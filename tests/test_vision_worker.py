"""Deterministic regression tests for the camera vision worker.

These tests use mocked captures, OCR readers, models and HTTP responses. They
verify pipeline logic only; they are not physical webcam or optical tests. The
environment used for local QA has the optional vision packages installed under
``C:\\ppvision`` (set PYTHONPATH when running these tests).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

import db_schema
import demo_data
import server
import vision_worker

try:
    import numpy as np
except ImportError:
    np = None


class FakeResponse:
    def __init__(self, body=None):
        self.body = b'{"ok": true}' if body is None else body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


class FakeCLAHE:
    def apply(self, gray):
        return gray


class FakeQRDetector:
    def detectAndDecode(self, _frame):
        return "", None, None


class FakeCV2:
    """Small numpy-backed OpenCV stand-in for deterministic pipeline tests."""

    COLOR_BGR2GRAY = 6
    COLOR_BGRA2GRAY = 7
    INTER_CUBIC = 2
    THRESH_BINARY = 0
    THRESH_OTSU = 8
    ADAPTIVE_THRESH_GAUSSIAN_C = 1
    CAP_PROP_POS_FRAMES = 1
    error = RuntimeError

    @staticmethod
    def cvtColor(image, _code):
        array = np.asarray(image)
        if array.ndim == 2:
            return array
        channels = array[..., :3].astype(np.float32)
        gray = channels @ np.array([0.114, 0.587, 0.299], dtype=np.float32)
        return np.clip(gray, 0, 255).astype(np.uint8)

    @staticmethod
    def createCLAHE(**_kwargs):
        return FakeCLAHE()

    @staticmethod
    def convertScaleAbs(image, alpha=1.0, beta=0.0):
        return np.clip(np.asarray(image) * alpha + beta, 0, 255).astype(np.uint8)

    @staticmethod
    def resize(image, _dsize=None, fx=1.0, fy=1.0, interpolation=None):
        array = np.asarray(image)
        return np.repeat(
            np.repeat(array, max(1, int(round(fy))), axis=0),
            max(1, int(round(fx))), axis=1,
        )

    @staticmethod
    def threshold(image, threshold, maxval, _flags=0):
        binary = (np.asarray(image) > threshold).astype(np.uint8) * maxval
        return threshold, binary

    @staticmethod
    def adaptiveThreshold(image, maxval, *_args, **_kwargs):
        array = np.asarray(image)
        return (array > array.mean()).astype(np.uint8) * maxval

    @staticmethod
    def QRCodeDetector():
        return FakeQRDetector()

    @staticmethod
    def pointPolygonTest(_polygon, _point, _measure=False):
        return 1

    @staticmethod
    def imshow(*_args):
        return None

    @staticmethod
    def waitKey(*_args):
        return 0

    @staticmethod
    def destroyAllWindows():
        return None


class FakeOCRReader:
    """Fixed EasyOCR-style readings; not a real OCR engine."""

    def __init__(self, readings):
        self.readings = readings
        self.calls = []

    def readtext(self, image, detail=1):
        self.calls.append(image)
        if callable(self.readings):
            return self.readings(image)
        return [tuple(item) for item in self.readings]


class FakeCapture:
    """Minimal VideoCapture stand-in; not a real camera."""

    def __init__(self, frames=(), opened=True, read_error=None):
        self.frames = list(frames)
        self.opened = opened
        self.read_error = read_error
        self.read_count = 0
        self.released = False

    def isOpened(self):
        return self.opened

    def read(self):
        self.read_count += 1
        if self.read_error is not None:
            raise self.read_error
        if self.read_count <= len(self.frames):
            return True, self.frames[self.read_count - 1]
        return False, None

    def set(self, *_args):
        return True

    def release(self):
        self.released = True


class FakeBox:
    def __init__(self, confidence, xyxy):
        self.conf = [confidence]
        self.xyxy = [np.array(list(xyxy), dtype=float)]


class FakeDetection:
    def __init__(self, boxes):
        self.boxes = boxes


class FakePlateModel:
    def __init__(self, box=None):
        self.boxes = [box or FakeBox(0.9, (20, 20, 90, 60))]

    def __call__(self, crop, verbose=False):
        return [FakeDetection(self.boxes)]


class RecordingPipeline:
    """Captures main() config without starting real vision work."""

    last_config = {}

    def __init__(self, config):
        self.config = config
        RecordingPipeline.last_config = config
        self.device_id = config.get("device_id", "CAM-UNKNOWN")
        self.source_mode = config.get("mode", "live")
        self.server_url = config.get("server_url", "")
        self.detection_mode = config.get("detection_mode", "vehicle")
        self.paper_confirm_frames = config.get("paper_confirm_frames", 2)
        self.confidence_threshold = config.get("min_confidence", 0.6)
        self.ocr_hint = "OCR hint: mocked"

    def run_entrance_loop(self, source):
        self.config["captured_source"] = source
        return True


@unittest.skipIf(np is None, "numpy is required for mocked frame tests")
class VisionWorkerAudit(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.keys_file = self.root / "camera_keys.json"
        self.keys_file.write_text(json.dumps({"CAM-TEST": "unit-test-key"}), encoding="utf-8")
        self.plates_file = self.root / "demo_plates.json"
        self.plates_file.write_text(json.dumps({
            "formats": ["LLLDDDD"],
            "registered": {"ABC1234": {"sticker": "STK-2026-001"}},
        }), encoding="utf-8")
        self.config = {
            "device_id": "CAM-TEST",
            "server_url": "http://127.0.0.1:9999",
            "api_key": "unit-test-key",
            "camera_keys_file": str(self.keys_file),
            "demo_plates_file": str(self.plates_file),
        }
        # Deterministic subprocess-free substitutes for optional vision stacks.
        # Individual tests may override these flags to exercise fail-closed paths.
        for target, value in (
            ("HAS_VISION", True), ("HAS_OCR", True), ("HAS_YOLO", False),
            ("cv2", FakeCV2()),
            ("easyocr", types.SimpleNamespace(
                Reader=lambda *_args, **_kwargs: FakeOCRReader([])
            )),
        ):
            patcher = patch.object(vision_worker, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def make_frame(height=120, width=240):
        return np.full((height, width, 3), 140, dtype=np.uint8)

    def capture_events(self, pipeline, action):
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append((request, timeout))
            return FakeResponse()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = action()
        payloads = [json.loads(request.data.decode("utf-8")) for request, _ in captured]
        return result, payloads, captured[0][0] if captured else None

    # ── Existing behaviour preserved ──────────────────────────────────────────

    def test_api_key_and_registry_file_overrides(self):
        config = dict(self.config)
        config.pop("api_key")
        pipeline = vision_worker.VisionPipeline(config)
        self.assertEqual(pipeline.api_key, "unit-test-key")
        self.assertEqual(
            pipeline.demo_plates["registered"]["ABC1234"]["sticker"],
            "STK-2026-001",
        )

    def test_unknown_source_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            vision_worker.VisionPipeline({**self.config, "mode": "camera-from-ai"})

    def test_live_and_fallback_events_are_labelled_explicitly(self):
        fallback = {"replay", "synthetic", "test", "manual"}
        for mode in sorted(vision_worker.ALLOWED_MODES):
            with self.subTest(mode=mode):
                pipeline = vision_worker.VisionPipeline({**self.config, "mode": mode})
                _result, payloads, request = self.capture_events(
                    pipeline,
                    lambda p=pipeline: p.send_event({
                        "type": "PLATE_READ", "plate": "ABC1234",
                    }),
                )
                self.assertEqual(len(payloads), 1)
                payload = payloads[0]
                self.assertEqual(payload["sourceMode"], mode)
                self.assertEqual(payload["simulated"], mode in fallback)
                self.assertEqual(payload["deviceId"], "CAM-TEST")
                self.assertIsInstance(payload["observedAt"], int)
                self.assertEqual(request.get_header("X-camera-key"), "unit-test-key")
                self.assertEqual(request.full_url, "http://127.0.0.1:9999/api/vision/event")

    def test_replay_mode_is_never_reported_as_live(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "replay"})
        _result, payloads, _request = self.capture_events(
            pipeline,
            lambda: pipeline.send_event({
                "type": "PLATE_READ", "plate": "ABC1234",
            }),
        )
        self.assertEqual(payloads[0]["sourceMode"], "replay")
        self.assertTrue(payloads[0]["simulated"])

    def test_event_payload_cannot_claim_simulated_for_live_mode(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        _result, payloads, _request = self.capture_events(
            pipeline,
            lambda: pipeline.send_event({
                "type": "PLATE_READ", "plate": "ABC1234", "simulated": True,
            }),
        )
        self.assertFalse(payloads[0]["simulated"])

    def test_synthetic_mode_sends_one_clearly_labelled_event(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "synthetic", "plate": "ABC1234",
            "lane": "exit", "limit": 1, "interval": 0,
        })
        result, payloads, _request = self.capture_events(
            pipeline, lambda: pipeline.run_entrance_loop("synthetic")
        )
        self.assertTrue(result)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["type"], "PLATE_READ")
        self.assertEqual(payloads[0]["plate"], "ABC1234")
        self.assertEqual(payloads[0]["lane"], "exit")
        self.assertEqual(payloads[0]["sourceMode"], "synthetic")
        self.assertEqual(payloads[0]["source"], "synthetic")
        self.assertTrue(payloads[0]["simulated"])

    def test_synthetic_without_configured_plate_uses_registry(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "synthetic", "limit": 2, "interval": 0,
        })
        result, payloads, _request = self.capture_events(
            pipeline, lambda: pipeline.run_entrance_loop("synthetic")
        )
        self.assertTrue(result)
        self.assertEqual([p["plate"] for p in payloads], ["ABC1234", "ABC1234"])
        self.assertTrue(all(p["simulated"] for p in payloads))

    def test_synthetic_transport_failure_is_bounded_and_nonzero(self):
        retry_config = self.root / "retry-camera.json"
        retry_config.write_text(json.dumps({
            "api_key": "unit-test-key",
            "max_delivery_attempts": 2,
            "delivery_retry_delay_s": 0,
        }), encoding="utf-8")
        captured = []

        def timed_out(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            raise TimeoutError("timed out")

        stdout, stderr = io.StringIO(), io.StringIO()
        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-TEST",
            "--server", "http://127.0.0.1:9999", "--config", str(retry_config),
            "--plate", "ZZZ9999", "--once", "--interval", "0",
        ]
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=timed_out), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)

        output = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["eventId"], captured[1]["eventId"])
        self.assertEqual(captured[0]["observedAt"], captured[1]["observedAt"])
        self.assertIn("delivery failed after 2 attempt(s): timed out", output)
        self.assertNotIn("-> None", output)
        self.assertNotIn("unit-test-key", output)

    def test_synthetic_malformed_server_response_is_nonzero(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-TEST",
            "--api-key", "unit-test-key", "--server", "http://127.0.0.1:9999",
            "--plate", "ZZZ9999", "--once", "--interval", "0",
        ]
        malformed = FakeResponse(b'{"unexpected": true}')
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", return_value=malformed), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)

        output = stdout.getvalue() + stderr.getvalue()
        self.assertIn("malformed server response", output)
        self.assertNotIn("-> None", output)
        self.assertNotIn("unit-test-key", output)

    def test_manual_heartbeat_is_simulated(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "manual"})
        _result, payloads, _request = self.capture_events(
            pipeline, pipeline.send_heartbeat
        )
        self.assertEqual(payloads[0]["type"], "HEARTBEAT")
        self.assertEqual(payloads[0]["sourceMode"], "manual")
        self.assertEqual(payloads[0]["source"], "manual")
        self.assertTrue(payloads[0]["simulated"])

    def test_live_loop_fails_closed_without_vision_dependencies(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append(request)
            return FakeResponse()

        with patch.object(vision_worker, "HAS_VISION", False), \
             patch.object(vision_worker, "HAS_YOLO", False), \
             patch.object(vision_worker, "HAS_OCR", False), \
             patch.object(pipeline, "_open_source", side_effect=AssertionError("should not open")), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertFalse(pipeline._require_live_dependencies())
            self.assertFalse(pipeline.run_entrance_loop("webcam:0"))
            pipeline.send_event({"type": "HEARTBEAT"})

        self.assertEqual(len(captured), 1)
        self.assertEqual(json.loads(captured[0].data.decode("utf-8"))["sourceMode"], "live")

    # ── A02: registry-independent OCR normalization ───────────────────────────

    def test_normalization_preserves_sequence_without_registry_bias(self):
        pipeline = vision_worker.VisionPipeline(self.config)
        self.assertEqual(pipeline.normalize_plate("abc-1234"), ("ABC1234", 1.0))
        self.assertEqual(pipeline.normalize_plate("ZZZ0000"), ("ZZZ0000", 1.0))
        self.assertEqual(pipeline.normalize_plate("ABCI234"), ("ABCI234", 0.8))
        self.assertEqual(pipeline.normalize_plate("ABC123L"), ("ABC123L", 0.95))
        self.assertEqual(pipeline.normalize_plate("---"), ("", 0.0))

    def test_ambiguous_characters_are_flagged_not_substituted(self):
        pipeline = vision_worker.VisionPipeline(self.config)
        info = pipeline.analyze_plate_text("ABCI234")
        self.assertEqual(info["plate"], "ABCI234")
        self.assertTrue(info["uncertain"])
        self.assertIn("ABC1234", info["alternatives"])
        self.assertEqual(
            pipeline.demo_plates["registered"]["ABC1234"]["sticker"],
            "STK-2026-001",
        )

    def test_unrelated_text_and_invalid_lengths_are_rejected(self):
        pipeline = vision_worker.VisionPipeline(self.config)
        for text in ("PARKING", "ABCDEFG", "1234567", "ABC12345", "", "   ", "NO ENTRY!"):
            with self.subTest(text=text):
                self.assertEqual(pipeline.normalize_plate(text), ("", 0.0))

    def test_ocr_hint_is_hint_only(self):
        pipeline = vision_worker.VisionPipeline(self.config)
        hint = pipeline.ocr_hint
        self.assertIn("LLLDDDD", hint)
        self.assertIn("ABC1234", hint)
        self.assertIn("hint only", hint)

    def test_duplicate_suppression_requires_successful_delivery(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "min_confidence": 0.6,
            "duplicate_suppression_ms": 8000,
        })
        self.assertFalse(pipeline._should_send_plate("ABC1234", 0.4))
        self.assertTrue(pipeline._should_send_plate("ABC1234", 0.8))
        first_event_id = pipeline._pending_event_ids["ABC1234"]
        self.assertTrue(pipeline.record_send_result("ABC1234", success=True))
        self.assertFalse(pipeline._should_send_plate("ABC1234", 0.8))

        retry = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "min_confidence": 0.6,
            "duplicate_suppression_ms": 8000,
        })
        self.assertTrue(retry._should_send_plate("ZZZ0000", 0.9))
        retry_event_id = retry._pending_event_ids["ZZZ0000"]
        self.assertFalse(retry.record_send_result("ZZZ0000", success=False))
        self.assertTrue(retry._should_send_plate("ZZZ0000", 0.9))
        self.assertEqual(retry._pending_event_ids["ZZZ0000"], retry_event_id)
        self.assertNotEqual(first_event_id, retry_event_id)

    # ── A01/A10: OCR reading, paper mode and vehicle mode ─────────────────────

    def test_read_plate_accepts_unregistered_high_confidence_plate(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        pipeline._ocr_reader = FakeOCRReader([([], "XYZ2345", 0.95)])
        result = pipeline.read_plate(self.make_frame(), (0, 0, 240, 120))
        self.assertIsNotNone(result)
        self.assertEqual(result.plate, "XYZ2345")
        self.assertEqual(result.confidence, 0.95)
        self.assertFalse(result.uncertain)
        self.assertNotIn("XYZ2345", pipeline.demo_plates["registered"])

    def test_read_plate_rejects_low_confidence_empty_and_invalid_text(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        pipeline._ocr_reader = FakeOCRReader([
            ([], "ABC1234", 0.4), ([], "PARKING", 0.99), ([], "", 0.99),
        ])
        self.assertIsNone(pipeline.read_plate(self.make_frame(), (0, 0, 240, 120)))

    def test_read_plate_selects_highest_confidence_valid_region(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        pipeline._ocr_reader = FakeOCRReader([
            ([], "ABC1234", 0.70), ([], "ZZZ0000", 0.95), ([], "BAD", 0.99),
        ])
        result = pipeline.read_plate(self.make_frame(), (0, 0, 240, 120))
        self.assertEqual(result.plate, "ZZZ0000")
        self.assertEqual(result.confidence, 0.95)

    def test_malformed_frames_are_rejected(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
        })
        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
        bad_frames = (
            None,
            np.array([]),
            np.arange(10, dtype=np.uint8),
            np.zeros((10, 10, 3), dtype=np.uint8),
            np.zeros((120, 240, 5), dtype=np.uint8),
        )
        for frame in bad_frames:
            with self.subTest(shape=getattr(frame, "shape", None)):
                self.assertIsNone(pipeline.read_plate(frame, (0, 0, 240, 120)))
                self.assertEqual(pipeline.process_paper_frame(frame), [])

    def test_grayscale_frame_is_accepted_in_paper_mode(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 1,
        })
        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
        frame = self.make_frame()[:, :, 0]
        results = pipeline.process_paper_frame(frame)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].plate, "ABC1234")

    def test_paper_mode_uses_ocr_without_vehicle_detection_or_yolo(self):
        config = {
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 1,
        }
        pipeline = vision_worker.VisionPipeline(config)
        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
        frame = self.make_frame()
        with patch.multiple(vision_worker, HAS_VISION=True, HAS_YOLO=False, HAS_OCR=True), \
             patch.object(vision_worker, "YOLO", side_effect=AssertionError("YOLO must not load")), \
             patch.object(pipeline, "vehicle_bboxes", side_effect=AssertionError("must not call vehicle_bboxes")):
            self.assertTrue(pipeline._require_live_dependencies())
            results = pipeline.process_frame_entrance(frame)
        self.assertEqual([result.plate for result in results], ["ABC1234"])
        self.assertEqual(results[0].bbox, pipeline._resolve_paper_roi(frame[:, :, 0]))

    def test_paper_mode_requires_repeated_frame_confirmation(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 2,
        })
        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
        frame = self.make_frame()
        with patch.object(pipeline, "_should_send_plate", wraps=pipeline._should_send_plate) as gate:
            first = pipeline.process_frame_entrance(frame)
            self.assertEqual(first, [])
            self.assertEqual(pipeline._paper_candidates["ABC1234"][0], 1)
            second = pipeline.process_frame_entrance(frame)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].plate, "ABC1234")
        self.assertEqual(gate.call_count, 1)
        self.assertNotIn("ABC1234", pipeline._paper_candidates)

    def test_paper_roi_accepts_pixels_and_normalized_values(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "detection_mode": "paper", "paper_roi": "0.25,0.25,0.75,0.75",
        })
        gray = pipeline._frame_to_gray(self.make_frame())
        self.assertEqual(pipeline._resolve_paper_roi(gray), (60, 30, 180, 90))

        pipeline.paper_roi_spec = "10,20,500,500"
        self.assertEqual(pipeline._resolve_paper_roi(gray), (10, 20, 240, 120))

        pipeline.paper_roi_spec = [0, 0, 1, 1]
        self.assertEqual(pipeline._resolve_paper_roi(gray), (0, 0, 240, 120))

        pipeline.paper_roi_spec = "1,2,3"
        self.assertEqual(pipeline._resolve_paper_roi(gray), (19, 14, 221, 106))

    def test_vehicle_mode_detects_vehicle_and_reads_plate_without_plate_model(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        pipeline._ocr_reader = FakeOCRReader([([], "XYZ1234", 0.93)])
        with patch.object(pipeline, "vehicle_bboxes", return_value=[(10, 10, 120, 80)]) as detect, \
             patch.object(pipeline, "read_qr", return_value=""):
            results = pipeline.process_frame_entrance(self.make_frame())
        detect.assert_called_once()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].plate, "XYZ1234")
        self.assertEqual(results[0].confidence, 0.93)
        self.assertEqual(results[0].bbox, (10, 10, 120, 80))

    def test_optional_plate_model_bbox_is_offset_to_frame_coordinates(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "plate_model": "missing-plate.pt",
        })
        pipeline._plate_model = FakePlateModel()
        expected = vision_worker.DetectionResult(
            plate="ABC1234", confidence=0.9, frame_time=0.0,
        )
        with patch.object(pipeline, "vehicle_bboxes", return_value=[(10, 10, 120, 80)]), \
             patch.object(pipeline, "read_plate", return_value=expected) as read_plate, \
             patch.object(pipeline, "read_qr", return_value=""):
            results = pipeline.process_frame_entrance(self.make_frame())
        read_plate.assert_called_once()
        bbox = read_plate.call_args.args[1]
        self.assertEqual(tuple(round(value, 2) for value in bbox), (30.0, 30.0, 100.0, 70.0))
        self.assertEqual(results[0].plate, "ABC1234")

    def test_unregistered_plate_reaches_send_event_as_live(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 1, "frame_stride": 1, "source": "webcam:0",
        })
        pipeline._ocr_reader = FakeOCRReader([([], "ZZZ0000", 0.95)])
        capture = FakeCapture(frames=[self.make_frame()])
        with patch.object(pipeline, "_open_source", return_value=capture):
            result, payloads, _request = self.capture_events(
                pipeline, lambda: pipeline.run_entrance_loop("webcam:0")
            )
        self.assertTrue(result)
        self.assertTrue(capture.released)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["plate"], "ZZZ0000")
        self.assertEqual(payloads[0]["sourceMode"], "live")
        self.assertFalse(payloads[0]["simulated"])
        self.assertEqual(payloads[0]["source"], "webcam")

    # ── Camera lifecycle, failures and stop handling ──────────────────────────

    def test_failed_open_capture_is_released(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
        })
        capture = FakeCapture(opened=False)
        stderr = io.StringIO()
        with patch.object(pipeline, "_open_source", return_value=capture), \
             contextlib.redirect_stderr(stderr):
            self.assertFalse(pipeline.run_entrance_loop("webcam:0"))
        self.assertTrue(capture.released)
        self.assertIn("Cannot open video source", stderr.getvalue())

    def test_live_zero_frame_run_fails_closed(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
        })
        capture = FakeCapture(frames=[])
        stderr = io.StringIO()
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch.object(pipeline, "process_frame_entrance", return_value=[]), \
             contextlib.redirect_stderr(stderr):
            self.assertFalse(pipeline.run_entrance_loop("webcam:0"))
        self.assertTrue(capture.released)
        self.assertIn("No frames received", stderr.getvalue())

    def test_replay_eof_terminates_without_looping_forever(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "replay", "detection_mode": "paper",
            "frame_stride": 1,
        })
        capture = FakeCapture(frames=[self.make_frame(), self.make_frame()])
        stdout = io.StringIO()
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch.object(pipeline, "process_frame_entrance", return_value=[]), \
             contextlib.redirect_stdout(stdout):
            self.assertTrue(pipeline.run_entrance_loop("clip:demo.mp4"))
        self.assertEqual(capture.read_count, 3)  # two frames + one EOF read
        self.assertTrue(capture.released)
        self.assertIn("Replay ended after 2 frame(s)", stdout.getvalue())

    def test_max_frames_stops_after_one_decoded_frame(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "frame_stride": 1, "max_frames": 1,
        })
        capture = FakeCapture(frames=[self.make_frame(), self.make_frame()])
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch.object(pipeline, "process_frame_entrance", return_value=[]):
            self.assertTrue(pipeline.run_entrance_loop("webcam:0"))
        self.assertEqual(capture.read_count, 1)
        self.assertTrue(capture.released)

    def test_capture_is_released_on_processing_error(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "frame_stride": 1,
        })
        capture = FakeCapture(frames=[self.make_frame()])
        stderr = io.StringIO()
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch.object(pipeline, "process_frame_entrance", side_effect=RuntimeError("boom")), \
             contextlib.redirect_stderr(stderr):
            self.assertFalse(pipeline.run_entrance_loop("webcam:0"))
        self.assertTrue(capture.released)
        self.assertIn("Frame processing failed: boom", stderr.getvalue())

    def test_keyboard_interrupt_stops_cleanly_and_releases(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "frame_stride": 1,
        })
        capture = FakeCapture(frames=[self.make_frame()])
        stdout = io.StringIO()
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch.object(pipeline, "process_frame_entrance", side_effect=KeyboardInterrupt), \
             contextlib.redirect_stdout(stdout):
            self.assertTrue(pipeline.run_entrance_loop("webcam:0"))
        self.assertTrue(capture.released)
        self.assertIn("Interrupted", stdout.getvalue())
        self.assertFalse(pipeline.running)

    def test_sigint_handler_is_installed_and_restored(self):
        pipeline = vision_worker.VisionPipeline(self.config)
        pipeline.running = True
        with patch("vision_worker.signal.signal", side_effect=[signal.SIG_DFL, None]) as signal_patch:
            with pipeline._sigint_stop():
                handler = signal_patch.call_args_list[0].args[1]
                handler(signal.SIGINT, None)
                self.assertFalse(pipeline.running)
            self.assertEqual(signal_patch.call_count, 2)
            self.assertEqual(signal_patch.call_args_list[1].args[1], signal.SIG_DFL)

    def test_preview_is_headless_safe(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "preview": True})
        stderr = io.StringIO()
        with patch.object(vision_worker.cv2, "imshow", side_effect=RuntimeError("no display")) as imshow, \
             patch.object(vision_worker.cv2, "waitKey", return_value=0), \
             contextlib.redirect_stderr(stderr):
            pipeline._show_preview(self.make_frame())
            pipeline._show_preview(self.make_frame())
        self.assertEqual(imshow.call_count, 1)
        self.assertTrue(pipeline._preview_unavailable)
        self.assertIn("Preview unavailable", stderr.getvalue())

    # ── Dependency failures fail closed ───────────────────────────────────────

    def test_missing_dependencies_fail_closed_in_both_modes(self):
        paper = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
        })
        vehicle = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "vehicle",
        })
        with patch.multiple(vision_worker, HAS_VISION=True, HAS_YOLO=False, HAS_OCR=False), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(paper._require_live_dependencies())
            self.assertFalse(vehicle._require_live_dependencies())
        with patch.multiple(vision_worker, HAS_VISION=True, HAS_YOLO=False, HAS_OCR=True), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(paper._require_live_dependencies())
            self.assertFalse(vehicle._require_live_dependencies())

    def test_model_and_ocr_load_errors_fail_closed(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        stderr = io.StringIO()
        with patch.object(vision_worker, "HAS_YOLO", True), \
             patch.object(vision_worker, "YOLO", side_effect=RuntimeError("weights missing")), \
             patch.object(vision_worker.easyocr, "Reader", side_effect=RuntimeError("ocr missing")), \
             contextlib.redirect_stderr(stderr):
            self.assertIsNone(pipeline.vehicle_model)
            self.assertEqual(pipeline.vehicle_bboxes(self.make_frame()), [])
            self.assertIsNone(pipeline.ocr_reader)
            self.assertIsNone(pipeline.read_plate(self.make_frame(), (0, 0, 240, 120)))
        self.assertIn("Vehicle model could not be loaded", stderr.getvalue())
        self.assertIn("EasyOCR could not be loaded", stderr.getvalue())

    # ── Hardened event contract, retries and HTTP handling ────────────────────

    def test_send_event_contract_fields_and_caller_event_id(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "source": "webcam:0",
        })
        _result, payloads, _request = self.capture_events(
            pipeline, lambda: pipeline.send_event({"type": "HEARTBEAT"})
        )
        payload = payloads[0]
        self.assertRegex(payload["eventId"], r"^[0-9a-f]{32}$")
        self.assertEqual(payload["source"], "webcam")
        self.assertIsInstance(payload["observedAt"], int)
        self.assertEqual(payload["sourceMode"], "live")

        _result, payloads, _request = self.capture_events(
            pipeline, lambda: pipeline.send_event({"eventId": "caller-supplied-id"})
        )
        self.assertEqual(payloads[0]["eventId"], "caller-supplied-id")
        self.assertRegex(payloads[0]["eventId"], r"^caller-supplied-id$")

    def test_send_event_does_not_label_non_live_events_as_webcam(self):
        for mode, expected in (
            ("replay", "video"), ("synthetic", "synthetic"),
            ("manual", "manual"), ("test", "test"),
        ):
            with self.subTest(mode=mode):
                pipeline = vision_worker.VisionPipeline({
                    **self.config, "mode": mode, "source": "webcam:0",
                })
                _result, payloads, _request = self.capture_events(
                    pipeline,
                    lambda p=pipeline: p.send_event({
                        "type": "HEARTBEAT", "source": "webcam",
                    }),
                )
                self.assertEqual(payloads[0]["source"], expected)
                self.assertEqual(payloads[0]["sourceMode"], mode)

    def test_event_source_classification_matrix(self):
        cases = (
            ("live", "webcam:0", "webcam"),
            ("live", "clip:entrance.mp4", "video"),
            ("live", "entrance_demo.mkv", "video"),
            ("live", "plate-front.png", "still"),
            ("live", "synthetic", "synthetic"),
            ("manual", "webcam:0", "manual"),
            ("test", "webcam:0", "test"),
        )
        for mode, source, expected in cases:
            with self.subTest(mode=mode, source=source):
                pipeline = vision_worker.VisionPipeline({
                    **self.config, "mode": mode, "source": source,
                })
                self.assertEqual(pipeline._event_source_for(source), expected)

        replay = vision_worker.VisionPipeline({
            **self.config, "mode": "replay", "source": "webcam:0",
            "allow_source_mode_mismatch": True,
        })
        self.assertEqual(replay._event_source_for("webcam:0"), "video")

    def test_observed_at_is_integer_milliseconds_from_frame_time(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        frame_time = 1_700_000_000.25
        observed = vision_worker.VisionPipeline._observed_at_ms(frame_time)
        self.assertEqual(observed, 1_700_000_000_250)
        self.assertIsInstance(observed, int)
        self.assertIsInstance(vision_worker.VisionPipeline._observed_at_ms("1700000000999"), int)
        self.assertIsInstance(vision_worker.VisionPipeline._observed_at_ms(None), int)

        _result, payloads, _request = self.capture_events(
            pipeline,
            lambda: pipeline.send_event({
                "type": "PLATE_READ", "observedAt": observed, "eventId": "frame-id",
            }),
        )
        self.assertEqual(payloads[0]["observedAt"], 1_700_000_000_250)
        self.assertIsInstance(payloads[0]["observedAt"], int)

    def test_failed_send_is_retried_with_the_same_event_id(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 1, "frame_stride": 1, "max_frames": 1,
            "source": "webcam:0",
        })
        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
        capture = FakeCapture(frames=[self.make_frame()])
        captured = []

        def flaky_urlopen(request, timeout=None):
            captured.append(request)
            if len(captured) == 1:
                raise urllib.error.URLError("offline")
            return FakeResponse()

        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch("urllib.request.urlopen", side_effect=flaky_urlopen):
            self.assertTrue(pipeline.run_entrance_loop("webcam:0"))
        payloads = [json.loads(request.data.decode("utf-8")) for request in captured]
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(payloads[0]["source"], "webcam")
        self.assertTrue(all(isinstance(p["observedAt"], int) for p in payloads))
        self.assertTrue(capture.released)

    def test_successful_send_commits_duplicate_cooldown(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 1, "frame_stride": 1, "max_frames": 2,
            "duplicate_suppression_ms": 8000,
        })
        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
        capture = FakeCapture(frames=[self.make_frame(), self.make_frame()])
        with patch.object(pipeline, "_open_source", return_value=capture):
            result, payloads, _request = self.capture_events(
                pipeline, lambda: pipeline.run_entrance_loop("webcam:0")
            )
        self.assertTrue(result)
        self.assertEqual(len(payloads), 1)
        self.assertIn("ABC1234", pipeline.last_plate_read)

    def test_http_error_is_handled_without_logging_api_key(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        error = urllib.error.HTTPError(
            "http://127.0.0.1:9999/api/vision/event", 401, "Unauthorized",
            {}, io.BytesIO(b"camera key rejected"),
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("urllib.request.urlopen", side_effect=error), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = pipeline.send_event({"type": "HEARTBEAT"})
        self.assertIsNone(result)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertIn("Event rejected (401)", output)
        self.assertNotIn("unit-test-key", output)

    # ── V2-08: delivery vs authorization decision ─────────────────────────────

    def test_domain_denial_is_delivered_and_commits_duplicate_cooldown(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "source": "webcam:0",
            "duplicate_suppression_ms": 8000,
        })
        denial = {
            "ok": False, "reason": "LANE_BUSY",
            "authorizationId": "auth-existing", "eventId": "denial-event",
        }
        error = urllib.error.HTTPError(
            "http://127.0.0.1:9999/api/vision/event", 409, "Conflict",
            {}, io.BytesIO(json.dumps(denial).encode("utf-8")),
        )
        self.assertTrue(pipeline._should_send_plate("ABC1234", 0.9))
        with patch("urllib.request.urlopen", side_effect=error):
            response = pipeline.send_event({
                "type": "PLATE_READ", "plate": "ABC1234",
                "confidence": 0.9, "lane": "entrance",
                "eventId": pipeline._pending_event_ids["ABC1234"],
            })
        self.assertEqual(response, denial)
        self.assertTrue(pipeline._send_succeeded(response))
        self.assertTrue(pipeline.record_send_result(
            "ABC1234", pipeline._send_succeeded(response)
        ))
        self.assertIn("ABC1234", pipeline.last_plate_read)
        self.assertNotIn("ABC1234", pipeline._pending_event_ids)
        self.assertFalse(pipeline._should_send_plate("ABC1234", 0.9))

    def test_camera_auth_failure_is_not_treated_as_delivered(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "source": "webcam:0",
        })
        error = urllib.error.HTTPError(
            "http://127.0.0.1:9999/api/vision/event", 401, "Unauthorized",
            {}, io.BytesIO(b'{"error": "camera key rejected"}'),
        )
        with patch("urllib.request.urlopen", side_effect=error):
            response = pipeline.send_event({"type": "HEARTBEAT"})
        self.assertIsNone(response)
        self.assertFalse(pipeline._send_succeeded(response))

    def test_transport_failures_retry_with_bounded_event_identity(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "detection_mode": "paper",
            "paper_confirm_frames": 1, "source": "webcam:0",
            "duplicate_suppression_ms": 0, "max_delivery_attempts": 2,
            "delivery_retry_delay_s": 0,
        })
        captured = []

        def offline(request, timeout=None):
            captured.append(request)
            raise urllib.error.URLError("offline")

        with patch("urllib.request.urlopen", side_effect=offline), \
             contextlib.redirect_stdout(io.StringIO()):
            for plate in ("ABC1234", "ZZZ9999"):
                for _ in range(2):
                    self.assertTrue(pipeline._should_send_plate(plate, 0.95))
                    event = {
                        "type": "PLATE_READ", "plate": plate, "confidence": 0.95,
                        "lane": "entrance",
                        "eventId": pipeline._pending_event_ids.get(plate) or pipeline._new_event_id(),
                        "source": "webcam",
                    }
                    response = pipeline.send_event(event)
                    delivered = pipeline._send_succeeded(response)
                    pipeline.record_send_result(plate, delivered)
                    if delivered:
                        break

        payloads = [json.loads(request.data.decode("utf-8")) for request in captured]
        self.assertEqual(len(payloads), 4)  # two attempts for each of two observations
        self.assertEqual(payloads[0]["eventId"], payloads[1]["eventId"])
        self.assertEqual(payloads[2]["eventId"], payloads[3]["eventId"])
        self.assertNotEqual(payloads[0]["eventId"], payloads[2]["eventId"])
        self.assertTrue(all(p["sourceMode"] == "live" for p in payloads))

    def test_transport_retry_preserves_original_observation_identity(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "source": "webcam:0",
        })
        captured = []

        def flaky(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            if len(captured) < 3:
                raise urllib.error.URLError("offline")
            return FakeResponse()

        with patch("urllib.request.urlopen", side_effect=flaky), \
             contextlib.redirect_stdout(io.StringIO()):
            pipeline.send_event({
                "type": "PLATE_READ", "eventId": "frozen-observation",
                "observedAt": 1_700_000_000_111, "plate": "ABC1234",
                "confidence": 0.95, "lane": "entrance",
            })
            # A later frame must not replace the pending observation's identity.
            pipeline.send_event({
                "type": "PLATE_READ", "eventId": "frozen-observation",
                "observedAt": 1_800_000_000_222, "plate": "DEF5678",
                "confidence": 0.8, "lane": "exit",
                "sourceMode": "synthetic", "source": "synthetic", "simulated": True,
            })
            delivered = pipeline.send_event({
                "type": "PLATE_READ", "eventId": "frozen-observation",
                "observedAt": 1_900_000_000_333, "plate": "GHI9012",
                "confidence": 0.7, "lane": "entrance",
            })
        self.assertIsNotNone(delivered)
        self.assertEqual(len(captured), 3)
        self.assertTrue(all(payload == captured[0] for payload in captured))
        self.assertEqual(captured[0]["eventId"], "frozen-observation")
        self.assertEqual(captured[0]["observedAt"], 1_700_000_000_111)
        self.assertEqual(captured[0]["plate"], "ABC1234")
        self.assertEqual(captured[0]["sourceMode"], "live")
        self.assertEqual(captured[0]["source"], "webcam")
        self.assertFalse(captured[0]["simulated"])
        self.assertNotIn("frozen-observation", pipeline._pending_observations)

    def test_non_plate_retry_preserves_event_id_and_observed_at(self):
        pipeline = vision_worker.VisionPipeline({**self.config, "mode": "live"})
        captured = []

        def flaky(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            if len(captured) < 3:
                raise urllib.error.URLError("offline")
            return FakeResponse()

        with patch("urllib.request.urlopen", side_effect=flaky), \
             contextlib.redirect_stdout(io.StringIO()):
            pipeline.send_heartbeat()
            pipeline.send_heartbeat()
            pipeline.send_heartbeat()

        self.assertEqual(len(captured), 3)
        self.assertTrue(all(payload == captured[0] for payload in captured))
        self.assertEqual(captured[0]["type"], "HEARTBEAT")
        self.assertEqual(captured[0]["eventId"], captured[1]["eventId"])
        self.assertEqual(captured[0]["observedAt"], captured[2]["observedAt"])
        self.assertNotIn("heartbeat", pipeline._stable_observations)

    def test_bay_and_queue_retries_preserve_observation_identity(self):
        for kind, event_type in (("bay", "BAY_OBSERVATION"),
                                 ("queue", "QUEUE_OBSERVATION")):
            with self.subTest(kind=kind):
                config = {
                    **self.config, "mode": "replay", "detection_mode": "paper",
                    "source": "clip:demo.mp4", "frame_stride": 1,
                    "max_frames": 2, "queue_window_frames": 1,
                }
                pipeline = vision_worker.VisionPipeline(config)
                capture = FakeCapture(frames=[self.make_frame(), self.make_frame()])
                captured = []

                def flaky(request, timeout=None):
                    captured.append(json.loads(request.data.decode("utf-8")))
                    if len(captured) == 1:
                        raise urllib.error.URLError("offline")
                    return FakeResponse()

                with patch.object(pipeline, "_open_source", return_value=capture), \
                     patch("urllib.request.urlopen", side_effect=flaky), \
                     contextlib.redirect_stdout(io.StringIO()):
                    if kind == "bay":
                        observation = vision_worker.BayObservation(
                            bay_id="B1", status="occupied", confidence=0.85,
                        )
                        with patch.object(pipeline, "process_frame_bay",
                                          return_value=[observation]):
                            result = pipeline.run_bay_loop(
                                "clip:demo.mp4", {"B1": [(0, 0), (10, 0), (10, 10)]}
                            )
                    else:
                        with patch.object(pipeline, "vehicle_bboxes", return_value=[]), \
                             patch.object(pipeline, "count_vehicles_in_region",
                                          return_value=1):
                            result = pipeline.run_queue_loop(
                                "clip:demo.mp4", [(0, 0), (10, 0), (10, 10)]
                            )

                self.assertTrue(result)
                self.assertEqual(len(captured), 2)
                self.assertTrue(all(p["type"] == event_type for p in captured))
                self.assertEqual(captured[0]["eventId"], captured[1]["eventId"])
                self.assertEqual(captured[0]["observedAt"], captured[1]["observedAt"])

    # ── V2-09: server-side provenance cannot be spoofed by the caller ─────────

    def test_send_event_overwrites_contradictory_provenance(self):
        pipeline = vision_worker.VisionPipeline({
            **self.config, "mode": "live", "source": "webcam:0",
        })
        _result, payloads, _request = self.capture_events(
            pipeline,
            lambda: pipeline.send_event({
                "type": "PLATE_READ", "plate": "ABC1234",
                "eventId": "caller-event-id", "sourceMode": "replay",
                "source": "video", "simulated": True, "deviceId": "OTHER-CAMERA",
                "observedAt": "yesterday",
            }),
        )
        payload = payloads[0]
        self.assertEqual(payload["eventId"], "caller-event-id")
        self.assertEqual(payload["deviceId"], "CAM-TEST")
        self.assertEqual(payload["sourceMode"], "live")
        self.assertEqual(payload["source"], "webcam")
        self.assertFalse(payload["simulated"])
        self.assertIsInstance(payload["observedAt"], int)

    def test_api_key_is_never_logged_by_main(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = [
            "vision_worker.py", "--source", "synthetic", "--mode", "synthetic",
            "--api-key", "secret-cli-key", "--once", "--interval", "0",
            "--server", "http://127.0.0.1:9999",
        ]
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", return_value=FakeResponse()), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 0)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertNotIn("secret-cli-key", output)

    # ── CLI validation and propagation ────────────────────────────────────────

    def test_main_propagates_paper_cli_configuration(self):
        argv = [
            "vision_worker.py", "--source", "webcam:0", "--paper-plate",
            "--paper-roi", "0.1,0.2,0.9,0.8", "--paper-confirm-frames", "3",
            "--min-confidence", "0.75", "--preview", "--max-frames", "7",
            "--device-id", "CAM-TEST", "--server", "http://127.0.0.1:9999",
        ]
        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        config = RecordingPipeline.last_config
        self.assertEqual(config["detection_mode"], "paper")
        self.assertEqual(config["paper_roi"], "0.1,0.2,0.9,0.8")
        self.assertEqual(config["paper_confirm_frames"], 3)
        self.assertEqual(config["min_confidence"], 0.75)
        self.assertTrue(config["preview"])
        self.assertEqual(config["max_frames"], 7)

    def test_main_malformed_config_json_fails_controlled(self):
        bad_config = self.root / "bad-camera.json"
        bad_config.write_text("{not json", encoding="utf-8")
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["vision_worker.py", "--config", str(bad_config)]), \
             patch("urllib.request.urlopen", side_effect=AssertionError("no network")), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)
        self.assertIn("Invalid camera config", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_main_rejects_conflicting_source_and_mode(self):
        stderr = io.StringIO()
        with patch.object(sys, "argv", [
            "vision_worker.py", "--source", "webcam:0", "--mode", "replay",
        ]), patch("urllib.request.urlopen", side_effect=AssertionError("no network")), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)
        self.assertIn("cannot be labelled 'replay'", stderr.getvalue())

    def test_explicit_synthetic_fallback_is_preserved(self):
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse()

        with patch.object(sys, "argv", [
            "vision_worker.py", "--source", "webcam:0", "--mode", "synthetic",
            "--once", "--interval", "0", "--server", "http://127.0.0.1:9999",
        ]), patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["sourceMode"], "synthetic")
        self.assertEqual(captured[0]["source"], "synthetic")
        self.assertTrue(captured[0]["simulated"])

    # ── Camera role inference and effective configuration ─────────────────────

    def test_main_infers_exit_role_and_lane_from_device_id(self):
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse()

        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-EXIT",
            "--server", "http://127.0.0.1:9999", "--api-key", "unit-test-key",
            "--plate", "ABC1234", "--once", "--interval", "0",
        ]
        stdout = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             contextlib.redirect_stdout(stdout):
            self.assertEqual(vision_worker.main(), 0)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["lane"], "exit")
        banner = stdout.getvalue()
        self.assertIn("Device:  CAM-EXIT", banner)
        self.assertIn("Type:    exit", banner)
        self.assertIn("Lane:    exit", banner)

    def test_main_conflicting_device_and_role_exits_before_network(self):
        stderr = io.StringIO()
        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-EXIT",
            "--camera-type", "entrance", "--once", "--server",
            "http://127.0.0.1:9999",
        ]
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=AssertionError("no network")), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)
        self.assertIn("conflicts with device", stderr.getvalue())

    def test_main_rejects_lane_conflicting_with_effective_role(self):
        stderr = io.StringIO()
        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-EXIT",
            "--lane", "entrance", "--once", "--server", "http://127.0.0.1:9999",
        ]
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=AssertionError("no network")), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)
        self.assertIn("does not match camera type 'exit'", stderr.getvalue())

    def test_main_config_device_override_is_inferred(self):
        config_path = self.root / "exit-camera.json"
        config_path.write_text(json.dumps({"device_id": "CAM-EXIT"}), encoding="utf-8")
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse()

        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-ENTRANCE",
            "--config", str(config_path), "--plate", "ABC1234", "--once",
            "--interval", "0", "--server", "http://127.0.0.1:9999",
        ]
        stdout = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             contextlib.redirect_stdout(stdout):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["lane"], "exit")
        self.assertIn("Device:  CAM-EXIT", stdout.getvalue())
        self.assertIn("Type:    exit", stdout.getvalue())

    def test_main_config_lane_override_is_validated(self):
        config_path = self.root / "bad-lane-camera.json"
        config_path.write_text(
            json.dumps({"device_id": "CAM-EXIT", "lane": "entrance"}), encoding="utf-8"
        )
        stderr = io.StringIO()
        argv = [
            "vision_worker.py", "--source", "synthetic", "--config", str(config_path),
            "--once", "--server", "http://127.0.0.1:9999",
        ]
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=AssertionError("no network")), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 2)
        self.assertIn("does not match camera type 'exit'", stderr.getvalue())

    # ── Delivered HTTP configuration failures ─────────────────────────────────

    def test_main_http_400_and_401_fail_without_key_leak(self):
        cases = (
            (400, "Camera device type does not match lane"),
            (401, "camera key rejected"),
        )
        for code, reason in cases:
            with self.subTest(code=code):
                captured = []

                def reject(request, timeout=None, code=code, reason=reason):
                    captured.append(request)
                    body = json.dumps({"error": reason}).encode("utf-8")
                    raise urllib.error.HTTPError(
                        "http://127.0.0.1:9999/api/vision/event", code, "Rejected",
                        {}, io.BytesIO(body),
                    )

                argv = [
                    "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-EXIT",
                    "--api-key", "secret-cli-key", "--plate", "ABC1234", "--once",
                    "--interval", "0", "--server", "http://127.0.0.1:9999",
                ]
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch.object(sys, "argv", argv), \
                     patch("urllib.request.urlopen", side_effect=reject), \
                     contextlib.redirect_stdout(stdout), \
                     contextlib.redirect_stderr(stderr):
                    self.assertEqual(vision_worker.main(), 2)

                output = stdout.getvalue() + stderr.getvalue()
                self.assertEqual(len(captured), 1)
                self.assertIn(reason, output)
                self.assertNotIn("secret-cli-key", output)

    def test_main_structured_409_decision_remains_successful(self):
        denial = {
            "ok": False, "reason": "LANE_BUSY",
            "authorizationId": "auth-existing",
        }
        captured = []

        def conflict(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            body = json.dumps(denial).encode("utf-8")
            raise urllib.error.HTTPError(
                "http://127.0.0.1:9999/api/vision/event", 409, "Conflict",
                {}, io.BytesIO(body),
            )

        argv = [
            "vision_worker.py", "--source", "synthetic", "--device-id", "CAM-EXIT",
            "--plate", "ABC1234", "--once", "--interval", "0",
            "--server", "http://127.0.0.1:9999",
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", side_effect=conflict), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(len(captured), 1)
        self.assertIn("LANE_BUSY", stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("secret-cli-key", stdout.getvalue() + stderr.getvalue())

    def test_http_400_fails_live_bay_and_queue_send_sites(self):
        for source_kind in ("live", "bay", "queue"):
            with self.subTest(source_kind=source_kind):
                config = {
                    **self.config, "mode": "live", "detection_mode": "paper",
                    "paper_confirm_frames": 1, "frame_stride": 1,
                    "queue_window_frames": 1, "max_frames": 1,
                    "source": "webcam:0",
                }
                pipeline = vision_worker.VisionPipeline(config)
                capture = FakeCapture(frames=[self.make_frame()])

                def reject(request, timeout=None):
                    body = b'{"error": "invalid camera configuration"}'
                    raise urllib.error.HTTPError(
                        "http://127.0.0.1:9999/api/vision/event", 400, "Bad Request",
                        {}, io.BytesIO(body),
                    )

                with patch.object(pipeline, "_open_source", return_value=capture), \
                     patch("urllib.request.urlopen", side_effect=reject), \
                     contextlib.redirect_stdout(io.StringIO()):
                    if source_kind == "live":
                        pipeline._ocr_reader = FakeOCRReader([([], "ABC1234", 0.95)])
                        result = pipeline.run_entrance_loop("webcam:0")
                    elif source_kind == "bay":
                        observation = vision_worker.BayObservation(
                            bay_id="B1", status="occupied", confidence=0.85,
                        )
                        with patch.object(pipeline, "process_frame_bay",
                                          return_value=[observation]):
                            result = pipeline.run_bay_loop(
                                "webcam:0", {"B1": [(0, 0), (10, 0), (10, 10)]}
                            )
                    else:
                        with patch.object(pipeline, "vehicle_bboxes", return_value=[]), \
                             patch.object(pipeline, "count_vehicles_in_region",
                                          return_value=1):
                            result = pipeline.run_queue_loop(
                                "webcam:0", [(0, 0), (10, 0), (10, 10)]
                            )

                self.assertFalse(result)
                self.assertIn("HTTP 400", pipeline.configuration_error)
                self.assertIn("invalid camera configuration",
                              pipeline.configuration_error)


class RecordingCV2(FakeCV2):
    """FakeCV2 that records GUI pumping and can encode atomic preview JPEGs."""

    def __init__(self):
        self.imshow_calls = 0
        self.wait_calls = 0
        self.destroy_calls = 0
        self.thread_calls = []
        self.wait_values = []

    @staticmethod
    def imencode(_extension, frame):
        if frame is None:
            return False, None
        return True, np.frombuffer(b"jpeg-frame-bytes", dtype=np.uint8)

    def setNumThreads(self, count):
        self.thread_calls.append(count)

    def imshow(self, *_args):
        self.imshow_calls += 1

    def waitKey(self, *_args):
        self.wait_calls += 1
        if self.wait_values:
            return self.wait_values.pop(0)
        return 0

    def destroyAllWindows(self):
        self.destroy_calls += 1


@unittest.skipIf(np is None, "numpy is required for mocked frame tests")
class VisionWorkerV6Audit(unittest.TestCase):
    """Deterministic checks for the bounded latest-frame worker architecture."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.keys_file = self.root / "camera_keys.json"
        self.keys_file.write_text(json.dumps({"CAM-TEST": "unit-test-key"}), encoding="utf-8")
        self.plates_file = self.root / "demo_plates.json"
        self.plates_file.write_text(json.dumps({
            "formats": ["LLLDDDD"],
            "registered": {"ABC1234": {"sticker": "STK-2026-001"}},
        }), encoding="utf-8")
        self.status_path = self.root / "camera" / "status.json"
        self.preview_path = self.root / "camera" / "preview.jpg"
        self.config = {
            "device_id": "CAM-TEST",
            "server_url": "http://127.0.0.1:9999",
            "api_key": "unit-test-key",
            "camera_keys_file": str(self.keys_file),
            "demo_plates_file": str(self.plates_file),
            "mode": "live",
            "source": "webcam:0",
            "detection_mode": "paper",
            "paper_confirm_frames": 1,
            "frame_stride": 1,
            "preview_fps": 60.0,
            "ocr_interval": 0.0,
            "thread_join_timeout": 0.3,
            "status_file": str(self.status_path),
            "preview_file": str(self.preview_path),
        }
        self.fake_cv2 = RecordingCV2()
        for target, value in (
            ("HAS_VISION", True), ("HAS_OCR", True), ("HAS_YOLO", False),
            ("cv2", self.fake_cv2),
            ("easyocr", types.SimpleNamespace(
                Reader=lambda *_args, **_kwargs: FakeOCRReader([])
            )),
        ):
            patcher = patch.object(vision_worker, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def make_frame():
        return np.full((120, 240, 3), 140, dtype=np.uint8)

    def new_pipeline(self, **overrides):
        return vision_worker.VisionPipeline({**self.config, **overrides})

    def read_status(self):
        return json.loads(self.status_path.read_text(encoding="utf-8"))

    def assert_no_live_worker_threads(self):
        self.assertFalse(any(
            thread.name.startswith("parkpulse-vision-") and thread.is_alive()
            for thread in threading.enumerate()
        ))

    def test_slow_ocr_does_not_block_preview_or_capture_and_stop_is_bounded(self):
        pipeline = self.new_pipeline(preview=True)
        pipeline._ocr_reader = FakeOCRReader([])
        entered = threading.Event()
        release = threading.Event()
        seen = []

        def slow_ocr(frame, captured_at=None):
            entered.set()
            seen.append(captured_at)
            release.wait(2.0)
            return []

        capture = FakeCapture(frames=[self.make_frame() for _ in range(60)])
        result = {}
        with patch.object(pipeline, "process_frame_entrance", side_effect=slow_ocr), \
             patch.object(pipeline, "_open_source", return_value=capture), \
             contextlib.redirect_stdout(io.StringIO()):
            runner = threading.Thread(
                target=lambda: result.update(value=pipeline.run_entrance_loop("webcam:0")),
                daemon=True,
            )
            started = time.monotonic()
            runner.start()
            self.assertTrue(entered.wait(1.0), "OCR worker never started")
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                if self.fake_cv2.wait_calls >= 5 and capture.read_count >= 5:
                    break
                time.sleep(0.005)
            self.assertGreaterEqual(self.fake_cv2.wait_calls, 5)
            self.assertGreaterEqual(capture.read_count, 5)
            release.set()
            pipeline.stop()
            runner.join(timeout=2.0)
            elapsed = time.monotonic() - started

        self.assertFalse(runner.is_alive())
        self.assertLess(elapsed, 2.0)
        self.assertTrue(capture.released)
        self.assertEqual(self.fake_cv2.destroy_calls, 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.read_status()["state"], "stopped")

    def test_latest_frame_deque_is_bounded_and_stale_frames_are_not_processed(self):
        pipeline = self.new_pipeline()
        pipeline._ocr_reader = FakeOCRReader([])
        entered = threading.Event()
        release = threading.Event()
        processed = []

        def slow_ocr(frame, captured_at=None):
            entered.set()
            processed.append(captured_at)
            release.wait(2.0)
            return []

        with patch.object(pipeline, "process_frame_entrance", side_effect=slow_ocr):
            pipeline._start_workers()
            try:
                first = pipeline._publish_frame(self.make_frame(), 1.0)
                self.assertTrue(entered.wait(1.0))
                for index in range(2, 8):
                    latest = pipeline._publish_frame(self.make_frame(), float(index))
                with pipeline._frame_condition:
                    self.assertEqual(pipeline._frames.maxlen, 1)
                    self.assertLessEqual(len(pipeline._frames), 1)
                    self.assertEqual(pipeline._frames[-1][0], latest)
                self.assertNotEqual(first, latest)
                # Release is requested while OCR is still blocked: queued stale
                # frames must be discarded instead of processed later.
                pipeline.stop()
                release.set()
                pipeline._stop_workers()
            finally:
                release.set()
                pipeline.stop()

        self.assertEqual(processed, [1.0])
        self.assertEqual(pipeline._ocr_runs, 1)
        with pipeline._frame_condition:
            self.assertEqual(len(pipeline._frames), 0)
            self.assertFalse(hasattr(pipeline, "_claimed"))
        self.assert_no_live_worker_threads()

    def test_easyocr_reader_is_constructed_once_and_failure_is_not_retried(self):
        reader = FakeOCRReader([([], "ABC1234", 0.95)])
        builder = Mock(return_value=reader)
        torch_stub = types.SimpleNamespace(set_num_threads=Mock())
        with patch.object(vision_worker.easyocr, "Reader", builder), \
             patch.object(vision_worker, "torch", torch_stub):
            pipeline = self.new_pipeline(ocr_threads=2)
            for _ in range(4):
                self.assertIs(pipeline._get_ocr_reader(), reader)
                self.assertIs(pipeline.ocr_reader, reader)
        self.assertEqual(builder.call_count, 1)
        builder.assert_called_once_with(["en"], gpu=False)
        self.assertEqual(self.fake_cv2.thread_calls, [2])
        torch_stub.set_num_threads.assert_called_once_with(2)

        failing = Mock(side_effect=RuntimeError("ocr missing"))
        stderr = io.StringIO()
        with patch.object(vision_worker.easyocr, "Reader", failing), \
             contextlib.redirect_stderr(stderr):
            failed_pipeline = self.new_pipeline()
            for _ in range(4):
                self.assertIsNone(failed_pipeline._get_ocr_reader())
        self.assertEqual(failing.call_count, 1)
        self.assertIn("EasyOCR could not be loaded", stderr.getvalue())

    def test_v9_directshow_preference_and_fallback(self):
        pipeline = self.new_pipeline()
        good = FakeCapture(opened=True)
        unavailable = FakeCapture(opened=False)
        fake = types.SimpleNamespace(CAP_DSHOW=700, VideoCapture=Mock(return_value=good))
        with patch.object(vision_worker.sys,"platform","win32"), patch.object(vision_worker,"cv2",fake):
            self.assertIs(pipeline._open_webcam(0),good)
            fake.VideoCapture.assert_called_once_with(0,700)
            fake.VideoCapture.reset_mock()
            fake.VideoCapture.side_effect = [unavailable,good]
            self.assertIs(pipeline._open_webcam(1),good)
            self.assertTrue(unavailable.released)
            self.assertEqual([c.args for c in fake.VideoCapture.call_args_list],[(1,700),(1,)])
        fake.VideoCapture.reset_mock(side_effect=True)
        fake.VideoCapture.return_value = good
        with patch.object(vision_worker.sys,"platform","linux"), patch.object(vision_worker,"cv2",fake):
            self.assertIs(pipeline._open_webcam(0),good)
            fake.VideoCapture.assert_called_once_with(0)

    def test_v17_fast_paper_recognition_preserves_confirmation_and_fallback(self):
        # A distinct bright plate rectangle on a darker camera ROI.
        frame = np.full((240, 480, 3), 25, dtype=np.uint8)
        frame[75:165, 100:380] = 235
        for x in range(130, 340, 30):
            frame[95:145, x:x+8] = 20
        pipeline = self.new_pipeline(paper_confirm_frames=2)
        reader = FakeOCRReader([([], "ABC1234", .98)])
        reader.recognize = unittest.mock.Mock(return_value=[([], "ABC1234", .94)])
        pipeline._ocr_reader = reader
        self.assertEqual(pipeline.process_paper_frame(frame), [])
        result = pipeline.process_paper_frame(frame)
        self.assertEqual([r.plate for r in result], ["ABC1234"])
        self.assertEqual(reader.recognize.call_count, 2)
        self.assertEqual(len(reader.calls), 0, "Strong isolated plates skip detector")
        for reading in ([([], "ABC1234", .71)], [([], "ABC12O4", .99)], []):
            fallback = self.new_pipeline(paper_confirm_frames=1)
            other = FakeOCRReader([([], "ZZZ9999", .93)])
            other.recognize = unittest.mock.Mock(return_value=reading)
            fallback._ocr_reader = other
            result = fallback.process_paper_frame(frame)
            self.assertEqual([r.plate for r in result], ["ZZZ9999"])
            self.assertEqual(len(other.calls), 1, "Uncertain fast reads use original OCR")
        fallback = self.new_pipeline(paper_confirm_frames=1)
        other = FakeOCRReader([([], "ABC1234", .93)])
        other.recognize = unittest.mock.Mock(side_effect=RuntimeError("unsupported"))
        fallback._ocr_reader = other
        self.assertEqual(fallback.process_paper_frame(frame)[0].plate, "ABC1234")
        self.assertEqual(len(other.calls), 1)

    def test_v11_continuous_paper_read_requires_absence_to_rearm(self):
        pipeline=self.new_pipeline(paper_confirm_frames=1,duplicate_suppression_ms=0)
        frame=self.make_frame()
        pipeline._ocr_reader=FakeOCRReader([([], "ABC1234", .98)])
        self.assertEqual(pipeline.process_paper_frame(frame)[0].plate,"ABC1234")
        self.assertTrue(pipeline.record_send_result("ABC1234",True))
        for _ in range(8):
            self.assertEqual(pipeline.process_paper_frame(frame),[])
        pipeline._ocr_reader=FakeOCRReader([])
        for _ in range(2):
            self.assertEqual(pipeline.process_paper_frame(frame),[])
        pipeline._ocr_reader=FakeOCRReader([([], "ABC1234", .98)])
        self.assertEqual(pipeline.process_paper_frame(frame),[])
        pipeline._ocr_reader=FakeOCRReader([])
        for _ in range(3):
            self.assertEqual(pipeline.process_paper_frame(frame),[])
        pipeline._ocr_reader=FakeOCRReader([([], "ABC1234", .98)])
        self.assertEqual(pipeline.process_paper_frame(frame)[0].plate,"ABC1234")

    def test_v9_ocr_retry_uses_real_second_read_not_registry_guess(self):
        pipeline = self.new_pipeline(paper_confirm_frames=2)
        reads = iter([[([], "BCD99OO", .9)],[([], "BCD9900", .95)],
                      [([], "BCD99OO", .9)],[([], "BCD9900", .95)]])
        reader = FakeOCRReader(lambda image: next(reads))
        pipeline._ocr_reader = reader
        self.assertEqual(pipeline.process_paper_frame(self.make_frame()),[])
        result = pipeline.process_paper_frame(self.make_frame())
        self.assertEqual(len(result),1)
        self.assertEqual(result[0].plate,"BCD9900")
        self.assertEqual(len(reader.calls),4)
        unchanged = self.new_pipeline(paper_confirm_frames=1)
        unchanged._ocr_reader = FakeOCRReader([([], "BCD99OO", .9)])
        result = unchanged.process_paper_frame(self.make_frame())
        self.assertEqual(result[0].plate,"BCD99OO")

    def test_paper_passes_and_default_confidence_semantics(self):
        frame = self.make_frame()
        default = self.new_pipeline()
        self.assertEqual(default.paper_upscale, 1.5)
        self.assertEqual(default.paper_ocr_passes, "otsu")
        reader = FakeOCRReader([([], "ABC1234", 0.95)])
        default._ocr_reader = reader
        result = default.read_plate(frame, (0, 0, 240, 120))
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(result.plate, "ABC1234")
        self.assertEqual(result.confidence, 0.95)
        self.assertEqual(default.normalize_plate("abc-1234"), ("ABC1234", 1.0))

        for mode, expected_calls in (("otsu", 1), ("adaptive", 1), ("both", 2)):
            with self.subTest(passes=mode):
                pipeline = self.new_pipeline(paper_ocr_passes=mode)
                single_reader = FakeOCRReader([([], "ZZZ0000", 0.9)])
                pipeline._ocr_reader = single_reader
                single = pipeline.read_plate(frame, (0, 0, 240, 120))
                self.assertEqual(len(single_reader.calls), expected_calls)
                self.assertEqual(single.plate, "ZZZ0000")
                self.assertEqual(single.confidence, 0.9)

    def test_start_stop_cleanup_releases_capture_preview_and_writes_status(self):
        pipeline = self.new_pipeline(preview=True)
        capture = FakeCapture(frames=[self.make_frame() for _ in range(3)])
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch("urllib.request.urlopen", return_value=FakeResponse()), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(pipeline.run_entrance_loop("webcam:0"))

        self.assertTrue(capture.released)
        self.assertEqual(self.fake_cv2.destroy_calls, 1)
        self.assertGreaterEqual(self.fake_cv2.imshow_calls, 1)
        self.assert_no_live_worker_threads()
        self.assertEqual(self.preview_path.read_bytes(), b"jpeg-frame-bytes")
        status = self.read_status()
        expected_keys = {
            "state", "detail", "mode", "deviceId", "lane", "deviceIndex", "plate",
            "confidence", "bay", "zone", "decision", "reason", "captureFps",
            "ocrLatencyMs", "framesCaptured", "ocrRuns", "error", "updatedAt", "pid",
        }
        self.assertEqual(set(status), expected_keys)
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(status["mode"], "entrance")
        self.assertEqual(status["deviceId"], "CAM-TEST")
        self.assertEqual(status["deviceIndex"], 0)
        self.assertGreaterEqual(status["framesCaptured"], 3)
        self.assertGreaterEqual(status["ocrRuns"], 1)
        self.assertGreater(status["captureFps"], 0)
        self.assertGreaterEqual(status["ocrLatencyMs"], 0)
        self.assertIsInstance(status["updatedAt"], int)
        self.assertEqual(status["pid"], os.getpid())

    def test_ocr_and_capture_exceptions_fail_closed_with_bounded_cleanup(self):
        pipeline = self.new_pipeline()
        capture = FakeCapture(frames=[self.make_frame()])
        stderr = io.StringIO()
        with patch.object(pipeline, "process_frame_entrance",
                          side_effect=RuntimeError("boom")), \
             patch.object(pipeline, "_open_source", return_value=capture), \
             contextlib.redirect_stderr(stderr):
            self.assertFalse(pipeline.run_entrance_loop("webcam:0"))
        self.assertTrue(capture.released)
        self.assertIn("Frame processing failed: boom", stderr.getvalue())
        self.assertEqual(self.read_status()["error"], "boom")
        self.assert_no_live_worker_threads()

        broken = self.new_pipeline()
        broken_capture = FakeCapture(
            frames=[], read_error=RuntimeError("device failed with unit-test-key")
        )
        stderr = io.StringIO()
        with patch.object(broken, "_open_source", return_value=broken_capture), \
             contextlib.redirect_stderr(stderr):
            self.assertFalse(broken.run_entrance_loop("webcam:0"))
        self.assertTrue(broken_capture.released)
        self.assertIn("Frame processing failed", stderr.getvalue())
        status = self.read_status()
        self.assertEqual(status["error"], "device failed with <redacted>")
        self.assertNotIn("unit-test-key", json.dumps(status))
        self.assert_no_live_worker_threads()

    def test_cli_propagates_new_flags_defaults_and_config_overlay(self):
        argv = [
            "vision_worker.py", "--source", "webcam:0", "--paper-plate",
            "--ocr-interval", "0.25", "--paper-upscale", "1.5",
            "--paper-ocr-passes", "otsu", "--preview-fps", "12",
            "--ocr-threads", "3", "--thread-join-timeout", "2.5",
            "--no-ocr-warmup", "--preview-file", "alt-preview.jpg",
            "--status-file", "alt-status.json", "--no-preview-file",
            "--capture-width", "800", "--capture-height", "600",
            "--device-id", "CAM-TEST",
        ]
        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", argv), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        config = RecordingPipeline.last_config
        self.assertEqual(config["ocr_interval"], 0.25)
        self.assertEqual(config["paper_upscale"], 1.5)
        self.assertEqual(config["paper_ocr_passes"], "otsu")
        self.assertEqual(config["capture_width"], 800)
        self.assertEqual(config["capture_height"], 600)
        self.assertEqual(config["preview_fps"], 12.0)
        self.assertEqual(config["ocr_threads"], 3)
        self.assertEqual(config["thread_join_timeout"], 2.5)
        self.assertTrue(config["no_ocr_warmup"])
        self.assertIsNone(config["preview_file"])
        self.assertEqual(config["status_file"], "alt-status.json")

        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", ["vision_worker.py", "--source", "webcam:0"]), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        defaults = RecordingPipeline.last_config
        self.assertEqual(defaults["ocr_interval"], vision_worker.DEFAULT_OCR_INTERVAL_S)
        self.assertEqual(defaults["paper_upscale"], vision_worker.DEFAULT_PAPER_UPSCALE)
        self.assertEqual(defaults["paper_ocr_passes"], vision_worker.DEFAULT_PAPER_OCR_PASSES)
        self.assertEqual(defaults["capture_width"], vision_worker.DEFAULT_CAPTURE_WIDTH)
        self.assertEqual(defaults["capture_height"], vision_worker.DEFAULT_CAPTURE_HEIGHT)
        self.assertEqual(defaults["preview_fps"], vision_worker.DEFAULT_PREVIEW_FPS)
        self.assertEqual(defaults["ocr_threads"], 1)
        self.assertEqual(defaults["thread_join_timeout"], vision_worker.DEFAULT_THREAD_JOIN_TIMEOUT_S)
        self.assertEqual(defaults["preview_file"], vision_worker.DEFAULT_PREVIEW_FILE)
        self.assertEqual(defaults["status_file"], vision_worker.DEFAULT_STATUS_FILE)

        overlay = self.root / "overlay.json"
        overlay.write_text(json.dumps({
            "ocr_interval": 0.75, "paper_ocr_passes": "adaptive",
            "preview_file": "config-preview.jpg", "ocr_threads": 5,
        }), encoding="utf-8")
        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", [
                 "vision_worker.py", "--source", "webcam:0", "--config", str(overlay),
                 "--ocr-interval", "0.1", "--preview-file", "cli.jpg",
             ]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        overlaid = RecordingPipeline.last_config
        self.assertEqual(overlaid["ocr_interval"], 0.75)
        self.assertEqual(overlaid["paper_ocr_passes"], "adaptive")
        self.assertEqual(overlaid["preview_file"], "config-preview.jpg")
        self.assertEqual(overlaid["ocr_threads"], 5)

    def test_newest_frame_wins_during_slow_ocr_and_latency_is_measured(self):
        pipeline = self.new_pipeline(ocr_interval=0.0)
        pipeline._ocr_reader = FakeOCRReader([])
        entered = threading.Event()
        release = threading.Event()
        processed = []
        latencies = []

        def slow_ocr(frame, captured_at=None):
            processed.append(captured_at)
            latencies.append(pipeline._ocr_latency_ms)
            if len(processed) == 1:
                entered.set()
                release.wait(2.0)
            return [vision_worker.DetectionResult(plate="ABC1234", confidence=0.95, frame_time=captured_at)]

        with patch.object(pipeline, "process_frame_entrance", side_effect=slow_ocr), \
             patch.object(pipeline, "send_event", return_value={"ok": True, "reason": "APPROVED", "bay": "U-01"}):
            pipeline._start_workers()
            try:
                pipeline._publish_frame(self.make_frame(), 10.0)
                self.assertTrue(entered.wait(1.0))
                for ts in (11.0, 12.0, 13.0, 14.0):
                    pipeline._publish_frame(self.make_frame(), ts)
                release.set()
                deadline = time.time() + 3.0
                while time.time() < deadline and pipeline._ocr_runs < 2:
                    time.sleep(0.01)
                pipeline.stop()
                pipeline._stop_workers()
            finally:
                release.set()
                pipeline.stop()

        self.assertGreaterEqual(pipeline._ocr_runs, 2)
        self.assertEqual(processed[0], 10.0)
        self.assertEqual(processed[1], 14.0, "OCR must consume the newest pending frame, not stale backlog")
        self.assertGreaterEqual(pipeline._ocr_latency_ms, 0.0)
        self.assertEqual(pipeline._status["ocrLatencyMs"], round(pipeline._ocr_latency_ms, 2))
        self.assert_no_live_worker_threads()

    def test_observed_at_uses_capture_time_and_event_identity_is_immutable(self):
        pipeline = self.new_pipeline()
        captured = []

        def flaky(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            if len(captured) == 1:
                raise urllib.error.URLError("offline")
            return FakeResponse(b'{"ok": true, "reason": "APPROVED"}')

        self.assertTrue(pipeline._should_send_plate("ABC1234", 0.95))
        event_id = pipeline._pending_event_ids["ABC1234"]
        first = vision_worker.DetectionResult(
            plate="ABC1234", confidence=0.95, frame_time=999.0,
        )
        with patch("urllib.request.urlopen", side_effect=flaky), \
             contextlib.redirect_stdout(io.StringIO()):
            pipeline._deliver_results([first], 1_700_000_000.25)

        self.assertEqual(len(captured), 2)
        self.assertTrue(all(payload["eventId"] == event_id for payload in captured))
        self.assertTrue(all(
            payload["observedAt"] == 1_700_000_000_250 for payload in captured
        ))
        self.assertTrue(all(payload["plate"] == "ABC1234" for payload in captured))
        self.assertEqual(self.read_status()["state"], "access_granted")

    def test_delivery_retries_malformed_response_without_new_detection(self):
        pipeline = self.new_pipeline(max_delivery_attempts=2, delivery_retry_delay_s=0)
        self.assertTrue(pipeline._should_send_plate("ABC1234", 0.95))
        captured = []

        def respond(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            if len(captured) == 1:
                return FakeResponse(b'{"unexpected": true}')
            return FakeResponse(b'{"ok": false, "reason": "LANE_BUSY"}')

        result = vision_worker.DetectionResult(plate="ABC1234", confidence=0.95)
        with patch("urllib.request.urlopen", side_effect=respond):
            pipeline._deliver_results([result], 1_700_000_000.25)
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0], captured[1])
        self.assertIn("ABC1234", pipeline.last_plate_read)
        self.assertEqual(self.read_status()["state"], "access_denied")
        self.assertFalse(pipeline._pending_observations)

    def test_delivery_exhausts_retry_budget_without_new_detection(self):
        pipeline = self.new_pipeline(max_delivery_attempts=2, delivery_retry_delay_s=0)
        self.assertTrue(pipeline._should_send_plate("ABC1234", 0.95))
        captured = []

        def offline(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            raise urllib.error.URLError("offline")

        result = vision_worker.DetectionResult(plate="ABC1234", confidence=0.95)
        with patch("urllib.request.urlopen", side_effect=offline):
            pipeline._deliver_results([result], 1_700_000_000.25)
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0], captured[1])
        self.assertNotIn("ABC1234", pipeline.last_plate_read)
        self.assertFalse(pipeline._pending_observations)
        self.assertNotIn("ABC1234", pipeline._pending_event_ids)
        self.assertFalse(pipeline._should_send_plate("ABC1234", 0.95))
        self.assertEqual(self.read_status()["state"], "server_communication_error")

    # ── Server-manager stop-file lifecycle ────────────────────────────────────

    def test_cli_stop_file_default_and_override(self):
        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", ["vision_worker.py", "--source", "webcam:0"]), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(
            RecordingPipeline.last_config["stop_file"], vision_worker.DEFAULT_STOP_FILE
        )
        self.assertEqual(vision_worker.DEFAULT_STOP_FILE, ".camera/stop.request")

        custom = self.root / "custom.stop"
        argv = [
            "vision_worker.py", "--source", "webcam:0",
            "--stop-file", str(custom),
        ]
        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", argv), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(RecordingPipeline.last_config["stop_file"], str(custom))

        overlay = self.root / "stop-overlay.json"
        overlay.write_text(json.dumps({"stop_file": str(custom)}), encoding="utf-8")
        with patch.object(vision_worker, "VisionPipeline", RecordingPipeline), \
             patch.object(sys, "argv", [
                 "vision_worker.py", "--source", "webcam:0",
                 "--config", str(overlay), "--stop-file", "cli.stop",
             ]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(RecordingPipeline.last_config["stop_file"], str(custom))

    def test_stop_file_requested_before_start_skips_all_frames(self):
        stop_file = self.root / "stop.request"
        stop_file.write_text("stop", encoding="utf-8")
        pipeline = self.new_pipeline(stop_file=str(stop_file))
        capture = FakeCapture(frames=[self.make_frame() for _ in range(5)])
        with patch.object(pipeline, "_open_source", return_value=capture), \
             patch("urllib.request.urlopen", return_value=FakeResponse()), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(pipeline.run_entrance_loop("webcam:0"))

        self.assertEqual(capture.read_count, 0)
        self.assertTrue(capture.released)
        self.assertTrue(pipeline._stop_requested)
        self.assertTrue(pipeline._stop_event.is_set())
        self.assertFalse(pipeline.running)
        self.assertIsNone(pipeline._ocr_thread)
        self.assertIsNone(pipeline._delivery_thread)
        self.assertEqual(self.read_status()["state"], "stopped")
        self.assertIn("stop file", self.read_status()["detail"].lower())
        self.assert_no_live_worker_threads()
        self.assertTrue(stop_file.exists())  # manager owns removal, not the worker

    def test_stop_file_during_live_paper_loop_is_checked_every_frame(self):
        stop_file = self.root / "stop.request"
        pipeline = self.new_pipeline(
            stop_file=str(stop_file), preview=True,
            preview_file=str(self.preview_path), no_ocr_warmup=True,
        )
        pipeline._ocr_reader = FakeOCRReader([])
        capture = FakeCapture(frames=[self.make_frame() for _ in range(40)])
        detected = threading.Event()

        def create_stop_request(frame, captured_at=None):
            detected.set()
            stop_file.write_text("stop", encoding="utf-8")
            return []

        with patch.object(pipeline, "process_frame_entrance",
                          side_effect=create_stop_request), \
             patch.object(pipeline, "_open_source", return_value=capture), \
             patch("urllib.request.urlopen", return_value=FakeResponse()), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(pipeline.run_entrance_loop("webcam:0"))

        self.assertTrue(detected.is_set())
        self.assertLess(capture.read_count, 40)  # stopped early, not at EOF
        self.assertTrue(capture.released)
        self.assertTrue(pipeline._stop_requested)
        self.assertTrue(pipeline._stop_event.is_set())
        self.assertEqual(self.fake_cv2.destroy_calls, 1)
        status = self.read_status()
        self.assertEqual(status["state"], "stopped")
        self.assertIn("stop file", status["detail"].lower())
        self.assert_no_live_worker_threads()

    def test_stop_file_joins_ocr_and_delivery_with_bounded_timeouts(self):
        stop_file = self.root / "stop.request"
        stop_file.write_text("stop", encoding="utf-8")
        pipeline = self.new_pipeline(stop_file=str(stop_file), thread_join_timeout=0.2)

        class JoinRecorder:
            def __init__(self):
                self.timeouts = []

            def join(self, timeout=None):
                self.timeouts.append(timeout)

        ocr = JoinRecorder()
        delivery = JoinRecorder()
        pipeline._ocr_thread = ocr
        pipeline._delivery_thread = delivery

        self.assertTrue(pipeline._check_stop_file())
        self.assertTrue(pipeline._stop_event.is_set())
        self.assertFalse(pipeline.running)
        pipeline._stop_workers()

        self.assertEqual(len(ocr.timeouts), 1)
        self.assertEqual(len(delivery.timeouts), 1)
        self.assertTrue(all(0.0 <= value <= 0.2 for value in ocr.timeouts + delivery.timeouts))
        self.assertIsNone(pipeline._ocr_thread)
        self.assertIsNone(pipeline._delivery_thread)
        self.assertEqual(self.read_status()["state"], "stopped")

    def test_main_returns_zero_for_stop_file_shutdown(self):
        stop_file = self.root / "stop.request"
        stop_file.write_text("stop", encoding="utf-8")
        capture = FakeCapture(frames=[self.make_frame() for _ in range(5)])
        argv = [
            "vision_worker.py", "--source", "webcam:0", "--paper-plate",
            "--device-id", "CAM-TEST", "--stop-file", str(stop_file),
            "--status-file", str(self.status_path),
            "--preview-file", str(self.preview_path),
            "--no-preview-file", "--ocr-interval", "0",
            "--thread-join-timeout", "0.2",
        ]
        with patch.object(vision_worker.VisionPipeline, "_open_source",
                          return_value=capture), \
             patch.object(sys, "argv", argv), \
             patch("urllib.request.urlopen", return_value=FakeResponse()), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vision_worker.main(), 0)
        self.assertEqual(capture.read_count, 0)
        self.assertTrue(capture.released)
        self.assertEqual(self.read_status()["state"], "stopped")


class VisionWorkerSubprocessAudit(unittest.TestCase):
    """End-to-end CLI checks against a real server and real localhost ports."""

    ROOT = Path(__file__).resolve().parents[1]

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.db_path = cls.root / "parkpulse.db"
        cls.keys_path = cls.root / "camera_keys.json"

        # Seed an isolated registry whose camera key is available to the worker
        # but never written into the repository's camera_keys.json.
        original_keys_file = demo_data.CAMERA_KEYS_FILE
        demo_data.CAMERA_KEYS_FILE = cls.keys_path
        connection = None
        try:
            connection = db_schema.init_db(cls.db_path)
            db_schema.seed_default_settings(connection)
            db_schema.seed_bays(connection)
            demo_data.ensure_demo_data(connection)
            server._ensure_movement_counters(connection)
            connection.commit()
        finally:
            if connection is not None:
                connection.close()
            demo_data.CAMERA_KEYS_FILE = original_keys_file

        cls.api_key = json.loads(cls.keys_path.read_text(encoding="utf-8"))["CAM-ENTRANCE"]
        cls.worker_config = cls.root / "worker-config.json"
        cls.worker_config.write_text(json.dumps({
            "api_key": cls.api_key,
            "max_delivery_attempts": 2,
            "delivery_retry_delay_s": 0,
        }), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @staticmethod
    def free_port():
        """Reserve and release an ephemeral loopback port for the test."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return int(probe.getsockname()[1])

    @staticmethod
    def stop_server(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()

    def run_worker(self, server_url, *args):
        command = [
            sys.executable, str(self.ROOT / "vision_worker.py"),
            "--source", "synthetic", "--server", server_url,
            "--config", str(self.worker_config), *args,
        ]
        return subprocess.run(
            command, cwd=str(self.ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )

    def start_server(self):
        """Launch the real server process with the isolated camera key file."""
        port = self.free_port()
        script = (
            "from pathlib import Path;"
            "import demo_data, server, sys;"
            f"demo_data.CAMERA_KEYS_FILE = Path({json.dumps(str(self.keys_path))});"
            f"sys.argv = ['server.py', '--host', '127.0.0.1', "
            f"'--port', '{port}', '--db', {json.dumps(str(self.db_path))}];"
            "server.main()"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", script], cwd=str(self.ROOT),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        self.addCleanup(self.stop_server, process)

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                self.fail(f"Server exited before accepting connections: {output}")
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/health", timeout=0.5
                ) as response:
                    if response.status == 200:
                        return f"http://127.0.0.1:{port}", process
            except (urllib.error.URLError, TimeoutError, OSError):
                time.sleep(0.05)
        self.fail("Server did not become ready on the allocated port")

    def test_subprocess_unavailable_port_fails_with_actionable_result(self):
        port = self.free_port()
        result = self.run_worker(
            f"http://127.0.0.1:{port}", "--device-id", "CAM-ENTRANCE",
            "--plate", "ZZZ9999", "--once", "--interval", "0",
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertRegex(output, r"Connection refused|actively refused")
        self.assertIn("delivery failed after", output)
        self.assertNotIn("-> None", output)
        self.assertNotIn(self.api_key, output)
        attempts = output.count("Event send failed:")
        self.assertGreaterEqual(attempts, 1)
        self.assertLessEqual(attempts, 2)  # bounded by the worker config

    def test_subprocess_delivered_denial_is_successful(self):
        server_url, _process = self.start_server()
        result = self.run_worker(
            server_url, "--device-id", "CAM-ENTRANCE",
            "--plate", "ZZZ9999", "--once", "--interval", "0",
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("DENIED: PLATE_NOT_REGISTERED (event delivered)", output)
        self.assertNotIn("-> None", output)
        self.assertNotIn("Event send failed", output)
        self.assertNotIn(self.api_key, output)

    def test_subprocess_delivered_approval_is_successful(self):
        server_url, _process = self.start_server()
        result = self.run_worker(
            server_url, "--device-id", "CAM-ENTRANCE",
            "--plate", "ABC1234", "--once", "--interval", "0",
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("APPROVED", output)
        self.assertNotIn("DENIED", output)
        self.assertNotIn("Event send failed", output)
        self.assertNotIn(self.api_key, output)

    def test_subprocess_contradictory_lane_fails_before_network(self):
        port = self.free_port()
        result = self.run_worker(
            f"http://127.0.0.1:{port}", "--device-id", "CAM-EXIT",
            "--lane", "entrance", "--plate", "ZZZ9999",
            "--once", "--interval", "0",
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn("does not match camera type 'exit'", output)
        self.assertNotIn("Event send failed", output)
        self.assertNotIn("Synthetic plate", output)
        self.assertNotIn(self.api_key, output)


if __name__ == "__main__":
    unittest.main()
