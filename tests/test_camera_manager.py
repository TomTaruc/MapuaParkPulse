"""Deterministic tests for the managed V6 camera lifecycle.

Every process, clock, sleep, path, status read and frame read is injected, so
these tests never open a webcam, spawn Python, or touch a real camera key.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import camera_manager as cm
import server

JPEG_A = b"\xff\xd8" + b"FRAME-A" + b"payload-a" + b"\xff\xd9"
JPEG_B = b"\xff\xd8" + b"FRAME-B" + b"payload-b" + b"\xff\xd9"
JPEG_C = b"\xff\xd8" + b"FRAME-C" + b"payload-c" + b"\xff\xd9"


class FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


class FakeProcess:
    """Minimal subprocess stand-in with stop-file and termination awareness."""

    def __init__(self, *, pid=4242, stop_file=None, exit_after=None, exit_code=0,
                 ignore_terminate=False):
        self.pid = pid
        self.returncode = None
        self.stop_file = Path(stop_file) if stop_file else None
        self.exit_after = exit_after
        self.exit_code = exit_code
        self.ignore_terminate = ignore_terminate
        self.polls = 0
        self.terminations = 0
        self.kills = 0
        self.capture_released = False

    def poll(self):
        self.polls += 1
        if self.returncode is not None:
            return self.returncode
        if self.stop_file is not None and self.stop_file.exists():
            self.capture_released = True
            self.returncode = 0
            return 0
        if self.exit_after is not None and self.polls >= self.exit_after:
            self.returncode = self.exit_code
            return self.exit_code
        return None

    def terminate(self):
        self.terminations += 1
        if not self.ignore_terminate:
            self.returncode = -15

    def kill(self):
        self.kills += 1
        self.returncode = -9


class ManagerFixture:
    """Shared dependency injection setup for manager-only tests."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runtime = self.root / ".camera"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.paths = {
            "preview": self.runtime / "preview.jpg",
            "status": self.runtime / "status.json",
            "stop": self.runtime / "stop.request",
        }
        (self.root / "vision_worker.py").write_text("# worker stub\n", encoding="utf-8")
        self.clock = FakeClock()
        self.popens = []
        self.process_specs = []
        self.statuses = {}
        self.frames = []
        self.tokens = iter(["stream-token-1", "stream-token-2", "stream-token-3"])

    def tearDown(self):
        self.temp.cleanup()

    def popen_factory(self, argv, **kwargs):
        spec = dict(self.process_specs.pop(0)) if self.process_specs else {}
        spec.setdefault("stop_file", self.paths["stop"])
        process = FakeProcess(**spec)
        self.popens.append((argv, kwargs, process))
        return process

    def make_manager(self, **overrides):
        options = {
            "root": self.root,
            "paths": self.paths,
            "worker_script": self.root / "vision_worker.py",
            "popen_factory": self.popen_factory,
            "clock": self.clock,
            "sleep": self.clock.sleep,
            "env_builder": lambda env: dict(env),
            "status_reader": lambda path: self.statuses.get(str(path)),
            "frame_provider": (
                lambda path, max_age, now: (
                    self.frames.pop(0) if self.frames else cm.PreviewFrame()
                )
            ),
            "token_factory": lambda: next(self.tokens, "stream-token-x"),
            "server_port": 4567,
            "stop_grace_s": 0.2,
            "terminate_grace_s": 0.1,
        }
        options.update(overrides)
        return cm.CameraWorkerManager(**options)

    def start_body(self, mode="entrance", index=0):
        return {"mode": mode, "source": f"webcam:{index}", "deviceIndex": index}


class CameraManagerAudit(ManagerFixture, unittest.TestCase):
    def test_devices_are_enumerated_without_probing_a_camera(self):
        fake_cv2 = Mock()
        with patch.dict(sys.modules, {"cv2": fake_cv2}):
            with patch.dict(os.environ, {
                "PARKPULSE_CAMERA_DEVICES": "9,1,1,x,12",
            }):
                devices = cm.discover_devices()
        fake_cv2.VideoCapture.assert_not_called()
        self.assertEqual(devices, [
            {"id": "webcam:9", "index": 9, "label": "Default webcam (index 9)"},
            {"id": "webcam:1", "index": 1, "label": "Default webcam (index 1)"},
        ])
        with patch.dict(os.environ, {"PARKPULSE_CAMERA_DEVICES": ""}):
            self.assertEqual(cm.discover_devices()[0]["id"], "webcam:0")

    def test_start_builds_only_the_fixed_argv_and_uses_bound_loopback_port(self):
        manager = self.make_manager()
        status, payload = manager.start(self.start_body(index=3))
        self.assertEqual(status, 200)
        self.assertTrue(payload["running"])
        self.assertEqual(payload["deviceId"], "CAM-ENTRANCE")
        self.assertEqual(payload["streamToken"], "stream-token-1")
        self.assertEqual(len(self.popens), 1)
        argv, kwargs, _process = self.popens[0]
        self.assertEqual(argv, [
            sys.executable,
            str(self.root / "vision_worker.py"),
            "--source", "webcam:3",
            "--device-id", "CAM-ENTRANCE",
            "--camera-type", "entrance",
            "--lane", "entrance",
            "--server", "http://127.0.0.1:4567",
            "--paper-plate",
            "--preview-file", str(self.paths["preview"]),
            "--status-file", str(self.paths["status"]),
            "--stop-file", str(self.paths["stop"]),
            "--paper-confirm-frames", "2",
            "--min-confidence", "0.60",
            "--paper-roi", cm.DEFAULT_PAPER_ROI,
            "--capture-width", str(cm.DEFAULT_CAPTURE_WIDTH),
            "--capture-height", str(cm.DEFAULT_CAPTURE_HEIGHT),
        ])
        self.assertNotIn("--api-key", argv)
        self.assertNotIn("--config", argv)
        self.assertFalse(any("--" in item and "key" in item.lower() for item in argv))
        self.assertEqual(kwargs["cwd"], str(self.root))
        self.assertIsInstance(kwargs["env"], dict)

    def test_default_env_builder_preserves_pythonpath_and_adds_vision_dir(self):
        extra = self.root / "vision_libs"
        extra.mkdir(parents=True, exist_ok=True)
        existing = Path(self.root / "existing").as_posix()
        with patch.dict(os.environ, {
            "PYTHONPATH": existing,
            "PARKPULSE_PYTHONPATH": str(extra),
        }):
            env = cm.default_env_builder(dict(os.environ))
        self.assertIn(existing, env["PYTHONPATH"].split(os.pathsep))
        self.assertIn(str(extra), env["PYTHONPATH"].split(os.pathsep))
        with patch.dict(os.environ, {
            "PYTHONPATH": "", "PARKPULSE_PYTHONPATH": "",
        }), patch.object(cm, "VISION_DIR", extra):
            env = cm.default_env_builder({})
        self.assertEqual(env["PYTHONPATH"], str(extra))

    def test_duplicate_start_is_rejected_with_cam_entrance_already_running(self):
        manager = self.make_manager()
        manager.start(self.start_body())
        with self.assertRaises(cm.CameraConflictError) as caught:
            manager.start(self.start_body())
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.reason, "CAMERA_ALREADY_RUNNING")
        payload = caught.exception.payload()
        self.assertIn("CAMERA_ALREADY_RUNNING", json.dumps(payload))
        self.assertEqual(len(self.popens), 1)

    def test_lane_switch_stops_old_worker_and_clears_stale_artifacts(self):
        manager = self.make_manager()
        manager.start(self.start_body("entrance"))
        old_process = self.popens[0][2]
        self.paths["preview"].write_bytes(JPEG_A)
        self.paths["status"].write_text(json.dumps({"plate": "STALE"}), encoding="utf-8")
        self.paths["stop"].write_text("stale", encoding="utf-8")

        status, payload = manager.start(self.start_body("exit"))
        self.assertEqual(status, 200)
        self.assertIsNotNone(old_process.returncode, "old worker must exit first")
        self.assertEqual(old_process.terminations, 0, "stop file should be enough")
        self.assertEqual(len(self.popens), 2)
        argv = self.popens[1][0]
        self.assertIn("CAM-EXIT", argv)
        self.assertIn("exit", argv)
        for path in self.paths.values():
            self.assertFalse(path.exists(), f"{path} should be cleared")
        self.assertEqual(payload["mode"], "exit")
        self.assertEqual(payload["lane"], "exit")
        self.assertEqual(payload["deviceId"], "CAM-EXIT")
        self.assertEqual(payload["streamToken"], "stream-token-2")

    def test_crash_detection_sets_error_and_allows_restart(self):
        self.process_specs.append({
            "pid": 777, "exit_after": 2, "exit_code": 7, "stop_file": None,
        })
        self.statuses[str(self.paths["status"])] = {
            "state": "scanning", "plate": "ABC1234", "confidence": 0.9,
        }
        manager = self.make_manager()
        manager.start(self.start_body())
        payload = manager.status_payload()
        self.assertFalse(payload["running"])
        self.assertEqual(payload["state"], "error")
        self.assertEqual(payload["lastExitCode"], 7)
        self.assertIn("7", payload["error"])
        self.assertIsNone(payload["streamToken"])
        status, restarted = manager.start(self.start_body())
        self.assertEqual(status, 200)
        self.assertEqual(len(self.popens), 2)
        self.assertNotEqual(restarted["state"], "error")

    def test_missing_worker_script_is_reported_without_spawning(self):
        manager = self.make_manager(worker_script=self.root / "absent_worker.py")
        with self.assertRaises(cm.CameraManagerError) as caught:
            manager.start(self.start_body())
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.reason, "WORKER_MISSING")
        self.assertEqual(self.popens, [])

    def test_startup_os_failure_is_redacted(self):
        secret = "C:\\secrets\\camera-key-" + "Z" * 40
        manager = self.make_manager(
            popen_factory=Mock(side_effect=OSError(secret))
        )
        with self.assertRaises(cm.CameraManagerError) as caught:
            manager.start(self.start_body())
        self.assertEqual(caught.exception.reason, "WORKER_START_FAILED")
        self.assertEqual(str(caught.exception), "Worker could not be started (OSError)")
        self.assertNotIn("Z" * 40, str(caught.exception))

    def test_early_exit_without_status_is_reported_with_exit_code(self):
        self.process_specs.append({"exit_after": 1, "exit_code": 2, "stop_file": None})
        manager = self.make_manager()
        with self.assertRaises(cm.CameraManagerError) as caught:
            manager.start(self.start_body())
        self.assertEqual(caught.exception.reason, "WORKER_EXITED_EARLY")
        payload = manager.status_payload()
        self.assertEqual(payload["state"], "error")
        self.assertEqual(payload["lastExitCode"], 2)
        self.assertIn("2", payload["error"])

    def test_status_merges_worker_fields_and_redacts_secrets(self):
        secret = "A" * 64
        self.statuses[str(self.paths["status"])] = {
            "state": "plate_recognized",
            "detail": f"api-key={secret}",
            "mode": "entrance", "deviceId": "CAM-ENTRANCE",
            "deviceIndex": 0, "plate": "ABC1234", "confidence": 0.93,
            "bay": "S-01", "zone": "UPPER", "decision": "ALLOW",
            "reason": "STICKER_OK", "captureFps": 12.5, "ocrLatencyMs": 140,
            "framesCaptured": 20, "ocrRuns": 5,
            "lastFrameAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:01Z", "pid": 999,
            "error": "", "apiKey": secret, "keyHash": secret,
            "env": {"CAMERA_KEY": secret}, "argv": ["--api-key", secret],
        }
        self.frames.append(cm.PreviewFrame(JPEG_A, self.clock.now, True))
        manager = self.make_manager()
        manager.start(self.start_body())
        payload = manager.status_payload()
        serialized = json.dumps(payload)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("apiKey", payload)
        self.assertNotIn("keyHash", payload)
        self.assertNotIn("env", payload)
        self.assertNotIn("argv", payload)
        expected_keys = {
            "ok", "running", "state", "mode", "deviceId", "source", "lane",
            "phase", "detail", "recognizedPlate", "confidence", "bay", "zone",
            "decision", "reason", "captureFps", "ocrLatencyMs", "framesCaptured",
            "ocrRuns", "lastFrameAt", "streamUrl", "streamToken", "error",
            "pid", "startedAt", "updatedAt", "devices",
        }
        self.assertTrue(expected_keys.issubset(payload))
        self.assertEqual(payload["state"], "plate_recognized")
        self.assertEqual(payload["phase"], "plate_recognized")
        self.assertEqual(payload["recognizedPlate"], "ABC1234")
        self.assertEqual(payload["confidence"], 0.93)
        self.assertEqual(payload["bay"], "S-01")
        self.assertEqual(payload["zone"], "UPPER")
        self.assertEqual(payload["decision"], "ALLOW")
        self.assertEqual(payload["framesCaptured"], 20)
        self.assertEqual(payload["ocrRuns"], 5)
        self.assertEqual(payload["updatedAt"], "2026-01-01T00:00:01Z")
        self.assertIn("/api/gate/camera/preview.mjpg?token=", payload["streamUrl"])

    def test_stop_writes_stop_file_and_is_bounded_and_idempotent(self):
        manager = self.make_manager()
        manager.start(self.start_body())
        process = self.popens[0][2]
        self.paths["preview"].write_bytes(JPEG_A)
        self.paths["status"].write_text('{"state":"scanning"}', encoding="utf-8")
        payload = manager.stop()
        self.assertEqual(process.returncode, 0)
        self.assertTrue(process.capture_released)
        self.assertLessEqual(process.polls, 10)
        self.assertEqual(process.terminations, 0)
        self.assertEqual(process.kills, 0)
        self.assertEqual(payload["state"], "stopped")
        self.assertFalse(payload["running"])
        self.assertIsNone(payload["streamToken"])
        for path in self.paths.values():
            self.assertFalse(path.exists())
        manager.stop()
        self.assertEqual(len(self.popens), 1)

    def test_stop_escalates_to_terminate_then_kill(self):
        self.process_specs.append({"ignore_terminate": True, "stop_file": None})
        manager = self.make_manager()
        manager.start(self.start_body())
        process = self.popens[0][2]
        manager.stop()
        self.assertEqual(process.terminations, 1)
        self.assertEqual(process.kills, 1)
        self.assertEqual(process.returncode, -9)
        self.assertLessEqual(process.polls, 20)

    def test_disconnect_does_not_stop_the_worker(self):
        manager = self.make_manager()
        manager.start(self.start_body())
        self.frames.extend([
            cm.PreviewFrame(JPEG_A, self.clock.now, True),
            cm.PreviewFrame(JPEG_B, self.clock.now, True),
        ])

        class ClosingSocket(io.BytesIO):
            def write(self, data):
                super().write(data)
                if b"FRAME-B" in data:
                    raise BrokenPipeError("kiosk navigated away")

        handler = SimpleNamespace(
            wfile=ClosingSocket(),
            send_response=Mock(),
            send_header=Mock(),
            end_headers=Mock(),
        )
        server.Handler.stream_camera_preview(
            handler, manager, {"token": ["stream-token-1"]}
        )
        self.assertTrue(manager.running)
        self.assertEqual(len(self.popens), 1)
        self.assertIn(b"--frame", handler.wfile.getvalue())
        self.assertIn(JPEG_B, handler.wfile.getvalue())

    def test_stream_session_is_bound_to_generation(self):
        manager = self.make_manager()
        manager.start(self.start_body())
        self.frames.extend([
            cm.PreviewFrame(JPEG_A, self.clock.now, True),
            cm.PreviewFrame(JPEG_B, self.clock.now, True),
        ])
        generation, frame = manager.begin_stream_session("stream-token-1")
        self.assertTrue(frame.fresh)
        manager.start(self.start_body(mode="exit"))
        self.frames.append(cm.PreviewFrame(JPEG_C, self.clock.now, True))
        self.assertIsNone(manager.stream_frame("stream-token-1", generation))
        new_gen, new_frame = manager.begin_stream_session("stream-token-2")
        self.assertNotEqual(generation, new_gen)
        self.assertTrue(new_frame.fresh)

    def test_fixed_argv_validation_rejects_injection(self):
        manager = self.make_manager()
        bad_bodies = [
            {"mode": "../exit", "source": "webcam:0", "deviceIndex": 0},
            {"mode": "entrance", "source": "webcam:0 --api-key secret", "deviceIndex": 0},
            {"mode": "entrance", "source": "clip:C:\\secret.mp4", "deviceIndex": 0},
            {"mode": "entrance", "source": "webcam:10", "deviceIndex": 10},
            {"mode": "entrance", "source": "webcam:0", "deviceIndex": "0"},
            {"mode": "entrance", "source": "webcam:0", "deviceIndex": True},
            {"mode": "entrance", "source": "webcam:0"},
        ]
        for body in bad_bodies:
            with self.assertRaises(cm.CameraManagerError, msg=str(body)):
                manager.start(body)
        self.assertEqual(self.popens, [])
        with self.assertRaises(cm.CameraManagerError):
            cm.build_worker_argv(
                worker_script=self.root / "vision_worker.py",
                source="webcam:0", device_index=0, mode="entrance",
                server_url="http://evil.example:4567",
                preview_file=self.paths["preview"], status_file=self.paths["status"],
                stop_file=self.paths["stop"],
            )

    def test_status_reader_and_preview_reader_handle_bad_files(self):
        missing = self.runtime / "missing.json"
        self.assertIsNone(cm.read_status_file(missing))
        missing.write_text("not json", encoding="utf-8")
        self.assertIsNone(cm.read_status_file(missing))
        missing.write_text('{"state":"ready"}', encoding="utf-8")
        self.assertEqual(cm.read_status_file(missing), {"state": "ready"})

        read = cm.read_preview_frame
        self.assertFalse(read(self.paths["preview"], 3.0, self.clock.now).fresh)
        self.paths["preview"].write_bytes(b"not a jpeg")
        self.assertFalse(read(self.paths["preview"], 3.0, self.clock.now).fresh)
        self.paths["preview"].write_bytes(JPEG_A)
        os.utime(self.paths["preview"], (self.clock.now, self.clock.now))
        fresh = read(self.paths["preview"], 3.0, self.clock.now)
        self.assertTrue(fresh.fresh)
        self.assertEqual(fresh.data, JPEG_A)
        os.utime(self.paths["preview"], (self.clock.now - 30, self.clock.now - 30))
        self.assertFalse(read(self.paths["preview"], 3.0, self.clock.now).fresh)

    def test_stream_token_is_ephemeral_and_rejects_wrong_values(self):
        manager = self.make_manager()
        manager.start(self.start_body())
        with self.assertRaises(cm.CameraManagerError) as caught:
            manager.require_stream_token("wrong")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.reason, "INVALID_STREAM_TOKEN")
        manager.require_stream_token("stream-token-1")
        manager.stop()
        with self.assertRaises(cm.CameraManagerError) as caught:
            manager.require_stream_token("stream-token-1")
        self.assertEqual(caught.exception.reason, "CAMERA_STREAM_INACTIVE")

    def test_stop_camera_manager_helper_stops_the_installed_manager(self):
        fake_manager = Mock()
        with patch.object(server, "CAMERA_MANAGER", fake_manager):
            server.stop_camera_manager()
        fake_manager.stop.assert_called_once_with()


class StubCameraManager:
    """HTTP-level stand-in; exercises routing without a real worker."""

    def __init__(self):
        self.token = "http-stream-token"
        self.frames = [
            cm.PreviewFrame(JPEG_A, 1_700_000_000.0, True),
            cm.PreviewFrame(JPEG_B, 1_700_000_000.0, True),
            cm.PreviewFrame(JPEG_C, 1_700_000_000.0, True),
        ]
        self.start_calls = []
        self.stop_calls = 0
        self.server_port = 4000
        self.status = {
            "ok": True, "running": True, "state": "scanning", "mode": "entrance",
            "phase": "scanning", "detail": "camera active",
            "recognizedPlate": "ABC1234", "streamToken": self.token,
        }

    def devices_payload(self):
        return {
            "ok": True,
            "devices": [{"id": "webcam:0", "index": 0, "label": "Default webcam (index 0)"}],
        }

    def status_payload(self):
        return dict(self.status)

    def start(self, body):
        self.start_calls.append(body)
        return 200, {"ok": True, "state": "running"}

    def stop(self):
        self.stop_calls += 1
        return {"ok": True, "state": "stopped"}

    def require_stream_token(self, token):
        if token != self.token:
            raise cm.CameraManagerError(
                "Invalid camera stream token", status=403, reason="INVALID_STREAM_TOKEN"
            )

    def begin_stream_session(self, token):
        self.require_stream_token(token)
        frame = self.get_preview_frame()
        return 1, frame

    def stream_frame(self, token, generation):
        if token != self.token or generation != 1:
            return None
        return self.get_preview_frame()

    def get_preview_frame(self):
        return self.frames.pop(0) if self.frames else cm.PreviewFrame()

    def refresh(self):
        return True

    def sleep(self, seconds):
        return None


class CameraHTTPAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        server.configure_db(Path(cls.temp.name) / "camera-http.db")
        server.get_db()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        server.reset_camera_manager()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)
        server.configure_db(None)
        cls.temp.cleanup()

    def setUp(self):
        server.reset_camera_manager()
        self.manager = StubCameraManager()
        server.configure_camera_manager(manager=self.manager)

    def api(self, path, method="GET", body=None, headers=None):
        all_headers = {"Content-Type": "application/json"}
        all_headers.update(headers or {})
        request = Request(
            self.base_url + path,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers=all_headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=5) as response:
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
                try:
                    return response.status, json.loads(raw), content_type
                except ValueError:
                    return response.status, raw, content_type
        except HTTPError as error:
            raw = error.read()
            try:
                return error.code, json.loads(raw), error.headers.get("Content-Type", "")
            except ValueError:
                return error.code, raw, error.headers.get("Content-Type", "")

    def test_http_routes_need_no_admin_token(self):
        status, document, _ = self.api("/api/gate/camera/devices")
        self.assertEqual(status, 200, document)
        self.assertEqual(document["devices"][0]["id"], "webcam:0")
        status, document, _ = self.api("/api/gate/camera/status")
        self.assertEqual(status, 200, document)
        self.assertEqual(document["state"], "scanning")
        status, document, _ = self.api("/api/gate/camera/start", "POST", {
            "mode": "entrance", "source": "webcam:0", "deviceIndex": 0,
        })
        self.assertEqual(status, 200, document)
        self.assertEqual(len(self.manager.start_calls), 1)
        status, document, _ = self.api("/api/gate/camera/stop", "POST")
        self.assertEqual(status, 200, document)
        self.assertEqual(self.manager.stop_calls, 1)

    def test_http_loopback_is_required_for_all_camera_endpoints(self):
        with patch.object(server, "_is_loopback", return_value=False):
            for path in (
                "/api/gate/camera/devices", "/api/gate/camera/status",
                "/api/gate/camera/preview.mjpg?token=http-stream-token",
            ):
                status, document, _ = self.api(path)
                self.assertEqual(status, 403, (path, document))
            for path in ("/api/gate/camera/start", "/api/gate/camera/stop"):
                status, document, _ = self.api(path, "POST", {
                    "mode": "entrance", "source": "webcam:0", "deviceIndex": 0,
                })
                self.assertEqual(status, 403, (path, document))
        self.assertEqual(self.manager.start_calls, [])
        self.assertEqual(self.manager.stop_calls, 0)

    def test_http_post_same_origin_still_rejected(self):
        status, document, _ = self.api("/api/gate/camera/start", "POST", {
            "mode": "entrance", "source": "webcam:0", "deviceIndex": 0,
        }, headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403, document)
        self.assertEqual(self.manager.start_calls, [])

    def test_http_preview_stream_is_multipart_and_token_checked(self):
        status, body, content_type = self.api(
            "/api/gate/camera/preview.mjpg?token=http-stream-token"
        )
        self.assertEqual(status, 200)
        self.assertIn("multipart/x-mixed-replace", content_type)
        self.assertIn("boundary=frame", content_type)
        self.assertEqual(body.count(b"--frame"), 2)
        self.assertIn(JPEG_B, body)
        self.assertIn(JPEG_C, body)

        self.manager.frames.append(cm.PreviewFrame(JPEG_A, 1_700_000_000.0, True))
        status, document, _ = self.api("/api/gate/camera/preview.mjpg?token=wrong")
        self.assertEqual(status, 403, document)
        self.manager.frames.append(cm.PreviewFrame(JPEG_A, 1_700_000_000.0, True))
        status, document, _ = self.api("/api/gate/camera/preview.mjpg")
        self.assertEqual(status, 403, document)
        self.manager.frames.clear()
        status, document, _ = self.api(
            "/api/gate/camera/preview.mjpg?token=http-stream-token"
        )
        self.assertEqual(status, 503, document)

    def test_http_status_endpoint_never_returns_keys_or_environment(self):
        secret = "B" * 64
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        runtime = Path(temp.name)
        manager = cm.CameraWorkerManager(
            root=runtime,
            paths={
                "preview": runtime / "preview.jpg",
                "status": runtime / "status.json",
                "stop": runtime / "stop.request",
            },
            worker_script=runtime / "vision_worker.py",
            popen_factory=Mock(),
            clock=lambda: 1_700_000_000.0,
            sleep=lambda seconds: None,
            env_builder=lambda env: dict(env),
            status_reader=lambda path: {
                "state": "ready", "detail": f"key={secret}",
                "error": secret, "apiKey": secret,
                "env": {"PYTHONPATH": secret}, "argv": ["--api-key", secret],
            },
            frame_provider=lambda path, max_age, now: cm.PreviewFrame(),
            server_port=self.httpd.server_port,
        )
        server.configure_camera_manager(manager=manager)
        status, document, _ = self.api("/api/gate/camera/status")
        self.assertEqual(status, 200, document)
        serialized = json.dumps(document)
        self.assertNotIn(secret, serialized)
        for forbidden in ("apiKey", "argv", "env", "PYTHONPATH"):
            self.assertNotIn(forbidden, serialized)


if __name__ == "__main__":
    unittest.main()
