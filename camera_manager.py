#!/usr/bin/env python3
"""Managed V6 camera lifecycle for the local ParkPulse gate demo.

The manager owns at most one vision-worker process. It never opens a camera
itself, never accepts camera keys or arbitrary command arguments, and exposes
only a sanitized status snapshot. All I/O boundaries (process creation, clock,
sleeping, filesystem paths, environment building, status and frame reads) are
injectable so tests never need a physical webcam or a real worker process.
"""
from __future__ import annotations

import hmac
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

ROOT = Path(__file__).resolve().parent
VISION_WORKER = ROOT / "vision_worker.py"
VISION_DIR = Path(r"C:\ppvision")

CAMERA_WORKER_STATES = frozenset({
    "stopped", "opening_camera", "loading_models", "ready", "scanning",
    "processing", "plate_recognized", "access_granted", "access_denied",
    "camera_unavailable", "recognition_error", "server_communication_error",
})
MANAGER_STATES = frozenset({"stopped", "starting", "running", "stopping", "error"})
DEVICE_IDS = {"entrance": "CAM-ENTRANCE", "exit": "CAM-EXIT"}
LANES = tuple(DEVICE_IDS)

DEFAULT_RUNTIME_DIR = ROOT / ".camera"
DEFAULT_PREVIEW_FILE = DEFAULT_RUNTIME_DIR / "preview.jpg"
DEFAULT_STATUS_FILE = DEFAULT_RUNTIME_DIR / "status.json"
DEFAULT_STOP_FILE = DEFAULT_RUNTIME_DIR / "stop.request"

DEFAULT_SERVER_PORT = 3000
DEFAULT_STOP_GRACE_S = 1.5
DEFAULT_TERMINATE_GRACE_S = 0.5
DEFAULT_FRAME_FRESHNESS_S = 3.0
DEFAULT_PREVIEW_INTERVAL_S = 0.1
DEFAULT_PAPER_CONFIRM_FRAMES = 2
DEFAULT_MIN_CONFIDENCE = 0.80
# V7: a centered ROI keeps the CPU OCR crop small while still covering a
# phone/printed plate held in the middle of the preview. The kiosk guide is
# generated from this exact value; resolution is capped for the same reason.
DEFAULT_PAPER_ROI = "0.08,0.12,0.92,0.88"
DEFAULT_CAPTURE_WIDTH = 960
DEFAULT_CAPTURE_HEIGHT = 720
MAX_TEXT_LENGTH = 400
MAX_ROI_TEXT_LENGTH = 80

_SOURCE_RE = re.compile(r"^webcam:([0-9])$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_SECRET_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[-_ ]?key|camera[-_ ]?key|key|token|secret|password|passwd)"
        r"\s*[:=]\s*\S+"
    ),
    re.compile(r"(?i)--api-key(?:\s+|=)\S+"),
    re.compile(r"\b[0-9a-f]{32,}\b", re.IGNORECASE),
    re.compile(r"\b[A-Za-z0-9+/]{24,}={0,2}\b"),
)


class CameraManagerError(Exception):
    """A camera lifecycle error that is safe to return to the kiosk."""

    def __init__(self, message, *, status: int = 400, reason: str = "CAMERA_ERROR",
                 data: dict | None = None):
        super().__init__(sanitize_text(message))
        self.status = int(status)
        self.reason = reason
        self.data = dict(data or {})

    def payload(self) -> dict:
        payload = {
            "ok": False,
            "error": str(self),
            "reason": self.reason,
        }
        payload.update(self.data)
        return payload


class CameraConflictError(CameraManagerError):
    """A second worker cannot use the already-occupied camera/lane."""

    def __init__(self, message="A camera worker is already running"):
        super().__init__(message, status=409, reason="CAMERA_ALREADY_RUNNING")


@dataclass(frozen=True)
class PreviewFrame:
    """The newest complete JPEG made available by the worker, if any."""

    data: bytes = b""
    captured_at: float | None = None
    fresh: bool = False


def sanitize_text(value, *, limit: int = MAX_TEXT_LENGTH) -> str:
    """Strip control characters and redact credential-looking substrings."""
    text = "" if value is None else str(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    if len(text) > limit:
        text = text[:limit] + "..."
    return text


def iso_time(timestamp) -> str | None:
    """Render a clock value as an ISO-8601 UTC string."""
    try:
        moment = datetime.fromtimestamp(float(timestamp), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def worker_time_text(value) -> str:
    """Normalize a worker epoch-ms/ISO timestamp, otherwise return sanitized text."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
        return iso_time(seconds) or ""
    text = sanitize_text(value)
    if re.fullmatch(r"[0-9]{10,16}", text):
        number = float(text)
        seconds = number / 1000.0 if number > 1e11 else number
        return iso_time(seconds) or ""
    return text


def discover_devices(env: Mapping[str, str] | None = None) -> list[dict]:
    """List configured webcam indices without probing or opening any camera."""
    source = os.environ if env is None else env
    raw = source.get("PARKPULSE_CAMERA_DEVICES", "") if hasattr(source, "get") else ""
    indices: list[int] = []
    for token in str(raw or "").split(","):
        token = token.strip()
        if re.fullmatch(r"[0-9]", token):
            index = int(token)
            if index not in indices:
                indices.append(index)
    if not indices:
        indices = [0]
    return [
        {
            "id": f"webcam:{index}",
            "index": index,
            "label": f"Default webcam (index {index})",
        }
        for index in indices
    ]


def read_status_file(path: Path) -> dict | None:
    """Read the worker's atomically replaced status JSON, if it is usable."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return document if isinstance(document, dict) else None


def read_preview_frame(path: Path, max_age_s: float = DEFAULT_FRAME_FRESHNESS_S,
                       now: float | None = None) -> PreviewFrame:
    """Read only a complete, recent JPEG. The worker replaces this atomically."""
    current = time.time() if now is None else float(now)
    try:
        file_path = Path(path)
        stat = file_path.stat()
        captured_at = stat.st_mtime
        age = current - captured_at
        if age > max_age_s or age < -1.0:
            return PreviewFrame(captured_at=captured_at, fresh=False)
        raw = file_path.read_bytes()
    except (OSError, ValueError, TypeError):
        return PreviewFrame()
    if not raw.startswith(b"\xff\xd8") or b"\xff\xd9" not in raw[-64:]:
        return PreviewFrame(captured_at=captured_at, fresh=False)
    return PreviewFrame(data=raw, captured_at=captured_at, fresh=True)


def default_env_builder(base_env: Mapping[str, str] | None = None) -> dict:
    """Copy the parent environment and add the bundled vision dependencies."""
    env = dict(os.environ if base_env is None else base_env)
    extra = str(env.get("PARKPULSE_PYTHONPATH", "") or "").strip()
    if not extra and VISION_DIR.exists():
        extra = str(VISION_DIR)
    if not extra:
        return env
    parts = [part for part in str(env.get("PYTHONPATH", "") or "").split(os.pathsep) if part]
    for part in extra.split(os.pathsep):
        part = part.strip()
        if part and part not in parts:
            parts.append(part)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def validate_start_request(body) -> tuple[str, str, int]:
    """Strictly validate the only supported start shape: mode + webcam:index."""
    if not isinstance(body, dict):
        raise CameraManagerError("Request body must be a JSON object")
    mode = body.get("mode")
    source = body.get("source")
    device_index = body.get("deviceIndex")
    if mode not in LANES:
        raise CameraManagerError("mode must be entrance or exit")
    if not isinstance(source, str):
        raise CameraManagerError("source must be webcam:0 through webcam:9")
    match = _SOURCE_RE.fullmatch(source)
    if not match:
        raise CameraManagerError("source must be webcam:0 through webcam:9")
    if (
        isinstance(device_index, bool)
        or not isinstance(device_index, int)
        or not 0 <= device_index <= 9
    ):
        raise CameraManagerError("deviceIndex must be an integer from 0 to 9")
    if int(match.group(1)) != device_index:
        raise CameraManagerError("deviceIndex must match source")
    return mode, source, device_index


def _validate_port(port) -> int:
    if isinstance(port, bool):
        raise CameraManagerError("Invalid server port")
    if isinstance(port, int):
        number = port
    elif isinstance(port, str) and _PORT_RE.fullmatch(port.strip()):
        number = int(port.strip())
    else:
        raise CameraManagerError("Invalid server port")
    if not 1 <= number <= 65535:
        raise CameraManagerError("Invalid server port")
    return number


def validate_paper_roi(value, *, default: str = DEFAULT_PAPER_ROI) -> str:
    """Validate one OCR ROI token; never allow a shell fragment or path."""
    if value is None:
        value = default
    text = sanitize_text(value, limit=MAX_ROI_TEXT_LENGTH)
    if not text or text.lower() == "full":
        return "full"
    parts = [part for part in re.split(r"[\s,]+", text) if part]
    if len(parts) != 4:
        raise CameraManagerError("paperRoi must be full or four coordinates")
    try:
        values = [float(part) for part in parts]
    except (TypeError, ValueError, OverflowError):
        raise CameraManagerError("paperRoi coordinates must be numbers")
    if any(not math.isfinite(number) for number in values):
        raise CameraManagerError("paperRoi coordinates must be finite")
    x1, y1, x2, y2 = values
    if all(0.0 <= number <= 1.0 for number in values):
        if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
            raise CameraManagerError("paperRoi must have increasing bounds")
        return ",".join(f"{number:.4f}".rstrip("0").rstrip(".") for number in values)
    if not (0 <= x1 < x2 <= 100000 and 0 <= y1 < y2 <= 100000):
        raise CameraManagerError("paperRoi pixel bounds are invalid")
    return ",".join(f"{number:g}" for number in values)


def paper_roi_rect(spec, *, width: int = DEFAULT_CAPTURE_WIDTH,
                   height: int = DEFAULT_CAPTURE_HEIGHT) -> list[float] | None:
    """Return a normalized [x1, y1, x2, y2] rectangle for the kiosk guide."""
    try:
        roi = validate_paper_roi(spec)
    except CameraManagerError:
        return None
    if roi == "full":
        return [0.0, 0.0, 1.0, 1.0]
    values = [float(part) for part in roi.split(",")]
    x1, y1, x2, y2 = values
    if all(0.0 <= number <= 1.0 for number in values):
        return [round(number, 4) for number in values]
    return [
        round(max(0.0, min(1.0, x1 / width)), 4),
        round(max(0.0, min(1.0, y1 / height)), 4),
        round(max(0.0, min(1.0, x2 / width)), 4),
        round(max(0.0, min(1.0, y2 / height)), 4),
    ]


def _validate_dimension(value, name: str, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise CameraManagerError(f"{name} must be an integer from 320 to 3840")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise CameraManagerError(f"{name} must be an integer from 320 to 3840")
    if not 320 <= number <= 3840:
        raise CameraManagerError(f"{name} must be an integer from 320 to 3840")
    return number


def build_worker_argv(*, worker_script: Path, source: str, device_index: int,
                      mode: str, server_url: str, preview_file: Path,
                      status_file: Path, stop_file: Path,
                      paper_confirm_frames: int = DEFAULT_PAPER_CONFIRM_FRAMES,
                      min_confidence: float = DEFAULT_MIN_CONFIDENCE,
                      paper_roi: str = DEFAULT_PAPER_ROI,
                      capture_width: int = DEFAULT_CAPTURE_WIDTH,
                      capture_height: int = DEFAULT_CAPTURE_HEIGHT) -> list[str]:
    """Build the one and only allowed worker command line (no shell, no keys)."""
    mode, source, device_index = validate_start_request({
        "mode": mode, "source": source, "deviceIndex": device_index,
    })
    if not isinstance(server_url, str) or not re.fullmatch(
        r"http://127\.0\.0\.1:[0-9]{1,5}", server_url
    ):
        raise CameraManagerError("server must be a loopback URL")
    _validate_port(server_url.rsplit(":", 1)[1])
    if (
        isinstance(paper_confirm_frames, bool)
        or not isinstance(paper_confirm_frames, int)
        or not 1 <= paper_confirm_frames <= 5
    ):
        raise CameraManagerError("paperConfirmFrames must be 1..5")
    try:
        confidence = float(min_confidence)
    except (TypeError, ValueError, OverflowError):
        raise CameraManagerError("minConfidence must be a number")
    if not 0.1 <= confidence <= 0.95:
        raise CameraManagerError("minConfidence must be between 0.1 and 0.95")
    roi = validate_paper_roi(paper_roi)
    width = _validate_dimension(capture_width, "captureWidth", DEFAULT_CAPTURE_WIDTH)
    height = _validate_dimension(capture_height, "captureHeight", DEFAULT_CAPTURE_HEIGHT)
    return [
        sys.executable,
        str(worker_script),
        "--source", source,
        "--device-id", DEVICE_IDS[mode],
        "--camera-type", mode,
        "--lane", mode,
        "--server", server_url,
        "--paper-plate",
        "--preview-file", str(preview_file),
        "--status-file", str(status_file),
        "--stop-file", str(stop_file),
        "--paper-confirm-frames", str(paper_confirm_frames),
        "--min-confidence", f"{confidence:.2f}",
        "--paper-roi", roi,
        "--capture-width", str(width),
        "--capture-height", str(height),
    ]


def _safe_float(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _safe_int(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return int(number) if number == number and abs(number) != float("inf") else None


def _safe_roi_rect(value) -> list[float] | None:
    """Return a sanitized four-number normalized ROI, never raw status text."""
    if isinstance(value, dict):
        value = [value.get(key) for key in ("x1", "y1", "x2", "y2")]
    if isinstance(value, str) or not hasattr(value, "__iter__"):
        return None
    try:
        numbers = [float(part) for part in value]
    except (TypeError, ValueError, OverflowError):
        return None
    if len(numbers) != 4 or any(not math.isfinite(number) for number in numbers):
        return None
    x1, y1, x2, y2 = numbers
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        return None
    return [round(number, 4) for number in numbers]


class CameraWorkerManager:
    """Own the single managed vision worker and its preview/status artifacts."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        paths: Mapping[str, Path] | None = None,
        worker_script: Path | None = None,
        popen_factory: Callable | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        env_builder: Callable[[Mapping[str, str]], dict] | None = None,
        status_reader: Callable[[Path], dict | None] | None = None,
        frame_provider: Callable[[Path, float, float], PreviewFrame] | None = None,
        token_factory: Callable[[], str] | None = None,
        server_port: int | None = None,
        stop_grace_s: float = DEFAULT_STOP_GRACE_S,
        terminate_grace_s: float = DEFAULT_TERMINATE_GRACE_S,
        frame_freshness_s: float = DEFAULT_FRAME_FRESHNESS_S,
        paper_confirm_frames: int = DEFAULT_PAPER_CONFIRM_FRAMES,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        paper_roi: str | None = None,
        capture_width: int | None = None,
        capture_height: int | None = None,
    ):
        self.root = Path(root) if root is not None else ROOT
        runtime = self.root / ".camera"
        base_paths = {
            "preview": runtime / "preview.jpg",
            "status": runtime / "status.json",
            "stop": runtime / "stop.request",
        }
        if paths:
            aliases = {
                "preview": ("preview", "preview_file"),
                "status": ("status", "status_file"),
                "stop": ("stop", "stop_file"),
            }
            for key, names in aliases.items():
                for name in names:
                    if name in paths and paths[name] is not None:
                        base_paths[key] = Path(paths[name])
                        break
        self.paths = base_paths
        self.worker_script = Path(worker_script) if worker_script is not None else VISION_WORKER
        self._popen_factory = popen_factory or subprocess.Popen
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._env_builder = env_builder or default_env_builder
        self._status_reader = status_reader or read_status_file
        self._frame_provider = frame_provider or read_preview_frame
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(18))
        self.server_port = _validate_port(
            server_port if server_port is not None else DEFAULT_SERVER_PORT
        )
        self.stop_grace_s = max(0.0, float(stop_grace_s))
        self.terminate_grace_s = max(0.0, float(terminate_grace_s))
        self.frame_freshness_s = max(0.0, float(frame_freshness_s))
        if (
            isinstance(paper_confirm_frames, bool)
            or not isinstance(paper_confirm_frames, int)
            or not 1 <= paper_confirm_frames <= 5
        ):
            raise CameraManagerError("paperConfirmFrames must be 1..5")
        self.paper_confirm_frames = paper_confirm_frames
        try:
            self.min_confidence = float(min_confidence)
        except (TypeError, ValueError, OverflowError):
            raise CameraManagerError("minConfidence must be a number")
        if not 0.1 <= self.min_confidence <= 0.95:
            raise CameraManagerError("minConfidence must be between 0.1 and 0.95")
        roi = paper_roi
        if roi is None:
            roi = os.environ.get("PARKPULSE_PAPER_ROI", DEFAULT_PAPER_ROI)
        self.paper_roi = validate_paper_roi(roi)
        width = capture_width
        if width is None:
            width = os.environ.get("PARKPULSE_CAPTURE_WIDTH", DEFAULT_CAPTURE_WIDTH)
        height = capture_height
        if height is None:
            height = os.environ.get("PARKPULSE_CAPTURE_HEIGHT", DEFAULT_CAPTURE_HEIGHT)
        self.capture_width = _validate_dimension(width, "captureWidth", DEFAULT_CAPTURE_WIDTH)
        self.capture_height = _validate_dimension(height, "captureHeight", DEFAULT_CAPTURE_HEIGHT)
        self.paper_roi_rect = paper_roi_rect(
            self.paper_roi, width=self.capture_width, height=self.capture_height
        )

        self._lock = threading.RLock()
        self._process = None
        self._pid: int | None = None
        self._state = "stopped"
        self._mode: str | None = None
        self._source: str | None = None
        self._device_index: int | None = None
        self._lane: str | None = None
        self._token: str | None = None
        self._generation = 0
        self._detail = ""
        self._last_error = ""
        self._last_exit_code: int | None = None
        self._started_at: float | None = None
        self._updated_at: float | None = None

    # ── small internal helpers ────────────────────────────────────────

    def _now(self) -> float:
        return float(self._clock())

    def _poll(self, process) -> int | None:
        try:
            code = process.poll()
        except Exception:
            return 1
        return None if code is None else int(code)

    def _running_locked(self) -> bool:
        return self._process is not None and self._poll(self._process) is None

    def _note_update_locked(self):
        self._updated_at = self._now()

    def _clear_artifacts_locked(self):
        for path in (self.paths["preview"], self.paths["status"], self.paths["stop"]):
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    def _write_stop_request_locked(self):
        stop_file = Path(self.paths["stop"])
        try:
            stop_file.parent.mkdir(parents=True, exist_ok=True)
            stop_file.write_text(f"stop {int(self._now())}\n", encoding="utf-8")
        except OSError:
            pass

    def _wait_for_exit_locked(self, process, duration: float) -> int | None:
        deadline = self._now() + max(0.0, duration)
        polls = 0
        while True:
            code = self._poll(process)
            if code is not None:
                return code
            polls += 1
            now = self._now()
            if now >= deadline or polls > 100:
                return None
            self._sleep(min(0.05, max(0.0, deadline - now)))

    def _record_exit_locked(self, code: int):
        self._last_exit_code = int(code)
        self._pid = getattr(self._process, "pid", self._pid)
        self._process = None
        self._token = None
        self._generation += 1
        self._state = "error"
        if code == 0:
            self._last_error = "Worker exited before it was stopped"
        else:
            self._last_error = f"Worker exited unexpectedly (exit code {code})"
        self._detail = self._last_error
        self._note_update_locked()

    def _refresh_locked(self) -> bool:
        if self._process is None:
            return False
        code = self._poll(self._process)
        if code is not None and self._state not in ("stopping", "stopped"):
            self._record_exit_locked(code)
            return False
        return code is None

    # ── public lifecycle ──────────────────────────────────────────────

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running_locked()

    def refresh(self) -> bool:
        """Poll the managed process; turn an unexpected exit into error state."""
        with self._lock:
            return self._refresh_locked()

    def devices_payload(self) -> dict:
        return {"ok": True, "devices": discover_devices()}

    def start(self, body) -> tuple[int, dict]:
        mode, source, device_index = validate_start_request(body)
        with self._lock:
            self._refresh_locked()
            if self._running_locked():
                if self._mode == mode and self._source == source:
                    raise CameraConflictError()
                # One physical webcam and one managed worker: a lane switch must
                # finish stopping the old process before the new one is spawned.
                self._stop_locked()

            self._clear_artifacts_locked()
            self._state = "starting"
            self._last_error = ""
            self._last_exit_code = None
            self._detail = "Starting managed camera worker"
            self._mode = mode
            self._source = source
            self._device_index = device_index
            self._lane = mode
            self._now_and_stamp_start_locked()

            if not self.worker_script.is_file():
                self._state = "error"
                self._last_error = "Worker script is not available"
                self._detail = self._last_error
                self._note_update_locked()
                raise CameraManagerError(
                    self._last_error, status=503, reason="WORKER_MISSING"
                )

            server_url = f"http://127.0.0.1:{self.server_port}"
            try:
                argv = build_worker_argv(
                    worker_script=self.worker_script,
                    source=source,
                    device_index=device_index,
                    mode=mode,
                    server_url=server_url,
                    preview_file=self.paths["preview"],
                    status_file=self.paths["status"],
                    stop_file=self.paths["stop"],
                    paper_confirm_frames=self.paper_confirm_frames,
                    min_confidence=self.min_confidence,
                    paper_roi=self.paper_roi,
                    capture_width=self.capture_width,
                    capture_height=self.capture_height,
                )
                env = self._env_builder(dict(os.environ))
                process = self._popen_factory(
                    argv,
                    cwd=str(self.root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except CameraManagerError:
                self._state = "error"
                self._last_error = "Camera worker configuration is invalid"
                self._note_update_locked()
                raise
            except Exception as exc:
                # Do not leak paths, argv, environment, or key material from
                # an OS-level failure.
                self._state = "error"
                self._last_error = (
                    f"Worker could not be started ({type(exc).__name__})"
                )
                self._detail = self._last_error
                self._note_update_locked()
                raise CameraManagerError(
                    self._last_error, status=503, reason="WORKER_START_FAILED"
                )

            if not all(hasattr(process, name) for name in ("poll", "terminate", "kill")):
                self._state = "error"
                self._last_error = "Worker process handle is invalid"
                self._note_update_locked()
                raise CameraManagerError(
                    self._last_error, status=503, reason="WORKER_START_FAILED"
                )

            self._process = process
            self._pid = getattr(process, "pid", None)
            code = self._poll(process)
            if code is not None:
                self._record_exit_locked(code)
                raise CameraManagerError(
                    self._last_error, status=503, reason="WORKER_EXITED_EARLY"
                )

            self._state = "running"
            self._token = str(self._token_factory())
            self._generation += 1
            self._detail = "Worker launched; waiting for camera status"
            self._note_update_locked()
            return 200, self._status_payload_locked()

    def _now_and_stamp_start_locked(self):
        self._started_at = self._now()
        self._updated_at = self._started_at

    def stop(self) -> dict:
        with self._lock:
            self._stop_locked()
            return self._status_payload_locked()

    def _stop_locked(self):
        # Invalidate every MJPEG reader before the worker is asked to exit. A
        # later replacement must never feed frames into the old session.
        self._generation += 1
        process = self._process
        if process is None:
            self._clear_artifacts_locked()
            self._state = "stopped"
            self._token = None
            self._detail = ""
            self._last_error = ""
            self._last_exit_code = None
            self._pid = None
            self._mode = None
            self._source = None
            self._device_index = None
            self._lane = None
            self._note_update_locked()
            return

        self._state = "stopping"
        self._note_update_locked()
        self._write_stop_request_locked()
        code = self._wait_for_exit_locked(process, self.stop_grace_s)
        if code is None:
            try:
                process.terminate()
            except OSError:
                pass
            code = self._wait_for_exit_locked(process, self.terminate_grace_s)
        if code is None:
            try:
                process.kill()
            except OSError:
                pass
            self._wait_for_exit_locked(process, min(0.3, self.terminate_grace_s))
            code = self._poll(process)

        self._last_exit_code = None if code is None else int(code)
        self._pid = getattr(process, "pid", self._pid)
        self._process = None
        self._token = None
        self._state = "stopped"
        self._last_error = ""
        self._detail = ""
        self._mode = None
        self._source = None
        self._device_index = None
        self._lane = None
        self._note_update_locked()
        self._clear_artifacts_locked()

    # ── status and preview reads ──────────────────────────────────────

    def status_payload(self) -> dict:
        with self._lock:
            self._refresh_locked()
            return self._status_payload_locked()

    def _status_payload_locked(self) -> dict:
        worker = self._status_reader(self.paths["status"])
        if not isinstance(worker, dict):
            worker = {}
        running = self._running_locked()
        worker_state = sanitize_text(worker.get("state"))
        has_worker_state = worker_state in CAMERA_WORKER_STATES and running

        if self._state == "error" and not running:
            state = "error"
        elif running:
            state = worker_state or "running"
        else:
            state = self._state

        phase = worker_state if has_worker_state else self._state
        manager_text = self._last_error or self._detail
        detail = sanitize_text(worker.get("detail")) if running else ""
        if not detail:
            detail = sanitize_text(manager_text)
        error = sanitize_text(worker.get("error")) if running and worker.get("error") else ""
        if not error:
            error = sanitize_text(self._last_error)

        last_frame_at = worker_time_text(worker.get("lastFrameAt"))
        if not last_frame_at and running:
            frame = self._frame_provider(
                self.paths["preview"], self.frame_freshness_s, self._now()
            )
            last_frame_at = iso_time(frame.captured_at) if frame.fresh else ""

        stream_token = self._token if running and self._token else None
        stream_url = (
            f"/api/gate/camera/preview.mjpg?token={stream_token}" if stream_token else ""
        )
        worker_updated = worker_time_text(worker.get("updatedAt"))
        return {
            "ok": True,
            "running": running,
            "state": state,
            "mode": sanitize_text(self._mode) if self._mode else None,
            "deviceId": DEVICE_IDS.get(self._mode) if self._mode else None,
            "source": sanitize_text(self._source) if self._source else None,
            "lane": sanitize_text(self._lane) if self._lane else None,
            "phase": phase,
            "detail": detail,
            "recognizedPlate": sanitize_text(worker.get("plate")) or None,
            "confidence": _safe_float(worker.get("confidence")),
            "bay": sanitize_text(worker.get("bay")) or None,
            "zone": sanitize_text(worker.get("zone")) or None,
            "decision": sanitize_text(worker.get("decision")) or None,
            "reason": sanitize_text(worker.get("reason")) or None,
            "captureFps": _safe_float(worker.get("captureFps")),
            "ocrLatencyMs": _safe_float(worker.get("ocrLatencyMs")),
            "framesCaptured": _safe_int(worker.get("framesCaptured")),
            "ocrRuns": _safe_int(worker.get("ocrRuns")),
            "paperRoi": _safe_roi_rect(self.paper_roi_rect),
            "lastFrameAt": last_frame_at or None,
            "streamUrl": stream_url,
            "streamToken": stream_token,
            "error": error or None,
            "lastExitCode": self._last_exit_code,
            "pid": (getattr(self._process, "pid", self._pid) if running else self._pid),
            "startedAt": iso_time(self._started_at),
            "updatedAt": worker_updated or iso_time(self._updated_at),
            "devices": discover_devices(),
        }

    def get_preview_frame(self) -> PreviewFrame:
        with self._lock:
            if not self._refresh_locked():
                return PreviewFrame()
            return self._frame_provider(
                self.paths["preview"], self.frame_freshness_s, self._now()
            )

    def _require_stream_token_locked(self, token) -> None:
        if not self._refresh_locked() or not self._token:
            raise CameraManagerError(
                "Camera stream is not active", status=403,
                reason="CAMERA_STREAM_INACTIVE",
            )
        candidate = "" if token is None else str(token)
        if not hmac.compare_digest(candidate, str(self._token)):
            raise CameraManagerError(
                "Invalid camera stream token", status=403,
                reason="INVALID_STREAM_TOKEN",
            )

    def require_stream_token(self, token) -> None:
        """Validate the ephemeral per-session token, never a camera key."""
        with self._lock:
            self._require_stream_token_locked(token)

    def begin_stream_session(self, token) -> tuple[int, PreviewFrame]:
        """Atomically bind a stream token to one worker generation and frame."""
        with self._lock:
            self._require_stream_token_locked(token)
            frame = self._frame_provider(
                self.paths["preview"], self.frame_freshness_s, self._now()
            )
            return self._generation, frame

    def stream_frame(self, token, generation) -> PreviewFrame | None:
        """Return a frame only while the same session still owns the worker."""
        with self._lock:
            if not self._refresh_locked() or not self._token:
                return None
            if generation != self._generation:
                return None
            candidate = "" if token is None else str(token)
            if not hmac.compare_digest(candidate, str(self._token)):
                return None
            return self._frame_provider(
                self.paths["preview"], self.frame_freshness_s, self._now()
            )

    def sleep(self, seconds: float) -> None:
        """Injected sleep used by the MJPEG loop and bounded waits."""
        self._sleep(float(seconds))
