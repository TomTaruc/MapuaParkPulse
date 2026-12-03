#!/usr/bin/env python3
"""ParkPulse Vision Worker — camera observation pipeline.

Adapted from Muhammad-Zeerak-Khan/Automatic-License-Plate-Recognition-using-YOLOv8
(commit c4928a4, MIT license). See ATTRIBUTION.md for full credits.

The worker sends observation events to the ParkPulse server via
POST /api/vision/event. It runs as a separate process from the web server so
heavyweight vision dependencies remain optional.

Two live detection modes are available:

* ``vehicle`` (default): YOLOv8 vehicle detection followed by EasyOCR on each
  vehicle crop, with an optional dedicated plate detector.
* ``paper`` (``--paper-plate``): EasyOCR on a validated camera/still frame (or a
  clamped ROI). Paper plates are the credential; YOLO is not loaded or called.
  Repeated observations are required before an event is emitted.

The demo registry in ``demo_plates.json`` supplies OCR *hint text* only. It is
never used to authorize, rewrite, or weight a recognized plate; the server
checks registration and sticker validity.

Synthetic, replay, test and manual events are demonstration fallbacks only.
They are sent with ``simulated=true`` and are never presented as real camera
detections. Only ``live`` mode can represent a current camera observation.

Usage:
    python vision_worker.py --source webcam:0 --device-id CAM-ENTRANCE \
        --server http://127.0.0.1:3000
    python vision_worker.py --source webcam:0 --paper-plate --paper-roi 0.1,0.2,0.9,0.8
    python vision_worker.py --source clip:entrance_demo.mp4 --mode replay \
        --device-id CAM-ENTRANCE
    python vision_worker.py --source synthetic --device-id CAM-ENTRANCE \
        --plate ABC1234 --once

Requires: requirements-vision.txt (ultralytics, opencv-python, easyocr, numpy).
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import collections
import json
import math
import os
import re
import signal
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# Keep NumPy available independently of OpenCV. The deterministic tests
# replace the optional OpenCV implementation but still use real arrays.
try:
    import numpy as np
except ImportError:
    np = None

try:
    import cv2
except ImportError:
    cv2 = None

HAS_VISION = cv2 is not None and np is not None

# The managed paper-plate camera never needs YOLO. Defer the heavy OCR
# import to the existing OCR thread so capture can publish preview frames.
_DEFER_PAPER_MODELS = __name__ == "__main__" and "--paper-plate" in sys.argv
if _DEFER_PAPER_MODELS:
    YOLO = None
    HAS_YOLO = False
    easyocr = None
    HAS_OCR = importlib.util.find_spec("easyocr") is not None
    torch = None
    HAS_TORCH = False
else:
    try:
        from ultralytics import YOLO
        HAS_YOLO = True
    except ImportError:
        # Keep the symbol patchable so deterministic tests can inject a stub model
        # without requiring the optional package in CI.
        YOLO = None
        HAS_YOLO = False

    try:
        import easyocr
        HAS_OCR = True
    except ImportError:
        easyocr = None
        HAS_OCR = False

    try:
        import torch
        HAS_TORCH = True
    except ImportError:
        torch = None
        HAS_TORCH = False


ROOT = Path(__file__).resolve().parent
VEHICLE_CLASSES = (2, 5, 7)  # COCO car, truck, bus
ALLOWED_MODES = {"live", "replay", "synthetic", "test", "manual"}
SIMULATED_MODES = {"replay", "synthetic", "test", "manual"}
DETECTION_MODES = {"vehicle", "paper"}
ALLOWED_EVENT_SOURCES = {"webcam", "video", "still", "synthetic", "manual", "test"}
VIDEO_SUFFIXES = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v"}
STILL_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}
MIN_PAPER_FRAME_DIM = 32
PAPER_CONFIRM_WINDOW_S = 10.0
PLATE_SEPARATORS = r"[\s\-_./·]"
# V7 bounded-pipeline defaults. 1.5x upscale keeps CPU OCR cheaper while still
# helping small paper plates; the single Otsu pass is the efficient primary pass.
# A second pass is opt-in only when explicitly requested or justified.
DEFAULT_PAPER_UPSCALE = 1.5
DEFAULT_PAPER_OCR_PASSES = "otsu"
DEFAULT_OCR_INTERVAL_S = 0.25
DEFAULT_PREVIEW_FPS = 20.0
DEFAULT_CAPTURE_WIDTH = 960
DEFAULT_CAPTURE_HEIGHT = 720
DEFAULT_PAPER_ROI = "0.08,0.12,0.92,0.88"
DEFAULT_THREAD_JOIN_TIMEOUT_S = 1.0
DEFAULT_PREVIEW_FILE = ".camera/preview.jpg"
DEFAULT_STATUS_FILE = ".camera/status.json"
# Server-manager stop protocol: create this file to request a clean worker exit.
DEFAULT_STOP_FILE = ".camera/stop.request"
STATUS_INTERVAL_S = 0.5
OCR_CLAIM_QUEUE_SIZE = 8  # bounded: never accumulate an unbounded OCR backlog
WORKER_POLL_S = 0.02
WORKER_STATES = {
    "stopped", "opening_camera", "loading_models", "ready", "scanning",
    "processing", "plate_recognized", "access_granted", "access_denied",
    "camera_unavailable", "recognition_error", "server_communication_error",
}
# Known demo roles let the CLI infer a camera's lane from its registered ID.
# An explicit --camera-type is still authoritative and is checked against this
# mapping so a contradictory configuration fails before any event is sent.
DEVICE_TYPE_BY_ID = {
    "CAM-ENTRANCE": "entrance",
    "CAM-EXIT": "exit",
    "CAM-QUEUE": "queue",
    "CAM-BAY-UPPER": "bay",
}
CAMERA_ROLES = ("entrance", "exit", "bay", "queue")


def _normalize_camera_role(value) -> Optional[str]:
    """Normalize an explicit camera role; ``None`` means it was not supplied."""
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _resolve_camera_role(device_id, explicit_role=None) -> tuple[str, str]:
    """Return ``(effective_role, error)`` for the effective device/role pair.

    Known device IDs are authoritative for inference, and an explicit role that
    contradicts one is rejected before any event can be sent. Unknown device
    IDs keep the historical entrance default so unregistered demo cameras still
    work.
    """
    role = _normalize_camera_role(explicit_role)
    device_key = str(device_id or "").strip().upper()
    known_role = DEVICE_TYPE_BY_ID.get(device_key)
    if role is None:
        return known_role or "entrance", ""
    if role not in CAMERA_ROLES:
        return "", f"Unsupported camera type: {explicit_role!r}"
    if known_role and role != known_role:
        return "", (
            f"Camera type {role!r} conflicts with device {device_id!r} "
            f"(expected {known_role!r})"
        )
    return role, ""


def _resolve_camera_lane(role: str, lane=None) -> tuple[str, str]:
    """Return ``(effective_lane, error)`` for the resolved camera role."""
    text = str(lane or "").strip().lower()
    if role in ("entrance", "exit"):
        if text and text != role:
            return "", f"Lane {text!r} does not match camera type {role!r}"
        return role, ""
    return text, ""


@dataclass
class DetectionResult:
    """A single detection from the vision pipeline."""

    plate: str = ""
    sticker_id: str = ""
    confidence: float = 0.0
    bbox: tuple = ()
    frame_time: float = 0.0
    # Alternative readings are informational only. The plate field always keeps
    # the recognized character sequence; no O/0 or I/1 substitution is sent.
    alternatives: tuple[str, ...] = ()
    uncertain: bool = False


@dataclass
class BayObservation:
    """Bay occupancy observation."""

    bay_id: str = ""
    status: str = "unknown"  # free / occupied
    confidence: float = 0.0
    dwell_frames: int = 0


@dataclass
class QueueObservation:
    """Entrance queue observation."""

    vehicle_count: int = 0
    dwell_window_ms: int = 3000


def _source_mode_error(source: str, mode: str, allow_mismatch: bool = False) -> str:
    """Return a human-readable error for an impossible source/mode pairing.

    ``--mode synthetic`` and ``--source synthetic`` are explicit fallback
    requests and stay supported. Camera sources cannot be labelled as replay,
    test or manual observations unless ``allow_source_mode_mismatch`` is set.
    """
    if allow_mismatch or not source or source == "synthetic" or mode == "synthetic":
        return ""
    if mode in {"test", "manual"}:
        return (
            f"Source {source!r} cannot be labelled {mode!r}; "
            "use --source synthetic or an explicit --mode synthetic"
        )
    if str(source).startswith("webcam:") and mode == "replay":
        return (
            f"Webcam source {source!r} cannot be labelled 'replay'; "
            "use a clip/file source or --mode live"
        )
    return ""


class VisionPipeline:
    """Core vision processing pipeline."""

    def __init__(self, config: dict):
        self.config = config
        self.device_id = config.get("device_id", "CAM-UNKNOWN")
        self.server_url = config.get("server_url", "http://127.0.0.1:3000")
        self.api_key = config.get("api_key") or self._load_api_key()
        self.source_mode = config.get("mode", "live")
        if self.source_mode not in ALLOWED_MODES:
            raise ValueError(f"Unsupported source mode: {self.source_mode}")
        self.source = str(config.get("source") or "")
        self.lane = config.get("lane", "entrance")

        configured_mode = config.get("detection_mode")
        if configured_mode is None:
            configured_mode = "paper" if config.get("paper_plate") else "vehicle"
        if configured_mode not in DETECTION_MODES:
            raise ValueError(f"Unsupported detection mode: {configured_mode}")
        self.detection_mode = configured_mode
        self.paper_roi_spec = config.get("paper_roi", DEFAULT_PAPER_ROI)
        self.paper_confirm_frames = max(1, int(config.get("paper_confirm_frames", 2) or 2))
        self.paper_confirm_window_s = max(
            0.1, float(config.get("paper_confirm_window_s", PAPER_CONFIRM_WINDOW_S))
        )
        self.preview = bool(config.get("preview", False))
        self._preview_unavailable = False
        self._preview_stop_logged = False
        self.preview_fps = max(
            1.0, float(config.get("preview_fps", DEFAULT_PREVIEW_FPS) or DEFAULT_PREVIEW_FPS)
        )
        try:
            width = int(config.get("capture_width", DEFAULT_CAPTURE_WIDTH) or DEFAULT_CAPTURE_WIDTH)
        except (TypeError, ValueError, OverflowError):
            width = DEFAULT_CAPTURE_WIDTH
        try:
            height = int(config.get("capture_height", DEFAULT_CAPTURE_HEIGHT) or DEFAULT_CAPTURE_HEIGHT)
        except (TypeError, ValueError, OverflowError):
            height = DEFAULT_CAPTURE_HEIGHT
        self.capture_width = max(320, min(3840, width))
        self.capture_height = max(240, min(2160, height))
        self._next_preview_at = 0.0
        self.preview_file = config.get("preview_file")
        if isinstance(self.preview_file, str) and self.preview_file.strip():
            self.preview_file = self.preview_file.strip()
        else:
            self.preview_file = ""
        if config.get("no_preview_file"):
            self.preview_file = ""
        self.status_file = config.get("status_file")
        if isinstance(self.status_file, str) and self.status_file.strip():
            self.status_file = self.status_file.strip()
        else:
            self.status_file = ""
        # A server manager signals shutdown by creating this file; the capture
        # loop checks it on every frame and exits cleanly with status "stopped".
        stop_file = config.get("stop_file")
        if stop_file is None or (isinstance(stop_file, str) and not stop_file.strip()):
            stop_file = DEFAULT_STOP_FILE
        self.stop_file = Path(str(stop_file).strip())

        # V6: capture/preview stay on the caller thread; OCR and event delivery
        # run on bounded daemon workers.  Only the newest frame is retained.
        self.ocr_interval = max(
            0.0, float(config.get("ocr_interval", DEFAULT_OCR_INTERVAL_S))
        )
        self.thread_join_timeout = max(
            0.01, float(config.get("thread_join_timeout", DEFAULT_THREAD_JOIN_TIMEOUT_S))
        )
        self.ocr_threads = max(1, int(config.get("ocr_threads", 1) or 1))
        self.no_ocr_warmup = bool(config.get("no_ocr_warmup", False))
        self._frame_lock = threading.Lock()
        self._frame_condition = threading.Condition(self._frame_lock)
        self._work_condition = threading.Condition(self._frame_lock)
        self._frames = collections.deque(maxlen=1)  # (seq, frame, captured_at)
        self._frame_seq = 0
        self._last_ocr_seq = 0
        self._stop_event = threading.Event()
        self._stop_requested = False
        self._preview_closed = False
        self._ocr_ready_event = threading.Event()
        self._ocr_done = threading.Event()
        self._ocr_busy = False
        self._draining = False
        self._ocr_thread = None
        self._delivery_thread = None
        self._pending_results = collections.deque(maxlen=OCR_CLAIM_QUEUE_SIZE)
        self._delivery_busy = False
        self._delivery_condition = threading.Condition()
        self._reader_lock = threading.RLock()
        self._ocr_state_lock = threading.RLock()
        self._status_lock = threading.RLock()
        self._ocr_runs = 0
        self._ocr_latency_ms = 0.0
        self._capture_times = collections.deque(maxlen=120)
        self._capture_start = None
        self._last_status_write = 0.0
        self._ocr_error = ""
        self._capture_error = ""
        self._interrupt_requested = False
        self.device_index = self._resolve_device_index()
        self.status_mode = self._resolve_status_mode()
        self._status = {
            "state": "stopped",
            "detail": "Worker stopped",
            "mode": self.status_mode,
            "deviceId": self.device_id,
            "lane": self.lane,
            "deviceIndex": self.device_index,
            "plate": None,
            "confidence": None,
            "bay": None,
            "zone": None,
            "decision": None,
            "reason": None,
            "captureFps": 0.0,
            "ocrLatencyMs": 0.0,
            "framesCaptured": 0,
            "ocrRuns": 0,
            "error": None,
            "updatedAt": int(time.time() * 1000),
            "pid": os.getpid(),
        }
        self._next_ocr_at = 0.0

        self.demo_plates = self._load_demo_plates()

        self._vehicle_model = None
        self._plate_model = None
        self._ocr_reader = None
        self._qr_detector = None
        self._vehicle_model_failed = False
        self._plate_model_failed = False
        self._ocr_reader_failed = False
        self._warned_about_plate_model = False

        try:
            paper_upscale = float(config.get("paper_upscale", DEFAULT_PAPER_UPSCALE))
            self.paper_upscale = paper_upscale if math.isfinite(paper_upscale) and paper_upscale > 0 else DEFAULT_PAPER_UPSCALE
        except (TypeError, ValueError):
            self.paper_upscale = DEFAULT_PAPER_UPSCALE
        passes = str(config.get("paper_ocr_passes", DEFAULT_PAPER_OCR_PASSES) or "").lower()
        self.paper_ocr_passes = passes if passes in ("both", "otsu", "adaptive") else DEFAULT_PAPER_OCR_PASSES

        self.running = False
        self.frame_count = 0
        self.last_plate_read: dict[str, float] = {}
        self._pending_plate_sends: dict[str, float] = {}
        self._pending_event_ids: dict[str, str] = {}
        # A transport retry must resend the original immutable observation,
        # including its event ID and timestamp, not a fresh frame reading.
        self._pending_observations: dict[str, dict] = {}
        self._stable_observations: dict[str, tuple[str, int]] = {}
        self._stable_event_keys: dict[str, str] = {}
        self._delivery_attempts: dict[str, int] = {}
        self._retry_after: dict[str, float] = {}
        # A delivered 4xx means the server rejected the worker configuration
        # (device type/lane, camera key, schema, etc.). Such a run is a failure
        # even though the HTTP request itself was delivered.
        self.configuration_error = ""
        # A one-shot synthetic run also has to distinguish a delivered domain
        # denial (successful delivery) from no usable decision arriving at all.
        # Live camera loops keep capturing frames and ignore this signal.
        self.delivery_error = ""
        self._paper_candidates: dict[str, tuple[int, float]] = {}
        self._paper_visible: set[str] = set()
        self._paper_absent_reads = 0
        self.bay_dwell: dict[str, tuple[bool, int]] = {}
        self.duplicate_ms = int(config.get("duplicate_suppression_ms", 8000))
        self.max_delivery_attempts = max(
            1, int(config.get("max_delivery_attempts", 3))
        )
        self.delivery_retry_delay_s = max(
            0.0, float(config.get("delivery_retry_delay_s", 0.0))
        )
        min_confidence = config.get("min_confidence")
        if min_confidence is None:
            min_confidence = config.get("confidence_threshold", 0.6)
        self.confidence_threshold = float(min_confidence)
        self.frame_stride = max(1, int(config.get("frame_stride", 5)))
        self.max_frames = max(0, int(config.get("max_frames", 0) or 0))

    def _resolve_device_index(self) -> int:
        """Best-effort numeric camera index for the status file."""
        value = self.config.get("device_index")
        if value is None:
            source = str(self.config.get("source") or "")
            if source.startswith("webcam:"):
                value = source.split(":", 1)[1]
            elif source.isdigit():
                value = source
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    def _resolve_status_mode(self) -> str:
        """Status 'mode' is the entrance/exit lane the camera serves."""
        role = str(self.config.get("camera_type") or "").strip().lower()
        if role in ("entrance", "exit"):
            return role
        lane = str(self.lane or "").strip().lower()
        return lane if lane in ("entrance", "exit") else "entrance"

    def _load_api_key(self) -> str:
        """Use the demo camera key when one was generated for this device."""
        bridge_key = os.environ.get("PARKPULSE_BRIDGE_CAMERA_KEY")
        if bridge_key:
            return bridge_key
        key_file = Path(self.config.get("camera_keys_file") or ROOT / "camera_keys.json")
        if not key_file.exists():
            return ""
        try:
            keys = json.loads(key_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return str(keys.get(self.device_id, "") or "")

    def _load_demo_plates(self) -> dict:
        """Load the demo plate registry for OCR hint text only.

        A generated ``demo_plates.json`` is preferred. If the seeder has not
        been run, fall back to the checked-in demo vehicle registry so the
        worker still has example plate formats to display. Registry membership
        never changes normalization, confidence, or authorization.
        """
        registry_path = Path(self.config.get("demo_plates_file") or ROOT / "demo_plates.json")
        if registry_path.exists():
            try:
                loaded = json.loads(registry_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("registered"), dict):
                    return loaded
            except (OSError, ValueError):
                pass
        try:
            from demo_data import VEHICLES
            return {
                "formats": ["LLLDDDD", "LLLDDDL"],
                "registered": {
                    vehicle["plate"]: {"sticker": vehicle["sticker"]}
                    for vehicle in VEHICLES
                },
            }
        except Exception:
            return {"formats": [], "registered": {}}

    @property
    def ocr_hint(self) -> str:
        """Format examples for OCR operators; never an authorization list."""
        formats = self.demo_plates.get("formats") or ["LLLDDDD", "LLLDDDL"]
        registered = self.demo_plates.get("registered") or {}
        examples = ", ".join(list(registered)[:3])
        hint = "OCR hint: " + ", ".join(str(item) for item in formats)
        if examples:
            hint += f"; examples: {examples}"
        return hint + " (hint only; not an authorization list)"

    @property
    def vehicle_model(self):
        if self._vehicle_model is None and not self._vehicle_model_failed and HAS_YOLO:
            model_path = self.config.get("vehicle_model") or "yolov8n.pt"
            try:
                self._vehicle_model = YOLO(model_path)
            except Exception as error:
                self._vehicle_model_failed = True
                print(
                    f"[VISION] Vehicle model could not be loaded ({error}); "
                    "no vehicle detections will be reported",
                    file=sys.stderr,
                )
        return self._vehicle_model

    @property
    def plate_model(self):
        if self._plate_model is None and not self._plate_model_failed and HAS_YOLO:
            model_path = self.config.get("plate_model") or ""
            if model_path and Path(model_path).exists():
                try:
                    self._plate_model = YOLO(model_path)
                except Exception as error:
                    self._plate_model_failed = True
                    print(
                        f"[VISION] Plate model could not be loaded ({error}); "
                        "using vehicle-crop OCR",
                        file=sys.stderr,
                    )
            elif model_path and not self._warned_about_plate_model:
                print(f"[VISION] Plate model not found: {model_path} — using vehicle-crop OCR")
                self._warned_about_plate_model = True
        return self._plate_model

    def _configure_ocr_threads(self):
        """Keep BLAS/OpenCV from oversubscribing the CPU alongside OCR."""
        count = max(1, int(self.ocr_threads))
        if cv2 is not None and hasattr(cv2, "setNumThreads"):
            try:
                cv2.setNumThreads(count)
            except Exception:
                pass
        if torch is not None and hasattr(torch, "set_num_threads"):
            try:
                torch.set_num_threads(count)
            except Exception:
                pass

    def _get_ocr_reader(self):
        """Initialize EasyOCR at most once per pipeline/worker lifecycle."""
        with self._reader_lock:
            if self._ocr_reader is None and not self._ocr_reader_failed and HAS_OCR:
                try:
                    global easyocr, torch
                    if _DEFER_PAPER_MODELS and easyocr is None:
                        easyocr = importlib.import_module("easyocr")
                        torch = sys.modules.get("torch")
                    self._configure_ocr_threads()
                    self._ocr_reader = easyocr.Reader(["en"], gpu=False)
                except Exception as error:
                    # A failed load is terminal for this worker: never retry per
                    # frame, which would repeat the expensive model download/load.
                    self._ocr_reader_failed = True
                    self._ocr_error = self._safe_reason(str(error)) or type(error).__name__
                    print(
                        f"[VISION] EasyOCR could not be loaded ({error}); plate reading disabled",
                        file=sys.stderr,
                    )
            return self._ocr_reader

    @property
    def ocr_reader(self):
        return self._get_ocr_reader()

    @property
    def qr_detector(self):
        if self._qr_detector is None and HAS_VISION:
            self._qr_detector = cv2.QRCodeDetector()
        return self._qr_detector

    def analyze_plate_text(self, raw_text: str) -> dict:
        """Normalize OCR text and describe recognition confidence.

        The recognized character sequence is preserved exactly. Ambiguous
        O/0 and I/1 readings are exposed only as ``alternatives`` plus an
        ``uncertain`` flag; they are never substituted into ``plate``. The
        demo registry is deliberately not consulted here.
        """
        info: dict = {"plate": "", "quality": 0.0, "alternatives": [], "uncertain": False}
        raw = str(raw_text or "").strip()
        if not raw:
            return info
        cleaned = re.sub(PLATE_SEPARATORS, "", raw).upper()
        if not re.fullmatch(r"[A-Z0-9]{7}", cleaned):
            return info

        if re.fullmatch(r"[A-Z]{3}[0-9]{4}", cleaned):
            quality = 1.0
        elif re.fullmatch(r"[A-Z]{3}[0-9]{3}[A-Z]", cleaned):
            quality = 0.95
        else:
            # Conservative generic LLLDDDL-like sequence: still plate-shaped,
            # but not a supported demo format. Reject words and digit-only text.
            if sum(char.isdigit() for char in cleaned) < 1:
                return info
            if sum(char.isalpha() for char in cleaned) < 3:
                return info
            quality = 0.8

        alternatives = set()
        for index, char in enumerate(cleaned):
            alternative = {"O": "0", "0": "O", "I": "1", "1": "I"}.get(char)
            if alternative:
                alternatives.add(cleaned[:index] + alternative + cleaned[index + 1:])
        info.update({
            "plate": cleaned,
            "quality": quality,
            "alternatives": sorted(alternatives),
            "uncertain": bool(alternatives),
        })
        return info

    def normalize_plate(self, raw_text: str) -> tuple[str, float]:
        """Return ``(recognized_plate, format_quality)``.

        Quality reflects OCR/format confidence only — never registry membership.
        """
        info = self.analyze_plate_text(raw_text)
        return info["plate"], info["quality"]

    @staticmethod
    def _frame_to_gray(frame):
        """Validate a camera/still frame and return a 2-D grayscale view."""
        if not HAS_VISION or np is None or frame is None:
            return None
        if not isinstance(frame, np.ndarray) or frame.size == 0:
            return None
        if frame.ndim == 2:
            gray = frame
        elif frame.ndim == 3 and frame.shape[2] in (1, 3, 4):
            if frame.shape[2] == 1:
                gray = frame[:, :, 0]
            elif frame.shape[2] == 3:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            else:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
        else:
            return None
        if gray.ndim != 2 or gray.shape[0] < MIN_PAPER_FRAME_DIM:
            return None
        if gray.shape[1] < MIN_PAPER_FRAME_DIM:
            return None
        return gray

    def _default_paper_roi(self, width: int, height: int) -> tuple[int, int, int, int]:
        return (
            int(round(width * 0.08)),
            int(round(height * 0.12)),
            int(round(width * 0.92)),
            int(round(height * 0.88)),
        )

    def _resolve_paper_roi(self, gray) -> tuple[int, int, int, int]:
        """Resolve a pixel or normalized ROI spec to clamped pixel bounds."""
        height, width = gray.shape[:2]
        full = self._default_paper_roi(width, height)
        spec = self.paper_roi_spec
        if spec is None:
            return full
        if isinstance(spec, str):
            if not spec.strip() or spec.strip().lower() == "full":
                return full
            parts = [part for part in re.split(r"[\s,]+", spec.strip()) if part]
        else:
            try:
                parts = list(spec)
            except TypeError:
                parts = []
        if len(parts) != 4:
            if parts:
                print(f"[VISION] Invalid paper ROI {spec!r}; using default ROI", file=sys.stderr)
            return full
        try:
            values = [float(part) for part in parts]
        except (TypeError, ValueError):
            print(f"[VISION] Invalid paper ROI {spec!r}; using default ROI", file=sys.stderr)
            return full
        if any(not math.isfinite(value) for value in values):
            return full

        if all(0.0 <= value <= 1.0 for value in values):
            x1, y1 = values[0] * width, values[1] * height
            x2, y2 = values[2] * width, values[3] * height
        else:
            x1, y1, x2, y2 = values
        x1 = max(0, min(width, int(round(x1))))
        x2 = max(0, min(width, int(round(x2))))
        y1 = max(0, min(height, int(round(y1))))
        y2 = max(0, min(height, int(round(y2))))
        if x2 <= x1 or y2 <= y1:
            return full
        return x1, y1, x2, y2

    def _prepare_plate_image(self, crop, passes=None):
        """Contrast-enhance, resize sensibly and threshold a plate crop.

        V7 defaults to a single efficient Otsu pass and a moderate upscale. The
        adaptive pass is opt-in and only used when explicitly requested.
        """
        gray = crop if crop.ndim == 2 else cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        try:
            enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        except cv2.error:
            enhanced = gray
        enhanced = cv2.convertScaleAbs(enhanced, alpha=1.3, beta=5)
        scale = self.paper_upscale
        height, width = enhanced.shape[:2]
        target_h = max(48, int(round(height * scale)))
        target_w = max(160, int(round(width * scale)))
        # Bounded resize keeps OCR input practical on CPU; never upscale to
        # enormous frames from large crops.
        max_h = 240
        max_w = 960
        shrink = min(1.0, max_h / float(target_h), max_w / float(target_w))
        target_h = max(48, int(round(target_h * shrink)))
        target_w = max(160, int(round(target_w * shrink)))
        upscaled = cv2.resize(
            enhanced, (target_w, target_h), interpolation=cv2.INTER_CUBIC
        )
        _, otsu = cv2.threshold(upscaled, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        adaptive = otsu
        passes = passes or self.paper_ocr_passes
        if passes in ("both", "adaptive"):
            try:
                adaptive = cv2.adaptiveThreshold(
                    upscaled, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                    cv2.THRESH_BINARY, 31, 7,
                )
            except cv2.error:
                adaptive = otsu
        if passes == "adaptive":
            return (adaptive,)
        if passes == "otsu":
            return (otsu,)
        return otsu, adaptive

    def _ocr_readings(self, image) -> list[tuple[str, float]]:
        reader = self.ocr_reader
        if reader is None:
            return []
        try:
            readings = reader.readtext(image, detail=1) or []
        except Exception as error:
            print(f"[VISION] OCR read failed: {error}", file=sys.stderr)
            return []
        return self._parse_ocr_readings(readings)

    @staticmethod
    def _parse_ocr_readings(readings) -> list[tuple[str, float]]:
        parsed = []
        for item in readings:
            if isinstance(item, dict):
                text, score = item.get("text", ""), item.get("conf", 0.0)
            elif isinstance(item, (tuple, list)) and len(item) >= 3:
                text, score = item[1], item[2]
            else:
                continue
            try:
                parsed.append((str(text or ""), float(score)))
            except (TypeError, ValueError):
                continue
        return parsed

    def _select_plate_reading(self, readings: list[tuple[str, float]]) -> Optional[DetectionResult]:
        """Choose the highest-confidence valid plate from OCR text regions."""
        best: Optional[tuple[float, dict]] = None
        for text, score in readings:
            info = self.analyze_plate_text(text)
            if not info["plate"]:
                continue
            confidence = round(float(score) * float(info["quality"]), 3)
            if confidence < self.confidence_threshold:
                continue
            if best is None or confidence > best[0]:
                best = (confidence, info)
        if best is None:
            return None
        confidence, info = best
        return DetectionResult(
            plate=info["plate"],
            confidence=confidence,
            frame_time=time.time(),
            alternatives=tuple(info["alternatives"]),
            uncertain=bool(info["uncertain"]),
        )

    def read_plate(self, frame, bbox) -> Optional[DetectionResult]:
        """Crop a plate region and read it with OCR."""
        if not HAS_VISION or not HAS_OCR:
            return None
        gray = self._frame_to_gray(frame)
        if gray is None:
            return None
        height, width = gray.shape[:2]
        try:
            x1, y1, x2, y2 = [int(value) for value in bbox]
        except (TypeError, ValueError):
            return None
        x1, x2 = max(0, min(width, x1)), max(0, min(width, x2))
        y1, y2 = max(0, min(height, y1)), max(0, min(height, y2))
        if x2 <= x1 or y2 <= y1:
            return None
        crop = gray[y1:y2, x1:x2]
        if crop.size == 0:
            return None

        readings: list[tuple[str, float]] = []
        for image in self._prepare_plate_image(crop):
            readings.extend(self._ocr_readings(image))
        result = self._select_plate_reading(readings)
        if result is not None:
            result.bbox = (x1, y1, x2, y2)
        return result

    def _confirm_paper_plate(self, plate: str) -> bool:
        """Require the same plate in several frames within a rolling window."""
        with self._ocr_state_lock:
            now = time.time()
            for candidate, (_count, first_seen) in list(self._paper_candidates.items()):
                if now - first_seen > self.paper_confirm_window_s:
                    self._paper_candidates.pop(candidate, None)
            if self._paper_candidates and plate not in self._paper_candidates:
                self._paper_candidates.clear()
            count, first_seen = self._paper_candidates.get(plate, (0, now))
            count += 1
            self._paper_candidates[plate] = (count, first_seen)
            if count < self.paper_confirm_frames:
                return False
            self._paper_candidates.pop(plate, None)
            return True

    def _fast_paper_read(self, crop) -> Optional[DetectionResult]:
        """Recognition-only path for a clearly isolated single-line plate.

        Skip EasyOCR's detector only for a bright, rectangular candidate with
        adequate contrast. Uncertain or unsupported reads fall back to the
        original detector + OCR. Never infer text from registered plates.
        """
        reader = self.ocr_reader
        recognize = getattr(reader, "recognize", None)
        if not callable(recognize) or self.paper_ocr_passes != "otsu":
            return None
        try:
            h, w = crop.shape
            lo, hi = np.percentile(crop[::2, ::2], [10, 90])
            if hi < 150 or hi - lo < 70:
                return None
            bright = crop >= max(135, (float(lo) + float(hi)) / 2)
            ys = np.flatnonzero(bright.sum(axis=1) >= w * .13)
            xs = np.flatnonzero(bright.sum(axis=0) >= h * .13)
            if not len(xs) or not len(ys):
                return None
            x1, x2, y1, y2 = int(xs[0]), int(xs[-1])+1, int(ys[0]), int(ys[-1])+1
            bw, bh = x2-x1, y2-y1
            if not (bw >= max(120, w*.25) and bh >= max(36, h*.20)
                    and 1.8 <= bw/bh <= 6.5 and bw < w*.96 and bh < h*.98):
                return None
            if bright[y1:y2, x1:x2].mean() < .55:
                return None
            inset = max(1, round(bh*.025))
            inner = crop[y1+inset:y2-inset, x1+inset:x2-inset]
            if inner.size == 0:
                return None
            # Bound OCR work without upscaling already readable characters.
            ih, iw = inner.shape
            scale = min(1.0, 560/iw, 160/ih)
            if scale < 1 and ih*scale >= 48:
                inner = cv2.resize(inner, (round(iw*scale), round(ih*scale)),
                                   interpolation=cv2.INTER_AREA)
            margin = max(6, round(inner.shape[0]*.10))
            image = np.pad(inner, margin, constant_values=255)
            ph, pw = image.shape
            readings = recognize(image, horizontal_list=[[0,pw,0,ph]],
                                 free_list=[], detail=1, reformat=False)
            result = self._select_plate_reading(self._parse_ocr_readings(readings or []))
            if (result is not None and re.fullmatch(r"[A-Z]{3}[0-9]{4}", result.plate)
                    and result.confidence >= max(.85, self.confidence_threshold)):
                return result
        except Exception:
            # The original OCR path remains authoritative on unsupported images,
            # recognition API failures, weak confidence or unusual plate formats.
            pass
        return None

    def process_paper_frame(self, frame, captured_at=None) -> list[DetectionResult]:
        """Read a paper plate directly from a frame, without vehicle detection.

        Pure analyzer: the caller owns capture, preview and event delivery times.
        ``captured_at`` is the frame's capture time and becomes the observation
        time instead of the (possibly much later) OCR completion time.
        """
        gray = self._frame_to_gray(frame)
        if gray is None:
            return []
        x1, y1, x2, y2 = self._resolve_paper_roi(gray)
        crop = gray[y1:y2, x1:x2]
        if crop.size == 0:
            return []

        result = self._fast_paper_read(crop)
        if result is None:
            readings: list[tuple[str, float]] = []
            for image in self._prepare_plate_image(crop):
                readings.extend(self._ocr_readings(image))
            result = self._select_plate_reading(readings)
        # A second independent image preprocessing pass is useful only for
        # a plate-shaped but nonstandard read. Never substitute characters
        # or look up a similar registered plate. Repeated frame confirmation
        # remains mandatory for the resulting exact OCR text.
        if (self.paper_ocr_passes == "otsu" and result is not None
                and not re.fullmatch(r"[A-Z]{3}[0-9]{4}", result.plate)):
            alternate = self._select_plate_reading([
                reading for image in self._prepare_plate_image(crop, "adaptive")
                for reading in self._ocr_readings(image)
            ])
            if (alternate is not None and re.fullmatch(r"[A-Z]{3}[0-9]{4}", alternate.plate)
                    and alternate.confidence >= result.confidence):
                result = alternate
        with self._ocr_state_lock:
            if result is None:
                # A single missed/low-confidence read is not a departure.
                self._paper_absent_reads += 1
                self._paper_candidates.clear()
                if self._paper_absent_reads >= 3:
                    self._paper_visible.clear()
                return []
            self._paper_absent_reads = 0
            if result.plate in self._paper_visible:
                return []
        result.bbox = (x1, y1, x2, y2)
        if captured_at is not None:
            result.frame_time = captured_at
        if not self._confirm_paper_plate(result.plate):
            return []
        if self._should_send_plate(result.plate, result.confidence):
            return [result]
        return []

    def read_qr(self, frame, region=None) -> Optional[str]:
        """Read an optional sticker QR code from the frame."""
        if not HAS_VISION or not self.qr_detector:
            return None
        if region:
            x1, y1, x2, y2 = [int(c) for c in region]
            frame = frame[max(0, y1):max(0, y2), max(0, x1):max(0, x2)]
        data, _points, _straight = self.qr_detector.detectAndDecode(frame)
        return str(data) if data else None

    def count_vehicles_in_region(self, detections, region_polygon) -> int:
        """Count vehicle detections whose centers fall inside a polygon."""
        if not HAS_VISION or not np:
            return 0
        polygon = np.array(region_polygon, dtype=np.int32)
        count = 0
        for bbox in detections:
            cx = (bbox[0] + bbox[2]) / 2
            cy = (bbox[1] + bbox[3]) / 2
            if cv2.pointPolygonTest(polygon, (cx, cy), False) >= 0:
                count += 1
        return count

    @staticmethod
    def _send_succeeded(response) -> bool:
        """Return whether an event reached the server, not whether it was approved.

        A JSON decision such as ``{"ok": false, "reason": "LANE_BUSY"}`` is a
        delivered event. Treating a domain denial as a transport failure caused
        the worker to retry the same observation and churn event IDs.
        """
        return response is not None

    @staticmethod
    def _delivered_decision(response) -> Optional[dict]:
        """Return a structured server decision, or ``None`` for a malformed body."""
        if not isinstance(response, dict):
            return None
        decision_keys = ("ok", "reason", "authorizationId", "authorization")
        if not any(key in response for key in decision_keys):
            return None
        return response

    @classmethod
    def _decision_summary(cls, response) -> str:
        """Describe a delivered decision without ever echoing credentials."""
        decision = cls._delivered_decision(response)
        if decision is None:
            return "DELIVERY FAILED (malformed server response)"
        reason = str(decision.get("reason") or "").strip()
        suffix = f": {reason}" if reason else ""
        if decision.get("ok") is False:
            return f"DENIED{suffix} (event delivered)"
        if decision.get("ok") is True:
            return f"APPROVED{suffix}"
        return reason or "DELIVERED (no decision details)"

    @staticmethod
    def _delivery_response_from_error(error, detail: bytes) -> Optional[dict]:
        """Extract a structured server decision from a controlled HTTP error.

        Only a 409 carrying an authorization decision is a delivered event.
        Authentication, validation and server errors remain transport failures
        so they can be retried with the same event ID.
        """
        if getattr(error, "code", None) != 409:
            return None
        try:
            body = json.loads(detail.decode("utf-8", "replace"))
        except (TypeError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        decision_keys = ("ok", "reason", "authorizationId", "authorization")
        if any(key in body for key in decision_keys):
            return body
        return None

    def _event_source_for(self, source: Optional[str] = None) -> str:
        """Classify the configured/active source for the hardened event API.

        A replay of a clip stays ``video`` (or ``still``). A live webcam stays
        ``webcam``; sourceMode/simulated are always set by ``send_event`` from
        the configured mode, so a webcam is never silently relabelled replay or
        synthetic.
        """
        configured = self.config.get("source_label") or self.config.get("source") or ""
        candidate = ""
        if isinstance(configured, str):
            lowered = configured.strip().lower()
            if lowered in ALLOWED_EVENT_SOURCES:
                candidate = lowered

        if not candidate:
            actual = str(source or getattr(self, "source", "") or "").strip()
            lowered = actual.lower()
            if actual == "synthetic" or self.source_mode == "synthetic":
                candidate = "synthetic"
            elif self.source_mode in ("manual", "test"):
                candidate = self.source_mode
            elif lowered.startswith("webcam:") or actual.isdigit():
                candidate = "webcam"
            elif lowered.startswith(("clip:", "file:", "video:")):
                candidate = "video"
            else:
                suffix = Path(actual).suffix.lower() if actual else ""
                if suffix in VIDEO_SUFFIXES:
                    candidate = "video"
                elif suffix in STILL_SUFFIXES:
                    candidate = "still"
                elif actual:
                    candidate = "webcam"
                else:
                    candidate = "webcam" if self.source_mode == "live" else "video"

        if self.source_mode == "replay" and candidate == "webcam":
            candidate = "video"
        return candidate if candidate in ALLOWED_EVENT_SOURCES else "webcam"

    @staticmethod
    def _observed_at_ms(value=None) -> int:
        """Normalize an observation time to integer epoch milliseconds."""
        if value is None or isinstance(value, bool):
            return int(time.time() * 1000)
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return int(time.time() * 1000)
        if not math.isfinite(number):
            return int(time.time() * 1000)
        if number < 1e11:  # seconds-style observation time
            number *= 1000
        return int(number)

    @staticmethod
    def _new_event_id() -> str:
        return uuid.uuid4().hex

    def _stable_identity(self, key: str) -> tuple[str, int]:
        """Return a stable ``(eventId, observedAt)`` for a logical observation.

        Transport retries must resend the same identity. The entry is cleared
        only after delivery, so the next bay/queue/heartbeat observation gets a
        fresh identity just like a newly recognized plate.
        """
        identity = self._stable_observations.get(key)
        if identity is None:
            identity = (self._new_event_id(), self._observed_at_ms())
            self._stable_observations[key] = identity
            self._stable_event_keys[identity[0]] = key
        return identity

    @staticmethod
    def _server_reason(detail) -> str:
        """Extract a readable server reason from an HTTP error body."""
        if isinstance(detail, bytes):
            text = detail.decode("utf-8", "replace").strip()
        else:
            text = str(detail or "").strip()
        if not text:
            return ""
        try:
            body = json.loads(text)
        except (TypeError, ValueError):
            return text
        if isinstance(body, dict):
            for key in ("error", "message", "reason", "detail"):
                value = body.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return text

    def _safe_reason(self, text: str) -> str:
        """Never echo a camera key, even if a server error body contains it."""
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, "<redacted>")
        return text

    def send_event(self, event: dict):
        """Send an observation event with an explicit source-mode label."""
        import urllib.request
        import urllib.error

        payload = dict(event)
        event_id = str(payload.get("eventId") or "").strip()
        if not event_id:
            event_id = self._new_event_id()
        # Source provenance is owned by the worker configuration/active source,
        # never by the event body. Otherwise a caller could send a valid but
        # inconsistent source label that contradicts sourceMode.
        source = self._event_source_for(payload.get("source"))
        payload.update({
            "eventId": event_id,
            "deviceId": self.device_id,
            "source": source,
            "sourceMode": self.source_mode,
            "observedAt": self._observed_at_ms(payload.get("observedAt")),
            "simulated": self.source_mode in SIMULATED_MODES,
        })
        if event_id in self._pending_observations:
            # A bounded transport retry is the same observation. Reuse the
            # frozen payload so a later frame cannot change its identity/time.
            payload = dict(self._pending_observations[event_id])
        else:
            self._pending_observations[event_id] = dict(payload)
        request = urllib.request.Request(
            f"{self.server_url}/api/vision/event",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Camera-Key": self.api_key,
            },
            method="POST",
        )
        response = None
        failure_reason = ""
        try:
            with urllib.request.urlopen(request, timeout=5) as http_response:
                response = json.loads(http_response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read()
            decision = self._delivery_response_from_error(error, detail)
            if decision is not None:
                response = decision
            else:
                reason = self._safe_reason(self._server_reason(detail)) or str(error)
                print(f"[VISION] Event rejected ({error.code}): {reason}")
                code = getattr(error, "code", None)
                if isinstance(code, int) and 400 <= code < 500:
                    # A structured 409 decision was handled above; every other
                    # 4xx is a configuration/validation failure for this run.
                    self.configuration_error = f"HTTP {code}: {reason}"
                else:
                    failure_reason = f"HTTP {code}: {reason}"
        except Exception as error:
            failure_reason = self._safe_reason(str(error)) or type(error).__name__
            print(f"[VISION] Event send failed: {failure_reason}")
        if response is not None:
            # Any parsed server decision means the observation was delivered;
            # only transport failures keep the frozen payload for retry.
            if self._delivered_decision(response) is None:
                self.delivery_error = (
                    "malformed server response (expected a JSON decision object)"
                )
            else:
                self.delivery_error = ""
            if self._delivered_decision(response) is not None:
                self._pending_observations.pop(event_id, None)
                key = self._stable_event_keys.pop(event_id, None)
                if key:
                    self._stable_observations.pop(key, None)
        elif not self.configuration_error:
            self.delivery_error = failure_reason or "no server decision received"
        return response

    def send_heartbeat(self):
        event_id, observed_at = self._stable_identity("heartbeat")
        self.send_event({
            "type": "HEARTBEAT",
            "eventId": event_id,
            "observedAt": observed_at,
        })

    def _should_send_plate(self, plate: str, confidence: float) -> bool:
        """Check confidence/cooldown without committing the cooldown timestamp.

        The timestamp is committed by :meth:`record_send_result` only after the
        event reached the server. Transport failures retry immediately (unless
        a retry delay is configured) and keep the same event ID.
        """
        with self._ocr_state_lock:
            now = time.time()
            if not plate or confidence < self.confidence_threshold:
                return False
            if now < self._retry_after.get(plate, 0.0):
                return False
            if self._delivery_attempts.get(plate, 0) >= self.max_delivery_attempts:
                return False
            last = self.last_plate_read.get(plate, 0.0)
            if now - last < self.duplicate_ms / 1000:
                return False
            self._pending_plate_sends[plate] = confidence
            if plate not in self._pending_event_ids:
                self._pending_event_ids[plate] = self._new_event_id()
            return True

    def record_send_result(self, plate: str, success: bool = True) -> bool:
        """Acknowledge a delivery; commit cooldown for any server decision.

        ``success`` means the event was delivered, not that it was approved.
        A transport failure keeps the event ID for a bounded number of retries;
        after the limit the observation is dropped and a later observation gets
        a fresh event ID.
        """
        with self._ocr_state_lock:
            if plate not in self._pending_plate_sends:
                return False
            self._pending_plate_sends.pop(plate, None)
            event_id = self._pending_event_ids.get(plate)
            now = time.time()
            if success:
                self.last_plate_read[plate] = now
                self._paper_visible.add(plate)
                if event_id:
                    self._pending_observations.pop(event_id, None)
                self._pending_event_ids.pop(plate, None)
                self._delivery_attempts.pop(plate, None)
                self._retry_after.pop(plate, None)
                return True

            attempts = self._delivery_attempts.get(plate, 0) + 1
            if attempts >= self.max_delivery_attempts:
                if event_id:
                    self._pending_observations.pop(event_id, None)
                self._pending_event_ids.pop(plate, None)
                self._delivery_attempts.pop(plate, None)
                self._retry_after[plate] = now + max(
                    self.duplicate_ms / 1000, self.delivery_retry_delay_s
                )
                print(f"[VISION] Dropping plate {plate} after {attempts} failed "
                      f"delivery attempt(s)")
                return False
            self._delivery_attempts[plate] = attempts
            self._retry_after[plate] = now + self.delivery_retry_delay_s
            return False

    def vehicle_bboxes(self, frame, min_confidence: float = 0.4) -> list[tuple]:
        """Detect cars/trucks/buses with YOLOv8."""
        model = self.vehicle_model
        if model is None:
            return []
        boxes = []
        for result in model(frame, verbose=False):
            for box in result.boxes:
                cls = int(box.cls[0])
                confidence = float(box.conf[0])
                if cls in VEHICLE_CLASSES and confidence >= min_confidence:
                    boxes.append(tuple(float(v) for v in box.xyxy[0].tolist()))
        return boxes

    def _process_vehicle_frame(self, frame, captured_at=None) -> list[DetectionResult]:
        """YOLO vehicle detection followed by optional plate-model/OCR reads."""
        results = []
        for bbox in self.vehicle_bboxes(frame):
            plate_result = None
            plate_model = self.plate_model
            if plate_model:
                vx1, vy1, vx2, vy2 = [int(c) for c in bbox]
                crop = frame[max(0, vy1):max(0, vy2), max(0, vx1):max(0, vx2)]
                if crop.size:
                    for result in plate_model(crop, verbose=False):
                        for box in result.boxes:
                            if float(box.conf[0]) <= 0.3:
                                continue
                            px1, py1, px2, py2 = box.xyxy[0].tolist()
                            plate_bbox = (px1 + vx1, py1 + vy1, px2 + vx1, py2 + vy1)
                            plate_result = self.read_plate(frame, plate_bbox)
                            break
            if plate_result is None:
                plate_result = self.read_plate(frame, bbox)

            sticker = self.read_qr(frame, bbox) or ""
            result = DetectionResult(
                plate=plate_result.plate if plate_result else "",
                sticker_id=sticker,
                confidence=plate_result.confidence if plate_result else 0.0,
                bbox=tuple(bbox),
                frame_time=captured_at if captured_at is not None else time.time(),
                alternatives=plate_result.alternatives if plate_result else (),
                uncertain=plate_result.uncertain if plate_result else False,
            )
            if result.plate and self._should_send_plate(result.plate, result.confidence):
                results.append(result)
        return results

    def process_frame_entrance(self, frame, captured_at=None) -> list[DetectionResult]:
        """Read entrance/exit frames using the configured detection mode."""
        if self.detection_mode == "paper":
            return self.process_paper_frame(frame, captured_at=captured_at)
        return self._process_vehicle_frame(frame, captured_at=captured_at)

    def process_frame_bay(self, frame, bay_polygons: dict) -> list[BayObservation]:
        """Check vehicle presence per bay polygon with dwell confirmation."""
        if not HAS_VISION or not np:
            return []
        boxes = self.vehicle_bboxes(frame, min_confidence=0.35)
        observations = []
        dwell_threshold = max(1, int(self.config.get("dwell_frames", 15)))
        for bay_id, polygon_points in bay_polygons.items():
            polygon = np.array(polygon_points, dtype=np.int32)
            occupied = self.count_vehicles_in_region(boxes, polygon) > 0
            previous = self.bay_dwell.get(bay_id, (occupied, 0))
            count = previous[1] + 1 if previous[0] == occupied else 1
            self.bay_dwell[bay_id] = (occupied, count)
            if count >= dwell_threshold:
                observations.append(BayObservation(
                    bay_id=bay_id,
                    status="occupied" if occupied else "free",
                    confidence=0.85,
                    dwell_frames=count,
                ))
                self.bay_dwell[bay_id] = (occupied, 0)
        return observations

    def _open_source(self, source: str):
        """Open a webcam index, video file, or plain file path."""
        if not HAS_VISION:
            return None
        if source.startswith("webcam:"):
            try:
                capture = self._open_webcam(int(source.split(":", 1)[1]))
            except ValueError:
                return None
        elif source.startswith("clip:"):
            capture = cv2.VideoCapture(source.split(":", 1)[1])
        elif os.path.isfile(source):
            capture = cv2.VideoCapture(source)
        else:
            try:
                capture = self._open_webcam(int(source))
            except ValueError:
                return None
        self._configure_capture(capture)
        return capture

    def _open_webcam(self, index: int):
        """Prefer DirectShow on Windows; retain default backend as fallback."""
        if sys.platform == "win32" and hasattr(cv2, "CAP_DSHOW"):
            capture = None
            try:
                capture = cv2.VideoCapture(index, cv2.CAP_DSHOW)
                if capture.isOpened():
                    return capture
            except Exception as error:
                print(f"[VISION] DirectShow unavailable: {error}", file=sys.stderr)
            self._release_capture(capture)
        return cv2.VideoCapture(index)

    def _configure_capture(self, capture) -> None:
        """Bound capture resolution for CPU OCR without changing OCR semantics."""
        if capture is None or not HAS_VISION:
            return
        for prop, value in (
            (getattr(cv2, "CAP_PROP_FRAME_WIDTH", None), self.capture_width),
            (getattr(cv2, "CAP_PROP_FRAME_HEIGHT", None), self.capture_height),
        ):
            if prop is None:
                continue
            try:
                capture.set(prop, value)
            except Exception:
                pass

    @staticmethod
    def _release_capture(capture):
        if capture is None:
            return
        try:
            capture.release()
        except Exception as error:
            print(f"[VISION] Capture release failed: {error}", file=sys.stderr)

    def _open_validated_capture(self, source: str):
        """Open a source and release it immediately when it cannot be read."""
        capture = self._open_source(source)
        if capture is None:
            print(f"[VISION] Cannot open video source: {source}", file=sys.stderr)
            return None
        try:
            opened = bool(capture.isOpened())
        except Exception as error:
            opened = False
            print(f"[VISION] Capture check failed: {error}", file=sys.stderr)
        if not opened:
            self._release_capture(capture)
            print(f"[VISION] Cannot open video source: {source}", file=sys.stderr)
            return None
        return capture

    def _handle_sigint(self, *_args):
        self.stop()

    @contextmanager
    def _sigint_stop(self):
        """Turn SIGINT into a clean running=False stop when supported."""
        previous_handler = None
        installed = False
        try:
            previous_handler = signal.signal(signal.SIGINT, self._handle_sigint)
            installed = True
        except (ValueError, OSError, AttributeError):
            installed = False
        try:
            yield
        finally:
            if installed:
                try:
                    signal.signal(signal.SIGINT, previous_handler)
                except (ValueError, OSError, AttributeError):
                    pass

    PREVIEW_WINDOW = "ParkPulse paper plate"

    def _preview_close_requested(self, key=0) -> bool:
        """Return whether waitKey or a closed window asked the worker to stop."""
        if key in (ord("q"), ord("Q")):
            if not self._preview_stop_logged:
                self._preview_stop_logged = True
                print("[VISION] Preview closed by user; stopping camera")
            return True
        getter = getattr(cv2, "getWindowProperty", None)
        visible = getattr(cv2, "WND_PROP_VISIBLE", None)
        if getter is not None and visible is not None:
            try:
                if getter(self.PREVIEW_WINDOW, visible) < 1:
                    if not self._preview_stop_logged:
                        self._preview_stop_logged = True
                        print("[VISION] Preview window closed; stopping camera")
                    return True
            except Exception:
                pass
        return False

    def _show_preview(self, frame):
        """Optional GUI preview that safely no-ops on headless systems.

        Called only by the capture thread so OpenCV GUI events (imshow/waitKey)
        keep pumping while OCR and HTTP run on worker threads.
        """
        if not self.preview or self._preview_unavailable or not HAS_VISION or frame is None:
            return
        try:
            cv2.imshow(self.PREVIEW_WINDOW, frame)
            key = cv2.waitKey(1)
            if self._preview_close_requested(key):
                self.stop()
        except Exception as error:
            self._preview_unavailable = True
            print(f"[VISION] Preview unavailable ({error}); continuing headless", file=sys.stderr)

    def _pump_preview(self, frame):
        """Main-thread preview/file pump; never blocks on OCR or HTTP."""
        if frame is None:
            return
        self._write_preview_file(frame)
        if not self.preview or self._preview_unavailable or not HAS_VISION:
            return
        now = time.monotonic()
        if now >= self._next_preview_at:
            self._next_preview_at = now + 1.0 / self.preview_fps
            self._show_preview(frame)
        else:
            # waitKey alone still pumps Windows GUI events between imshow ticks.
            try:
                key = cv2.waitKey(1)
                if self._preview_close_requested(key):
                    self.stop()
            except Exception as error:
                self._preview_unavailable = True
                print(
                    f"[VISION] Preview unavailable ({error}); continuing headless",
                    file=sys.stderr,
                )

    def _close_preview(self):
        """Destroy the OpenCV preview at most once per worker lifecycle."""
        if getattr(self, "_preview_closed", False):
            return
        self._preview_closed = True
        if not self.preview or self._preview_unavailable or not HAS_VISION:
            return
        try:
            cv2.destroyAllWindows()
        except Exception:
            pass

    @staticmethod
    def _atomic_write(path: Path, data: bytes):
        """Write bytes via a same-directory temp file then os.replace()."""
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _write_preview_file(self, frame):
        """Publish the newest live paper frame as JPEG for the local MJPEG stream.

        This path is independent of the OpenCV preview window and never writes
        camera keys. It is called from the capture thread only.
        """
        if not self.preview_file or frame is None or not HAS_VISION or cv2 is None:
            return
        try:
            encoder = getattr(cv2, "imencode", None)
            if encoder is None:
                return
            ok, buffer = encoder(".jpg", frame)
            if not ok:
                return
            self._atomic_write(Path(self.preview_file), bytes(buffer))
        except Exception as error:
            # A failed preview file must never stop capture or OCR.
            if not getattr(self, "_preview_file_error_logged", False):
                self._preview_file_error_logged = True
                print(
                    f"[VISION] Preview file unavailable: {self._safe_reason(str(error))}",
                    file=sys.stderr,
                )

    def _measure_capture_fps(self) -> float:
        times = self._capture_times
        if len(times) < 2:
            return 0.0
        span = times[-1] - times[0]
        if span > 0:
            return (len(times) - 1) / span
        # Coarse monotonic clocks can return the same tick for several fast
        # captures. Fall back to elapsed time since the first real capture.
        if self._capture_start is not None:
            elapsed = time.monotonic() - self._capture_start
            if elapsed > 0:
                return len(times) / elapsed
        return 0.0

    def _set_status(self, state: str, detail="", **updates):
        """Atomically publish a status transition (all errors sanitized)."""
        with self._status_lock:
            if state not in WORKER_STATES:
                state = "recognition_error"
            self._status.update(updates)
            self._status["state"] = state
            self._status["detail"] = str(detail or "")[:200]
            raw_error = self._status.get("error") or ""
            self._status["error"] = self._safe_reason(str(raw_error)) or None
            self._status["mode"] = self.status_mode
            self._status["deviceId"] = self.device_id
            self._status["lane"] = self.lane
            self._status["deviceIndex"] = self.device_index
            self._status["captureFps"] = round(self._measure_capture_fps(), 2)
            self._status["ocrLatencyMs"] = round(self._ocr_latency_ms, 2)
            self._status["framesCaptured"] = self.frame_count
            self._status["ocrRuns"] = self._ocr_runs
            self._status["updatedAt"] = int(time.time() * 1000)
            self._status["pid"] = os.getpid()
            self._last_status_write = time.monotonic()
            self._write_status_locked()

    def _write_status_locked(self):
        if not self.status_file:
            return
        try:
            payload = dict(self._status)
            # Exact schema: every key is always present with a JSON-safe value.
            for key in ("plate", "bay", "zone", "decision", "reason", "error"):
                if payload.get(key) is None:
                    payload[key] = None
                else:
                    payload[key] = str(payload[key])
            if payload["confidence"] is not None:
                payload["confidence"] = round(float(payload["confidence"]), 3)
            self._atomic_write(
                Path(self.status_file),
                (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
            )
        except Exception as error:
            if not getattr(self, "_status_error_logged", False):
                self._status_error_logged = True
                print(
                    f"[VISION] Status file unavailable: {self._safe_reason(str(error))}",
                    file=sys.stderr,
                )

    def _status_due(self):
        if not self.status_file:
            return
        if time.monotonic() - self._last_status_write >= STATUS_INTERVAL_S:
            with self._status_lock:
                self._set_status(self._status["state"], self._status.get("detail", ""))

    def _publish_frame(self, frame, captured_at=None):
        """Publish only the newest frame; older frames are never queued."""
        if frame is None:
            return None
        if captured_at is None:
            captured_at = time.time()
        with self._frame_condition:
            self._frame_seq += 1
            seq = self._frame_seq
            self._frames.clear()
            self._frames.append((seq, frame, captured_at))
            now = time.monotonic()
            if self._capture_start is None:
                self._capture_start = now
            self._capture_times.append(now)
            self._frame_condition.notify_all()
        return seq

    def _enqueue_heartbeat(self):
        with self._delivery_condition:
            self._pending_results.append((None, time.time()))
            self._delivery_busy = True
            self._delivery_condition.notify_all()

    def _wait_for_delivery_idle(self, timeout=None) -> bool:
        deadline = time.monotonic() + (self.thread_join_timeout if timeout is None else timeout)
        while True:
            with self._delivery_condition:
                if not self._pending_results and not self._delivery_busy:
                    return True
                if time.monotonic() >= deadline:
                    return False
                self._delivery_condition.wait(timeout=WORKER_POLL_S)

    def _start_workers(self):
        self._stop_event.clear()
        self._ocr_ready_event.clear()
        self._ocr_done.clear()
        self._ocr_busy = False
        self._draining = False
        self._ocr_error = ""
        self._capture_error = ""
        self._interrupt_requested = False
        self._capture_times.clear()
        self._capture_start = None
        self._delivery_thread = threading.Thread(
            target=self._delivery_worker, name="parkpulse-vision-delivery", daemon=True
        )
        self._ocr_thread = threading.Thread(
            target=self._ocr_worker, name="parkpulse-vision-ocr", daemon=True
        )
        self._delivery_thread.start()
        self._ocr_thread.start()

    def _clear_ocr_busy(self):
        with self._frame_condition:
            self._ocr_busy = False
            self._frame_condition.notify_all()

    def _ocr_worker(self):
        """OCR thread: warm up once, then read distinct newest frame numbers."""
        try:
            self._set_status("loading_models", "Loading OCR models")
            if not self.no_ocr_warmup:
                self._get_ocr_reader()
                if self._ocr_error:
                    self._set_status("recognition_error", self._ocr_error, error=self._ocr_error)
                    return
            # Signal readiness before the status write so a fast capture loop
            # can start pumping the GUI preview without waiting on file I/O.
            self._ocr_ready_event.set()
            if not self._stop_event.is_set():
                self._set_status(
                    "ready", "Camera ready", plate=None, confidence=None,
                    decision=None, reason=None, bay=None, zone=None, error=None,
                )
            while not self._stop_event.is_set():
                with self._frame_condition:
                    while (
                        not self._frames
                        or self._frames[-1][0] <= self._last_ocr_seq
                    ) and not self._stop_event.is_set():
                        self._frame_condition.wait(timeout=WORKER_POLL_S)
                    if self._stop_event.is_set():
                        break
                    seq, frame, captured_at = self._frames[-1]
                    # Drop the claimed newest frame immediately. Any fresher
                    # frame published during OCR or delivery will be read on the
                    # next loop iteration, preventing backlog from building up.
                    self._frames.clear()
                    if seq <= self._last_ocr_seq:
                        continue
                    self._last_ocr_seq = seq
                    self._ocr_busy = True
                # Let the previous observation commit its bounded retry state
                # before the next analyzer call; HTTP waits never touch the
                # capture thread or its preview pump.
                while not self._stop_event.is_set() and not self._wait_for_delivery_idle():
                    pass
                if self._stop_event.is_set():
                    self._clear_ocr_busy()
                    break
                # Rate limiting paces live capture; draining an already-ended
                # stream must not stretch bounded cleanup by one interval/frame.
                delay = 0.0 if self._draining else self._next_ocr_at - time.monotonic()
                if delay > 0:
                    self._stop_event.wait(delay)
                if self._stop_event.is_set():
                    self._clear_ocr_busy()
                    break
                self._next_ocr_at = time.monotonic() + self.ocr_interval
                self._set_status("processing", "Reading plate")
                started = time.perf_counter()
                try:
                    # Pass the capture time explicitly: OCR may block for a long
                    # time, but observedAt must describe the observed frame.
                    results = self.process_frame_entrance(frame, captured_at=captured_at)
                except KeyboardInterrupt:
                    print("[VISION] Interrupted; stopping camera")
                    self._interrupt_requested = True
                    self.stop()
                    self._clear_ocr_busy()
                    break
                except Exception as error:
                    self._ocr_error = self._safe_reason(str(error)) or type(error).__name__
                    self._set_status(
                        "recognition_error", self._ocr_error, error=self._ocr_error
                    )
                    self._clear_ocr_busy()
                    break
                self._ocr_runs += 1
                self._ocr_latency_ms = (time.perf_counter() - started) * 1000.0
                for result in results:
                    result.frame_time = captured_at
                if results:
                    leading = results[0]
                    self._set_status(
                        "plate_recognized", f"Plate {leading.plate}",
                        plate=leading.plate, confidence=leading.confidence,
                        decision=None, reason=None, error=None,
                    )
                else:
                    self._set_status("scanning", "Scanning for plates")
                with self._delivery_condition:
                    self._pending_results.append((results, captured_at))
                    self._delivery_busy = True
                    self._delivery_condition.notify_all()
                self._clear_ocr_busy()
        except Exception as error:
            # Any worker failure is contained: capture/preview keep running and
            # the status file records a single sanitized error.
            self._ocr_error = self._safe_reason(str(error)) or type(error).__name__
            self._set_status("recognition_error", self._ocr_error, error=self._ocr_error)
        finally:
            self._clear_ocr_busy()
            self._ocr_ready_event.set()
            self._ocr_done.set()

    def _deliver_results(self, results, captured_at):
        """Send one analyzer result batch and apply its server decision."""
        for result in results:
            event = {
                "type": "PLATE_READ",
                "plate": result.plate,
                "stickerId": result.sticker_id,
                "confidence": result.confidence,
                "lane": self.lane,
                "eventId": self._pending_event_ids.get(result.plate) or self._new_event_id(),
                "source": self._event_source_for(getattr(self, "active_source", "")),
                # The capture thread supplies the observation time; OCR may
                # finish much later and must never rewrite it.
                "observedAt": self._observed_at_ms(captured_at),
            }
            # Retry the immutable observation on the delivery thread; never
            # require another OCR frame to complete a bounded transport retry.
            response = None
            delivered = False
            for attempt in range(self.max_delivery_attempts):
                if self._stop_event.is_set():
                    break
                response = self.send_event(event)
                delivered = self._delivered_decision(response) is not None
                if delivered or self.configuration_error:
                    break
                if attempt + 1 < self.max_delivery_attempts:
                    if self._stop_event.wait(self.delivery_retry_delay_s):
                        break
            if not delivered:
                # The delivery loop owns the complete retry budget. Drop the
                # frozen observation and apply cooldown after final failure.
                with self._ocr_state_lock:
                    self._delivery_attempts[result.plate] = self.max_delivery_attempts - 1
            self.record_send_result(result.plate, delivered)
            if self.configuration_error:
                self._set_status(
                    "server_communication_error", self.configuration_error,
                    error=self.configuration_error, plate=result.plate,
                    confidence=result.confidence,
                )
            decision = self._delivered_decision(response)
            if decision is not None:
                ok = decision.get("ok")
                reason = self._safe_reason(str(decision.get("reason") or ""))
                if ok is True:
                    state = "access_granted"
                elif ok is False:
                    state = "access_denied"
                else:
                    state = "plate_recognized"
                bay = decision.get("bay") or decision.get("bayId") or ""
                zone = decision.get("zone") or decision.get("zoneId") or ""
                self._set_status(
                    state, self._decision_summary(decision),
                    plate=result.plate, confidence=result.confidence,
                    decision=self._decision_summary(decision), reason=reason or None,
                    bay=str(bay) or None, zone=str(zone) or None, error=None,
                )
            elif response is not None:
                detail = "malformed server response (expected a JSON decision object)"
                self._set_status(
                    "server_communication_error", detail, error=detail,
                    plate=result.plate, confidence=result.confidence,
                )
            elif not self.configuration_error:
                detail = self._safe_reason(
                    self.delivery_error or "no server decision received"
                )
                self._set_status(
                    "server_communication_error", detail, error=detail,
                    plate=result.plate, confidence=result.confidence,
                )
            print(
                f"[VISION] Plate {result.plate} conf={result.confidence:.2f} -> "
                f"{self._decision_summary(response) if delivered else 'DELIVERY FAILED'}"
            )

    def _delivery_worker(self):
        """Delivery thread: HTTP/event delivery never blocks GUI pumping."""
        try:
            while True:
                with self._delivery_condition:
                    while not self._pending_results and not self._stop_event.is_set():
                        self._delivery_condition.wait(timeout=WORKER_POLL_S)
                    if not self._pending_results and self._stop_event.is_set():
                        break
                    item = self._pending_results.popleft()
                if item[0] is None:
                    # Heartbeat marker; send_event keeps the stable identity.
                    self.send_heartbeat()
                else:
                    self._deliver_results(item[0], item[1])
                with self._delivery_condition:
                    self._delivery_busy = False
                    self._delivery_condition.notify_all()
        except Exception as error:
            detail = self._safe_reason(str(error)) or type(error).__name__
            self._set_status(
                "server_communication_error", detail, error=detail
            )
            print(f"[VISION] Event delivery failed: {detail}", file=sys.stderr)
        finally:
            with self._delivery_condition:
                self._delivery_busy = False
                self._delivery_condition.notify_all()

    def _stop_workers(self):
        """Bounded cleanup: drop stale work, signal stop, join with timeout."""
        with self._frame_condition:
            self._frames.clear()
            self._ocr_busy = False
            self._frame_condition.notify_all()
        self._draining = False
        self.stop()
        deadline = time.monotonic() + self.thread_join_timeout
        for thread in (self._ocr_thread, self._delivery_thread):
            if thread is None:
                continue
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
        self._ocr_thread = None
        self._delivery_thread = None
        if self._ocr_error:
            print(f"[VISION] Frame processing failed: {self._ocr_error}", file=sys.stderr)
        self._set_status("stopped", "Worker stopped", error=self._capture_error or self._ocr_error or None)

    def _require_live_dependencies(self) -> bool:
        if not HAS_VISION:
            print("[VISION] OpenCV is not installed. Install requirements-vision.txt.", file=sys.stderr)
            return False
        if self.detection_mode == "vehicle" and not HAS_YOLO:
            print("[VISION] ultralytics is not installed. Install requirements-vision.txt.", file=sys.stderr)
            return False
        if not HAS_OCR:
            print("[VISION] easyocr is not installed. Install requirements-vision.txt.", file=sys.stderr)
            return False
        return True

    def _heartbeat_due(self, last: float, interval: int = 30, sender=None) -> tuple[bool, float]:
        now = time.time()
        if now - last >= interval:
            (sender or self.send_heartbeat)()
            return True, now
        return False, last

    def _source_mode_problem(self, source: str) -> str:
        return _source_mode_error(
            source, self.source_mode,
            bool(self.config.get("allow_source_mode_mismatch", False)),
        )

    def run_entrance_loop(self, source: str):
        """Capture frames continuously; OCR and delivery run off-thread."""
        if source == "synthetic" or self.source_mode == "synthetic":
            return self._run_synthetic_entrance()
        problem = self._source_mode_problem(source)
        if problem:
            print(f"[VISION] {problem}", file=sys.stderr)
            self._set_status("stopped", problem)
            return False
        if not self._require_live_dependencies():
            self._set_status("stopped", "Vision dependencies unavailable")
            return False
        self._set_status("opening_camera", f"Opening camera: {source}")
        capture = self._open_validated_capture(source)
        if capture is None:
            self._set_status("camera_unavailable", f"Cannot open source: {source}")
            self._set_status("stopped", "Worker stopped")
            return False
        self.source = source
        self.active_source = source

        lane = self.lane
        print(f"[VISION] {'Live' if self.source_mode == 'live' else 'Replay'} {lane} camera started: {source}")
        print(f"[VISION] Detection: {self.detection_mode}")
        if self.detection_mode == "paper":
            print(f"[VISION] {self.ocr_hint}")
        self.running = True
        last_heartbeat = time.time()
        frames_read = 0
        success = True
        self._start_workers()
        with self._sigint_stop():
            try:
                while self.running:
                    # Server-manager stop file: check before every frame read
                    # (covers a request arriving while read() was blocked).
                    if self._check_stop_file():
                        break
                    ok, frame = capture.read()
                    if not ok:
                        if (self.source_mode == "replay"
                                and self.config.get("loop_replay")
                                and (not self.max_frames or frames_read < self.max_frames)):
                            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            continue
                        if frames_read == 0:
                            print(f"[VISION] No frames received from source: {source}", file=sys.stderr)
                            success = False
                        elif self.source_mode == "replay":
                            print(f"[VISION] Replay ended after {frames_read} frame(s)")
                        break
                    frames_read += 1
                    self.frame_count += 1
                    # Check every captured frame, including stride-skipped ones.
                    if self._check_stop_file():
                        break
                    captured_at = time.time()
                    stop_after_frame = bool(self.max_frames and frames_read >= self.max_frames)
                    # The newest frame is always published; the OCR worker reads
                    # only distinct sequence numbers from the bounded deque.
                    self._publish_frame(frame, captured_at)
                    # Warm-up runs on the OCR thread. The capture thread always
                    # pumps the GUI preview/file even while OCR is still loading.
                    self._pump_preview(frame)
                    self._status_due()
                    if self.configuration_error:
                        success = False
                        break
                    if self._ocr_error:
                        success = False
                        break
                    _sent, last_heartbeat = self._heartbeat_due(
                        last_heartbeat, sender=self._enqueue_heartbeat
                    )
                    if self.configuration_error:
                        success = False
                        break
                    if self._check_stop_file():
                        break
                    if stop_after_frame:
                        break
            except KeyboardInterrupt:
                print("[VISION] Interrupted; stopping camera")
            except Exception as error:
                detail = self._safe_reason(str(error)) or type(error).__name__
                self._capture_error = detail
                self._set_status("camera_unavailable", detail, error=detail)
                print(f"[VISION] Frame processing failed: {detail}", file=sys.stderr)
                success = False
            finally:
                self.running = False
                # A stop-file shutdown must not wait for the natural drain window;
                # _stop_workers still signals the stop event and joins both
                # OCR/delivery threads with the bounded thread_join_timeout.
                if not self._stop_requested:
                    self._drain_before_stop()
                self._stop_workers()
                if self._ocr_error or self._capture_error:
                    success = False
                if self._interrupt_requested:
                    success = True
                if self.configuration_error:
                    success = False
                if self._stop_requested:
                    # A manager-requested stop is a successful lifecycle exit.
                    success = True
                self._release_capture(capture)
                self._close_preview()
                if self._stop_requested:
                    self._set_status("stopped", "Stopped by stop file")
        return success

    def _drain_before_stop(self):
        """Give natural end-of-stream runs a bounded chance to finish OCR/delivery."""
        if self._stop_event.is_set():
            return
        self._draining = True
        deadline = time.monotonic() + max(
            self.thread_join_timeout, self.ocr_interval * 2, 0.1
        )
        while time.monotonic() < deadline:
            with self._frame_condition:
                pending = bool(self._frames) or self._ocr_busy
            if not pending and self._wait_for_delivery_idle(timeout=0.01):
                break
            time.sleep(WORKER_POLL_S)

    def _run_synthetic_entrance(self):
        """Generate clearly labelled demonstration plate reads."""
        self.running = True
        self.delivery_error = ""
        configured = str(self.config.get("plate") or "").strip()
        registered = self.demo_plates.get("registered", {})
        plates = [configured] if configured else list(registered.keys())
        if not plates:
            print("[VISION] No demo plates available for synthetic mode", file=sys.stderr)
            return False
        limit = max(1, int(self.config.get("limit", 0) or len(plates)))
        interval = max(0.0, float(self.config.get("interval", 10)))
        print("[VISION] SYNTHETIC MODE — events are simulated, not camera detections")
        for index in range(limit):
            if not self.running:
                break
            plate = plates[index % len(plates)]
            identity_key = f"synthetic:{index}:{plate}"
            event_id, observed_at = self._stable_identity(identity_key)
            event = {
                "type": "PLATE_READ",
                "plate": plate,
                "lane": self.lane,
                "confidence": 0.99,
                "simulated": True,
                "eventId": event_id,
                "source": "synthetic",
                "observedAt": observed_at,
            }
            decision = None
            for attempt in range(1, self.max_delivery_attempts + 1):
                # send_event freezes the payload on the first attempt, so every
                # bounded retry carries the same event ID and observation time.
                response = self.send_event(event)
                if self.configuration_error:
                    self.running = False
                    return False
                decision = self._delivered_decision(response)
                if decision is not None:
                    break
                # send_event records either the transport reason or the
                # malformed-response reason in delivery_error for this attempt.
                if attempt < self.max_delivery_attempts:
                    if self.delivery_retry_delay_s:
                        time.sleep(self.delivery_retry_delay_s)
                    continue
                detail = self.delivery_error or "no server decision received"
                print(f"[VISION] Synthetic plate {plate} delivery failed after "
                      f"{attempt} attempt(s): {detail}", file=sys.stderr)
                self._stable_observations.pop(identity_key, None)
                self._stable_event_keys.pop(event_id, None)
                self._pending_observations.pop(event_id, None)
                self.running = False
                return False
            print(f"[VISION] Synthetic plate {plate} -> "
                  f"{self._decision_summary(decision)}")
            if index < limit - 1 and interval:
                time.sleep(interval)
        return True

    def run_bay_loop(self, source: str, bay_polygons: dict):
        """Observe bay occupancy from a bay camera."""
        problem = self._source_mode_problem(source)
        if problem:
            print(f"[VISION] {problem}", file=sys.stderr)
            return False
        if not self._require_live_dependencies():
            return False
        capture = self._open_validated_capture(source)
        if capture is None:
            return False
        self.source = source
        self.running = True
        last_heartbeat = time.time()
        frames_read = 0
        success = True
        print(f"[VISION] Bay camera started: {source}")
        with self._sigint_stop():
            try:
                while self.running:
                    if self._check_stop_file():
                        break
                    ok, frame = capture.read()
                    if not ok:
                        if (self.source_mode == "replay"
                                and self.config.get("loop_replay")
                                and (not self.max_frames or frames_read < self.max_frames)):
                            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            continue
                        if frames_read == 0:
                            print(f"[VISION] No frames received from source: {source}", file=sys.stderr)
                            success = False
                        break
                    frames_read += 1
                    self.frame_count += 1
                    if self._check_stop_file():
                        break
                    stop_after_frame = bool(self.max_frames and frames_read >= self.max_frames)
                    if self.frame_count % self.frame_stride:
                        if stop_after_frame:
                            break
                        continue
                    for observation in self.process_frame_bay(frame, bay_polygons):
                        event_id, observed_at = self._stable_identity(
                            f"bay:{observation.bay_id}"
                        )
                        self.send_event({
                            "type": "BAY_OBSERVATION",
                            "bayId": observation.bay_id,
                            "status": observation.status,
                            "confidence": observation.confidence,
                            "eventId": event_id,
                            "observedAt": observed_at,
                        })
                        if self.configuration_error:
                            success = False
                            break
                    if self.configuration_error:
                        break
                    _sent, last_heartbeat = self._heartbeat_due(last_heartbeat)
                    if self.configuration_error:
                        success = False
                        break
                    if self._check_stop_file():
                        break
                    if stop_after_frame:
                        break
            except KeyboardInterrupt:
                print("[VISION] Interrupted; stopping camera")
            except Exception as error:
                print(f"[VISION] Frame processing failed: {error}", file=sys.stderr)
                success = False
            finally:
                self.running = False
                if self._stop_requested:
                    self._stop_workers()
                    success = True
                self._release_capture(capture)
                self._close_preview()
                if self._stop_requested:
                    self._set_status("stopped", "Stopped by stop file")
        return success

    def run_queue_loop(self, source: str, region_polygon: list):
        """Observe entrance queue length from an approach camera."""
        problem = self._source_mode_problem(source)
        if problem:
            print(f"[VISION] {problem}", file=sys.stderr)
            return False
        if not self._require_live_dependencies():
            return False
        capture = self._open_validated_capture(source)
        if capture is None:
            return False
        self.source = source
        self.running = True
        last_heartbeat = time.time()
        frames_read = 0
        success = True
        window = int(self.config.get("queue_window_frames", 30))
        print(f"[VISION] Queue camera started: {source}")
        with self._sigint_stop():
            try:
                while self.running:
                    if self._check_stop_file():
                        break
                    ok, frame = capture.read()
                    if not ok:
                        if (self.source_mode == "replay"
                                and self.config.get("loop_replay")
                                and (not self.max_frames or frames_read < self.max_frames)):
                            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            continue
                        if frames_read == 0:
                            print(f"[VISION] No frames received from source: {source}", file=sys.stderr)
                            success = False
                        break
                    frames_read += 1
                    self.frame_count += 1
                    if self._check_stop_file():
                        break
                    stop_after_frame = bool(self.max_frames and frames_read >= self.max_frames)
                    if self.frame_count % window:
                        if stop_after_frame:
                            break
                        continue
                    boxes = self.vehicle_bboxes(frame, min_confidence=0.35)
                    count = self.count_vehicles_in_region(boxes, region_polygon)
                    event_id, observed_at = self._stable_identity("queue")
                    self.send_event({
                        "type": "QUEUE_OBSERVATION",
                        "vehicleCount": count,
                        "dwellWindowMs": int(self.config.get("queue_window_ms", 3000)),
                        "eventId": event_id,
                        "observedAt": observed_at,
                    })
                    if self.configuration_error:
                        success = False
                        break
                    _sent, last_heartbeat = self._heartbeat_due(last_heartbeat)
                    if self.configuration_error:
                        success = False
                        break
                    if self._check_stop_file():
                        break
                    if stop_after_frame:
                        break
            except KeyboardInterrupt:
                print("[VISION] Interrupted; stopping camera")
            except Exception as error:
                print(f"[VISION] Frame processing failed: {error}", file=sys.stderr)
                success = False
            finally:
                self.running = False
                if self._stop_requested:
                    self._stop_workers()
                    success = True
                self._release_capture(capture)
                self._close_preview()
                if self._stop_requested:
                    self._set_status("stopped", "Stopped by stop file")
        return success

    def _stop_file_exists(self) -> bool:
        """True when the server manager has created the stop-request file."""
        try:
            return self.stop_file.exists()
        except (OSError, TypeError, ValueError):
            return False

    def _check_stop_file(self) -> bool:
        """Check the stop request on the capture thread and request a clean stop.

        The caller invokes this before every frame read and immediately after
        each captured frame, so a stop request is never delayed by frame
        strides, OCR rate limiting, or HTTP delivery latency.
        """
        if self._stop_requested or not self._stop_file_exists():
            return False
        self._stop_requested = True
        print("[VISION] Stop file detected; shutting down cleanly")
        self.stop()
        return True

    def stop(self):
        """Request a clean stop from any thread (signal, GUI, or caller)."""
        self.running = False
        self._stop_event.set()
        with self._frame_condition:
            self._frame_condition.notify_all()
        with self._delivery_condition:
            self._delivery_condition.notify_all()


def main():
    parser = argparse.ArgumentParser(description="ParkPulse Vision Worker")
    parser.add_argument("--source", default="synthetic",
                        help="Video source: webcam:0, clip:path.mp4, file path, synthetic")
    parser.add_argument("--device-id", default="CAM-ENTRANCE",
                        help="Camera device ID registered in ParkPulse")
    parser.add_argument("--server", default="http://127.0.0.1:3000",
                        help="ParkPulse server URL")
    parser.add_argument("--mode", default="live",
                        choices=sorted(ALLOWED_MODES), help="Source-mode label")
    parser.add_argument("--api-key", default="", help="Camera key (default: camera_keys.json)")
    parser.add_argument("--vehicle-model", default="yolov8n.pt",
                        help="YOLOv8 vehicle detector weights")
    parser.add_argument("--plate-model", default="",
                        help="Optional YOLOv8 plate detector weights; otherwise OCR on vehicle crop")
    parser.add_argument("--paper-plate", action="store_true",
                        help="Read paper plates with OCR only; do not load or call YOLO")
    parser.add_argument("--paper-roi", default=DEFAULT_PAPER_ROI,
                        help="Paper OCR ROI x1,y1,x2,y2 in pixels or 0..1 normalized (default: centered ROI)")
    parser.add_argument("--paper-confirm-frames", type=int, default=2,
                        help="Repeated matching paper readings required before an event (default: 2)")
    parser.add_argument("--min-confidence", type=float, default=0.6,
                        help="Minimum OCR confidence for a plate event (default: 0.6)")
    parser.add_argument("--preview", action="store_true",
                        help="Show an optional GUI preview; automatically skipped when headless")
    parser.add_argument("--ocr-interval", type=float, default=DEFAULT_OCR_INTERVAL_S,
                        help="Minimum seconds between OCR runs (default: 0.5)")
    parser.add_argument("--paper-upscale", type=float, default=DEFAULT_PAPER_UPSCALE,
                        help="Paper OCR upscale factor; 1.5 is the CPU default (default: 1.5)")
    parser.add_argument("--paper-ocr-passes", choices=("both", "otsu", "adaptive"),
                        default=DEFAULT_PAPER_OCR_PASSES,
                        help="Paper OCR thresholding passes (default: otsu)")
    parser.add_argument("--capture-width", type=int, default=DEFAULT_CAPTURE_WIDTH,
                        help="Requested webcam capture width for CPU OCR (default: 960)")
    parser.add_argument("--capture-height", type=int, default=DEFAULT_CAPTURE_HEIGHT,
                        help="Requested webcam capture height for CPU OCR (default: 720)")
    parser.add_argument("--preview-fps", type=float, default=DEFAULT_PREVIEW_FPS,
                        help="Maximum OpenCV preview refresh rate (default: 20)")
    parser.add_argument("--ocr-threads", type=int, default=1,
                        help="CPU threads for OpenCV/torch during OCR (default: 1)")
    parser.add_argument("--thread-join-timeout", type=float,
                        default=DEFAULT_THREAD_JOIN_TIMEOUT_S,
                        help="Bounded seconds to join OCR/delivery workers (default: 1.0)")
    parser.add_argument("--no-ocr-warmup", action="store_true",
                        help="Skip the one-time EasyOCR reader warm-up before preview")
    parser.add_argument("--preview-file", default=DEFAULT_PREVIEW_FILE,
                        help=f"Atomic JPEG preview for the local stream (default: {DEFAULT_PREVIEW_FILE})")
    parser.add_argument("--status-file", default=DEFAULT_STATUS_FILE,
                        help=f"Atomic worker status JSON (default: {DEFAULT_STATUS_FILE})")
    parser.add_argument("--stop-file", default=DEFAULT_STOP_FILE,
                        help=f"Create-this-file stop request for the server manager "
                             f"(default: {DEFAULT_STOP_FILE})")
    parser.add_argument("--no-preview-file", action="store_true",
                        help="Do not write the atomic JPEG preview file")
    parser.add_argument("--max-frames", type=int, default=0,
                        help="Stop after N decoded frames (0 = unlimited)")
    parser.add_argument("--camera-type", default=None, choices=list(CAMERA_ROLES),
                        help="Camera role (default: inferred from device ID)")
    parser.add_argument("--lane", default="", help="Gate lane override for entrance/exit cameras")
    parser.add_argument("--plate", default="", help="Single plate for synthetic mode")
    parser.add_argument("--once", action="store_true", help="Send one synthetic event and exit")
    parser.add_argument("--limit", type=int, default=0, help="Synthetic event count (0 = registry size)")
    parser.add_argument("--interval", type=float, default=10, help="Seconds between synthetic events")
    parser.add_argument("--config", default="", help="Camera config JSON file")
    args = parser.parse_args()

    config = {
        "device_id": args.device_id,
        "server_url": args.server,
        "mode": args.mode,
        "source": args.source,
        "api_key": args.api_key,
        "vehicle_model": args.vehicle_model,
        "plate_model": args.plate_model,
        "detection_mode": "vehicle",
        "paper_roi": args.paper_roi,
        "paper_confirm_frames": args.paper_confirm_frames,
        "min_confidence": args.min_confidence,
        "confidence_threshold": args.min_confidence,
        "preview": args.preview,
        "ocr_interval": args.ocr_interval,
        "paper_upscale": args.paper_upscale,
        "paper_ocr_passes": args.paper_ocr_passes,
        "capture_width": args.capture_width,
        "capture_height": args.capture_height,
        "preview_fps": args.preview_fps,
        "ocr_threads": args.ocr_threads,
        "thread_join_timeout": args.thread_join_timeout,
        "no_ocr_warmup": args.no_ocr_warmup,
        "preview_file": args.preview_file,
        "status_file": args.status_file,
        "stop_file": args.stop_file,
        "no_preview_file": args.no_preview_file,
        "max_frames": 1 if args.once else args.max_frames,
        "camera_type": args.camera_type,
        "lane": args.lane,
        "plate": args.plate,
        "interval": args.interval,
        "limit": 1 if args.once else args.limit,
    }
    if args.config:
        config_path = Path(args.config)
        if not config_path.is_file():
            print(f"[VISION] Camera config not found: {args.config}", file=sys.stderr)
            return 2
        try:
            file_config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            print(f"[VISION] Invalid camera config {args.config}: {error}", file=sys.stderr)
            return 2
        if not isinstance(file_config, dict):
            print(f"[VISION] Camera config must be a JSON object: {args.config}", file=sys.stderr)
            return 2
        config.update(file_config)
        if "confidence_threshold" in file_config and "min_confidence" not in file_config:
            config["min_confidence"] = file_config["confidence_threshold"]
        if "min_confidence" in file_config and "confidence_threshold" not in file_config:
            config["confidence_threshold"] = file_config["min_confidence"]
    if config.get("no_preview_file"):
        config["preview_file"] = None
    if args.paper_plate:
        config["detection_mode"] = "paper"

    camera_type, problem = _resolve_camera_role(
        config.get("device_id"), config.get("camera_type")
    )
    if problem:
        print(f"[VISION] {problem}", file=sys.stderr)
        return 2
    lane, problem = _resolve_camera_lane(camera_type, config.get("lane"))
    if problem:
        print(f"[VISION] {problem}", file=sys.stderr)
        return 2
    config["camera_type"] = camera_type
    config["lane"] = lane

    problem = _source_mode_error(
        args.source, config["mode"],
        bool(config.get("allow_source_mode_mismatch", False)),
    )
    if problem:
        print(f"[VISION] {problem}", file=sys.stderr)
        return 2
    if args.source == "synthetic":
        config["mode"] = "synthetic"
    elif args.source.startswith("clip:") and config["mode"] == "live":
        config["mode"] = "replay"

    pipeline = VisionPipeline(config)
    print("ParkPulse Vision Worker v7.1")
    print(f"  Device:  {pipeline.device_id}")
    print(f"  Source:  {args.source}")
    print(f"  Mode:    {pipeline.source_mode}")
    print(f"  Server:  {pipeline.server_url}")
    print(f"  Type:    {camera_type}")
    print(f"  Lane:    {lane or '(none)'}")
    print(f"  Detect:  {pipeline.detection_mode}")
    if pipeline.detection_mode == "paper":
        print(f"  ROI:     {args.paper_roi or 'full frame'}")
        print(f"  Confirm: {pipeline.paper_confirm_frames} frame(s) at min confidence "
              f"{pipeline.confidence_threshold:.2f}")
        print(f"  {pipeline.ocr_hint}")
    if pipeline.source_mode == "synthetic":
        print("  NOTE:    SYNTHETIC / SIMULATED DEMONSTRATION EVENTS")
    print()

    if pipeline.source_mode == "synthetic":
        success = pipeline.run_entrance_loop("synthetic")
    elif camera_type in ("entrance", "exit"):
        success = pipeline.run_entrance_loop(args.source)
    elif camera_type == "bay":
        polygons = config.get("bay_polygons", {})
        if not polygons:
            print("[VISION] bay_polygons missing from camera config", file=sys.stderr)
            success = False
        else:
            success = pipeline.run_bay_loop(args.source, polygons)
    else:
        region = config.get("queue_polygon", [])
        if not region:
            print("[VISION] queue_polygon missing from camera config", file=sys.stderr)
            success = False
        else:
            success = pipeline.run_queue_loop(args.source, region)
    if getattr(pipeline, "configuration_error", ""):
        return 2
    if pipeline.source_mode == "synthetic" and getattr(pipeline, "delivery_error", ""):
        # One-shot synthetic events have no later frames to recover a dropped
        # observation; live loops deliberately keep capturing and are unchanged.
        return 2
    return 0 if success else 2


if __name__ == "__main__":
    sys.exit(main())
