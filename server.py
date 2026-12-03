#!/usr/bin/env python3
"""Mapúa ParkPulse camera-automated demonstration server.

Roles: Public (no auth), Student (enrollment-linked), Administrator.
The Guard role is retired as a system user: cameras supply routine
observations, while physical guards remain in the basement for discrepancy
checks recorded and resolved by an Administrator.

Demo identities are NOT university accounts. For class demonstration only.
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import camera_manager as camera_manager_module
import db_schema
import demo_data
from db_schema import ZONE_FOR_BAY, ZONES, new_id, now_ms

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("PARKPULSE_DB", str(ROOT / "parkpulse.db")))
LOCK = threading.RLock()
ROUNDS = 175_000
ALLOWED_SOURCE_MODES = {"live", "replay", "synthetic", "test", "manual"}
SIMULATED_SOURCE_MODES = {"replay", "synthetic", "test", "manual"}
KNOWN_EVENT_TYPES = {
    "PLATE_READ", "CROSSING", "BAY_OBSERVATION", "QUEUE_OBSERVATION",
    "HEARTBEAT", "TURN_AWAY",
}
ALLOWED_EVENT_SOURCES = {"webcam", "video", "still", "synthetic", "manual", "test"}
SOURCE_MODE_BY_SOURCE = {
    "webcam": "live",
    "video": "replay",
    "still": "replay",
    "synthetic": "synthetic",
    "manual": "manual",
    "test": "test",
}
DEVICE_TYPE_BY_EVENT = {
    ("PLATE_READ", "entrance"): "entrance",
    ("PLATE_READ", "exit"): "exit",
    ("CROSSING", "inward"): "entrance",
    ("CROSSING", "outward"): "exit",
    ("QUEUE_OBSERVATION", None): "queue",
    ("TURN_AWAY", None): "entrance",
}
# Non-plate events use the audit log as their receipt ledger. PLATE_READ keeps
# its dedicated authorization tables because it also owns lane approvals.
RECEIPT_EVENT_TYPES = {
    "CROSSING", "BAY_OBSERVATION", "QUEUE_OBSERVATION", "TURN_AWAY",
}
RECEIPT_EVENT_TYPE = "CAMERA_EVENT_RECEIPT"
ACTIVE_VISIT_STATUSES = ("hold", "active", "exiting", "review")
LOGIN_FAILURES: dict[tuple[str, str], list[float]] = {}

# ── Managed camera lifecycle ─────────────────────────────────────────
# The gate kiosk has no admin token. These endpoints are reachable only from
# loopback and remain under the same-origin-protected /api/gate/ family.
CAMERA_MANAGER = None
CAMERA_MANAGER_GUARD = threading.RLock()


def configure_camera_manager(port=None, manager=None):
    """Install or lazily create the single managed camera worker holder."""
    global CAMERA_MANAGER
    with CAMERA_MANAGER_GUARD:
        if manager is not None:
            CAMERA_MANAGER = manager
            return CAMERA_MANAGER
        if CAMERA_MANAGER is None:
            CAMERA_MANAGER = camera_manager_module.CameraWorkerManager(
                server_port=port,
            )
        elif port is not None:
            CAMERA_MANAGER.server_port = port
        return CAMERA_MANAGER


def stop_camera_manager():
    with CAMERA_MANAGER_GUARD:
        manager = CAMERA_MANAGER
    if manager is not None:
        manager.stop()


def reset_camera_manager():
    """Detach and cleanly stop the managed worker (test/server teardown)."""
    global CAMERA_MANAGER
    with CAMERA_MANAGER_GUARD:
        manager = CAMERA_MANAGER
        CAMERA_MANAGER = None
    if manager is not None:
        manager.stop()


atexit.register(stop_camera_manager)

# ── Database singleton ────────────────────────────────────────────────
_db: sqlite3.Connection | None = None


def configure_db(path: str | Path | None = None):
    """Point the server at an isolated database (tests, demos, multiple runs)."""
    global DB_PATH, _db
    if path:
        DB_PATH = Path(path).expanduser().resolve()
    else:
        DB_PATH = Path(os.getenv("PARKPULSE_DB", str(ROOT / "parkpulse.db"))).resolve()
    if _db is not None:
        try:
            _db.close()
        except sqlite3.Error:
            pass
    _db = None


def get_db() -> sqlite3.Connection:
    global _db
    if _db is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _db = db_schema.init_db(DB_PATH)
        db_schema.seed_default_settings(_db)
        db_schema.seed_bays(_db)
        demo_data.ensure_demo_data(_db)
        _ensure_movement_counters(_db)
    return _db


# ── Password hashing ─────────────────────────────────────────────────

def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ROUNDS)
    return salt.hex() + ":" + hashed.hex()


def validated_student_password(body):
    password = body.get("password")
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise StateError("Password must contain 8–128 characters")
    if password != body.get("passwordConfirmation"):
        raise StateError("Passwords do not match")
    return password_hash(password)


def check_password(password: str, stored: str) -> bool:
    try:
        salt_hex, hash_hex = stored.split(":")
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), ROUNDS
        )
        return hmac.compare_digest(actual, bytes.fromhex(hash_hex))
    except (ValueError, AttributeError):
        return False


# ── Small helpers ────────────────────────────────────────────────────

class StateError(Exception):
    """A validated request error that should be returned to the client."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def normalize_plate(value) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def normalize_sticker(value) -> str:
    return str(value or "").strip().upper()


def parse_iso_date(value) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _iso_date_string(
    value, name: str, *, default: str | None = None,
    allow_empty: bool = False, required: bool = False,
) -> str | None:
    """Validate a strict YYYY-MM-DD write value instead of truncating it."""
    if value is None or value == "":
        if required:
            raise StateError(f"{name} is required")
        if allow_empty:
            return None
        if default is not None:
            return default
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise StateError(f"Invalid {name}: expected YYYY-MM-DD")
    text = value.strip()
    try:
        date.fromisoformat(text)
    except ValueError:
        raise StateError(f"Invalid {name}: not a calendar date")
    return text


def _date_order(first: str | None, second: str | None, first_name: str, second_name: str):
    if not first or not second:
        return
    if parse_iso_date(second) < parse_iso_date(first):
        raise StateError(f"{second_name} must be on or after {first_name}")


def _valid_plate(value, name: str = "plate") -> str:
    plate = normalize_plate(value)
    if not re.fullmatch(r"[A-Z]{3}\d{4}", plate):
        raise StateError(f"Invalid {name}: expected three letters and four digits")
    return plate


def _valid_sticker(value, name: str = "stickerId") -> str:
    sticker = normalize_sticker(value)
    if not re.fullmatch(r"STK-\d{4}-\d{3}", sticker):
        raise StateError(f"Invalid {name}: expected STK-YYYY-NNN")
    return sticker


def _strict_bool(value, name: str) -> str:
    """Return canonical lowercase text for the supported boolean forms."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value in (0, 1):
        return "true" if value == 1 else "false"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return "true"
        if normalized in ("false", "0", "no", "off"):
            return "false"
    raise StateError(f"Invalid {name}: expected a boolean")


def _parse_queue_bands(value) -> str:
    """Validate and canonicalize the three ordered, contiguous queue bands."""
    bands = value
    if isinstance(bands, str):
        try:
            bands = json.loads(bands)
        except (TypeError, ValueError):
            raise StateError("queue_bands must be a JSON object")
    if not isinstance(bands, dict) or set(bands) != {"LOW", "MODERATE", "HEAVY"}:
        raise StateError("queue_bands must define exactly LOW, MODERATE and HEAVY")
    previous_high = -1
    canonical: dict[str, list[int]] = {}
    for label in ("LOW", "MODERATE", "HEAVY"):
        band = bands[label]
        if (
            not isinstance(band, (list, tuple)) or len(band) != 2
            or any(isinstance(n, bool) or not isinstance(n, int) for n in band)
        ):
            raise StateError(f"queue_bands {label} must contain two integers")
        low, high = band
        if low != previous_high + 1 or high < low:
            raise StateError("queue_bands must be ordered, non-overlapping and continuous")
        previous_high = high
        canonical[label] = [low, high]
    return json.dumps(canonical)


def _integer(value, name: str, *, low: int | None = None, high: int | None = None,
             required: bool = True, default: int | None = None) -> int | None:
    """Parse a strict integer without leaking ValueError on malformed input."""
    if value is None or value == "":
        if required:
            raise StateError(f"{name} is required")
        return default
    if isinstance(value, bool):
        raise StateError(f"{name} must be an integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise StateError(f"{name} must be an integer")
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        number = int(value.strip())
    else:
        raise StateError(f"{name} must be an integer")
    if low is not None and number < low:
        raise StateError(f"{name} is too small")
    if high is not None and number > high:
        raise StateError(f"{name} is too large")
    return number


def _number(value, name: str, *, low: float, high: float,
            default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise StateError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise StateError(f"{name} must be numeric")
    if not math.isfinite(number) or not low <= number <= high:
        raise StateError(f"{name} must be between {low} and {high}")
    return number


def _request_key(value, name: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value.strip()) < 1 or len(value) > 120:
        raise StateError(f"{name} must be a string of 1..120 characters")
    return value.strip()


def _is_loopback(client_address) -> bool:
    """Local-demo writes are limited to loopback clients."""
    try:
        host = str(client_address[0])
        return ipaddress.ip_address(host).is_loopback
    except (ValueError, TypeError, IndexError):
        return False


def _evidence_for_mode(source_mode: str, source: str | None = None) -> str:
    if source_mode == "live":
        return "live_ocr"
    if source_mode == "replay":
        return "replay"
    if source_mode == "synthetic":
        return "synthetic_plate"
    if source_mode == "manual":
        return "manual_entry"
    return "test_observation"


def _recognition_source(source_mode: str, source: str | None = None) -> str:
    if source_mode == "live":
        return source if source in ALLOWED_EVENT_SOURCES else "webcam"
    return source_mode


def _authorization_ttl_ms(conn: sqlite3.Connection) -> int:
    return max(30, _setting_int(conn, "authorization_ttl_seconds", 180)) * 1000


def _active_authorization(
    conn: sqlite3.Connection, lane: str, plate: str | None = None
) -> sqlite3.Row | None:
    """Return the one actionable authorization currently owning a lane."""
    sql = """SELECT * FROM gate_authorizations
             WHERE lane=? AND decision='approved'
               AND status IN ('pending','acknowledged') AND expires_at>=?
             ORDER BY issued_at DESC LIMIT 1"""
    args: list = [lane, now_ms()]
    if plate is not None:
        sql = """SELECT * FROM gate_authorizations
                 WHERE lane=? AND plate=? AND decision='approved'
                   AND status IN ('pending','acknowledged') AND expires_at>=?
                 ORDER BY issued_at DESC LIMIT 1"""
        args.insert(1, plate)
    return conn.execute(sql, args).fetchone()


def _stored_authorization_response(row: sqlite3.Row) -> dict:
    return json.loads(row["response_json"] or "{}")


def _replayed_authorization_response(
    row: sqlite3.Row, request_key: str, *, event_id: str | None = None
) -> dict:
    """Return the original decision for an exact transport replay.

    The stored decision is copied rather than recomputed. Only transport-level
    identity fields are labelled; domain state in the response stays untouched.
    """
    response = _stored_authorization_response(row)
    response.update({
        "requestId": request_key,
        "replayEventId": event_id or request_key,
        "authorizationId": row["id"],
        "duplicateOf": row["id"],
        "transportReplay": True,
        "observedAt": row["observed_at"],
    })
    if event_id and not response.get("eventId"):
        # Approved responses have no domain event ID; denials keep their
        # original audit event ID so the exact retry returns the same denial.
        response["eventId"] = event_id
    if row["request_key"] != request_key:
        # A later observation was mapped to this authorization as a domain
        # repeat; its exact retry must replay that decision, not reissue it.
        response.update({
            "reason": "REPLAY", "duplicateOf": row["id"], "domainReplay": True,
        })
    return response


def _prior_authorization_decision(
    conn: sqlite3.Connection,
    request_key: str,
    *,
    lane: str,
    plate: str,
    device_id: str | None,
    source_mode: str,
    source: str,
    evidence_type: str,
) -> sqlite3.Row | None:
    """Resolve an already-processed transport identity before domain mutation.

    A request key may be the original ``gate_authorizations.request_key`` or a
    later observation mapped through ``gate_authorization_events.event_key``.
    Any conflicting identity is rejected here, so no denial, reservation, bay
    hold, barrier command, or movement counter can be created by a replay.
    """
    original = conn.execute(
        "SELECT * FROM gate_authorizations WHERE request_key=?", (request_key,)
    ).fetchone()
    origin = None
    if original is not None:
        origin = {
            "operation": "PLATE_READ",
            "lane": original["lane"],
            "plate": original["plate"],
            "device_id": original["device_id"],
            "source_mode": original["source_mode"],
            "source": original["source"],
            "evidence_type": original["evidence_type"],
        }
    else:
        event = conn.execute(
            "SELECT * FROM gate_authorization_events WHERE event_key=?", (request_key,)
        ).fetchone()
        if event is None:
            return None
        original = conn.execute(
            "SELECT * FROM gate_authorizations WHERE id=?",
            (event["authorization_id"],),
        ).fetchone()
        if original is None:
            raise StateError("Stored authorization event is inconsistent", 409)
        origin = {
            "operation": event["event_type"],
            "lane": event["lane"],
            "plate": event["plate"],
            "device_id": event["device_id"],
            "source_mode": event["source_mode"],
            "source": event["source"],
            # The event mapping stores the observation's provenance; derive
            # its evidence label instead of borrowing the owner's earlier one.
            "evidence_type": _evidence_for_mode(event["source_mode"], event["source"]),
        }

    expected = {
        "operation": "PLATE_READ",
        "lane": lane,
        "plate": plate,
        "device_id": device_id,
        "source_mode": source_mode,
        "source": source,
        "evidence_type": evidence_type,
    }
    labels = {
        "operation": "operation", "lane": "lane", "plate": "plate",
        "device_id": "camera device", "source_mode": "source mode",
        "source": "source", "evidence_type": "evidence type",
    }
    for field, value in expected.items():
        if origin.get(field) != value:
            raise StateError(
                f"Request identity reused with a different {labels[field]}", 409
            )
    return original


def _camera_event_identity(
    event_type: str,
    device_id: str,
    event_id: str,
    *,
    lane: str | None = None,
    direction: str | None = None,
    bay_id: str | None = None,
    visit_id: str | None = None,
    source_mode: str,
    source: str,
    observed_at: int,
    **extra,
) -> dict:
    identity = {
        "eventType": event_type,
        "deviceId": device_id,
        "eventId": event_id,
        "lane": lane,
        "direction": direction,
        "bayId": bay_id,
        "visitId": visit_id,
        "sourceMode": source_mode,
        "source": source,
        "observedAt": observed_at,
    }
    identity.update({key: value for key, value in extra.items() if value is not None})
    return identity


def _prior_camera_event_receipt(conn: sqlite3.Connection, identity: dict) -> dict | None:
    """Resolve an exact replay before any state-changing operation runs."""
    event_id = identity["eventId"]
    row = conn.execute(
        """SELECT * FROM events WHERE event_type=? AND attempt_id=?
           ORDER BY created_at DESC LIMIT 1""",
        (RECEIPT_EVENT_TYPE, event_id),
    ).fetchone()
    if row is None:
        return None
    try:
        receipt = json.loads(row["raw_data"] or "{}")
    except (TypeError, ValueError):
        raise StateError("Stored camera receipt is inconsistent", 409)
    stored = receipt.get("identity") or {}
    labels = {
        "eventType": "event type", "deviceId": "camera device", "eventId": "event id",
        "lane": "lane", "direction": "direction", "bayId": "bay",
        "visitId": "visit", "sourceMode": "source mode", "source": "source",
        "observedAt": "observation time", "status": "status",
        "authorizationId": "authorization", "vehicleCount": "vehicle count",
        "dwellWindowMs": "dwell window",
    }
    for key, value in identity.items():
        if stored.get(key) != value:
            raise StateError(
                f"Event identity reused with a different {labels.get(key, key)}", 409
            )
    response = dict(receipt.get("response") or {})
    response.update({
        "transportReplay": True,
        "duplicateOf": event_id,
        "replayEventId": event_id,
        "eventId": event_id,
    })
    return response


def _store_camera_event_receipt(
    conn: sqlite3.Connection, identity: dict, response: dict
) -> None:
    record_event(
        conn, RECEIPT_EVENT_TYPE, identity["sourceMode"],
        device_id=identity["deviceId"], lane=identity.get("lane"),
        bay=identity.get("bayId"), visit_id=identity.get("visitId"),
        observed_at=identity["observedAt"], attempt_id=identity["eventId"],
        raw={"identity": identity, "response": response},
    )


def _setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    return db_schema.get_setting(conn, key, default)


def _setting_bool(conn: sqlite3.Connection, key: str, default: bool = False) -> bool:
    return str(_setting(conn, key, "true" if default else "false")).strip().lower() in (
        "1", "true", "yes", "on"
    )


def _setting_int(conn: sqlite3.Connection, key: str, default: int) -> int:
    try:
        return int(_setting(conn, key, str(default)))
    except (TypeError, ValueError):
        return default


def _ensure_movement_counters(conn: sqlite3.Connection):
    cur = conn.execute("SELECT COUNT(*) as c FROM movement_counters")
    if cur.fetchone()["c"] == 0:
        occ = conn.execute(
            "SELECT COUNT(*) as c FROM bays WHERE status='occupied'"
        ).fetchone()["c"]
        conn.execute(
            """INSERT INTO movement_counters
               (id, opening_vehicles, confirmed_entries, confirmed_exits,
                manual_adjustments, last_updated)
               VALUES (1, ?, 0, 0, 0, ?)""",
            (occ, now_ms()),
        )
        conn.commit()


def visible_account(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "name": row["name"],
        "role": row["role"],
        "active": bool(row["active"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _safe_device(conn: sqlite3.Connection, device_id: str | None) -> str | None:
    if not device_id:
        return None
    row = conn.execute("SELECT id FROM camera_devices WHERE id=?", (device_id,)).fetchone()
    return row["id"] if row else None


# ── Revision counter ─────────────────────────────────────────────────

def current_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()
    try:
        return int(row["value"]) if row else 1
    except (TypeError, ValueError):
        return 1


def bump_revision(conn: sqlite3.Connection) -> int:
    revision = current_revision(conn) + 1
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('revision', ?)",
        (str(revision),),
    )
    return revision


# ── Dashboard computations ───────────────────────────────────────────

def _capacity(conn: sqlite3.Connection) -> int:
    return max(1, min(34, _setting_int(conn, "capacity", 34)))


def compute_vehicles_inside(conn: sqlite3.Connection) -> int:
    """Vehicles inside = opening + entries - exits + adjustments."""
    row = conn.execute(
        """SELECT opening_vehicles, confirmed_entries, confirmed_exits,
                  manual_adjustments FROM movement_counters WHERE id=1"""
    ).fetchone()
    if not row:
        return 0
    return max(
        0,
        row["opening_vehicles"] + row["confirmed_entries"]
        - row["confirmed_exits"] + row["manual_adjustments"],
    )


def _bay_availability_rows(conn: sqlite3.Connection, capacity: int | None = None) -> list[sqlite3.Row]:
    """One canonical row per active bay with assignment and discrepancy facts."""
    cap = capacity if capacity is not None else _capacity(conn)
    return conn.execute(
        """SELECT b.bay_id, b.status, b.assigned_visit_id, b.zone,
                  b.last_confirmed_at,
                  EXISTS (
                      SELECT 1 FROM visits v
                      WHERE v.assigned_bay=b.bay_id
                        AND v.status IN ('hold','active','exiting','review')
                  ) AS active_visit,
                  (
                      SELECT v.status FROM visits v
                      WHERE v.assigned_bay=b.bay_id
                        AND v.status IN ('hold','active','exiting','review')
                      ORDER BY v.updated_at DESC, v.created_at DESC LIMIT 1
                  ) AS active_visit_status,
                  EXISTS (
                      SELECT 1 FROM visits v
                      WHERE v.assigned_bay=b.bay_id
                        AND v.status IN ('active','exiting','review')
                        AND v.parked_at IS NOT NULL
                  ) AS confirmed_park_visit,
                  EXISTS (
                      SELECT 1 FROM flags f
                      WHERE f.bay_id=b.bay_id AND f.status='open'
                  ) AS open_flag
           FROM bays b
           WHERE b.bay_type='student' AND b.display_order <= ?
           ORDER BY b.display_order""",
        (cap,),
    ).fetchall()


def _bay_is_assignable(row: sqlite3.Row) -> bool:
    """Reserved, disputed and blocked bays are never freely assignable."""
    return (
        row["status"] == "free"
        and not row["assigned_visit_id"]
        and not row["active_visit"]
        and not row["open_flag"]
    )


def _classify_bay_rows(rows: list[sqlite3.Row]) -> dict:
    """Classify canonical bay rows into non-overlapping V5 categories."""
    unknown = sum(1 for r in rows if r["status"] == "unknown")
    blocked = sum(1 for r in rows if r["status"] == "blocked")
    disputed = sum(1 for r in rows if r["open_flag"] or r["status"] == "unknown")

    def not_disputed(row) -> bool:
        return not row["open_flag"] and row["status"] != "unknown"

    confirmed_occupied = sum(
        1 for r in rows if r["status"] == "occupied" and not_disputed(r)
    )
    reserved = 0
    for row in rows:
        if not not_disputed(row):
            continue
        if row["status"] == "held":
            reserved += 1
            continue
        if not row["active_visit"] or row["confirmed_park_visit"]:
            continue
        if row["active_visit_status"] in ("hold", "review", "active"):
            reserved += 1

    assignable = sum(1 for r in rows if _bay_is_assignable(r))
    return {
        "assignable": assignable,
        "reserved": reserved,
        "held": reserved,
        "disputed": disputed,
        "unknown": unknown,
        "blocked": blocked,
        "confirmedOccupied": confirmed_occupied,
        "unavailable": len(rows) - assignable,
    }


def compute_bay_counts(conn: sqlite3.Connection) -> dict:
    """Authoritative, non-overlapping occupancy and availability classes.

    ``occupied`` remains the legacy two-state *unavailable* count. Confirmed
    parking, held/reserved visits, disputes and assignability are separate
    additive fields so a confirmed parked visit is never also counted as a
    reservation.
    """
    capacity = _capacity(conn)
    rows = _bay_availability_rows(conn, capacity)
    counts = _classify_bay_rows(rows)
    counts.update({
        "capacity": capacity,
        # Legacy two-state consumers use this authoritative unavailable count.
        "occupied": counts["unavailable"],
        "free": counts["assignable"],
        "physicallyOccupied": counts["confirmedOccupied"],
        "vehiclesInside": compute_vehicles_inside(conn),
        "total_active": len(rows),
    })
    return counts


def compute_advisory(conn: sqlite3.Connection, bay_counts: dict) -> str:
    """AVAILABLE / ALMOST_FULL / FULL / VERIFICATION_PENDING / CLOSED."""
    facility = _setting(conn, "facility", "OPEN")
    if facility == "CLOSED":
        return "CLOSED"
    threshold = _setting_int(conn, "threshold", 80)
    cap = bay_counts["capacity"]
    assignable = bay_counts["assignable"]
    if assignable <= 0:
        return "FULL"
    occupied_pct = ((cap - assignable) / cap * 100) if cap > 0 else 100
    if bay_counts["unknown"] > cap * 0.3:
        return "VERIFICATION_PENDING"
    if occupied_pct >= threshold:
        return "ALMOST_FULL"
    return "AVAILABLE"


DEMO_QUEUE_TTL_MS = 15 * 60 * 1000


def queue_label_for_count(conn, count):
    bands = json.loads(_parse_queue_bands(_setting(conn, "queue_bands",
                       '{"LOW":[0,1],"MODERATE":[2,3],"HEAVY":[4,999]}')))
    return next((label for label, (low, high) in bands.items()
                 if low <= count <= high), "HEAVY")


def demo_queue_count(conn):
    return conn.execute("SELECT COUNT(*) AS n FROM simulated_arrivals WHERE expires_at>?",
                        (now_ms(),)).fetchone()["n"]


def record_demo_queue(conn, action):
    count = demo_queue_count(conn)
    t = now_ms()
    conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES ('demo_queue_at',?)", (str(t),))
    record_event(conn, "DEMO_QUEUE", "synthetic", status=queue_label_for_count(conn,count),
                 simulated=True, evidence_type="simulation",
                 raw={"vehicleCount":count,"action":action})
    bump_revision(conn)


def expire_demo_queue(conn):
    if conn.execute("DELETE FROM simulated_arrivals WHERE expires_at<=?", (now_ms(),)).rowcount:
        record_demo_queue(conn, "expired")
        conn.commit()


def current_demo_queue(conn):
    if not _setting_bool(conn, "demo_queue_enabled", False):
        return None
    count = demo_queue_count(conn)
    row = conn.execute("SELECT value FROM meta WHERE key='demo_queue_at'").fetchone()
    return {"label":queue_label_for_count(conn,count),"vehicle_count":count,
            "observed_at":int(row["value"]) if row else now_ms(),
            "source":"simulation"}


def join_demo_queue(conn, student):
    if not _setting_bool(conn, "demo_queue_enabled", False):
        raise StateError("Admin must enable congestion simulation first", 409)
    if not student or student["enrollment_status"] != "active":
        raise StateError("Active enrollment required",403)
    today = date.today()
    start, end = parse_iso_date(student["effective_from"]), parse_iso_date(student["effective_to"])
    if (start and today < start) or (end and today > end):
        raise StateError("Enrollment is not currently effective",403)
    if find_active_visit_for_student(conn,student["id"]):
        raise StateError("An active parking visit already exists",409)
    vehicle = conn.execute("""SELECT * FROM vehicles WHERE student_id=? AND revoked=0
                             AND sticker_expiry>=? ORDER BY sticker_expiry DESC LIMIT 1""",
                           (student["id"],today.isoformat())).fetchone()
    if not vehicle:
        raise StateError("A registered vehicle with a valid sticker is required",403)
    if find_active_visit_by_plate(conn,vehicle["plate_normalized"]):
        raise StateError("Vehicle already has an active parking visit",409)
    t = now_ms()
    if conn.execute("""INSERT INTO simulated_arrivals(student_id,plate,arrived_at,expires_at)
                    VALUES (?,?,?,?) ON CONFLICT(student_id) DO NOTHING""",
                 (student["id"],vehicle["plate_normalized"],t,t+DEMO_QUEUE_TTL_MS)).rowcount:
        record_demo_queue(conn,"arrival")
    conn.commit()


def get_latest_queue(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT * FROM queue_observations ORDER BY observed_at DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    value = dict(row)
    evidence = conn.execute("""SELECT source_mode FROM events
        WHERE event_type='QUEUE_OBSERVATION' AND device_id=? AND observed_at=?
        ORDER BY created_at DESC LIMIT 1""",(row["device_id"],row["observed_at"])).fetchone()
    value["source"] = ("camera_observation" if evidence and evidence["source_mode"]=="live"
                       else "demonstration_record")
    return value


def get_zone_summary(conn: sqlite3.Connection) -> list[dict]:
    capacity = _capacity(conn)
    rows = _bay_availability_rows(conn, capacity)
    result = []
    for zone_name, bay_nums in ZONES.items():
        bay_ids = {f"S-{n:02d}" for n in bay_nums if n <= capacity}
        zone_rows = [r for r in rows if r["bay_id"] in bay_ids]
        counts = _classify_bay_rows(zone_rows)
        result.append({
            "zone": zone_name,
            "total": len(zone_rows),
            "occupied": counts["confirmedOccupied"],
            "unavailable": counts["unavailable"],
            "free": counts["assignable"],
            "assignable": counts["assignable"],
            "held": counts["held"],
            "reserved": counts["reserved"],
            "unknown": counts["unknown"],
            "blocked": counts["blocked"],
            "disputed": counts["disputed"],
            "confirmedOccupied": counts["confirmedOccupied"],
        })
    return result


def build_public_summary(conn: sqlite3.Connection) -> dict:
    bay_counts = compute_bay_counts(conn)
    expire_demo_queue(conn)
    queue = current_demo_queue(conn) or get_latest_queue(conn)
    queue_stale = _setting_int(conn, "queue_stale_minutes", 45)
    t = now_ms()
    queue_info = None
    if queue:
        age_min = (t - queue["observed_at"]) / 60000
        queue_info = {
            "label": queue["label"],
            "vehicleCount": queue["vehicle_count"],
            "observedAt": queue["observed_at"],
            "stale": False if queue.get("source") == "simulation" else age_min > queue_stale,
            "source": queue.get("source", "camera_observation"),
        }
    return {
        "facility": _setting(conn, "facility", "OPEN"),
        "available": bay_counts["assignable"],
        "capacity": bay_counts["capacity"],
        # "occupied" is the authoritative unavailable count for kiosk/Student
        # displays; the physical and derived classifications are additive
        # fields below so no consumer mistakes capacity-minus-occupied for
        # true assignability.
        "occupied": bay_counts["unavailable"],
        "unavailable": bay_counts["unavailable"],
        "confirmedOccupied": bay_counts["confirmedOccupied"],
        "reserved": bay_counts["reserved"],
        "disputed": bay_counts["disputed"],
        "advisory": compute_advisory(conn, bay_counts),
        "zones": get_zone_summary(conn),
        "queue": queue_info,
        "notice": _setting(conn, "notice", ""),
        "timestamp": t,
        "vehiclesInside": bay_counts["vehiclesInside"],
        "bayCounts": bay_counts,
    }


def build_bay_map(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM bays ORDER BY display_order").fetchall()
    return [
        {
            "bayId": r["bay_id"],
            "zone": r["zone"],
            "type": r["bay_type"],
            "status": r["status"],
            "assignedVisitId": r["assigned_visit_id"],
            "lastConfirmedAt": r["last_confirmed_at"],
            "cameraId": r["camera_id"],
        }
        for r in rows
    ]


# ── Visit / gate lookups ─────────────────────────────────────────────

def find_student_by_account(conn: sqlite3.Connection, account_id: str):
    return conn.execute(
        "SELECT * FROM students WHERE account_id=?", (account_id,)
    ).fetchone()


def find_active_visit_for_student(conn: sqlite3.Connection, student_id: str):
    return conn.execute(
        """SELECT * FROM visits
           WHERE student_id=? AND status NOT IN ('closed','cancelled')
           ORDER BY created_at DESC LIMIT 1""",
        (student_id,),
    ).fetchone()


def find_active_visit_by_plate(conn: sqlite3.Connection, plate: str):
    return conn.execute(
        """SELECT * FROM visits
           WHERE vehicle_plate=? AND status NOT IN ('closed','cancelled')
           ORDER BY created_at DESC LIMIT 1""",
        (plate,),
    ).fetchone()


def active_visit_for_bay(
    conn: sqlite3.Connection, bay_id: str, exclude_visit_id: str | None = None
):
    """Return the visit that currently owns a bay, if any."""
    sql = """SELECT * FROM visits
             WHERE assigned_bay=? AND status IN ('hold','active','exiting','review')"""
    args: list = [bay_id]
    if exclude_visit_id:
        sql += " AND id<>?"
        args.append(exclude_visit_id)
    sql += " ORDER BY created_at DESC LIMIT 1"
    return conn.execute(sql, args).fetchone()


def _open_bay_discrepancy(
    conn: sqlite3.Connection,
    bay_id: str,
    visit_id: str | None,
    flag_type: str,
    description: str,
) -> str | None:
    """Open one deduplicated discrepancy tied to the affected bay and visit."""
    existing = conn.execute(
        """SELECT id FROM flags WHERE status='open' AND flag_type=?
           AND bay_id IS ? AND visit_id IS ? LIMIT 1""",
        (flag_type, bay_id, visit_id),
    ).fetchone()
    if existing:
        return existing["id"]
    flag_id = new_id()
    conn.execute(
        """INSERT INTO flags
           (id, flag_type, bay_id, visit_id, description, status, created_at)
           VALUES (?, ?, ?, ?, ?, 'open', ?)""",
        (flag_id, flag_type, bay_id, visit_id, description[:1000], now_ms()),
    )
    return flag_id


def _expected_bay_status_for_visit(visit) -> str:
    return "held" if visit["status"] == "hold" else "occupied"


def generate_gate_pass(conn: sqlite3.Connection, student_id: str) -> dict | None:
    t = now_ms()
    existing = conn.execute(
        """SELECT * FROM gate_passes
           WHERE student_id=? AND used_at IS NULL AND expires_at > ?
           ORDER BY created_at DESC LIMIT 1""",
        (student_id, t),
    ).fetchone()
    if existing:
        return dict(existing)
    ttl = _setting_int(conn, "pass_ttl_seconds", 300)
    pass_id = new_id()
    code = secrets.token_urlsafe(16)
    conn.execute(
        """INSERT INTO gate_passes
           (id, student_id, code, created_at, expires_at, one_time)
           VALUES (?, ?, ?, ?, ?, 1)""",
        (pass_id, student_id, code, t, t + ttl * 1000),
    )
    conn.commit()
    return {
        "id": pass_id,
        "student_id": student_id,
        "code": code,
        "created_at": t,
        "expires_at": t + ttl * 1000,
        "used_at": None,
    }


# ── Event helpers ────────────────────────────────────────────────────

def record_event(
    conn: sqlite3.Connection,
    event_type: str,
    source_mode: str,
    *,
    device_id: str | None = None,
    lane: str | None = None,
    bay: str | None = None,
    observed_at: int | None = None,
    direction: str | None = None,
    status: str | None = None,
    confidence: float | None = None,
    visit_id: str | None = None,
    raw: dict | None = None,
    processed: int = 1,
    evidence_type: str | None = None,
    recognition_source: str | None = None,
    simulated: bool = False,
    replay_of: str | None = None,
    source_ref: str | None = None,
    attempt_id: str | None = None,
) -> str | None:
    if source_mode not in ALLOWED_SOURCE_MODES:
        source_mode = "test"
    t = now_ms()
    event_id = new_id()
    raw = dict(raw or {})
    if event_type in ("PARKING_CONFIRMED", "BAY_RELEASED", "BAY_VACANCY", "BAY_OBSERVATION"):
        raw["confirmedOccupiedAfter"] = compute_bay_counts(conn)["confirmedOccupied"]
    try:
        conn.execute(
            """INSERT INTO events
               (id, event_type, source_mode, device_id, lane, bay, observed_at,
                received_at, direction, status, confidence, attempt_id, visit_id,
                evidence_type, recognition_source, simulated, replay_of, source_ref,
                raw_data, processed, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event_id, event_type, source_mode, _safe_device(conn, device_id),
                lane, bay, observed_at or t, t, direction, status, confidence,
                attempt_id, visit_id, evidence_type or "observation",
                recognition_source or "unknown", 1 if simulated else 0,
                replay_of, source_ref, json.dumps(raw or {}, default=str),
                processed, t,
            ),
        )
    except sqlite3.IntegrityError:
        return None
    return event_id


def _record_denial(
    conn: sqlite3.Connection,
    plate: str,
    reason: str,
    detail: str,
    device_id: str | None,
    source_mode: str,
    lane: str = "entrance",
    *,
    source: str | None = None,
    attempt_id: str | None = None,
    replay_of: str | None = None,
    source_ref: str | None = None,
    commit: bool = True,
) -> dict:
    simulated = source_mode in SIMULATED_SOURCE_MODES
    event_id = record_event(
        conn, "ENTRY_DENIED" if lane == "entrance" else "EXIT_DENIED",
        source_mode, device_id=device_id, lane=lane, status=reason,
        evidence_type=_evidence_for_mode(source_mode, source),
        recognition_source=_recognition_source(source_mode, source),
        simulated=simulated, replay_of=replay_of, source_ref=source_ref,
        attempt_id=attempt_id,
        raw={"plate": plate, "reason": reason, "detail": detail},
    )
    # Credential failures become discrepancy records for physical guards.
    flag_reasons = {
        "PLATE_NOT_REGISTERED", "STICKER_MISMATCH", "STICKER_REVOKED",
        "STICKER_EXPIRED", "STICKER_NOT_STARTED", "STICKER_REQUIRED", "ENROLLMENT_INACTIVE",
        "ENROLLMENT_EXPIRED", "ENROLLMENT_NOT_STARTED", "STUDENT_NOT_FOUND",
    }
    flag_id = None
    if reason in flag_reasons and plate:
        description = f"Entry denied for {plate}: {detail}"
        existing = conn.execute(
            """SELECT id FROM flags
               WHERE status='open' AND flag_type='ENTRY_DENIED'
                 AND description=? AND created_at > ?""",
            (description, now_ms() - 10 * 60 * 1000),
        ).fetchone()
        if existing:
            flag_id = existing["id"]
        else:
            flag_id = new_id()
            conn.execute(
                """INSERT INTO flags
                   (id, flag_type, description, status, created_at)
                   VALUES (?, 'ENTRY_DENIED', ?, 'open', ?)""",
                (flag_id, description, now_ms()),
            )
    if commit:
        conn.commit()
    result = {
        "ok": False,
        "denied": True,
        "reason": reason,
        "detail": detail,
        "eventId": event_id,
    }
    if flag_id:
        result["flagId"] = flag_id
    return result


def _count_at(conn: sqlite3.Connection, timestamp: int) -> int:
    row = conn.execute(
        "SELECT opening_vehicles, manual_adjustments FROM movement_counters WHERE id=1"
    ).fetchone()
    opening = row["opening_vehicles"] if row else 0
    adjustments = row["manual_adjustments"] if row else 0
    entries = conn.execute(
        "SELECT COUNT(*) AS c FROM visits WHERE entry_at IS NOT NULL AND entry_at <= ?",
        (timestamp,),
    ).fetchone()["c"]
    exits = conn.execute(
        "SELECT COUNT(*) AS c FROM visits WHERE exit_at IS NOT NULL AND exit_at <= ?",
        (timestamp,),
    ).fetchone()["c"]
    return max(0, opening + entries - exits + adjustments)


def current_occupied(conn: sqlite3.Connection) -> int:
    """Legacy 'occupied' count means unavailable, not merely status=occupied."""
    return compute_bay_counts(conn)["unavailable"]


# ── Entry authorization ──────────────────────────────────────────────

def _deny(
    conn, plate, reason, detail, device_id, source_mode, **metadata
) -> dict:
    return _record_denial(
        conn, plate, reason, detail, device_id, source_mode, "entrance", **metadata
    )


def _issue_gate_command(
    conn: sqlite3.Connection,
    lane: str,
    command: str,
    visit_id: str | None,
    source_mode: str,
    *,
    recognition_source: str | None = None,
    authorization_id: str | None = None,
    expires_at: int | None = None,
    simulated: bool | None = None,
    raw: dict | None = None,
) -> str:
    t = now_ms()
    cmd_id = new_id()
    execution_simulated = (
        source_mode in SIMULATED_SOURCE_MODES if simulated is None else bool(simulated)
    )
    conn.execute(
        """INSERT INTO gate_commands
           (id, lane, command, visit_id, source_mode, issued_at, status,
            authorization_id, expires_at, recognition_source, simulated, raw_data)
           VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)""",
        (
            cmd_id, lane, command, visit_id, source_mode, t, authorization_id,
            expires_at if expires_at is not None else t + _authorization_ttl_ms(conn),
            recognition_source or _recognition_source(source_mode),
            1 if execution_simulated else 0,
            json.dumps(raw or {}, default=str) if raw else None,
        ),
    )
    return cmd_id


def parking_eligibility(vehicle, student, today=None):
    """Registry-based entry eligibility, independent of login and bay availability."""
    today = today or date.today()
    if vehicle is None or not vehicle["plate_normalized"]:
        return "PLATE_NOT_REGISTERED", "No vehicle is registered with this plate"
    if vehicle["revoked"]:
        return "STICKER_REVOKED", "The registered sticker has been revoked"
    expiry = parse_iso_date(vehicle["sticker_expiry"])
    if expiry is None:
        return "STICKER_INVALID", "The registered sticker has no valid expiry date"
    if expiry < today:
        return "STICKER_EXPIRED", f"The sticker expired on {expiry.isoformat()}"
    issued = parse_iso_date(vehicle["sticker_issued"])
    if issued and today < issued:
        return "STICKER_NOT_STARTED", f"The sticker becomes valid on {issued.isoformat()}"
    if student is None:
        return "STUDENT_NOT_FOUND", "No student record is linked to this vehicle"
    if student["enrollment_status"] != "active":
        return "ENROLLMENT_INACTIVE", f"Student enrollment is {student['enrollment_status']}"
    effective_from = parse_iso_date(student["effective_from"])
    effective_to = parse_iso_date(student["effective_to"])
    if effective_from and today < effective_from:
        return "ENROLLMENT_NOT_STARTED", f"Enrollment begins on {effective_from.isoformat()}"
    if effective_to and today > effective_to:
        return "ENROLLMENT_EXPIRED", f"Enrollment ended on {effective_to.isoformat()}"
    return "ELIGIBLE", "Registered plate, active enrollment and valid sticker"


def attempt_entry(
    conn: sqlite3.Connection,
    plate: str,
    sticker_id: str = "",
    pass_code: str | None = None,
    device_id: str = "CAM-ENTRANCE",
    source_mode: str = "live",
    confidence: float = 0.9,
    *,
    source: str | None = None,
    attempt_id: str | None = None,
    replay_of: str | None = None,
    source_ref: str | None = None,
    ttl_ms: int | None = None,
    barrier_simulated: bool = True,
    commit: bool = True,
) -> dict:
    """Validate enrollment + plate + sticker, assign a bay, raise the barrier.

    The plate is the primary credential for the paper-plate prototype. If a
    sticker is supplied it must match the registry. A sticker scan is only
    mandatory when the ``require_sticker_scan`` setting is enabled.
    """
    t = now_ms()
    plate = normalize_plate(plate)
    sticker_id = normalize_sticker(sticker_id)
    decision_meta = {
        "source": source, "attempt_id": attempt_id,
        "replay_of": replay_of, "source_ref": source_ref,
        "commit": commit,
    }
    if source_mode not in ALLOWED_SOURCE_MODES:
        return _deny(conn, plate, "INVALID_SOURCE_MODE",
                     f"Unknown source mode {source_mode}", device_id, "test")
    if not plate:
        return _deny(conn, plate, "PLATE_REQUIRED",
                     "No license plate was read", device_id, source_mode, **decision_meta)

    # 1. Registered vehicle (prefer a non-revoked, latest expiry record).
    vehicle = conn.execute(
        """SELECT * FROM vehicles WHERE plate_normalized=?
           ORDER BY revoked ASC, sticker_expiry DESC LIMIT 1""",
        (plate,),
    ).fetchone()
    if not vehicle:
        return _deny(conn, plate, "PLATE_NOT_REGISTERED",
                     "No vehicle is registered with this plate", device_id, source_mode, **decision_meta)

    # 2. Optional sticker scan must match the registry.
    if sticker_id:
        if sticker_id != vehicle["sticker_id"]:
            return _deny(conn, plate, "STICKER_MISMATCH",
                         "Scanned sticker does not match the registered vehicle",
                         device_id, source_mode, **decision_meta)
    elif _setting_bool(conn, "require_sticker_scan", False):
        return _deny(conn, plate, "STICKER_REQUIRED",
                     "A sticker scan is required by the current policy",
                     device_id, source_mode, **decision_meta)

    # 3–4. Use the same registry eligibility rules as the Admin portal.
    student = conn.execute(
        "SELECT * FROM students WHERE id=?", (vehicle["student_id"],)
    ).fetchone()
    reason, detail = parking_eligibility(vehicle, student)
    if reason != "ELIGIBLE":
        return _deny(conn, plate, reason, detail, device_id, source_mode, **decision_meta)

    # 5. A repeated observation references the existing decision; it must not
    #    reserve another bay or issue another competing raise command.
    existing = find_active_visit_by_plate(conn, plate)
    if existing:
        if existing["status"] == "hold":
            owner = _active_authorization(conn, "entrance", plate)
            if owner:
                replay = _stored_authorization_response(owner)
                replay.update({
                    "reason": "REPLAY", "duplicateOf": owner["id"],
                    "domainReplay": True,
                    "visit": dict(existing), "bay": existing["assigned_bay"],
                })
                return replay
            pending = conn.execute(
                """SELECT id FROM gate_commands
                   WHERE visit_id=? AND command='raise' AND ack_at IS NULL
                     AND status='active'""",
                (existing["id"],),
            ).fetchone()
            if pending:
                return {
                    "ok": True, "visit": dict(existing), "bay": existing["assigned_bay"],
                    "zone": ZONE_FOR_BAY.get(existing["assigned_bay"], ""),
                    "reason": "REPLAY", "domainReplay": True,
                    "gate_command": {"id": pending["id"], "command": "raise",
                                     "lane": "entrance", "sourceMode": source_mode},
                    "sourceMode": source_mode,
                    "source": source or _recognition_source(source_mode),
                    "evidenceType": _evidence_for_mode(source_mode, source),
                }
        else:
            return _deny(conn, plate, "ACTIVE_VISIT_EXISTS",
                         f"Vehicle already has an active visit ({existing['status']})",
                         device_id, source_mode, **decision_meta)

    owner = _active_authorization(conn, "entrance")
    if owner and owner["plate"] != plate:
        return _deny(
            conn, plate, "LANE_BUSY",
            "Entrance lane is busy with another active authorization; retry later",
            device_id, source_mode, **decision_meta,
        )

    # 6. Validate a gate pass without consuming it yet.
    gate_pass = None
    if pass_code:
        gate_pass = conn.execute(
            "SELECT * FROM gate_passes WHERE code=? AND student_id=?",
            (pass_code, student["id"]),
        ).fetchone()
        if not gate_pass:
            return _deny(conn, plate, "PASS_INVALID",
                         "Gate pass not found or does not belong to this student",
                         device_id, source_mode, **decision_meta)
        if gate_pass["used_at"] is not None:
            return _deny(conn, plate, "PASS_ALREADY_USED",
                         "Gate pass has already been used", device_id, source_mode, **decision_meta)
        if gate_pass["expires_at"] < t:
            return _deny(conn, plate, "PASS_EXPIRED",
                         "Gate pass has expired", device_id, source_mode, **decision_meta)

    # 7. Facility and capacity checks happen before consuming the pass.
    if _setting(conn, "facility", "OPEN") != "OPEN":
        return _deny(conn, plate, "FACILITY_CLOSED",
                     "Facility is not accepting new entries", device_id, source_mode, **decision_meta)

    bay_counts = compute_bay_counts(conn)
    if bay_counts["assignable"] <= 0:
        return _deny(conn, plate, "NO_BAYS_AVAILABLE",
                     "No assignable bays are available", device_id, source_mode, **decision_meta)
    if compute_vehicles_inside(conn) >= bay_counts["capacity"]:
        return _deny(conn, plate, "CAPACITY_FULL",
                     "Vehicle capacity has been reached", device_id, source_mode, **decision_meta)

    # Use the same predicate as every availability consumer: a bay with an
    # active visit owner, stale assignment or open discrepancy is not free.
    candidates = [
        row["bay_id"]
        for row in _bay_availability_rows(conn, bay_counts["capacity"])
        if _bay_is_assignable(row)
    ]
    assigned_bay = candidates[0] if candidates else None
    if not assigned_bay:
        return _deny(conn, plate, "NO_ELIGIBLE_BAY",
                     "Every free bay has an unresolved discrepancy or assignment",
                     device_id, source_mode, **decision_meta)

    # 8. Consume the pass only after all checks pass.
    if gate_pass:
        conn.execute(
            "UPDATE gate_passes SET used_at=? WHERE id=?", (t, gate_pass["id"])
        )

    # 9. Create the hold, reserve the bay atomically, and raise the barrier.
    visit_id = new_id()
    conn.execute(
        """INSERT INTO visits
           (id, student_id, vehicle_plate, vehicle_id, assigned_bay, status,
            hold_at, gate_pass_id, sticker_id, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 'hold', ?, ?, ?, ?, ?)""",
        (
            visit_id, student["id"], plate, vehicle["id"], assigned_bay, t,
            gate_pass["id"] if gate_pass else None,
            sticker_id or vehicle["sticker_id"], t, t,
        ),
    )
    reserved = conn.execute(
        """UPDATE bays SET status='held', assigned_visit_id=?, last_confirmed_at=?,
           last_evidence_type='entry_assignment'
           WHERE bay_id=? AND status='free' AND assigned_visit_id IS NULL
             AND NOT EXISTS (
                 SELECT 1 FROM visits v WHERE v.assigned_bay=bays.bay_id
                   AND v.id<>? AND v.status IN ('hold','active','exiting','review')
             )
             AND NOT EXISTS (
                 SELECT 1 FROM flags f WHERE f.bay_id=bays.bay_id AND f.status='open'
             )""",
        (visit_id, t, assigned_bay, visit_id),
    )
    if reserved.rowcount != 1:
        # Remove the provisional visit before anything is committed so a lost
        # reservation can never leave a second owner attached to the bay.
        conn.execute("DELETE FROM visits WHERE id=?", (visit_id,))
        conflict_owner = active_visit_for_bay(conn, assigned_bay)
        flag_id = _open_bay_discrepancy(
            conn, assigned_bay, conflict_owner["id"] if conflict_owner else None,
            "BAY_OWNERSHIP_CONFLICT",
            f"Bay {assigned_bay} changed ownership before assignment could be committed",
        )
        bump_revision(conn)
        denial = _deny(
            conn, plate, "BAY_ASSIGNMENT_CONFLICT",
            f"Bay {assigned_bay} is no longer assignable", device_id, source_mode,
            **{**decision_meta, "commit": False},
        )
        denial["flagId"] = flag_id
        if commit:
            conn.commit()
        return denial
    ttl = ttl_ms if ttl_ms is not None else _authorization_ttl_ms(conn)
    cmd_id = _issue_gate_command(
        conn, "entrance", "raise", visit_id, source_mode,
        recognition_source=_recognition_source(source_mode, source),
        expires_at=t + ttl, simulated=barrier_simulated,
    )
    record_event(
        conn, "ENTRY_AUTHORIZED", source_mode, device_id=device_id,
        lane="entrance", bay=assigned_bay, direction="inward",
        confidence=confidence, visit_id=visit_id,
        evidence_type=_evidence_for_mode(source_mode, source),
        recognition_source=_recognition_source(source_mode, source),
        simulated=source_mode in SIMULATED_SOURCE_MODES,
        replay_of=replay_of, source_ref=source_ref, attempt_id=attempt_id,
        raw={
            "plate": plate,
            "sticker": sticker_id or vehicle["sticker_id"],
            "pass": pass_code,
            "assignedBay": assigned_bay,
            "simulated": source_mode in SIMULATED_SOURCE_MODES,
        },
    )
    bump_revision(conn)
    if commit:
        conn.commit()

    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    return {
        "ok": True,
        "visit": dict(visit),
        "bay": assigned_bay,
        "zone": ZONE_FOR_BAY.get(assigned_bay, ""),
        "student": {"id": student["id"], "studentId": student["student_id"], "name": student["name"]},
        "reason": "ASSIGNED",
        "gate_command": {
            "id": cmd_id, "command": "raise", "lane": "entrance",
            "sourceMode": source_mode,
        },
        "sourceMode": source_mode,
        "source": source or _recognition_source(source_mode),
        "evidenceType": _evidence_for_mode(source_mode, source),
        # Recognition provenance and physical execution are separate facts.
        "simulated": source_mode in SIMULATED_SOURCE_MODES,
        "barrierSimulated": bool(barrier_simulated),
    }


# ── Crossing / parking / exit ────────────────────────────────────────

def confirm_entry_crossing(
    conn: sqlite3.Connection,
    visit_id: str,
    event_id: str | None = None,
    source_mode: str = "live",
    *,
    source: str | None = None,
    attempt_id: str | None = None,
    simulated: bool | None = None,
    evidence_type: str | None = None,
    commit: bool = True,
) -> dict:
    """Confirm inward crossing: hold → active, then auto-confirm parking."""
    t = now_ms()
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not visit:
        return {"ok": False, "reason": "VISIT_NOT_FOUND"}
    if visit["status"] == "active":
        return {"ok": True, "reason": "ALREADY_ACTIVE", "visit": dict(visit)}
    if visit["status"] != "hold":
        return {"ok": False, "reason": f"INVALID_STATUS_{visit['status']}"}
    if visit["assigned_bay"]:
        owner = active_visit_for_bay(
            conn, visit["assigned_bay"], exclude_visit_id=visit_id
        )
        if owner:
            flag_id = _open_bay_discrepancy(
                conn, visit["assigned_bay"], owner["id"], "BAY_OWNERSHIP_CONFLICT",
                f"Entry crossing for {visit_id} conflicts with bay owner {owner['id']}",
            )
            bump_revision(conn)
            if commit:
                conn.commit()
            return {
                "ok": False, "reason": "BAY_OWNERSHIP_CONFLICT",
                "flagId": flag_id, "ownerVisitId": owner["id"],
            }

    conn.execute(
        "UPDATE visits SET status='active', entry_at=?, entry_event_id=?, updated_at=? WHERE id=?",
        (t, event_id, t, visit_id),
    )
    conn.execute(
        """UPDATE movement_counters
           SET confirmed_entries = confirmed_entries + 1, last_updated=?
           WHERE id=1""",
        (t,),
    )
    execution_simulated = (
        source_mode in SIMULATED_SOURCE_MODES if simulated is None else bool(simulated)
    )
    crossing_evidence = evidence_type or (
        "simulated_crossing" if execution_simulated else "live_ocr"
    )
    cmd_id = _issue_gate_command(
        conn, "entrance", "lower", visit_id, source_mode,
        recognition_source=_recognition_source(source_mode, source),
        simulated=execution_simulated,
    )
    record_event(
        conn, "ENTRY_CONFIRMED", source_mode, lane="entrance", bay=visit["assigned_bay"],
        direction="inward", visit_id=visit_id,
        evidence_type=crossing_evidence,
        recognition_source=_recognition_source(source_mode, source),
        simulated=execution_simulated, attempt_id=attempt_id,
        raw={"plate": visit["vehicle_plate"], "simulated": execution_simulated,
             "evidenceType": crossing_evidence},
    )

    if conn.execute("DELETE FROM simulated_arrivals WHERE plate=?", (visit["vehicle_plate"],)).rowcount:
        record_demo_queue(conn, "entered")
    parking = None
    if _setting_bool(conn, "auto_confirm_parking", True) and visit["assigned_bay"]:
        parking = confirm_parking(
            conn, visit_id, visit["assigned_bay"],
            evidence_type="inferred_parking", source_mode=source_mode,
            commit=False, bump=False, attempt_id=attempt_id,
            simulated=execution_simulated,
        )

    bump_revision(conn)
    if commit:
        conn.commit()
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    result = {
        "ok": True,
        "visit": dict(visit),
        "gate_command": {"id": cmd_id, "command": "lower", "lane": "entrance"},
        "simulated": execution_simulated,
        "recognitionSource": _recognition_source(source_mode, source),
    }
    if parking:
        result["parking"] = parking
    return result


def confirm_parking(
    conn: sqlite3.Connection,
    visit_id: str,
    observed_bay: str,
    evidence_type: str = "camera",
    source_mode: str = "live",
    commit: bool = True,
    bump: bool = True,
    attempt_id: str | None = None,
    simulated: bool | None = None,
) -> dict:
    """Confirm a vehicle at its assigned bay, or flag a wrong-bay observation."""
    t = now_ms()
    execution_simulated = (
        source_mode in SIMULATED_SOURCE_MODES if simulated is None else bool(simulated)
    )
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not visit:
        return {"ok": False, "reason": "VISIT_NOT_FOUND"}
    if visit["status"] not in ("active", "hold"):
        return {"ok": False, "reason": f"INVALID_STATUS_{visit['status']}"}

    assigned = visit["assigned_bay"]
    if observed_bay == assigned:
        owner = active_visit_for_bay(conn, observed_bay, exclude_visit_id=visit_id)
        if owner:
            flag_id = _open_bay_discrepancy(
                conn, observed_bay, owner["id"], "BAY_OWNERSHIP_CONFLICT",
                f"Bay {observed_bay} is assigned to visit {owner['id']}; observation for {visit_id} was rejected",
            )
            record_event(
                conn, "BAY_OBSERVATION", source_mode, bay=observed_bay,
                status="discrepancy", visit_id=visit_id,
                evidence_type=evidence_type, recognition_source=_recognition_source(source_mode),
                simulated=execution_simulated, attempt_id=attempt_id,
                raw={"requested": "occupied", "ownerVisitId": owner["id"], "flagId": flag_id},
            )
            if bump:
                bump_revision(conn)
            if commit:
                conn.commit()
            return {
                "ok": True, "status": "discrepancy_flagged", "bay": observed_bay,
                "ownerVisitId": owner["id"], "flagId": flag_id,
            }
        conn.execute(
            """UPDATE visits SET observed_bay=?, parked_at=?, status='active',
               updated_at=? WHERE id=?""",
            (observed_bay, t, t, visit_id),
        )
        conn.execute(
            """UPDATE bays SET status='occupied', assigned_visit_id=?,
               last_confirmed_at=?, last_evidence_type=? WHERE bay_id=?
               AND (assigned_visit_id IS NULL OR assigned_visit_id=?)""",
            (visit_id, t, evidence_type, observed_bay, visit_id),
        )
        record_event(
            conn, "PARKING_CONFIRMED", source_mode, bay=observed_bay,
            status="occupied", visit_id=visit_id,
            evidence_type=evidence_type,
            recognition_source="inference" if evidence_type == "inferred_parking" else _recognition_source(source_mode),
            simulated=execution_simulated, attempt_id=attempt_id,
            raw={
                "plate": visit["vehicle_plate"],
                "evidence": evidence_type,
                "simulated": execution_simulated,
            },
        )
        if bump:
            bump_revision(conn)
        if commit:
            conn.commit()
        return {
            "ok": True, "status": "confirmed_parked", "bay": observed_bay,
            "simulated": execution_simulated,
        }

    flag_id = new_id()
    conn.execute(
        """INSERT INTO flags
           (id, flag_type, bay_id, visit_id, description, status, created_at)
           VALUES (?, 'WRONG_BAY', ?, ?, ?, 'open', ?)""",
        (
            flag_id, observed_bay, visit_id,
            f"Vehicle {visit['vehicle_plate']} assigned to {assigned} but observed at {observed_bay}",
            t,
        ),
    )
    flag_id2 = new_id()
    conn.execute(
        """INSERT INTO flags
           (id, flag_type, bay_id, visit_id, description, status, created_at)
           VALUES (?, 'WRONG_BAY', ?, ?, ?, 'open', ?)""",
        (
            flag_id2, assigned, visit_id,
            f"Assigned vehicle {visit['vehicle_plate']} not observed here; seen at {observed_bay}",
            t,
        ),
    )
    conn.execute(
        "UPDATE visits SET observed_bay=?, updated_at=? WHERE id=?",
        (observed_bay, t, visit_id),
    )
    # A wrong-bay observation is a discrepancy, not a licence to overwrite
    # another visit's reservation. Only unowned bays may become unknown.
    for bay_id in (observed_bay, assigned):
        conflicting_owner = active_visit_for_bay(conn, bay_id, exclude_visit_id=visit_id)
        if conflicting_owner:
            _open_bay_discrepancy(
                conn, bay_id, conflicting_owner["id"], "BAY_OWNERSHIP_CONFLICT",
                f"Wrong-bay observation at {observed_bay} conflicts with visit {conflicting_owner['id']}",
            )
            continue
        conn.execute(
            """UPDATE bays SET status='unknown', last_confirmed_at=?,
               last_evidence_type='wrong_bay' WHERE bay_id=?
               AND assigned_visit_id IS NULL""",
            (t, bay_id),
        )
    record_event(
        conn, "WRONG_BAY", source_mode, bay=observed_bay, status="unknown",
        visit_id=visit_id,
        evidence_type="bay_camera" if source_mode == "live" else _evidence_for_mode(source_mode),
        recognition_source=_recognition_source(source_mode),
        simulated=source_mode in SIMULATED_SOURCE_MODES, attempt_id=attempt_id,
        raw={"assigned": assigned, "observed": observed_bay},
    )
    if bump:
        bump_revision(conn)
    if commit:
        conn.commit()
    return {
        "ok": True, "status": "wrong_bay_flagged", "assigned": assigned,
        "observed": observed_bay, "flags": [flag_id, flag_id2],
    }


def attempt_exit(
    conn: sqlite3.Connection,
    plate: str,
    device_id: str = "CAM-EXIT",
    source_mode: str = "live",
    *,
    source: str | None = None,
    attempt_id: str | None = None,
    replay_of: str | None = None,
    source_ref: str | None = None,
    ttl_ms: int | None = None,
    barrier_simulated: bool = True,
    commit: bool = True,
) -> dict:
    """Authorize an exit: find the active visit and raise the exit barrier."""
    t = now_ms()
    plate = normalize_plate(plate)
    decision_meta = {
        "source": source, "attempt_id": attempt_id,
        "replay_of": replay_of, "source_ref": source_ref,
        "commit": commit,
    }
    if source_mode not in ALLOWED_SOURCE_MODES:
        return {"ok": False, "reason": "INVALID_SOURCE_MODE"}
    if not plate:
        return {"ok": False, "reason": "PLATE_REQUIRED"}

    owner = _active_authorization(conn, "exit")
    if owner:
        if owner["plate"] == plate:
            replay = _stored_authorization_response(owner)
            replay.update({
                "reason": "REPLAY", "duplicateOf": owner["id"],
                "domainReplay": True,
            })
            return replay
        return _record_denial(
            conn, plate, "LANE_BUSY",
            "Exit lane is busy with another active authorization; retry later",
            device_id, source_mode, "exit", **decision_meta,
        )

    visit = find_active_visit_by_plate(conn, plate)
    if not visit:
        flag_id = new_id()
        conn.execute(
            """INSERT INTO flags
               (id, flag_type, description, status, created_at)
               VALUES (?, 'UNMATCHED_EXIT', ?, 'open', ?)""",
            (flag_id, f"Exit plate {plate} does not match any active visit", t),
        )
        record_event(
            conn, "EXIT_DENIED", source_mode, device_id=device_id, lane="exit",
            status="NO_ACTIVE_VISIT",
            evidence_type=_evidence_for_mode(source_mode, source),
            recognition_source=_recognition_source(source_mode, source),
            simulated=source_mode in SIMULATED_SOURCE_MODES,
            replay_of=replay_of, source_ref=source_ref, attempt_id=attempt_id,
            raw={"plate": plate},
        )
        bump_revision(conn)
        if commit:
            conn.commit()
        return {"ok": False, "denied": True, "reason": "NO_ACTIVE_VISIT", "flag_id": flag_id}

    if visit["status"] == "hold":
        return _record_denial(
            conn, plate, "INVALID_STATUS_hold",
            "A vehicle still at the entrance hold cannot authorize an exit",
            device_id, source_mode, "exit", **decision_meta,
        )

    conn.execute(
        "UPDATE visits SET status='exiting', exit_request_at=?, updated_at=? WHERE id=?",
        (t, t, visit["id"]),
    )
    ttl = ttl_ms if ttl_ms is not None else _authorization_ttl_ms(conn)
    cmd_id = _issue_gate_command(
        conn, "exit", "raise", visit["id"], source_mode,
        recognition_source=_recognition_source(source_mode, source),
        expires_at=t + ttl, simulated=barrier_simulated,
    )
    record_event(
        conn, "EXIT_AUTHORIZED", source_mode, device_id=device_id, lane="exit",
        bay=visit["assigned_bay"], direction="outward", visit_id=visit["id"],
        evidence_type=_evidence_for_mode(source_mode, source),
        recognition_source=_recognition_source(source_mode, source),
        simulated=source_mode in SIMULATED_SOURCE_MODES,
        replay_of=replay_of, source_ref=source_ref, attempt_id=attempt_id,
        raw={"plate": plate, "simulated": source_mode in SIMULATED_SOURCE_MODES},
    )
    bump_revision(conn)
    if commit:
        conn.commit()
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit["id"],)).fetchone()
    return {
        "ok": True,
        "visit": dict(visit),
        "gate_command": {
            "id": cmd_id, "command": "raise", "lane": "exit",
            "sourceMode": source_mode,
        },
        "sourceMode": source_mode,
        "source": source or _recognition_source(source_mode),
        "evidenceType": _evidence_for_mode(source_mode, source),
        "simulated": source_mode in SIMULATED_SOURCE_MODES,
        "barrierSimulated": bool(barrier_simulated),
    }


def confirm_exit_crossing(
    conn: sqlite3.Connection,
    visit_id: str,
    event_id: str | None = None,
    source_mode: str = "live",
    *,
    source: str | None = None,
    attempt_id: str | None = None,
    simulated: bool | None = None,
    evidence_type: str | None = None,
    commit: bool = True,
) -> dict:
    """Confirm outward crossing, close the visit, and release the bay."""
    t = now_ms()
    execution_simulated = (
        source_mode in SIMULATED_SOURCE_MODES if simulated is None else bool(simulated)
    )
    crossing_evidence = evidence_type or (
        "simulated_crossing" if execution_simulated else "live_ocr"
    )
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not visit:
        return {"ok": False, "reason": "VISIT_NOT_FOUND"}
    if visit["status"] == "closed":
        return {"ok": True, "reason": "ALREADY_CLOSED", "visit": dict(visit)}
    if visit["status"] not in ("exiting", "active", "hold"):
        return {"ok": False, "reason": f"INVALID_STATUS_{visit['status']}"}
    if visit["assigned_bay"]:
        owner = active_visit_for_bay(
            conn, visit["assigned_bay"], exclude_visit_id=visit_id
        )
        if owner:
            flag_id = _open_bay_discrepancy(
                conn, visit["assigned_bay"], owner["id"], "BAY_OWNERSHIP_CONFLICT",
                f"Exit crossing for {visit_id} conflicts with bay owner {owner['id']}",
            )
            bump_revision(conn)
            if commit:
                conn.commit()
            return {
                "ok": False, "reason": "BAY_OWNERSHIP_CONFLICT",
                "flagId": flag_id, "ownerVisitId": owner["id"],
            }

    conn.execute(
        """UPDATE visits SET status='closed', exit_at=?, closed_at=?,
           exit_event_id=?, updated_at=? WHERE id=?""",
        (t, t, event_id, t, visit_id),
    )
    conn.execute(
        """UPDATE movement_counters
           SET confirmed_exits = confirmed_exits + 1, last_updated=?
           WHERE id=1""",
        (t,),
    )

    assigned_bay = visit["assigned_bay"]
    released = False
    if assigned_bay:
        conn.execute(
            "UPDATE bays SET assigned_visit_id=NULL WHERE bay_id=? AND assigned_visit_id=?",
            (assigned_bay, visit_id),
        )
        bay = conn.execute("SELECT * FROM bays WHERE bay_id=?", (assigned_bay,)).fetchone()
        if bay and bay["status"] == "held":
            conn.execute(
                """UPDATE bays SET status='free', last_confirmed_at=?,
                   last_evidence_type='hold_released' WHERE bay_id=?""",
                (t, assigned_bay),
            )
            released = True
        elif _setting_bool(conn, "auto_release_bay", True) and bay and bay["status"] == "occupied":
            evidence = "inferred_release"
            conn.execute(
                """UPDATE bays SET status='free', last_confirmed_at=?,
                   last_evidence_type=? WHERE bay_id=?""",
                (t, evidence, assigned_bay),
            )
            record_event(
                conn, "BAY_RELEASED", source_mode, lane="exit", bay=assigned_bay,
                status="free", visit_id=visit_id,
                evidence_type=evidence, recognition_source="inference",
                simulated=execution_simulated, attempt_id=attempt_id,
                raw={"plate": visit["vehicle_plate"], "evidence": evidence,
                     "simulated": execution_simulated},
            )
            released = True
        if not released and bay and bay["status"] in ("unknown", "blocked"):
            still_disputed = conn.execute(
                """SELECT 1 FROM flags WHERE bay_id=? AND status='open' LIMIT 1""",
                (assigned_bay,),
            ).fetchone()
            if not still_disputed:
                evidence = "reconciled_release"
                conn.execute(
                    """UPDATE bays SET status='free', last_confirmed_at=?,
                       last_evidence_type=? WHERE bay_id=?""",
                    (t, evidence, assigned_bay),
                )
                record_event(
                    conn, "BAY_RELEASED", source_mode, lane="exit", bay=assigned_bay,
                    status="free", visit_id=visit_id,
                    evidence_type=evidence, recognition_source="system",
                    simulated=execution_simulated, attempt_id=attempt_id,
                    raw={"plate": visit["vehicle_plate"], "evidence": evidence,
                         "simulated": execution_simulated},
                )
                released = True

    cmd_id = _issue_gate_command(
        conn, "exit", "lower", visit_id, source_mode,
        recognition_source=_recognition_source(source_mode, source),
        simulated=execution_simulated,
    )
    record_event(
        conn, "EXIT_CONFIRMED", source_mode, lane="exit", bay=assigned_bay,
        direction="outward", visit_id=visit_id,
        evidence_type=crossing_evidence,
        recognition_source=_recognition_source(source_mode, source),
        simulated=execution_simulated, attempt_id=attempt_id,
        raw={"plate": visit["vehicle_plate"], "bayReleased": released,
             "simulated": execution_simulated, "evidenceType": crossing_evidence},
    )
    bump_revision(conn)
    if commit:
        conn.commit()
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    return {
        "ok": True,
        "visit": dict(visit),
        "gate_command": {"id": cmd_id, "command": "lower", "lane": "exit"},
        "bayReleased": released,
        "simulated": execution_simulated,
        "recognitionSource": _recognition_source(source_mode, source),
    }


def cancel_hold(
    conn: sqlite3.Connection, visit_id: str, reason: str = "turn_away",
    commit: bool = True,
) -> dict:
    """Cancel a hold (turn-away or timeout) and release its bay."""
    t = now_ms()
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not visit:
        return {"ok": False, "reason": "VISIT_NOT_FOUND"}
    if visit["status"] != "hold":
        return {"ok": False, "reason": f"NOT_A_HOLD_{visit['status']}"}

    conn.execute(
        "UPDATE visits SET status='cancelled', closed_at=?, updated_at=? WHERE id=?",
        (t, t, visit_id),
    )
    assigned = visit["assigned_bay"]
    if assigned:
        cur = conn.execute(
            """UPDATE bays SET status='free', assigned_visit_id=NULL,
               last_confirmed_at=?, last_evidence_type='hold_cancelled'
               WHERE bay_id=? AND assigned_visit_id=?""",
            (t, assigned, visit_id),
        )
        if cur.rowcount == 0:
            _open_bay_discrepancy(
                conn, assigned, visit_id, "BAY_OWNERSHIP_CONFLICT",
                f"Hold {visit_id} could not release {assigned}: ownership no longer matches",
            )
    record_event(
        conn, "HOLD_CANCELLED", "test", bay=assigned, status="cancelled",
        visit_id=visit_id, evidence_type="hold_cancelled",
        recognition_source="system",
        raw={"reason": reason, "plate": visit["vehicle_plate"]},
    )
    bump_revision(conn)
    if commit:
        conn.commit()
    return {"ok": True, "reason": reason}


def confirm_bay_vacancy(
    conn: sqlite3.Connection, bay_id: str, device_id: str, source_mode: str = "live",
    *,
    evidence_type: str | None = None,
    attempt_id: str | None = None,
    commit: bool = True,
) -> dict:
    """Camera confirms a bay is vacant, but never overrides an active owner."""
    t = now_ms()
    bay = conn.execute("SELECT * FROM bays WHERE bay_id=?", (bay_id,)).fetchone()
    if not bay:
        return {"ok": False, "reason": "BAY_NOT_FOUND"}
    evidence = evidence_type or (
        "bay_camera" if source_mode == "live" else _evidence_for_mode(source_mode)
    )
    owner = active_visit_for_bay(conn, bay_id)
    if owner:
        flag_id = _open_bay_discrepancy(
            conn, bay_id, owner["id"], "BAY_STATE_CONFLICT",
            f"Vacancy observation conflicts with active visit {owner['id']} assigned to {bay_id}",
        )
        record_event(
            conn, "BAY_OBSERVATION", source_mode, device_id=device_id, bay=bay_id,
            status="discrepancy", evidence_type=evidence,
            recognition_source=_recognition_source(source_mode),
            simulated=source_mode in SIMULATED_SOURCE_MODES,
            attempt_id=attempt_id,
            raw={"requested": "free", "ownerVisitId": owner["id"], "flagId": flag_id},
        )
        bump_revision(conn)
        if commit:
            conn.commit()
        return {
            "ok": True, "bay": bay_id, "status": bay["status"],
            "flagged": True, "ownerVisitId": owner["id"], "flagId": flag_id,
        }
    conn.execute(
        """UPDATE bays SET status='free', assigned_visit_id=NULL,
           last_confirmed_at=?, last_evidence_type=? WHERE bay_id=?
           AND assigned_visit_id IS NULL""",
        (t, evidence, bay_id),
    )
    record_event(
        conn, "BAY_VACANCY", source_mode, device_id=device_id, bay=bay_id,
        status="free", evidence_type=evidence,
        recognition_source=_recognition_source(source_mode),
        simulated=source_mode in SIMULATED_SOURCE_MODES,
        attempt_id=attempt_id,
        raw={"simulated": source_mode in SIMULATED_SOURCE_MODES},
    )
    bump_revision(conn)
    if commit:
        conn.commit()
    return {"ok": True, "bay": bay_id, "status": "free"}


# ── Legacy state view-model ──────────────────────────────────────────

def _actor_for(source_mode: str) -> str:
    return {
        "live": "Camera system",
        "synthetic": "Demo kiosk (synthetic)",
        "manual": "Demo kiosk (manual entry)",
        "test": "Test harness",
        "replay": "Replay",
    }.get(source_mode, "System")


def _flag_view(row) -> dict:
    camera_flags = {"WRONG_BAY", "UNKNOWN_VEHICLE", "ENTRY_DENIED", "UNMATCHED_EXIT"}
    return {
        "id": row["id"],
        "space": row["bay_id"] or "—",
        "issue": row["flag_type"],
        "reason": row["description"],
        "at": row["created_at"],
        "status": (row["status"] or "open").upper(),
        "openedBy": "Camera system" if row["flag_type"] in camera_flags else "System",
        "resolution": row["resolution"] or "",
        "resolvedAt": row["resolved_at"],
    }


def _legacy_log(conn: sqlite3.Connection, limit: int = 1500) -> list[dict]:
    entries: list[dict] = []
    current = current_occupied(conn)

    for r in conn.execute(
        "SELECT * FROM events ORDER BY observed_at DESC LIMIT 600"
    ).fetchall():
        if r["event_type"] == "HEARTBEAT":
            continue
        try:
            raw = json.loads(r["raw_data"]) if r["raw_data"] else {}
        except (TypeError, ValueError):
            raw = {}
        plate = raw.get("plate", "")
        source_mode = r["source_mode"]
        actor = "Authorized browser OCR" if r["source_ref"]=="browser-ocr" else _actor_for(source_mode)
        event_type = r["event_type"]
        space = r["bay"] or "—"
        before, after = "—", "—"
        note = ""
        log_type = event_type

        if event_type == "ENTRY_AUTHORIZED":
            log_type, after = "ENTRY", "AUTHORIZED"
            note = f"Plate {plate}"
            if raw.get("sticker"):
                note += f" · sticker {raw['sticker']}"
            if raw.get("pass"):
                note += " · gate pass"
        elif event_type == "ENTRY_DENIED":
            log_type, after = "ENTRY_DENIED", r["status"] or "DENIED"
            note = f"Plate {plate}: {raw.get('detail', '')}".strip()
        elif event_type == "ENTRY_CONFIRMED":
            log_type, after = "ENTRY", "CROSSED"
            note = f"Plate {plate}" + (" · simulated crossing" if raw.get("simulated") else "")
        elif event_type == "EXIT_AUTHORIZED":
            log_type, after = "EXIT", "AUTHORIZED"
            note = f"Plate {plate}"
        elif event_type == "EXIT_DENIED":
            log_type, after = "EXIT_DENIED", r["status"] or "DENIED"
            note = f"Plate {plate}"
        elif event_type == "EXIT_CONFIRMED":
            log_type, after = "EXIT", "CROSSED"
            note = f"Plate {plate}" + (" · simulated crossing" if raw.get("simulated") else "")
        elif event_type == "PARKING_CONFIRMED":
            log_type, after = "PARKING", "OCCUPIED"
            note = f"Plate {plate} · {raw.get('evidence', 'camera')}"
        elif event_type == "BAY_RELEASED":
            log_type, after = "SPACE_STATUS", "available"
            note = f"Released after exit · {raw.get('evidence', '')}".strip()
        elif event_type == "BAY_VACANCY":
            log_type, after = "SPACE_STATUS", "available"
            note = "Camera vacancy confirmation"
        elif event_type == "WRONG_BAY":
            log_type, after = "DISCREPANCY_OPEN", "FLAGGED"
            note = f"Assigned {raw.get('assigned')} · observed {raw.get('observed')}"
        elif event_type == "HOLD_CANCELLED":
            log_type, after = "ENTRY", "CANCELLED"
            note = f"Plate {plate} · {raw.get('reason', '')}".strip()
        elif event_type == "MANUAL_ADJUSTMENT":
            log_type, after = "ADJUSTMENT", "APPLIED"
            note = f"Adjustment {raw.get('adjustment', 0):+d} · {raw.get('reason', '')}"
        elif event_type == "QUEUE_OBSERVATION":
            log_type, after = "CONGESTION", r["status"] or "OBSERVED"
            note = f"{raw.get('vehicleCount', '')} vehicles observed".strip()
        elif event_type == "DEMO_QUEUE":
            log_type, after = "DEMO_CONGESTION", r["status"] or "OBSERVED"
            actor = "Simulation"
            note = f"{raw.get('vehicleCount', 0)} waiting · {raw.get('action','')}"
        elif event_type.startswith("REGISTRY_"):
            actor = raw.get("actor", "Administrator")
            after = r["status"] or "updated"
            note = f"Student {raw.get('studentId','')}"
        elif event_type == "GATE_RAISE":
            log_type, after = "GATE", "RAISE"
        elif event_type == "GATE_LOWER":
            log_type, after = "GATE", "LOWER"

        count_after = (
            _count_at(conn, r["observed_at"])
            if event_type in ("ENTRY_AUTHORIZED", "ENTRY_CONFIRMED", "EXIT_CONFIRMED")
            else current
        )
        entries.append({
            "id": r["id"],
            "time": r["observed_at"],
            "type": log_type,
            "space": space,
            "before": before,
            "after": after,
            "actor": actor,
            "note": note,
            "countAfter": count_after,
            "confirmedOccupiedAfter": raw.get("confirmedOccupiedAfter"),
            "observationAt": r["observed_at"],
            "visitId": r["visit_id"],
        })

    for r in conn.execute(
        "SELECT * FROM corrections ORDER BY created_at DESC LIMIT 400"
    ).fetchall():
        entries.append({
            "id": r["id"],
            "time": r["approved_at"],
            "type": "CORRECTION",
            "space": r["bay_id"],
            "before": r["before_status"],
            "after": r["after_status"],
            "actor": "Demo Admin",
            "note": r["reason"],
            "countAfter": current,
            "observationAt": r["observed_at"],
        })

    for r in conn.execute(
        "SELECT * FROM queue_observations ORDER BY observed_at DESC LIMIT 200"
    ).fetchall():
        entries.append({
            "id": r["id"],
            "time": r["observed_at"],
            "type": "CONGESTION",
            "space": "—",
            "before": "—",
            "after": r["label"],
            "actor": "Camera system" if conn.execute("""SELECT 1 FROM events WHERE event_type='QUEUE_OBSERVATION' AND device_id=? AND observed_at=? AND source_mode='live'""",(r["device_id"],r["observed_at"])).fetchone() else "Demonstration record",
            "note": f"{r['vehicle_count']} vehicles recorded",
            "countAfter": current,
        })

    entries.sort(key=lambda e: e.get("time") or 0, reverse=True)
    return entries[:limit]


def _initial_occupied(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """SELECT bay_id FROM opening_inventory
           WHERE status_at_open='occupied' ORDER BY bay_id"""
    ).fetchall()
    if rows:
        return [r["bay_id"] for r in rows]
    cap = _capacity(conn)
    return [
        r["bay_id"] for r in conn.execute(
            """SELECT bay_id FROM bays
               WHERE display_order <= ? AND status IN ('occupied','held','unknown','blocked')
               ORDER BY bay_id""",
            (cap,),
        ).fetchall()
    ]


def build_legacy_state(conn: sqlite3.Connection, user=None) -> dict:
    """Translate the SQLite domain into the state shape used by index.html."""
    cap = _capacity(conn)
    active_ids = {
        r["bay_id"] for r in conn.execute(
            "SELECT bay_id FROM bays WHERE bay_type='student' AND display_order<=?", (cap,)
        ).fetchall()
    }
    bay_map = {}
    last_bay_at = 0
    for r in _bay_availability_rows(conn, 34):
        bay_map[r["bay_id"]] = (
            "available" if r["bay_id"] in active_ids and _bay_is_assignable(r) else "occupied"
        )
        if r["last_confirmed_at"]:
            last_bay_at = max(last_bay_at, r["last_confirmed_at"])

    expire_demo_queue(conn)
    initial = _initial_occupied(conn)
    demo_queue = current_demo_queue(conn)
    queue = demo_queue or get_latest_queue(conn)
    queue_label = queue["label"] if queue else "MODERATE"
    queue_at = queue["observed_at"] if queue else now_ms() - 5 * 60 * 1000

    verified_row = conn.execute(
        "SELECT MAX(verified_at) AS t FROM opening_inventory"
    ).fetchone()
    last_verified = verified_row["t"] if verified_row and verified_row["t"] else None

    try:
        pilot = json.loads(_setting(conn, "pilot_notes", "{}"))
        if not isinstance(pilot, dict):
            pilot = {}
    except (TypeError, ValueError):
        pilot = {}
    for key in ("accuracy", "timeliness", "correction", "queue", "usability", "waiting"):
        pilot.setdefault(key, None)

    queue_history = [
        {"at": r["observed_at"], "value": r["label"]}
        for r in conn.execute(
            "SELECT observed_at, label FROM queue_observations ORDER BY observed_at ASC LIMIT 500"
        ).fetchall()
    ]

    state = {
        "version": 4,
        "capacity": cap,
        "registryApproved": _setting_bool(conn, "registry_approved", False),
        "threshold": _setting_int(conn, "threshold", 80),
        "staleMinutes": _setting_int(conn, "stale_minutes", 60),
        "queueStaleMinutes": _setting_int(conn, "queue_stale_minutes", 45),
        "bay": bay_map,
        "bayCounts": compute_bay_counts(conn),
        "initialOccupied": initial,
        "facility": _setting(conn, "facility", "OPEN"),
        "queue": queue_label,
        "queueAt": queue_at,
        "queueSource": "simulation" if demo_queue else "camera_observation",
        "queueDemonstration": bool(queue and queue.get("source")=="demonstration_record"),
        "queueCount": queue["vehicle_count"] if queue else None,
        "queueSimulationEnabled": demo_queue is not None,
        "notice": _setting(conn, "notice", ""),
        "lastBayAt": last_bay_at or now_ms() - 2 * 60 * 1000,
        "lastVerifiedAt": last_verified or now_ms() - 30 * 60 * 1000,
        "shift": True,
        "flags": [
            _flag_view(r)
            for r in conn.execute("SELECT * FROM flags ORDER BY created_at DESC LIMIT 500").fetchall()
        ],
        "log": _legacy_log(conn),
        "pilot": pilot,
        "queueHistory": queue_history,
        "revision": current_revision(conn),
        "notes": "",
    }

    if user is not None and user["role"] == "student":
        keys = (
            "version", "capacity", "registryApproved", "threshold", "staleMinutes",
            "queueStaleMinutes", "bay", "bayCounts", "facility", "queue", "queueAt",
            "queueSource", "queueCount", "queueSimulationEnabled", "myQueued", "queueDemonstration",
            "notice", "lastBayAt", "lastVerifiedAt", "revision", "myVisit", "myPass",
        )
        student = find_student_by_account(conn, user["id"])
        if student:
            state["myQueued"] = bool(conn.execute("SELECT 1 FROM simulated_arrivals WHERE student_id=? AND expires_at>?",
                                                  (student["id"],now_ms())).fetchone())
            visit = find_active_visit_for_student(conn, student["id"])
            if visit:
                state["myVisit"] = {
                    "id": visit["id"],
                    "plate": visit["vehicle_plate"],
                    "status": visit["status"],
                    "bay": visit["assigned_bay"],
                    "zone": ZONE_FOR_BAY.get(visit["assigned_bay"], ""),
                    "holdAt": visit["hold_at"],
                    "entryAt": visit["entry_at"],
                    "parkedAt": visit["parked_at"],
                    "exitRequestAt": visit["exit_request_at"],
                }
            else:
                state["myVisit"] = None
            gate_pass = conn.execute(
                """SELECT * FROM gate_passes
                   WHERE student_id=? AND used_at IS NULL AND expires_at > ?
                   ORDER BY created_at DESC LIMIT 1""",
                (student["id"], now_ms()),
            ).fetchone()
            state["myPass"] = (
                {"code": gate_pass["code"], "expiresAt": gate_pass["expires_at"]}
                if gate_pass else None
            )
        else:
            state["myVisit"] = None
            state["myPass"] = None
        return {"revision": state["revision"], "state": {k: state[k] for k in keys if k in state}}

    state["activeVisits"] = [
        dict(r) for r in conn.execute(
            """SELECT * FROM visits WHERE status NOT IN ('closed','cancelled')
               ORDER BY created_at DESC LIMIT 100"""
        ).fetchall()
    ]
    state["gate"] = {
        "entrance": build_gate_state(conn, "entrance"),
        "exit": build_gate_state(conn, "exit"),
    }
    return {"revision": state["revision"], "state": state}


def _validate_legacy_state(state) -> None:
    if not isinstance(state, dict) or state.get("version") != 4:
        raise StateError("Invalid state version")
    cap = state.get("capacity")
    if type(cap) is not int or not 1 <= cap <= 34:
        raise StateError("Capacity must be an integer between 1 and 34")
    bays = state.get("bay")
    if not isinstance(bays, dict):
        raise StateError("Bay map missing")
    for i in range(1, 35):
        bay_id = f"S-{i:02d}"
        if bays.get(bay_id) not in ("occupied", "available"):
            raise StateError(f"Invalid status for {bay_id}")
    if not isinstance(state.get("flags"), list) or not isinstance(state.get("log"), list):
        raise StateError("Flags and log must be lists")


def apply_legacy_state(
    conn: sqlite3.Connection, user, incoming: dict, expected_revision
) -> dict:
    """Compatibility adapter for the existing Student/Admin UI.

    The UI still submits a full state document. Only administrator-safe
    inventory, settings, discrepancy and pilot fields are translated into
    audited domain changes. Visits, gate commands and entry authorization are
    never writable through this endpoint.
    """
    if user["role"] != "admin":
        raise StateError("Administrator access required", 403)
    _validate_legacy_state(incoming)
    if expected_revision is not None and int(expected_revision) != current_revision(conn):
        raise StateError("Another window changed the data. Latest record loaded.", 409)

    current = build_legacy_state(conn, user)["state"]
    t = now_ms()
    changed = False

    # ── Settings ──────────────────────────────────────────────────────
    new_cap = incoming["capacity"]
    if new_cap != current["capacity"]:
        blocked = conn.execute(
            """SELECT bay_id FROM bays
               WHERE display_order > ? AND status IN ('occupied','held')
               ORDER BY display_order""",
            (new_cap,),
        ).fetchall()
        if blocked:
            raise StateError(
                "Cannot deactivate occupied or held spaces: "
                + ", ".join(r["bay_id"] for r in blocked), 409
            )
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('capacity', ?)",
            (str(new_cap),),
        )
        changed = True

    for key, allowed, cast in (
        ("threshold", range(1, 100), int),
        ("staleMinutes", range(1, 1441), int),
        ("queueStaleMinutes", range(1, 1441), int),
    ):
        value = incoming.get(key)
        if value is None or value == current.get(key):
            continue
        try:
            value = cast(value)
        except (TypeError, ValueError):
            raise StateError(f"Invalid {key}")
        if value not in allowed:
            raise StateError(f"Invalid {key}")
        setting_key = {
            "threshold": "threshold",
            "staleMinutes": "stale_minutes",
            "queueStaleMinutes": "queue_stale_minutes",
        }[key]
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (setting_key, str(value)),
        )
        changed = True

    facility = incoming.get("facility")
    if facility in ("OPEN", "CLOSED") and facility != current["facility"]:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('facility', ?)",
            (facility,),
        )
        changed = True

    notice = str(incoming.get("notice", ""))[:400]
    if notice != current["notice"]:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('notice', ?)",
            (notice,),
        )
        changed = True

    approved = bool(incoming.get("registryApproved"))
    if approved != current["registryApproved"]:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('registry_approved', ?)",
            ("true" if approved else "false",),
        )
        changed = True

    # ── Bay inventory corrections ─────────────────────────────────────
    reasons = {}
    for entry in incoming.get("log", [])[:80]:
        if (
            isinstance(entry, dict)
            and entry.get("type") in ("CORRECTION", "SPACE_STATUS", "VERIFICATION")
            and entry.get("space") in incoming["bay"]
        ):
            reasons.setdefault(entry["space"], str(entry.get("note") or "Administrator correction")[:400])

    for i in range(1, new_cap + 1):
        bay_id = f"S-{i:02d}"
        before = current["bay"][bay_id]
        after = incoming["bay"][bay_id]
        if before == after:
            continue
        before_db = conn.execute(
            "SELECT status, assigned_visit_id FROM bays WHERE bay_id=?", (bay_id,)
        ).fetchone()
        after_db = "occupied" if after == "occupied" else "free"
        reason = reasons.get(bay_id, "Administrator correction from the live dashboard")
        owner = active_visit_for_bay(conn, bay_id)
        if owner and after_db != _expected_bay_status_for_visit(owner):
            # Keep the authoritative bay state intact; record the attempted
            # release as a discrepancy tied to the actual visit owner.
            _open_bay_discrepancy(
                conn, bay_id, owner["id"], "MANUAL_RELEASE_ACTIVE_VISIT",
                f"Admin marked {bay_id} {after} while visit {owner['id']} is still active",
            )
            record_event(
                conn, "SPACE_STATUS", "manual", bay=bay_id,
                status=before_db["status"],
                raw={"before": before_db["status"], "after": after,
                     "reason": reason, "actor": user["name"], "rejected": True,
                     "visitId": owner["id"]},
            )
            changed = True
            continue
        conn.execute(
            """INSERT INTO corrections
               (id, bay_id, before_status, after_status, reason, observed_at,
                approver_id, approved_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (new_id(), bay_id, before_db["status"], after_db, reason, t,
             user["id"], t, t),
        )
        conn.execute(
            """UPDATE bays SET status=?, last_confirmed_at=?,
               last_evidence_type='admin_correction' WHERE bay_id=?""",
            (after_db, t, bay_id),
        )
        if after_db == "free" and not owner and before_db["assigned_visit_id"]:
            conn.execute(
                """UPDATE bays SET assigned_visit_id=NULL WHERE bay_id=?
                   AND (assigned_visit_id IS NULL OR assigned_visit_id NOT IN
                        (SELECT id FROM visits WHERE status IN ('hold','active','exiting','review')))""",
                (bay_id,),
            )
        record_event(
            conn, "SPACE_STATUS", "manual", bay=bay_id, status=after_db,
            raw={"before": before_db["status"], "after": after_db, "reason": reason,
                 "actor": user["name"]},
        )
        changed = True

    # ── Discrepancy reports ───────────────────────────────────────────
    current_flags = {f["id"]: f for f in current["flags"]}
    incoming_flags = {f.get("id"): f for f in incoming.get("flags", []) if isinstance(f, dict)}
    for flag_id, flag in incoming_flags.items():
        if not flag_id or flag_id in current_flags:
            continue
        bay_id = flag.get("space") if flag.get("space") in incoming["bay"] else None
        conn.execute(
            """INSERT OR IGNORE INTO flags
               (id, flag_type, bay_id, description, status, created_at)
               VALUES (?, ?, ?, ?, 'open', ?)""",
            (flag_id, str(flag.get("issue") or "LEGACY")[:80], bay_id,
             str(flag.get("reason") or "Discrepancy reported from dashboard")[:1000],
             int(flag.get("at") or t)),
        )
        changed = True
    for flag_id, flag in incoming_flags.items():
        old = current_flags.get(flag_id)
        if not old:
            continue
        new_status = str(flag.get("status") or "").upper()
        if old["status"] == "OPEN" and new_status == "RESOLVED":
            if old.get("issue") == "MANUAL_RELEASE_ACTIVE_VISIT" and old.get("space") != "—":
                active_owner = active_visit_for_bay(conn, old["space"])
                if active_owner:
                    continue
            conn.execute(
                """UPDATE flags SET status='resolved', resolved_at=?,
                   resolver_id=?, resolution=? WHERE id=? AND status='open'""",
                (t, user["id"], str(flag.get("resolution") or "")[:1000], flag_id),
            )
            record_event(
                conn, "DISCREPANCY_RESOLVED", "manual",
                status="resolved", raw={"flagId": flag_id,
                                        "resolution": flag.get("resolution", "")},
            )
            changed = True

    # ── Entrance congestion observation ───────────────────────────────
    queue = incoming.get("queue")
    if queue in ("LOW", "MODERATE", "HEAVY") and queue != current["queue"]:
        cam = conn.execute("SELECT id FROM camera_devices WHERE id='CAM-QUEUE'").fetchone()
        if not cam:
            raise StateError("Queue camera is not registered", 503)
        conn.execute(
            """INSERT INTO queue_observations
               (id, device_id, vehicle_count, label, observed_at, dwell_window_ms)
               VALUES (?, 'CAM-QUEUE', ?, ?, ?, 0)""",
            (new_id(), {"LOW": 1, "MODERATE": 3, "HEAVY": 5}[queue], queue, t),
        )
        record_event(
            conn, "QUEUE_OBSERVATION", "manual", device_id="CAM-QUEUE",
            lane="entrance", status=queue,
            raw={"vehicleCount": {"LOW": 1, "MODERATE": 3, "HEAVY": 5}[queue],
                 "label": queue, "actor": user["name"]},
        )
        changed = True

    # ── Opening inventory and pilot notes ─────────────────────────────
    initial = incoming.get("initialOccupied")
    if isinstance(initial, list) and initial != current["initialOccupied"]:
        valid = {f"S-{i:02d}" for i in range(1, 35)}
        for bay_id in valid:
            status = "occupied" if bay_id in initial else "free"
            conn.execute(
                """INSERT OR REPLACE INTO opening_inventory
                   (bay_id, status_at_open, verified_by, verified_at)
                   VALUES (?, ?, ?, ?)""",
                (bay_id, status, user["id"], t),
            )
        changed = True

    pilot = incoming.get("pilot")
    if isinstance(pilot, dict):
        normalized = {k: (str(v)[:400] if v not in (None, "") else None) for k, v in pilot.items()}
        if normalized != current.get("pilot"):
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('pilot_notes', ?)",
                (json.dumps(normalized),),
            )
            changed = True

    if changed:
        bump_revision(conn)
        conn.commit()
    return build_legacy_state(conn, user)


# ── Gate state helpers ───────────────────────────────────────────────

def _command_view(row) -> dict:
    keys = row.keys()
    mode = row["source_mode"] if "source_mode" in keys else "live"
    # `simulated` describes physical execution. It is independent of the
    # recognition source: a live OCR read may drive a simulated barrier.
    simulated = (
        bool(row["simulated"]) if "simulated" in keys
        else mode in SIMULATED_SOURCE_MODES
    )
    view = {
        "id": row["id"],
        "lane": row["lane"],
        "command": row["command"],
        "visitId": row["visit_id"],
        "authorizationId": row["authorization_id"] if "authorization_id" in keys else None,
        "sourceMode": mode,
        "recognitionSource": row["recognition_source"] if "recognition_source" in keys else mode,
        "issuedAt": row["issued_at"],
        "expiresAt": row["expires_at"] if "expires_at" in keys else None,
        "ackAt": row["ack_at"],
        "status": row["status"] if "status" in keys else "active",
        "simulated": simulated,
    }
    return view


def _pending_commands(conn: sqlite3.Connection, lane: str) -> list:
    """Pending commands that still belong to a live visit."""
    return conn.execute(
        """SELECT g.* FROM gate_commands g
           LEFT JOIN visits v ON g.visit_id=v.id
           WHERE g.lane=? AND g.ack_at IS NULL AND g.status='active'
             AND (g.visit_id IS NULL OR v.status NOT IN ('closed','cancelled'))
           ORDER BY g.issued_at ASC""",
        (lane,),
    ).fetchall()


def _expire_gate_state(conn: sqlite3.Connection, lane: str | None = None) -> bool:
    """Expire stale state and deterministically recover the affected lane.

    An expired approval invalidates its raise command, closes the simulated
    barrier, releases an entrance hold or makes an exit retryable, and records
    one recovery event. Other lanes and unrelated authorizations are untouched.
    """
    t = now_ms()
    changed = False
    where = " AND lane=?" if lane else ""
    args = (t, lane) if lane else (t,)
    stale = conn.execute(
        f"""SELECT * FROM gate_authorizations
            WHERE decision='approved' AND status IN ('pending','acknowledged')
              AND expires_at IS NOT NULL AND expires_at < ?{where}""",
        args,
    ).fetchall()
    for auth in stale:
        conn.execute(
            """UPDATE gate_authorizations SET status='expired' WHERE id=?""",
            (auth["id"],),
        )
        conn.execute(
            """UPDATE gate_commands SET status='expired'
               WHERE authorization_id=? AND status IN ('active','acknowledged')""",
            (auth["id"],),
        )
        raise_cmd = conn.execute(
            """SELECT * FROM gate_commands
               WHERE authorization_id=? AND command='raise'
               ORDER BY issued_at DESC LIMIT 1""",
            (auth["id"],),
        ).fetchone()
        keys = raise_cmd.keys() if raise_cmd is not None else {}
        simulated = (
            bool(raise_cmd["simulated"]) if "simulated" in keys
            else auth["source_mode"] in SIMULATED_SOURCE_MODES
        )
        meta = json.loads(auth["raw_data"] or "{}")
        if not meta.get("recoveryAt"):
            meta["recoveryAt"] = t
            meta["recoveryReason"] = "AUTHORIZATION_EXPIRED"
            conn.execute(
                "UPDATE gate_authorizations SET raw_data=? WHERE id=?",
                (json.dumps(meta, default=str), auth["id"]),
            )
            visit_action = "none"
            if auth["visit_id"]:
                visit = conn.execute(
                    "SELECT * FROM visits WHERE id=?", (auth["visit_id"],)
                ).fetchone()
                if visit and auth["lane"] == "entrance" and visit["status"] == "hold":
                    cancel_hold(conn, visit["id"], "authorization_expired", commit=False)
                    visit_action = "hold_released"
                elif visit and auth["lane"] == "exit" and visit["status"] == "exiting":
                    conn.execute(
                        """UPDATE visits SET status='active', exit_request_at=NULL,
                           updated_at=? WHERE id=?""",
                        (t, visit["id"]),
                    )
                    visit_action = "exit_retry"
            lower_id = _issue_gate_command(
                conn, auth["lane"], "lower", auth["visit_id"], auth["source_mode"],
                recognition_source="system", simulated=simulated,
                raw={"recoveryOf": auth["id"]},
            )
            conn.execute(
                """UPDATE gate_commands SET status='completed', ack_at=? WHERE id=?""",
                (t, lower_id),
            )
            already_logged = conn.execute(
                """SELECT 1 FROM events
                   WHERE event_type='GATE_RECOVERY' AND attempt_id=? LIMIT 1""",
                (auth["id"],),
            ).fetchone()
            if not already_logged:
                record_event(
                    conn, "GATE_RECOVERY", auth["source_mode"], lane=auth["lane"],
                    visit_id=auth["visit_id"], status="recovered",
                    evidence_type="expiry_recovery", recognition_source="system",
                    simulated=simulated, attempt_id=auth["id"],
                    raw={
                        "authorizationId": auth["id"], "visitAction": visit_action,
                        "barrierCommandId": lower_id, "simulated": simulated,
                    },
                )
        changed = True
    cur = conn.execute(
        """UPDATE gate_commands SET status='expired'
           WHERE status='active' AND expires_at IS NOT NULL AND expires_at < ?"""
        + (" AND lane=?" if lane else ""),
        args,
    )
    if cur.rowcount:
        changed = True
    timeout_ms = _setting_int(conn, "hold_timeout_seconds", 900) * 1000
    for hold in conn.execute(
        "SELECT id FROM visits WHERE status='hold' AND hold_at IS NOT NULL AND hold_at < ?",
        (t - timeout_ms,),
    ).fetchall():
        cancel_hold(conn, hold["id"], "hold_timeout", commit=False)
        changed = True
    if changed:
        bump_revision(conn)
        conn.commit()
    return changed


def _authorization_view(conn: sqlite3.Connection, row) -> dict:
    student = None
    visit = None
    if row["student_id"]:
        s = conn.execute(
            "SELECT id, student_id FROM students WHERE id=?", (row["student_id"],)
        ).fetchone()
        if s:
            student = {"id": s["id"], "studentId": s["student_id"]}
    if row["visit_id"]:
        v = conn.execute("SELECT * FROM visits WHERE id=?", (row["visit_id"],)).fetchone()
        if v:
            visit = {"id": v["id"], "status": v["status"], "bay": v["assigned_bay"]}
    command = conn.execute(
        """SELECT * FROM gate_commands WHERE authorization_id=?
           AND command='raise' ORDER BY issued_at DESC LIMIT 1""",
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "authorizationId": row["id"],
        "requestId": row["request_key"],
        "lane": row["lane"],
        "decision": row["decision"],
        "reason": row["reason"],
        "detail": row["detail"],
        "plate": row["plate"],
        "sourceMode": row["source_mode"],
        "source": row["source"],
        "evidenceType": row["evidence_type"],
        "recognitionSource": row["source"],
        # `simulated` here classifies the plate-decision evidence. Barrier and
        # crossing simulation are reported separately in the command views.
        "simulated": bool(row["source_mode"] in SIMULATED_SOURCE_MODES),
        "barrierSimulated": bool(command["simulated"]) if command and "simulated" in command.keys() else False,
        "status": row["status"],
        "issuedAt": row["issued_at"],
        "expiresAt": row["expires_at"],
        "ackAt": row["ack_at"],
        "crossingAt": row["crossing_at"],
        "visitId": row["visit_id"],
        "bay": visit["bay"] if visit else None,
        "student": student,
        "display": row["display"],
        "commandId": command["id"] if command else None,
        "commandStatus": command["status"] if command else None,
    }


def record_authorization(
    conn: sqlite3.Connection,
    request_key: str,
    lane: str,
    plate: str,
    result: dict,
    *,
    source_mode: str,
    source: str,
    evidence_type: str,
    device_id: str | None = None,
    confidence: float | None = None,
    observed_at: int | None = None,
    replay_of: str | None = None,
    source_ref: str | None = None,
    ttl_ms: int | None = None,
    barrier_simulated: bool = True,
    commit: bool = True,
) -> tuple[dict, bool]:
    """Persist one authoritative decision per request key.

    A repeated request key is transport idempotency. A new event ID for the
    same active plate/lane is a domain repeat: it keeps its own identity, maps
    to the existing authorization and never reissues a barrier command.
    """
    # A domain repeat is a new observation of an already-approved plate/lane.
    # It keeps the original evidence and approval, but is mapped under its own
    # event key below; transport-level provenance is validated only for new
    # decisions.
    if not result.get("domainReplay"):
        if result.get("sourceMode") not in (None, source_mode):
            raise StateError("Authorization provenance does not match the request", 409)
        if result.get("source") not in (None, source):
            raise StateError("Authorization source does not match the request", 409)
        if result.get("evidenceType") not in (None, evidence_type):
            raise StateError("Authorization evidence does not match the request", 409)

    existing = conn.execute(
        "SELECT * FROM gate_authorizations WHERE request_key=?", (request_key,)
    ).fetchone()
    if existing:
        if (existing["lane"], existing["plate"], existing["source_mode"],
                existing["source"], existing["evidence_type"]) != (
                lane, plate, source_mode, source, evidence_type):
            raise StateError("Request key reused with a different authorization", 409)
        return json.loads(existing["response_json"]), False

    t = now_ms()
    ttl = ttl_ms if ttl_ms is not None else _authorization_ttl_ms(conn)
    decision = "approved" if result.get("ok") else "denied"
    visit = result.get("visit") or {}
    visit_id = visit.get("id")
    student = result.get("student") or {}
    student_id = student.get("id")
    bay = result.get("bay") or visit.get("assigned_bay")

    raw_data = {
        "reason": result.get("reason"),
        "detail": result.get("detail"),
        "bay": bay,
        "commandId": (result.get("gate_command") or {}).get("id"),
        "replayOf": replay_of,
        "sourceRef": source_ref,
    }
    if decision == "approved":
        owner = _active_authorization(conn, lane)
        if owner:
            if result.get("domainReplay"):
                compatible = (
                    owner["plate"] == plate
                    and (not visit_id or owner["visit_id"] == visit_id)
                )
            else:
                compatible = (
                    owner["plate"] == plate
                    and owner["source_mode"] == source_mode
                    and owner["source"] == source
                    and owner["evidence_type"] == evidence_type
                    and (not visit_id or owner["visit_id"] == visit_id)
                )
            if not compatible:
                raise StateError(
                    f"{lane.capitalize()} lane is busy with another active authorization",
                    409,
                )
            conn.execute(
                """INSERT OR IGNORE INTO gate_authorization_events
                   (event_key, authorization_id, event_type, lane, plate,
                    source_mode, source, device_id, confidence, observed_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (request_key, owner["id"], "PLATE_READ", lane, plate, source_mode,
                 source, device_id, confidence, observed_at, t),
            )
            response = _stored_authorization_response(owner)
            response.update({
                "requestId": request_key, "replayEventId": request_key,
                "authorizationId": owner["id"],
                "reason": "REPLAY", "duplicateOf": owner["id"],
                "domainReplay": True,
                "barrierSimulated": bool(
                    result.get("barrierSimulated",
                               response.get("barrierSimulated", True))
                ),
            })
            bump_revision(conn)
            if commit:
                conn.commit()
            return response, False

    expires_at = t + ttl
    status = "pending" if decision == "approved" else "cancelled"
    auth_id = new_id()
    display = str(result.get("display") or (
        f"Approved · {plate}" + (f" · slot {bay}" if bay else "")
        if decision == "approved"
        else f"Denied · {result.get('reason', 'UNKNOWN')}"
    ))[:300]
    response = dict(result)
    response.update({
        "authorizationId": auth_id,
        "requestId": request_key,
        "lane": lane,
        "plate": plate,
        "decision": decision,
        "display": display,
        "sourceMode": source_mode,
        "source": source,
        "evidenceType": evidence_type,
        "expiresAt": expires_at,
        "observedAt": observed_at,
        "simulated": source_mode in SIMULATED_SOURCE_MODES,
        "barrierSimulated": bool(barrier_simulated),
    })
    try:
        conn.execute(
            """INSERT INTO gate_authorizations
               (id, request_key, lane, plate, student_id, visit_id, decision,
                reason, detail, source_mode, source, evidence_type, device_id,
                confidence, observed_at, issued_at, expires_at, status, display,
                response_json, raw_data)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                auth_id, request_key, lane, plate, student_id, visit_id, decision,
                str(result.get("reason") or ""), str(result.get("detail") or "")[:400],
                source_mode, source, evidence_type, device_id, confidence, observed_at,
                t, expires_at, status, display,
                json.dumps(response, ensure_ascii=False, default=str),
                json.dumps(raw_data, default=str),
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise StateError(
            f"{lane.capitalize()} lane is busy with another active authorization", 409
        ) from exc
    cmd_id = (result.get("gate_command") or {}).get("id")
    if cmd_id:
        conn.execute(
            """UPDATE gate_commands
               SET authorization_id=?, status=?, expires_at=?, recognition_source=?,
                   simulated=?, raw_data=? WHERE id=?""",
            (
                auth_id, "active" if decision == "approved" else "cancelled",
                expires_at, source, 1 if barrier_simulated else 0,
                json.dumps(raw_data, default=str), cmd_id,
            ),
        )
    row = conn.execute(
        "SELECT * FROM gate_authorizations WHERE id=?", (auth_id,)
    ).fetchone()
    conn.execute(
        """INSERT OR IGNORE INTO gate_authorization_events
           (event_key, authorization_id, event_type, lane, plate,
            source_mode, source, device_id, confidence, observed_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (request_key, auth_id, "PLATE_READ", lane, plate, source_mode,
         source, device_id, confidence, observed_at, t),
    )
    bump_revision(conn)
    if commit:
        conn.commit()
    return response, True


def _authorization_http_status(response: dict) -> int:
    """Domain denials stay 200; a lane conflict is a controlled 409."""
    return 409 if response.get("reason") == "LANE_BUSY" else 200


def ack_command(conn: sqlite3.Connection, command_id: str) -> dict:
    """Acknowledge a raise command once; repeated acks replay safely."""
    t = now_ms()
    row = conn.execute(
        "SELECT * FROM gate_commands WHERE id=?", (command_id,)
    ).fetchone()
    if not row:
        raise StateError("Command not found", 404)
    mode = row["source_mode"] if "source_mode" in row.keys() else "live"
    if row["expires_at"] is not None and row["expires_at"] < t:
        conn.execute(
            "UPDATE gate_commands SET status='expired' WHERE id=?", (command_id,)
        )
        auth_id = row["authorization_id"] if "authorization_id" in row.keys() else None
        if auth_id:
            conn.execute(
                """UPDATE gate_authorizations SET status='expired'
                   WHERE id=? AND status IN ('pending','acknowledged')""",
                (auth_id,),
            )
        conn.commit()
        raise StateError("Command has expired", 409)
    if row["ack_at"] is not None:
        return {"ok": True, "command": _command_view(row), "reason": "ALREADY_ACKNOWLEDGED"}
    if row["command"] != "raise":
        raise StateError("Only a raise command can be acknowledged here", 409)
    auth = conn.execute(
        "SELECT * FROM gate_authorizations WHERE id=?", (row["authorization_id"],)
    ).fetchone() if row["authorization_id"] else None
    if not auth or auth["decision"] != "approved" or auth["status"] == "expired":
        raise StateError("Command has no approved authorization", 409)
    if auth["expires_at"] < t or auth["status"] not in ("pending", "acknowledged"):
        raise StateError("Authorization is no longer pending", 409)
    conn.execute(
        "UPDATE gate_commands SET ack_at=?, status='acknowledged' WHERE id=?",
        (t, command_id),
    )
    conn.execute(
        """UPDATE gate_authorizations SET ack_at=?, status='acknowledged'
           WHERE id=? AND status='pending'""",
        (t, auth["id"]),
    )
    already_logged = conn.execute(
        "SELECT 1 FROM events WHERE event_type='GATE_RAISE' AND attempt_id=? LIMIT 1",
        (command_id,),
    ).fetchone()
    if not already_logged:
        simulated = (
            bool(row["simulated"]) if "simulated" in row.keys()
            else mode in SIMULATED_SOURCE_MODES
        )
        record_event(
            conn, "GATE_RAISE", mode, lane=row["lane"], visit_id=row["visit_id"],
            evidence_type="simulated_barrier" if simulated else "barrier_ack",
            recognition_source=row["recognition_source"] if "recognition_source" in row.keys() else _recognition_source(mode),
            simulated=simulated, attempt_id=command_id,
            raw={"commandId": command_id, "acknowledged": True},
        )
    bump_revision(conn)
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM gate_commands WHERE id=?", (command_id,)
    ).fetchone()
    return {"ok": True, "command": _command_view(updated)}


def cross_with_authorization(
    conn: sqlite3.Connection,
    *,
    visit_id: str,
    direction: str,
    simulated: bool,
    authorization_id: str,
    source_mode: str,
    source: str,
    attempt_id: str | None = None,
    replay_of: str | None = None,
    source_ref: str | None = None,
    commit: bool = True,
) -> dict:
    """Apply a crossing only for its acknowledged, legal authorization."""
    t = now_ms()
    auth = conn.execute(
        "SELECT * FROM gate_authorizations WHERE id=?", (authorization_id,)
    ).fetchone()
    if not auth:
        raise StateError("authorizationId not found", 404)
    if auth["source_mode"] != source_mode or auth["source"] != source:
        raise StateError("Crossing provenance does not match the authorization", 409)
    auth_meta = json.loads(auth["raw_data"] or "{}")
    if replay_of and auth_meta.get("replayOf") not in (None, replay_of):
        raise StateError("Replay reference does not match the authorization", 409)
    if source_ref and auth_meta.get("sourceRef") not in (None, source_ref):
        raise StateError("Source reference does not match the authorization", 409)
    expected_lane = "entrance" if direction == "inward" else "exit"
    if auth["lane"] != expected_lane:
        raise StateError("Authorization lane does not match direction", 409)
    if auth["visit_id"] != visit_id:
        raise StateError("Authorization does not belong to this visit", 409)
    if auth["decision"] != "approved" or auth["status"] == "expired":
        raise StateError("Authorization was not approved", 409)
    if auth["expires_at"] < t:
        conn.execute(
            """UPDATE gate_authorizations SET status='expired' WHERE id=?""",
            (auth["id"],),
        )
        conn.execute(
            """UPDATE gate_commands SET status='expired'
               WHERE authorization_id=? AND status IN ('active','acknowledged')""",
            (auth["id"],),
        )
        if commit:
            conn.commit()
        raise StateError("Authorization has expired", 409)
    if auth["status"] == "crossed":
        stored = json.loads(auth["raw_data"] or "{}")
        stored = dict(stored)
        stored["reason"] = "ALREADY_CROSSED"
        stored["authorizationId"] = auth["id"]
        stored["ok"] = stored.get("ok", True)
        return stored
    if auth["status"] != "acknowledged" or auth["ack_at"] is None:
        raise StateError("Barrier raise has not been acknowledged", 409)
    raise_command = conn.execute(
        """SELECT * FROM gate_commands
           WHERE authorization_id=? AND command='raise' ORDER BY issued_at DESC LIMIT 1""",
        (auth["id"],),
    ).fetchone()
    if not raise_command or raise_command["ack_at"] is None:
        raise StateError("Barrier raise command is not acknowledged", 409)
    visit = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not visit:
        raise StateError("Visit not found", 404)
    legal_status = "hold" if direction == "inward" else "exiting"
    if visit["status"] != legal_status:
        raise StateError(f"Visit must be {legal_status} to cross", 409)

    kwargs = {
        "source": source, "attempt_id": attempt_id or auth["id"],
        "simulated": simulated, "commit": False,
        "evidence_type": "simulated_crossing" if simulated else "live_ocr",
    }
    if direction == "inward":
        result = confirm_entry_crossing(
            conn, visit_id, event_id=attempt_id, source_mode=source_mode, **kwargs
        )
    else:
        result = confirm_exit_crossing(
            conn, visit_id, event_id=attempt_id, source_mode=source_mode, **kwargs
        )
    if not result.get("ok"):
        raise StateError(result.get("reason", "CROSSING_FAILED"), 409)

    result["authorizationId"] = auth["id"]
    result["simulated"] = simulated
    conn.execute(
        """UPDATE gate_authorizations
           SET status='crossed', crossing_at=?, raw_data=? WHERE id=?""",
        (t, json.dumps(result, default=str), auth["id"]),
    )
    conn.execute(
        """UPDATE gate_commands SET status='completed',
           ack_at=COALESCE(ack_at, ?) WHERE authorization_id=? AND command='raise'""",
        (t, auth["id"]),
    )
    lower_id = (result.get("gate_command") or {}).get("id")
    if lower_id:
        conn.execute(
            """UPDATE gate_commands SET status='completed',
               ack_at=COALESCE(ack_at, ?) WHERE id=?""",
            (t, lower_id),
        )
    bump_revision(conn)
    if commit:
        conn.commit()
    return result


def build_gate_state(conn: sqlite3.Connection, lane: str) -> dict:
    """Return separated, authoritative views of one gate lane.

    Recognition decisions, actionable approvals, barrier commands, the command
    queue and history are deliberately distinct. A later denial must never
    hide or disable an earlier valid approval.
    """
    if lane not in ("entrance", "exit"):
        raise StateError("Lane must be entrance or exit")
    _expire_gate_state(conn, lane)
    t = now_ms()
    queue = _pending_commands(conn, lane)

    actionable_row = conn.execute(
        """SELECT * FROM gate_authorizations
           WHERE lane=? AND decision='approved'
             AND status IN ('pending','acknowledged') AND expires_at>=?
           ORDER BY CASE status
                      WHEN 'pending' THEN 0
                      ELSE 1 END,
                    issued_at DESC LIMIT 1""",
        (lane, t),
    ).fetchone()
    # Equal millisecond timestamps are possible for consecutive reads.
    # The SQLite insertion order breaks ties without changing lane ownership.
    latest_decision_row = conn.execute(
        """SELECT * FROM gate_authorizations WHERE lane=?
           ORDER BY issued_at DESC, rowid DESC LIMIT 1""",
        (lane,),
    ).fetchone()

    barrier_row = None
    if actionable_row:
        barrier_row = conn.execute(
            """SELECT * FROM gate_commands
               WHERE authorization_id=? AND command='raise'
               ORDER BY issued_at DESC LIMIT 1""",
            (actionable_row["id"],),
        ).fetchone()
    if barrier_row is None:
        barrier_row = conn.execute(
            """SELECT * FROM gate_commands WHERE lane=? AND command='raise'
               ORDER BY issued_at DESC LIMIT 1""",
            (lane,),
        ).fetchone()
    latest = conn.execute(
        """SELECT * FROM gate_commands WHERE lane=?
           ORDER BY issued_at DESC LIMIT 1""",
        (lane,),
    ).fetchone()

    visit_row = None
    for candidate in (barrier_row, latest):
        if candidate and candidate["visit_id"]:
            visit_row = conn.execute(
                "SELECT * FROM visits WHERE id=?", (candidate["visit_id"],)
            ).fetchone()
            if visit_row:
                break

    barrier = "closed"
    if queue:
        barrier = "raising" if queue[-1]["command"] == "raise" else "lowering"
    elif latest and latest["command"] == "lower":
        # A completed lower command is the authoritative close observation.
        barrier = "closed"
    elif barrier_row and barrier_row["command"] == "raise":
        visit_status = visit_row["status"] if visit_row else None
        if visit_status not in ("closed", "cancelled"):
            barrier = "open"

    visit = None
    if visit_row:
        visit = {
            "id": visit_row["id"],
            "plate": visit_row["vehicle_plate"],
            "status": visit_row["status"],
            "bay": visit_row["assigned_bay"],
            "zone": ZONE_FOR_BAY.get(visit_row["assigned_bay"], ""),
            "holdAt": visit_row["hold_at"],
            "entryAt": visit_row["entry_at"],
            "parkedAt": visit_row["parked_at"],
            "exitRequestAt": visit_row["exit_request_at"],
        }

    actionable = _authorization_view(conn, actionable_row) if actionable_row else None
    last_decision = (
        _authorization_view(conn, latest_decision_row) if latest_decision_row else None
    )
    # The legacy `authorization` field stays usable: it is the actionable
    # approval when one exists, otherwise the latest plate decision.
    authorization = actionable or last_decision
    history_rows = conn.execute(
        """SELECT * FROM gate_authorizations WHERE lane=?
           ORDER BY issued_at DESC, rowid DESC LIMIT 5""",
        (lane,),
    ).fetchall()
    history = []
    for row in history_rows:
        item = _authorization_view(conn, row)
        history.append({
            k: item[k] for k in (
                "id", "decision", "reason", "detail", "plate", "sourceMode", "source",
                "evidenceType", "status", "issuedAt", "expiresAt", "display",
            )
        })

    can_ack = False
    can_cross = False
    if actionable and actionable["decision"] == "approved":
        if actionable["status"] == "pending" and barrier_row:
            can_ack = (
                barrier_row["ack_at"] is None
                and barrier_row["status"] == "active"
                and (barrier_row["expires_at"] is None or barrier_row["expires_at"] >= t)
            )
        if actionable["status"] == "acknowledged" and actionable["ackAt"] is not None:
            legal_status = "hold" if lane == "entrance" else "exiting"
            can_cross = bool(visit and visit["id"] == actionable["visitId"]
                             and visit["status"] == legal_status)

    # The barrier view is the newest command; the authorization keeps its own
    # raise-command reference for acknowledgement and crossing validation.
    barrier_view = _command_view(latest) if latest else None
    command_view = barrier_view
    return {
        "lane": lane,
        "barrier": barrier,
        "queue": [_command_view(r) for r in queue],
        "pending": [_command_view(r) for r in queue],
        "barrierCommand": barrier_view,
        "lastCommand": command_view,
        "visit": visit,
        "simulated": bool(barrier_view and barrier_view["simulated"]),
        "authorization": authorization,
        "actionableAuthorization": actionable,
        "lastPlateDecision": last_decision,
        "canAck": can_ack,
        "canCross": can_cross,
        "stateVersion": current_revision(conn),
        "authorizationHistory": history,
    }


# ── Camera authentication ────────────────────────────────────────────

def public_camera_view(row) -> dict:
    """Camera listing view: key hashes and any embedded secrets never leave."""
    view = {k: row[k] for k in row.keys() if k != "api_key_hash"}
    raw_config = row["config_json"]
    if raw_config:
        try:
            config = json.loads(raw_config)
        except (TypeError, ValueError):
            config = None
        if isinstance(config, dict):
            sensitive = ("key", "secret", "token", "password", "credential")
            config = {
                k: "[redacted]"
                for k in config
                if any(word in str(k).lower() for word in sensitive)
            } or {}
            view["config_json"] = json.dumps(config)
        else:
            view["config_json"] = None
    return view


def authenticate_camera(
    conn: sqlite3.Connection, device_id: str, provided_key: str
) -> tuple[dict | None, str | None]:
    if not device_id:
        return None, "deviceId is required"
    cam = conn.execute("SELECT * FROM camera_devices WHERE id=?", (device_id,)).fetchone()
    if not cam:
        return None, f"Unknown camera device: {device_id}"
    if not cam["api_key_hash"]:
        return None, "Camera device has no registered key"
    if not provided_key:
        return None, "X-Camera-Key header is required"
    if not hmac.compare_digest(
        hashlib.sha256(provided_key.encode("utf-8")).hexdigest(),
        str(cam["api_key_hash"]),
    ):
        return None, "Invalid camera key"
    return cam, None


# ── HTTP Handler ──────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "ParkPulse/7.1"

    def log_message(self, fmt, *args):
        path = urlsplit(self.path).path
        if not path.startswith("/api/public") and not path.startswith("/api/student/visit"):
            super().log_message(fmt, *args)

    def respond(self, status, body):
        raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def serve_file(self, filepath, content_type="text/html; charset=utf-8"):
        try:
            raw = filepath.read_bytes()
        except OSError:
            return self.respond(404, {"error": "File not found"})
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def json_body(self):
        # Always drain the declared body before rejecting it. Otherwise a
        # client can see a TCP reset instead of the intended 400/403/415.
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            length = -1
        raw = self.rfile.read(length) if 0 < length <= 2_500_000 else b""
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise StateError("Content-Type must be application/json", 415)
        try:
            if not raw:
                return None
            body = json.loads(raw.decode("utf-8"))
            return body if isinstance(body, dict) else None
        except (ValueError, UnicodeDecodeError):
            return None

    def require_same_origin(self, path: str):
        """Absent Origin/Referer is allowed for CLI workers and tests."""
        if not (path.startswith("/api/gate/") or path == "/api/vision/event"):
            return
        host = (self.headers.get("Host") or "").strip().lower()
        for header in ("Origin", "Referer"):
            value = self.headers.get(header, "").strip()
            if not value:
                continue
            if value.lower() == "null" or urlsplit(value).netloc.lower() != host:
                raise StateError("Cross-site writes are not allowed", 403)

    def require_local_demo(self, path: str = ""):
        if not _is_loopback(self.client_address):
            raise StateError("Local demo endpoints are loopback-only", 403)

    def camera_manager(self):
        """Use the manager bound to this server's actual listening port."""
        return configure_camera_manager(port=getattr(self.server, "server_port", None))

    def stream_camera_preview(self, manager, query):
        """Serve only the worker's newest fresh JPEG; never stop the worker."""
        token = query.get("token", [""])[0]
        try:
            generation, frame = manager.begin_stream_session(token)
        except camera_manager_module.CameraManagerError as exc:
            raise StateError(str(exc), exc.status)
        if not getattr(frame, "fresh", False) or not getattr(frame, "data", b""):
            raise StateError("No fresh camera frame is available", 503)

        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            while True:
                manager.refresh()
                frame = manager.stream_frame(token, generation)
                if frame is None:
                    break
                if not getattr(frame, "fresh", False) or not getattr(frame, "data", b""):
                    break
                data = frame.data
                chunk = (
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    + b"Content-Length: " + str(len(data)).encode("ascii")
                    + b"\r\n\r\n" + data + b"\r\n"
                )
                self.wfile.write(chunk)
                self.wfile.flush()
                manager.sleep(camera_manager_module.DEFAULT_PREVIEW_INTERVAL_S)
        except (BrokenPipeError, ConnectionResetError, OSError):
            # A kiosk/UI disconnect must never terminate the managed worker.
            pass
        except Exception:
            # Once the stream has started, a broken client must never surface
            # as a second HTTP response or stop the managed worker.
            pass

    def auth(self):
        h = self.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            return None
        token = h[7:].strip()
        conn = get_db()
        row = conn.execute(
            """SELECT a.* FROM sessions s JOIN accounts a ON s.account_id=a.id
               WHERE s.token=? AND a.active=1 AND s.expires_at > ?""",
            (token, now_ms()),
        ).fetchone()
        return row

    def authorized(self, roles):
        a = self.auth()
        if not a:
            return None
        return a if a["role"] in roles else None

    # ── GET ───────────────────────────────────────────────────────────

    def do_GET(self):
        try:
            return self._do_get()
        except StateError as exc:
            return self.respond(exc.status, {"error": str(exc)})
        except sqlite3.IntegrityError:
            return self.respond(409, {"error": "Database constraint rejected the change"})
        except Exception:
            return self.respond(500, {"error": "Server error"})

    def _do_get(self):
        path = urlsplit(self.path).path
        query = parse_qs(urlsplit(self.path).query)

        # Gate state includes private plate/visit details; only the local
        # kiosk may read them. LAN Student clients use authenticated state.
        if path.startswith("/api/gate/"):
            self.require_local_demo(path)

        # Static pages
        if path in ("/", "/portal", "/portal.html"):
            return self.serve_file(ROOT / "portal.html")
        if path.rstrip("/").lower() in ("/flowboard", "/flowboard.html", "/stageboard", "/stageboard.html", "/board", "/legacy-board"):
            return self.respond(410, {"error": "Presentation board retired. Use the homepage to access the parking portals."})
        if path in ("/student", "/admin", "/index.html"):
            return self.serve_file(ROOT / "index.html")
        if path in ("/gate", "/gate.html", "/kiosk"):
            gate_page = ROOT / "gate.html"
            if gate_page.exists():
                return self.serve_file(gate_page)
            return self.respond(503, {"error": "Gate kiosk page is not installed yet"})
        if path == "/Basement_Map_Vector.svg":
            return self.serve_file(ROOT / "Basement_Map_Vector.svg", "image/svg+xml")
        if path == "/parkpulse.css":
            return self.serve_file(ROOT / "parkpulse.css", "text/css; charset=utf-8")

        # API
        if path == "/api/health":
            return self.respond(200, {
                "status": "ok", "mode": "camera-automated-prototype",
                "version": "7.1",
            })

        if path == "/api/public/summary":
            with LOCK:
                return self.respond(200, build_public_summary(get_db()))

        if path == "/api/auth/me":
            a = self.auth()
            return self.respond(200, {"user": visible_account(a) if a else None})

        if path == "/api/state":
            a = self.auth()
            if not a:
                return self.respond(401, {"error": "Sign in required"})
            with LOCK:
                return self.respond(200, build_legacy_state(get_db(), a))

        if path == "/api/student/visit":
            a = self.authorized(("student",))
            if not a:
                return self.respond(401, {"error": "Student sign-in required"})
            with LOCK:
                conn = get_db()
                student = find_student_by_account(conn, a["id"])
                if not student:
                    return self.respond(200, {"visit": None, "student": None, "bayMap": build_bay_map(conn)})
                visit = find_active_visit_for_student(conn, student["id"])
                return self.respond(200, {
                    "visit": dict(visit) if visit else None,
                    "student": {"id": student["id"], "studentId": student["student_id"], "name": student["name"]},
                    "bayMap": build_bay_map(conn),
                })

        if path == "/api/student/pass":
            a = self.authorized(("student",))
            if not a:
                return self.respond(401, {"error": "Student sign-in required"})
            with LOCK:
                conn = get_db()
                student = find_student_by_account(conn, a["id"])
                if not student:
                    return self.respond(404, {"error": "No student record linked to this account"})
                return self.respond(200, {"pass": generate_gate_pass(conn, student["id"])})

        if path == "/api/gate/state":
            lane = query.get("lane", ["entrance"])[0]
            try:
                with LOCK:
                    return self.respond(200, build_gate_state(get_db(), lane))
            except StateError as exc:
                return self.respond(exc.status, {"error": str(exc)})

        if path == "/api/gate/pending":
            lane = query.get("lane", ["entrance"])[0]
            if lane not in ("entrance", "exit"):
                return self.respond(400, {"error": "Lane must be entrance or exit"})
            with LOCK:
                conn = get_db()
                rows = _pending_commands(conn, lane)
                return self.respond(200, {"commands": [_command_view(r) for r in rows]})

        if path == "/api/gate/demo-plates":
            self.require_local_demo(path)
            with LOCK:
                conn = get_db()
                rows = conn.execute(
                    """SELECT v.plate_normalized, v.sticker_id, v.sticker_expiry, v.revoked,
                              s.student_id, s.enrollment_status
                       FROM vehicles v JOIN students s ON v.student_id=s.id
                       ORDER BY v.plate_normalized"""
                ).fetchall()
                return self.respond(200, {
                    "demoOnly": True,
                    "plates": [
                        {
                            "plate": r["plate_normalized"],
                            "studentId": r["student_id"],
                            "sticker": r["sticker_id"],
                            "expiry": r["sticker_expiry"],
                            "revoked": bool(r["revoked"]),
                            "enrollment": r["enrollment_status"],
                        }
                        for r in rows
                    ],
                })

        if path == "/api/gate/camera/devices":
            self.require_local_demo(path)
            return self.respond(200, self.camera_manager().devices_payload())

        if path == "/api/gate/camera/status":
            self.require_local_demo(path)
            return self.respond(200, self.camera_manager().status_payload())

        if path == "/api/gate/camera/preview.mjpg":
            self.require_local_demo(path)
            return self.stream_camera_preview(self.camera_manager(), query)

        if path == "/api/admin/dashboard":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                bay_counts = compute_bay_counts(conn)
                return self.respond(200, {
                    "summary": build_public_summary(conn),
                    "bayMap": build_bay_map(conn),
                    "bayCounts": bay_counts,
                    "vehiclesInside": compute_vehicles_inside(conn),
                    "advisory": compute_advisory(conn, bay_counts),
                    "openFlags": conn.execute(
                        "SELECT COUNT(*) as c FROM flags WHERE status='open'"
                    ).fetchone()["c"],
                })

        if path == "/api/admin/visits":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                try:
                    limit = max(1, min(int(query.get("limit", ["100"])[0]), 500))
                    offset = max(0, int(query.get("offset", ["0"])[0]))
                except ValueError:
                    return self.respond(400, {"error": "Invalid pagination"})
                rows = conn.execute(
                    "SELECT * FROM visits ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
                return self.respond(200, {"visits": [dict(r) for r in rows]})

        if path == "/api/admin/events":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                try:
                    limit = max(1, min(int(query.get("limit", ["200"])[0]), 1000))
                    offset = max(0, int(query.get("offset", ["0"])[0]))
                except ValueError:
                    return self.respond(400, {"error": "Invalid pagination"})
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY observed_at DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
                return self.respond(200, {"events": [dict(r) for r in rows]})

        if path == "/api/admin/flags":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                status_filter = query.get("status", ["open"])[0]
                if status_filter not in ("open", "resolved", "dismissed", "all"):
                    return self.respond(400, {"error": "Invalid flag status"})
                if status_filter == "all":
                    rows = conn.execute("SELECT * FROM flags ORDER BY created_at DESC").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM flags WHERE status=? ORDER BY created_at DESC",
                        (status_filter,),
                    ).fetchall()
                return self.respond(200, {"flags": [dict(r) for r in rows]})

        if path == "/api/admin/settings":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                rows = conn.execute("SELECT key, value FROM settings").fetchall()
                return self.respond(200, {"settings": {r["key"]: r["value"] for r in rows}})

        if path == "/api/admin/cameras":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM camera_devices ORDER BY name").fetchall()
                return self.respond(200, {
                    "cameras": [public_camera_view(r) for r in rows]
                })

        if path == "/api/admin/students":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                rows = conn.execute(
                    """SELECT s.*, v.plate_normalized, v.sticker_id,
                              v.sticker_issued, v.sticker_expiry, v.revoked,
                              CASE WHEN s.account_id IS NULL THEN 0 ELSE 1 END AS account_linked,
                              a.active AS account_active
                       FROM students s LEFT JOIN vehicles v ON s.id = v.student_id
                       LEFT JOIN accounts a ON a.id=s.account_id
                       ORDER BY s.student_id"""
                ).fetchall()
                records = []
                for row in rows:
                    record = dict(row)
                    reason, detail = parking_eligibility(row, row)
                    record.update(parking_eligibility=reason, parking_eligibility_detail=detail)
                    records.append(record)
                return self.respond(200, {"students": records})

        if path == "/api/admin/corrections":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                rows = conn.execute(
                    "SELECT * FROM corrections ORDER BY created_at DESC LIMIT 500"
                ).fetchall()
                return self.respond(200, {"corrections": [dict(r) for r in rows]})

        if path == "/api/admin/reports":
            a = self.authorized(("admin",))
            if not a:
                return self.respond(403, {"error": "Administrator access required"})
            with LOCK:
                conn = get_db()
                legacy = conn.execute(
                    "SELECT * FROM legacy_log ORDER BY imported_at DESC LIMIT 500"
                ).fetchall()
                corrections = conn.execute(
                    "SELECT * FROM corrections ORDER BY created_at DESC LIMIT 500"
                ).fetchall()
                events = conn.execute(
                    """SELECT * FROM events
                       WHERE event_type IN ('ENTRY_AUTHORIZED','ENTRY_DENIED',
                                            'ENTRY_CONFIRMED','EXIT_AUTHORIZED',
                                            'EXIT_CONFIRMED','BAY_VACANCY','BAY_RELEASED')
                       ORDER BY observed_at DESC LIMIT 500"""
                ).fetchall()
                return self.respond(200, {
                    "legacy": [dict(r) for r in legacy],
                    "corrections": [dict(r) for r in corrections],
                    "movements": [dict(r) for r in events],
                    "bayCounts": compute_bay_counts(conn),
                    "zones": get_zone_summary(conn),
                })

        # Guard routes — retired
        if path == "/guard":
            return self.respond(410, {"error": "Guard portal has been retired. Cameras supply routine observations."})
        if path in ("/api/guards", "/api/bay"):
            return self.respond(410, {"error": "Guard API retired. Use camera observation endpoints."})

        return self.respond(404, {"error": "Not found"})

    # ── POST ──────────────────────────────────────────────────────────

    def do_POST(self):
        try:
            return self._do_post()
        except StateError as exc:
            get_db().rollback()
            return self.respond(exc.status, {"error": str(exc)})
        except sqlite3.IntegrityError:
            get_db().rollback()
            return self.respond(409, {"error": "Database constraint rejected the change"})
        except Exception:  # keep the demo server alive on unexpected input
            get_db().rollback()
            return self.respond(500, {"error": "Server error"})

    def _do_post(self):
        path = urlsplit(self.path).path
        body = self.json_body()
        self.require_same_origin(path)
        if body is None and path != "/api/gate/camera/stop":
            return self.respond(400, {"error": "Invalid JSON body"})
        if body is None:
            body = {}

        with LOCK:
            conn = get_db()

            # ── Auth ──────────────────────────────────────────────────
            if path == "/api/auth/login":
                user = str(body.get("username", "")).strip()
                pw = str(body.get("password", ""))
                portal = body.get("portal")
                if portal not in ("student", "staff"):
                    return self.respond(400, {"error": "Invalid sign-in portal"})

                key = (self.client_address[0], user.lower())
                failures = [t for t in LOGIN_FAILURES.get(key, []) if time.time() - t < 90]
                if len(failures) >= 8:
                    return self.respond(429, {"error": "Too many attempts. Try again later."})

                row = conn.execute(
                    "SELECT * FROM accounts WHERE username=? COLLATE NOCASE", (user,)
                ).fetchone()
                valid = (
                    row is not None and row["active"]
                    and ((portal == "student" and row["role"] == "student")
                         or (portal == "staff" and row["role"] == "admin"))
                    and check_password(pw, row["password_hash"])
                )
                if not valid:
                    failures.append(time.time())
                    LOGIN_FAILURES[key] = failures
                    return self.respond(401, {"error": "Invalid username or password"})
                LOGIN_FAILURES.pop(key, None)

                t = now_ms()
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (t,))
                token = secrets.token_urlsafe(32)
                conn.execute(
                    "INSERT INTO sessions (token, account_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (token, row["id"], t, t + 24 * 3600 * 1000),
                )
                conn.commit()
                return self.respond(200, {"token": token, "user": visible_account(row)})

            if path == "/api/auth/logout":
                h = self.headers.get("Authorization", "")
                if h.startswith("Bearer "):
                    conn.execute("DELETE FROM sessions WHERE token=?", (h[7:].strip(),))
                    conn.commit()
                return self.respond(200, {"ok": True})

            # ── Vision events (from camera worker) ────────────────────
            if path == "/api/vision/event":
                t = now_ms()
                event_type = body.get("type")
                if event_type not in KNOWN_EVENT_TYPES:
                    raise StateError("Unknown event type", 400)
                state_changing = event_type != "HEARTBEAT"
                device_id = str(body.get("deviceId") or "").strip()
                event_id = _request_key(body.get("eventId"), "eventId")
                source_mode = str(body.get("sourceMode") or "live").strip().lower()
                if source_mode not in ALLOWED_SOURCE_MODES:
                    raise StateError("Invalid sourceMode", 400)
                source = str(body.get("source") or "").strip().lower()
                if not source:
                    source = (
                        "webcam" if source_mode == "live"
                        else "video" if source_mode == "replay"
                        else source_mode
                    )
                if source not in ALLOWED_EVENT_SOURCES:
                    raise StateError("Invalid source", 400)
                if SOURCE_MODE_BY_SOURCE[source] != source_mode:
                    raise StateError("source and sourceMode are inconsistent", 400)
                simulated = body.get("simulated")
                if simulated is None:
                    simulated = source_mode in SIMULATED_SOURCE_MODES
                if not isinstance(simulated, bool):
                    raise StateError("simulated must be a boolean", 400)
                # `simulated` is execution provenance and is independent of the
                # recognition source. A live OCR read may drive a simulated
                # barrier/crossing; fallback modes remain labelled as such.
                replay_of = body.get("replayOf", body.get("replay_of"))
                if replay_of in (None, ""):
                    replay_of = None
                else:
                    if not isinstance(replay_of, str) or len(replay_of) > 200:
                        raise StateError("replay_of must be a string of at most 200 characters")
                    if source_mode != "replay":
                        raise StateError("replay_of is only valid in replay mode")
                source_ref = body.get("sourceRef", body.get("source_ref"))
                if source_ref is not None:
                    if not isinstance(source_ref, str) or len(source_ref) > 200:
                        raise StateError("source_ref must be a string of at most 200 characters")
                observed_at = _integer(
                    body.get("observedAt"), "observedAt", low=t - 600_000,
                    high=t + 60_000, required=False, default=t,
                )

                cam, error = authenticate_camera(
                    conn, device_id, self.headers.get("X-Camera-Key", "")
                )
                if error:
                    raise StateError(error, 401)

                # Identity and per-event provenance are validated before any
                # state-changing branch can reserve a bay or issue a command.
                if state_changing and not event_id:
                    raise StateError(f"eventId is required for {event_type}", 400)
                if state_changing and body.get("observedAt") in (None, ""):
                    raise StateError(f"observedAt is required for {event_type}", 400)
                if not state_changing and not event_id:
                    event_id = new_id()
                if event_type == "CROSSING":
                    if simulated is not True:
                        raise StateError(
                            "Only simulated crossing is supported by this prototype", 400
                        )
                else:
                    # Recognition evidence follows its source mode; simulated
                    # crossing execution is handled separately above.
                    expected_recognition_simulation = (
                        source_mode in SIMULATED_SOURCE_MODES
                    )
                    if simulated != expected_recognition_simulation:
                        raise StateError(
                            f"simulated provenance does not match {event_type}", 400
                        )

                lane = body.get("lane") or ("exit" if cam["device_type"] == "exit" else "entrance")
                direction = body.get("direction")
                bay_id = body.get("bayId")
                device_type = cam["device_type"]
                if event_type == "PLATE_READ":
                    if lane not in ("entrance", "exit"):
                        raise StateError("lane must be entrance or exit")
                    if device_type != lane:
                        raise StateError("Camera device type does not match lane", 400)
                elif event_type == "CROSSING":
                    if direction not in ("inward", "outward"):
                        raise StateError("direction must be inward or outward")
                    expected_type = "entrance" if direction == "inward" else "exit"
                    if device_type != expected_type:
                        raise StateError("Camera device type does not match direction", 400)
                elif event_type == "BAY_OBSERVATION":
                    if device_type not in ("bay", "approach"):
                        raise StateError("Bay observation requires a bay camera", 400)
                elif event_type == "QUEUE_OBSERVATION":
                    if device_type != "queue":
                        raise StateError("Queue observation requires a queue camera", 400)
                elif event_type == "TURN_AWAY":
                    if device_type != "entrance":
                        raise StateError("Turn-away requires an entrance camera", 400)

                # UAT-07: cross/observation/turn-away identities are resolved
                # before the camera is even marked online. Exact replays return
                # the stored decision; conflicting reuse is a controlled 409.
                receipt_identity = None
                if event_type in RECEIPT_EVENT_TYPES:
                    status_value = body.get("status")
                    extra = {}
                    if event_type == "CROSSING":
                        receipt_visit_id = body.get("visitId")
                        if not receipt_visit_id or not isinstance(receipt_visit_id, str):
                            raise StateError("visitId required", 400)
                        receipt_auth = _request_key(
                            body.get("authorizationId"), "authorizationId"
                        )
                        if not receipt_auth:
                            raise StateError("authorizationId required for CROSSING", 400)
                        extra = {
                            "authorizationId": receipt_auth,
                            "status": status_value,
                        }
                        receipt_visit = receipt_visit_id
                        receipt_lane = None
                        receipt_bay = None
                    elif event_type == "BAY_OBSERVATION":
                        receipt_bay = body.get("bayId")
                        if not isinstance(receipt_bay, str) or not receipt_bay:
                            raise StateError("bayId required", 400)
                        if status_value not in ("free", "occupied"):
                            raise StateError("status must be free or occupied", 400)
                        receipt_visit = body.get("visitId")
                        extra = {"status": status_value}
                        receipt_lane = None
                    elif event_type == "QUEUE_OBSERVATION":
                        extra = {
                            "vehicleCount": _integer(
                                body.get("vehicleCount"), "vehicleCount",
                                low=0, high=9999, default=0, required=False,
                            ),
                            "dwellWindowMs": _integer(
                                body.get("dwellWindowMs"), "dwellWindowMs",
                                low=0, high=600_000, default=0, required=False,
                            ),
                        }
                        receipt_visit = None
                        receipt_bay = None
                        receipt_lane = None
                    else:
                        receipt_visit = body.get("visitId")
                        if not receipt_visit or not isinstance(receipt_visit, str):
                            raise StateError("visitId required", 400)
                        receipt_bay = None
                        receipt_lane = "entrance"
                    receipt_identity = _camera_event_identity(
                        event_type, device_id, event_id,
                        lane=receipt_lane, direction=direction,
                        bay_id=receipt_bay, visit_id=receipt_visit,
                        source_mode=source_mode, source=source,
                        observed_at=observed_at, **extra,
                    )
                    prior_receipt = _prior_camera_event_receipt(conn, receipt_identity)
                    if prior_receipt is not None:
                        return self.respond(200, prior_receipt)
                if event_type != "PLATE_READ":
                    conn.execute(
                        "UPDATE camera_devices SET status='online', last_heartbeat=? WHERE id=?",
                        (t, device_id),
                    )

                meta = {
                    "source": source, "attempt_id": event_id,
                    "replay_of": replay_of, "source_ref": source_ref,
                }
                if event_type == "PLATE_READ":
                    plate = normalize_plate(body.get("plate", ""))
                    if not plate:
                        raise StateError("plate is required for PLATE_READ")
                    if body.get("confidence") is None:
                        raise StateError("confidence is required for PLATE_READ")
                    confidence = _number(
                        body.get("confidence"), "confidence", low=0.0, high=1.0
                    )
                    sticker = normalize_sticker(body.get("stickerId", ""))
                    pass_code = body.get("passCode")
                    ttl = _authorization_ttl_ms(conn)
                    evidence_type = _evidence_for_mode(source_mode, source)

                    # V3-01: transport identity is resolved before attempt_entry
                    # or attempt_exit can mutate visits, bays, commands, events,
                    # or counters. A conflicting identity is a controlled 409.
                    original = _prior_authorization_decision(
                        conn, event_id, lane=lane, plate=plate,
                        device_id=device_id, source_mode=source_mode,
                        source=source, evidence_type=evidence_type,
                    )
                    if original is not None:
                        response = _replayed_authorization_response(
                            original, event_id, event_id=event_id
                        )
                        return self.respond(
                            _authorization_http_status(response), response
                        )

                    conn.execute(
                        "UPDATE camera_devices SET status='online', last_heartbeat=? WHERE id=?",
                        (t, device_id),
                    )
                    if lane == "entrance":
                        result = attempt_entry(
                            conn, plate, sticker, pass_code, device_id,
                            source_mode, confidence, ttl_ms=ttl,
                            commit=False, **meta,
                        )
                    else:
                        result = attempt_exit(
                            conn, plate, device_id, source_mode, ttl_ms=ttl,
                            commit=False, **meta,
                        )
                    response, _created = record_authorization(
                        conn, event_id, lane, plate, result,
                        source_mode=source_mode, source=source,
                        evidence_type=evidence_type,
                        device_id=device_id, confidence=confidence,
                        observed_at=observed_at, replay_of=replay_of,
                        source_ref=source_ref, ttl_ms=ttl, commit=False,
                    )
                    conn.commit()
                    return self.respond(_authorization_http_status(response), response)

                if event_type == "CROSSING":
                    visit_id = body.get("visitId")
                    if not visit_id or not isinstance(visit_id, str):
                        raise StateError("visitId required")
                    authorization_id = _request_key(
                        body.get("authorizationId"), "authorizationId"
                    )
                    if not authorization_id:
                        raise StateError("authorizationId required for CROSSING", 400)
                    execution_simulated = body.get("simulated", True)
                    if not isinstance(execution_simulated, bool) or not execution_simulated:
                        raise StateError(
                            "Only simulated crossing is supported by this prototype", 400
                        )
                    # A crossing is an execution event: it must reference the
                    # validated approval, even when the plate decision came
                    # from a live camera observation.
                    result = cross_with_authorization(
                        conn, visit_id=visit_id, direction=direction,
                        simulated=execution_simulated,
                        authorization_id=authorization_id,
                        source_mode=source_mode, source=source,
                        attempt_id=event_id, replay_of=replay_of,
                        source_ref=source_ref, commit=False,
                    )
                    result["eventId"] = event_id
                    if receipt_identity is not None:
                        _store_camera_event_receipt(conn, receipt_identity, result)
                    conn.commit()
                    return self.respond(200, result)

                if event_type == "BAY_OBSERVATION":
                    bay_status = body.get("status")
                    if not isinstance(bay_id, str) or not bay_id:
                        raise StateError("bayId required")
                    bay_evidence = (
                        "bay_camera" if source_mode == "live"
                        else _evidence_for_mode(source_mode)
                    )
                    bay_result = None
                    bump_at_end = True
                    if bay_status == "free":
                        bump_at_end = False
                        bay_result = confirm_bay_vacancy(
                            conn, bay_id, device_id, source_mode,
                            evidence_type=bay_evidence, attempt_id=event_id,
                            commit=False,
                        )
                    elif bay_status == "occupied":
                        visit_id = body.get("visitId")
                        if visit_id:
                            bump_at_end = False
                            bay_result = confirm_parking(
                                conn, visit_id, bay_id,
                                evidence_type=bay_evidence, source_mode=source_mode,
                                attempt_id=event_id, commit=False,
                            )
                        else:
                            owner = active_visit_for_bay(conn, bay_id)
                            if owner:
                                flag_id = _open_bay_discrepancy(
                                    conn, bay_id, owner["id"], "BAY_STATE_CONFLICT",
                                    f"Occupied observation at {bay_id} conflicts with active visit {owner['id']}",
                                )
                                record_event(
                                    conn, "BAY_OBSERVATION", source_mode,
                                    device_id=device_id, bay=bay_id, status="discrepancy",
                                    evidence_type=bay_evidence,
                                    recognition_source=_recognition_source(source_mode, source),
                                    simulated=simulated, replay_of=replay_of,
                                    source_ref=source_ref, attempt_id=event_id,
                                    raw={"vehicle": "unmatched", "ownerVisitId": owner["id"]},
                                )
                                bay_result = {
                                    "ok": True, "flagged": True, "bay": bay_id,
                                    "flagId": flag_id, "ownerVisitId": owner["id"],
                                }
                            else:
                                existing_flag = conn.execute(
                                    """SELECT id FROM flags WHERE status='open'
                                       AND flag_type='UNKNOWN_VEHICLE' AND bay_id=?
                                       ORDER BY created_at DESC LIMIT 1""",
                                    (bay_id,),
                                ).fetchone()
                                flag_id = existing_flag["id"] if existing_flag else new_id()
                                if not existing_flag:
                                    conn.execute(
                                        """INSERT INTO flags
                                           (id, flag_type, bay_id, description, status, created_at)
                                           VALUES (?, 'UNKNOWN_VEHICLE', ?, ?, 'open', ?)""",
                                        (flag_id, bay_id,
                                         f"Unknown vehicle observed at {bay_id}", t),
                                    )
                                conn.execute(
                                    """UPDATE bays SET status='unknown', last_confirmed_at=?,
                                       last_evidence_type=? WHERE bay_id=?
                                       AND assigned_visit_id IS NULL""",
                                    (t, bay_evidence, bay_id),
                                )
                                record_event(
                                    conn, "BAY_OBSERVATION", source_mode,
                                    device_id=device_id, bay=bay_id, status="unknown",
                                    evidence_type=bay_evidence,
                                    recognition_source=_recognition_source(source_mode, source),
                                    simulated=simulated, replay_of=replay_of,
                                    source_ref=source_ref, attempt_id=event_id,
                                    raw={"vehicle": "unmatched"},
                                )
                                bay_result = {"ok": True, "flagId": flag_id}
                    else:
                        raise StateError("status must be free or occupied")
                    bay_result["eventId"] = event_id
                    if receipt_identity is not None:
                        _store_camera_event_receipt(conn, receipt_identity, bay_result)
                    if bump_at_end:
                        bump_revision(conn)
                    conn.commit()
                    return self.respond(200, bay_result)

                if event_type == "QUEUE_OBSERVATION":
                    vehicle_count = _integer(
                        body.get("vehicleCount"), "vehicleCount", low=0, high=9999,
                        default=0, required=False,
                    )
                    dwell = _integer(
                        body.get("dwellWindowMs"), "dwellWindowMs", low=0,
                        high=600_000, default=0, required=False,
                    )
                    try:
                        bands = json.loads(_parse_queue_bands(_setting(
                            conn, "queue_bands",
                            '{"LOW":[0,1],"MODERATE":[2,3],"HEAVY":[4,999]}',
                        )))
                    except (TypeError, ValueError, StateError) as exc:
                        raise StateError(str(exc), 400)
                    label = "LOW"
                    for lbl, rng in bands.items():
                        if rng[0] <= vehicle_count <= rng[1]:
                            label = lbl
                            break
                    obs_id = new_id()
                    conn.execute(
                        """INSERT INTO queue_observations
                           (id, device_id, vehicle_count, label, observed_at, dwell_window_ms)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (obs_id, device_id, vehicle_count, label, observed_at, dwell),
                    )
                    record_event(
                        conn, "QUEUE_OBSERVATION", source_mode, device_id=device_id,
                        lane="entrance", status=label, observed_at=observed_at,
                        evidence_type="queue_camera" if source_mode == "live" else _evidence_for_mode(source_mode),
                        recognition_source=_recognition_source(source_mode, source),
                        simulated=simulated, replay_of=replay_of, source_ref=source_ref,
                        attempt_id=event_id,
                        raw={"vehicleCount": vehicle_count},
                    )
                    queue_result = {
                        "ok": True, "label": label, "observationId": obs_id,
                        "eventId": event_id,
                    }
                    if receipt_identity is not None:
                        _store_camera_event_receipt(conn, receipt_identity, queue_result)
                    bump_revision(conn)
                    conn.commit()
                    return self.respond(200, queue_result)

                if event_type == "HEARTBEAT":
                    conn.commit()
                    return self.respond(200, {"ok": True, "eventId": event_id})

                # TURN_AWAY reached here after camera authentication above.
                visit_id = body.get("visitId")
                if not visit_id or not isinstance(visit_id, str):
                    raise StateError("visitId required")
                result = cancel_hold(conn, visit_id, "turn_away", commit=False)
                result["eventId"] = event_id
                record_event(
                    conn, "TURN_AWAY", source_mode, device_id=device_id,
                    lane="entrance", visit_id=visit_id,
                    evidence_type=_evidence_for_mode(source_mode, source),
                    recognition_source=_recognition_source(source_mode, source),
                    simulated=simulated, replay_of=replay_of, source_ref=source_ref,
                    attempt_id=event_id, raw={"visitId": visit_id},
                )
                if receipt_identity is not None:
                    _store_camera_event_receipt(conn, receipt_identity, result)
                conn.commit()
                return self.respond(200, result)

            # ── Managed camera lifecycle (kiosk, no admin token) ──────
            if path in ("/api/gate/camera/start", "/api/gate/camera/stop"):
                self.require_local_demo(path)
                manager = self.camera_manager()
                try:
                    if path == "/api/gate/camera/start":
                        status, payload = manager.start(body)
                        return self.respond(status, payload)
                    return self.respond(200, manager.stop())
                except camera_manager_module.CameraManagerError as exc:
                    return self.respond(exc.status, exc.payload())

            # ── Gate kiosk (simulated by default) ─────────────────────
            if path.startswith("/api/gate/"):
                self.require_local_demo(path)
                _expire_gate_state(conn)

            if path == "/api/gate/authorize":
                request_key = _request_key(body.get("requestId"), "requestId") or new_id()
                lane = body.get("lane", "entrance")
                mode = body.get("mode", "manual")
                if lane not in ("entrance", "exit"):
                    raise StateError("Lane must be entrance or exit")
                if mode not in ("manual", "synthetic"):
                    raise StateError("mode must be manual or synthetic")
                plate = normalize_plate(body.get("plate", ""))
                if not plate:
                    raise StateError("License plate required")
                confidence = _number(
                    body.get("confidence"), "confidence", low=0.0, high=1.0, default=0.99
                )
                source_mode = "manual" if mode == "manual" else "synthetic"
                device_id = "CAM-ENTRANCE" if lane == "entrance" else "CAM-EXIT"
                if not conn.execute(
                    "SELECT 1 FROM camera_devices WHERE id=?", (device_id,)
                ).fetchone():
                    raise StateError("Camera device is not registered", 503)
                ttl = _authorization_ttl_ms(conn)
                evidence_type = _evidence_for_mode(source_mode)
                original = _prior_authorization_decision(
                    conn, request_key, lane=lane, plate=plate,
                    device_id=device_id, source_mode=source_mode,
                    source=source_mode, evidence_type=evidence_type,
                )
                if original is not None:
                    response = _replayed_authorization_response(
                        original, request_key, event_id=request_key
                    )
                    return self.respond(
                        _authorization_http_status(response), response
                    )
                meta = {"source": source_mode, "attempt_id": request_key}
                # Authorization and its command/reservation commit as one unit.
                if lane == "entrance":
                    result = attempt_entry(
                        conn, plate, body.get("stickerId", ""), body.get("passCode"),
                        device_id, source_mode, confidence, ttl_ms=ttl,
                        commit=False, **meta,
                    )
                else:
                    result = attempt_exit(
                        conn, plate, device_id, source_mode, ttl_ms=ttl,
                        commit=False, **meta,
                    )
                if not result.get("domainReplay"):
                    result["mode"] = mode
                    result["simulated"] = True
                    bay = result.get("bay") or (result.get("visit") or {}).get("assigned_bay")
                    result["display"] = (
                        f"Approved · {plate}" + (f" · slot {bay}" if bay else "")
                        if result.get("ok")
                        else f"Denied · {result.get('reason', 'UNKNOWN')}"
                    )
                response, _created = record_authorization(
                    conn, request_key, lane, plate, result,
                    source_mode=source_mode, source=source_mode,
                    evidence_type=evidence_type,
                    device_id=device_id, confidence=confidence,
                    observed_at=now_ms(), ttl_ms=ttl, commit=False,
                )
                conn.commit()
                return self.respond(_authorization_http_status(response), response)

            if path == "/api/gate/ack":
                command_id = _request_key(body.get("commandId"), "commandId")
                if not command_id:
                    raise StateError("commandId required")
                return self.respond(200, ack_command(conn, command_id))

            if path == "/api/gate/cross":
                visit_id = body.get("visitId")
                direction = body.get("direction")
                if not isinstance(visit_id, str) or not visit_id:
                    raise StateError("visitId required")
                if direction not in ("inward", "outward"):
                    raise StateError("direction must be inward or outward")
                simulated = body.get("simulated")
                if not isinstance(simulated, bool) or not simulated:
                    raise StateError(
                        "Only simulated crossing is supported by this prototype", 400
                    )
                authorization_id = _request_key(
                    body.get("authorizationId"), "authorizationId"
                )
                if not authorization_id:
                    raise StateError("authorizationId required")
                request_id = _request_key(body.get("requestId"), "requestId") or new_id()
                auth_row = conn.execute(
                    "SELECT source_mode, source FROM gate_authorizations WHERE id=?",
                    (authorization_id,),
                ).fetchone()
                if not auth_row:
                    raise StateError("authorizationId not found", 404)
                source_mode = auth_row["source_mode"]
                source = auth_row["source"] or _recognition_source(source_mode)
                # The simulation flag describes execution, not the recognition
                # source. Live OCR approvals can be crossed by the kiosk here.
                result = cross_with_authorization(
                    conn, visit_id=visit_id, direction=direction,
                    simulated=simulated, authorization_id=authorization_id,
                    source_mode=source_mode, source=source, attempt_id=request_id,
                    replay_of=body.get("replayOf"), source_ref=body.get("sourceRef"),
                )
                return self.respond(200, result)

            # ── Legacy full-state compatibility (admin only) ──────────
            if path == "/api/state":
                a = self.authorized(("admin",))
                if not a:
                    return self.respond(403, {"error": "Administrator access required"})
                state = body.get("state")
                result = apply_legacy_state(conn, a, state, body.get("revision"))
                return self.respond(200, result)

            # ── Admin endpoints ───────────────────────────────────────
            a = self.auth()
            if not a:
                return self.respond(401, {"error": "Sign in required"})

            if path == "/api/admin/demo-queue":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                enabled = _strict_bool(body.get("enabled"), "enabled")
                if _setting_bool(conn, "demo_queue_enabled", False) == (enabled == "true"):
                    return self.respond(200, {"ok":True})
                conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('demo_queue_enabled',?)",(enabled,))
                conn.execute("DELETE FROM simulated_arrivals")
                record_demo_queue(conn, "enabled" if enabled == "true" else "disabled")
                conn.commit()
                return self.respond(200, {"ok":True})
            if path == "/api/student/demo-queue":
                if a["role"] != "student":
                    return self.respond(403, {"error": "Student access required"})
                student = find_student_by_account(conn,a["id"])
                expire_demo_queue(conn)
                if body.get("action") == "join":
                    join_demo_queue(conn,student)
                elif body.get("action") == "cancel" and student:
                    if conn.execute("DELETE FROM simulated_arrivals WHERE student_id=?",(student["id"],)).rowcount:
                        record_demo_queue(conn,"cancelled")
                    conn.commit()
                else:
                    return self.respond(400, {"error":"Invalid queue action"})
                return self.respond(200, {"ok":True})
            if path == "/api/admin/correction":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                bay_id = body.get("bayId")
                after = body.get("after")
                reason = str(body.get("reason", "")).strip()
                observed_at = _integer(
                    body.get("observedAt"), "observedAt", default=now_ms()
                )
                if body.get("revision") is not None:
                    expected_revision = _integer(body["revision"], "revision")
                    if expected_revision != current_revision(conn):
                        return self.respond(
                            409, {"error": "Another window changed the data. Latest record loaded."}
                        )
                if after == "available":
                    after = "free"
                if not bay_id or after not in ("free", "occupied", "unknown", "blocked"):
                    return self.respond(400, {"error": "Invalid correction"})
                if len(reason) < 3:
                    return self.respond(400, {"error": "Reason required"})
                bay = conn.execute("SELECT * FROM bays WHERE bay_id=?", (bay_id,)).fetchone()
                if not bay:
                    return self.respond(404, {"error": "Bay not found"})
                owner = active_visit_for_bay(conn, bay_id)
                if owner and after != _expected_bay_status_for_visit(owner):
                    _open_bay_discrepancy(
                        conn, bay_id, owner["id"], "MANUAL_RELEASE_ACTIVE_VISIT",
                        f"Admin correction to {after} rejected while visit {owner['id']} owns {bay_id}",
                    )
                    conn.commit()
                    return self.respond(409, {
                        "error": "Active visit owns this bay; close or turn away the visit before correcting it",
                        "visitId": owner["id"], "bay": bay_id,
                    })
                later_events = conn.execute(
                    "SELECT COUNT(*) as c FROM events WHERE bay=? AND observed_at > ? AND processed=1",
                    (bay_id, observed_at),
                ).fetchone()["c"]
                if later_events > 0:
                    return self.respond(409, {"error": "Later events affect this bay. Review the latest state before correcting."})
                t = now_ms()
                corr_id = new_id()
                conn.execute(
                    """INSERT INTO corrections
                       (id, bay_id, before_status, after_status, reason, observed_at,
                        approver_id, approved_at, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (corr_id, bay_id, bay["status"], after, reason, observed_at,
                     a["id"], t, t),
                )
                conn.execute(
                    """UPDATE bays SET status=?, last_confirmed_at=?,
                       last_evidence_type='admin_correction' WHERE bay_id=?""",
                    (after, t, bay_id),
                )
                if after == "free" and not owner:
                    conn.execute(
                        """UPDATE bays SET assigned_visit_id=NULL WHERE bay_id=?
                           AND (assigned_visit_id IS NULL OR assigned_visit_id NOT IN
                                (SELECT id FROM visits WHERE status IN ('hold','active','exiting','review')))""",
                        (bay_id,),
                    )
                record_event(
                    conn, "SPACE_STATUS", "manual", bay=bay_id, status=after,
                    raw={"before": bay["status"], "after": after, "reason": reason,
                         "actor": a["name"]},
                )
                bump_revision(conn)
                conn.commit()
                return self.respond(200, {"ok": True, "correctionId": corr_id,
                                          "before": bay["status"], "after": after})

            if path == "/api/admin/resolve-flag":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                flag_id = body.get("flagId")
                resolution = str(body.get("resolution", "")).strip()
                if not flag_id:
                    return self.respond(400, {"error": "flagId required"})
                flag = conn.execute(
                    "SELECT * FROM flags WHERE id=? AND status='open'", (flag_id,)
                ).fetchone()
                if not flag:
                    return self.respond(404, {"error": "Open flag not found"})
                t = now_ms()
                reconciled = None
                if body.get("after") is not None:
                    after = body["after"]
                    if after == "available":
                        after = "free"
                    if after not in ("free", "occupied", "unknown", "blocked"):
                        return self.respond(400, {"error": "Invalid reconciliation status"})
                    bay_id = body.get("bayId") or flag["bay_id"] or "—"
                    bay = conn.execute(
                        "SELECT * FROM bays WHERE bay_id=?", (bay_id,)
                    ).fetchone()
                    if not bay:
                        return self.respond(404, {"error": "Bay not found"})
                    owner = active_visit_for_bay(conn, bay_id)
                    if owner and after != _expected_bay_status_for_visit(owner):
                        return self.respond(409, {
                            "error": "Active visit owns this bay", "visitId": owner["id"],
                        })
                    conn.execute(
                        """UPDATE bays SET status=?, last_confirmed_at=?,
                           last_evidence_type='discrepancy_reconciled' WHERE bay_id=?""",
                        (after, t, bay_id),
                    )
                    if after == "free" and not owner:
                        conn.execute(
                            """UPDATE bays SET assigned_visit_id=NULL WHERE bay_id=?
                               AND (assigned_visit_id IS NULL OR assigned_visit_id NOT IN
                                    (SELECT id FROM visits WHERE status IN ('hold','active','exiting','review')))""",
                            (bay_id,),
                        )
                    conn.execute(
                        """INSERT INTO corrections
                           (id, bay_id, before_status, after_status, reason, observed_at,
                            approver_id, approved_at, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (new_id(), bay_id, bay["status"], after,
                         resolution or "Discrepancy reconciliation", t, a["id"], t, t),
                    )
                    record_event(
                        conn, "SPACE_STATUS", "manual", bay=bay_id, status=after,
                        raw={"before": bay["status"], "after": after, "reason": resolution,
                             "actor": a["name"], "flagId": flag_id},
                    )
                    reconciled = {"bay": bay_id, "before": bay["status"], "after": after}
                cur = conn.execute(
                    "UPDATE flags SET status='resolved', resolved_at=?, resolver_id=?, resolution=? WHERE id=? AND status='open'",
                    (t, a["id"], resolution, flag_id),
                )
                if cur.rowcount == 0:
                    return self.respond(404, {"error": "Open flag not found"})
                record_event(
                    conn, "DISCREPANCY_RESOLVED", "manual", status="resolved",
                    raw={"flagId": flag_id, "resolution": resolution},
                )
                bump_revision(conn)
                conn.commit()
                response = {"ok": True}
                if reconciled:
                    response["reconciled"] = reconciled
                return self.respond(200, response)

            if path == "/api/admin/settings":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                updates = {}
                for key in ("facility", "capacity", "threshold", "stale_minutes",
                            "queue_stale_minutes", "notice", "queue_bands",
                            "queue_dwell_ms", "hold_timeout_seconds", "pass_ttl_seconds",
                            "authorization_ttl_seconds",
                            "auto_confirm_parking", "auto_release_bay",
                            "require_sticker_scan", "registry_approved", "pilot_notes"):
                    if key in body:
                        updates[key] = body[key]
                if "facility" in updates and updates["facility"] not in ("OPEN", "CLOSED"):
                    return self.respond(400, {"error": "facility must be OPEN or CLOSED"})
                try:
                    for key, lo, hi in (("capacity", 1, 34), ("threshold", 1, 99),
                                        ("stale_minutes", 1, 1440), ("queue_stale_minutes", 1, 1440),
                                        ("queue_dwell_ms", 0, 600000),
                                        ("hold_timeout_seconds", 30, 86400),
                                        ("pass_ttl_seconds", 30, 86400),
                                        ("authorization_ttl_seconds", 30, 3600)):
                        if key in updates:
                            value = _integer(updates[key], key, low=lo, high=hi)
                            updates[key] = str(value)
                except StateError as exc:
                    return self.respond(400, {"error": str(exc)})
                if "capacity" in updates:
                    new_cap = int(updates["capacity"])
                    blocked = conn.execute(
                        """SELECT bay_id FROM bays WHERE display_order > ?
                           AND (status IN ('occupied','held','unknown','blocked')
                                OR assigned_visit_id IS NOT NULL)""",
                        (new_cap,),
                    ).fetchall()
                    if blocked:
                        return self.respond(409, {"error": "Cannot deactivate occupied or held spaces: "
                                                  + ", ".join(r["bay_id"] for r in blocked)})
                if "notice" in updates:
                    updates["notice"] = str(updates["notice"])[:400]
                try:
                    if "queue_bands" in updates:
                        updates["queue_bands"] = _parse_queue_bands(updates["queue_bands"])
                    for key in ("auto_confirm_parking", "auto_release_bay",
                                "require_sticker_scan", "registry_approved"):
                        if key in updates:
                            updates[key] = _strict_bool(updates[key], key)
                    if "pilot_notes" in updates:
                        pilot = updates["pilot_notes"]
                        if isinstance(pilot, str):
                            pilot = json.loads(pilot)
                        if not isinstance(pilot, dict):
                            raise StateError("pilot_notes must be a JSON object")
                        normalized = {
                            str(k): (str(v)[:400] if v not in (None, "") else None)
                            for k, v in pilot.items()
                        }
                        updates["pilot_notes"] = json.dumps(normalized)
                except StateError as exc:
                    return self.respond(400, {"error": str(exc)})
                except (TypeError, ValueError):
                    return self.respond(400, {"error": "Invalid JSON setting"})
                for key, value in updates.items():
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (key, str(value)),
                    )
                if updates:
                    bump_revision(conn)
                    conn.commit()
                return self.respond(200, {"ok": True, "updated": sorted(updates)})

            if path == "/api/admin/students":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                action = body.get("action", "create")
                try:
                    if action == "create":
                        sid = str(body.get("studentId", "")).strip()
                        name = str(body.get("name", "")).strip()
                        if not sid or not name:
                            return self.respond(400, {"error": "Student ID and name required"})
                        if conn.execute("SELECT 1 FROM students WHERE student_id=?", (sid,)).fetchone():
                            return self.respond(409, {"error": "Student ID already exists"})
                        effective_from = _iso_date_string(
                            body.get("effectiveFrom", body.get("effective_from")),
                            "effectiveFrom", default="2026-01-01",
                        )
                        effective_to = _iso_date_string(
                            body.get("effectiveTo", body.get("effective_to")),
                            "effectiveTo", allow_empty=True,
                        )
                        _date_order(effective_from, effective_to,
                                    "effectiveFrom", "effectiveTo")
                        plate_supplied = bool(body.get("plate"))
                        sticker_supplied = bool(
                            body.get("stickerId", body.get("sticker_id"))
                        )
                        if plate_supplied != sticker_supplied:
                            return self.respond(400, {
                                "error": "Plate and sticker must be supplied together",
                            })
                        plate = ""
                        sticker = ""
                        issued = ""
                        expiry = ""
                        if plate_supplied:
                            plate = _valid_plate(body["plate"])
                            sticker = _valid_sticker(
                                body.get("stickerId", body.get("sticker_id"))
                            )
                            issued = _iso_date_string(
                                body.get("stickerIssued", body.get("sticker_issued")),
                                "stickerIssued", default="2026-01-01",
                            )
                            expiry = _iso_date_string(
                                body.get("stickerExpiry", body.get("sticker_expiry")),
                                "stickerExpiry", default="2027-06-30",
                            )
                            _date_order(issued, expiry, "stickerIssued", "stickerExpiry")
                            if conn.execute(
                                "SELECT 1 FROM vehicles WHERE sticker_id=?", (sticker,)
                            ).fetchone():
                                return self.respond(409, {"error": "Sticker ID already in use"})
                            existing_active = conn.execute(
                                """SELECT v.* FROM vehicles v JOIN students s
                                   ON v.student_id=s.id
                                   WHERE v.plate_normalized=? AND s.enrollment_status='active'
                                     AND v.revoked=0""",
                                (plate,),
                            ).fetchone()
                            if existing_active:
                                return self.respond(409, {
                                    "error": f"Plate {plate} is already bound to an active student",
                                })
                        t = now_ms()
                        student_id = new_id()
                        account_id = None
                        # Legacy registry-only clients remain supported; the V9 UI
                        # always supplies the two password fields.
                        if "password" in body or "passwordConfirmation" in body:
                            digest = validated_student_password(body)
                            if conn.execute("SELECT 1 FROM accounts WHERE username=? COLLATE NOCASE", (sid,)).fetchone():
                                return self.respond(409, {"error": "Username already exists"})
                            account_id = new_id()
                            conn.execute(
                                """INSERT INTO accounts (id,username,name,role,password_hash,active,created_at,updated_at)
                                   VALUES (?,?,?,'student',?,1,?,?)""",
                                (account_id, sid, name, digest, t, t),
                            )
                        conn.execute(
                            """INSERT INTO students
                               (id, student_id, account_id, name, enrollment_status, effective_from,
                                effective_to, created_at, updated_at)
                               VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)""",
                            (student_id, sid, account_id, name, effective_from, effective_to, t, t),
                        )
                        if plate:
                            conn.execute(
                                """INSERT INTO vehicles
                                   (id, student_id, plate_normalized, sticker_id,
                                    sticker_issued, sticker_expiry, created_at, updated_at)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                (new_id(), student_id, plate, sticker, issued, expiry, t, t),
                            )
                        record_event(conn, "REGISTRY_CREATED", "manual", status="created",
                                     raw={"studentId": sid, "actor": a["username"], "accountLinked": bool(account_id)})
                        bump_revision(conn)
                        conn.commit()
                        return self.respond(201, {"ok": True, "studentId": student_id})
                    if action == "demo-passwords":
                        prefix = body.get("prefix")
                        if not isinstance(prefix,str) or not 8 <= len(prefix) <= 100:
                            raise StateError("Use a private password prefix of 8–100 characters")
                        if body.get("confirmation") != prefix:
                            raise StateError("Password prefixes do not match")
                        changed = 0
                        for i in range(3,11):
                            sid = f"2026000{i:02d}"
                            row = conn.execute("""SELECT s.account_id,a.role FROM students s
                                JOIN accounts a ON a.id=s.account_id WHERE s.student_id=?""",(sid,)).fetchone()
                            if not row or row["role"] != "student":
                                continue
                            digest = password_hash(prefix+str(i))
                            conn.execute("UPDATE accounts SET password_hash=?,updated_at=? WHERE id=?",
                                         (digest,now_ms(),row["account_id"]))
                            conn.execute("DELETE FROM sessions WHERE account_id=?",(row["account_id"],))
                            changed += 1
                        record_event(conn,"REGISTRY_ACCOUNT","manual",status="demo-passwords",
                                     raw={"actor":a["username"],"count":changed})
                        bump_revision(conn)
                        conn.commit()
                        return self.respond(200,{"ok":True,"updated":changed})
                    if action in ("password", "account-status"):
                        student = conn.execute("SELECT * FROM students WHERE id=?", (body.get("id"),)).fetchone()
                        if not student:
                            return self.respond(404, {"error": "Student record not found"})
                        account_id = student["account_id"]
                        t = now_ms()
                        if action == "password":
                            digest = validated_student_password(body)
                            if account_id:
                                account = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
                                if not account or account["role"] != "student":
                                    raise StateError("Student login link is invalid; contact the administrator", 409)
                                if account["username"].casefold() != student["student_id"].casefold():
                                    conflict = conn.execute("SELECT id FROM accounts WHERE username=? COLLATE NOCASE AND id<>?", (student["student_id"], account_id)).fetchone()
                                    if conflict:
                                        raise StateError("Student number is already used by another login", 409)
                                conn.execute("UPDATE accounts SET username=?, password_hash=?, active=1, updated_at=? WHERE id=? AND role='student'",
                                             (student["student_id"], digest, t, account_id))
                            else:
                                account_id = new_id()
                                conn.execute("""INSERT INTO accounts (id,username,name,role,password_hash,active,created_at,updated_at)
                                                VALUES (?,?,?,'student',?,1,?,?)""",
                                             (account_id, student["student_id"], student["name"], digest, t, t))
                                conn.execute("UPDATE students SET account_id=?, updated_at=? WHERE id=?",
                                             (account_id, t, student["id"]))
                        else:
                            if not account_id:
                                return self.respond(400, {"error": "Create a login account first"})
                            active = int(_strict_bool(body.get("active"), "active") == "true")
                            conn.execute("UPDATE accounts SET active=?, updated_at=? WHERE id=? AND role='student'",
                                         (active, t, account_id))
                        if action == "password":
                            verified = conn.execute("SELECT * FROM accounts WHERE id=? AND role='student'", (account_id,)).fetchone()
                            if not verified or not verified["active"] or verified["username"].casefold() != student["student_id"].casefold() or not check_password(body["password"], verified["password_hash"]):
                                raise StateError("Unable to verify student login update", 409)
                            for failure_key in list(LOGIN_FAILURES):
                                if failure_key[1] == student["student_id"].lower():
                                    LOGIN_FAILURES.pop(failure_key, None)
                        conn.execute("DELETE FROM sessions WHERE account_id=?", (account_id,))
                        record_event(conn, "REGISTRY_ACCOUNT", "manual", status=action,
                                     raw={"studentId": student["student_id"], "actor": a["username"]})
                        bump_revision(conn)
                        conn.commit()
                        return self.respond(200, {"ok": True, "username": student["student_id"], "accountActive": bool(conn.execute("SELECT active FROM accounts WHERE id=?", (account_id,)).fetchone()["active"])})
                    if action == "update":
                        record_id = body.get("id")
                        if not record_id:
                            return self.respond(400, {"error": "Student record id required"})
                        existing = conn.execute(
                            "SELECT * FROM students WHERE id=?", (record_id,)
                        ).fetchone()
                        if not existing:
                            return self.respond(404, {"error": "Student record not found"})
                        vehicle = conn.execute(
                            "SELECT * FROM vehicles WHERE student_id=? ORDER BY created_at DESC LIMIT 1",
                            (record_id,),
                        ).fetchone()
                        updates = {}
                        if "name" in body:
                            name = str(body["name"]).strip()
                            if not 2 <= len(name) <= 70:
                                return self.respond(400, {"error": "Name must be 2–70 characters"})
                            updates["name"] = name
                        if "enrollment_status" in body:
                            if body["enrollment_status"] not in (
                                "active", "inactive", "graduated", "suspended"
                            ):
                                return self.respond(400, {"error": "Invalid enrollment status"})
                            updates["enrollment_status"] = body["enrollment_status"]
                        dates: dict[str, str | None] = {}
                        for field in ("effective_from", "effective_to"):
                            if field in body:
                                dates[field] = _iso_date_string(
                                    body[field], field, allow_empty=True
                                )
                            else:
                                dates[field] = existing[field] or None
                        _date_order(dates["effective_from"], dates["effective_to"],
                                    "effective_from", "effective_to")
                        for field in ("effective_from", "effective_to"):
                            if field in body:
                                updates[field] = dates[field]

                        vehicle_keys = (
                            "plate", "stickerId", "sticker_id", "stickerIssued",
                            "sticker_issued", "stickerExpiry", "sticker_expiry", "revoked",
                        )
                        vehicle_supplied = any(key in body for key in vehicle_keys)
                        vehicle_updates = {}
                        if vehicle_supplied:
                            plate = _valid_plate(
                                body.get("plate", vehicle["plate_normalized"] if vehicle else "")
                            )
                            sticker = _valid_sticker(
                                body.get("stickerId", body.get(
                                    "sticker_id", vehicle["sticker_id"] if vehicle else ""
                                ))
                            )
                            if not plate or not sticker:
                                return self.respond(400, {
                                    "error": "Plate and sticker must be supplied together",
                                })
                            issued = _iso_date_string(
                                body.get("stickerIssued", body.get(
                                    "sticker_issued", vehicle["sticker_issued"] if vehicle else None
                                )), "stickerIssued", default="2026-01-01",
                            )
                            expiry = _iso_date_string(
                                body.get("stickerExpiry", body.get(
                                    "sticker_expiry", vehicle["sticker_expiry"] if vehicle else None
                                )), "stickerExpiry", default="2027-06-30",
                            )
                            if vehicle is None or any(k in body for k in (
                                "stickerIssued", "sticker_issued", "stickerExpiry", "sticker_expiry"
                            )):
                                _date_order(issued, expiry, "stickerIssued", "stickerExpiry")
                            if conn.execute(
                                """SELECT 1 FROM vehicles WHERE sticker_id=? AND student_id<>?""",
                                (sticker, record_id),
                            ).fetchone():
                                return self.respond(409, {"error": "Sticker ID already in use"})
                            if conn.execute(
                                """SELECT v.id FROM vehicles v JOIN students s
                                   ON v.student_id=s.id
                                   WHERE v.plate_normalized=? AND v.student_id<>?
                                     AND s.enrollment_status='active' AND v.revoked=0""",
                                (plate, record_id),
                            ).fetchone():
                                return self.respond(409, {
                                    "error": f"Plate {plate} is already bound to an active student",
                                })
                            vehicle_updates.update({
                                "plate_normalized": plate, "sticker_id": sticker,
                                "sticker_issued": issued, "sticker_expiry": expiry,
                            })
                            if "revoked" in body:
                                vehicle_updates["revoked"] = (
                                    1 if _strict_bool(body["revoked"], "revoked") == "true" else 0
                                )
                        if updates:
                            updates["updated_at"] = now_ms()
                            conn.execute(
                                f"UPDATE students SET {', '.join(f'{k}=?' for k in updates)} WHERE id=?",
                                (*updates.values(), record_id),
                            )
                        if vehicle_supplied:
                            t = now_ms()
                            if vehicle:
                                vehicle_updates["updated_at"] = t
                                conn.execute(
                                    f"""UPDATE vehicles SET
                                        {', '.join(f'{k}=?' for k in vehicle_updates)}
                                        WHERE id=?""",
                                    (*vehicle_updates.values(), vehicle["id"]),
                                )
                            else:
                                conn.execute(
                                    """INSERT INTO vehicles
                                       (id, student_id, plate_normalized, sticker_id,
                                        sticker_issued, sticker_expiry, revoked,
                                        created_at, updated_at)
                                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                    (new_id(), record_id,
                                     vehicle_updates["plate_normalized"],
                                     vehicle_updates["sticker_id"],
                                     vehicle_updates["sticker_issued"],
                                     vehicle_updates["sticker_expiry"],
                                     vehicle_updates.get("revoked", 0), t, t),
                                )
                        if updates or vehicle_supplied:
                            if "name" in updates and existing["account_id"]:
                                conn.execute("UPDATE accounts SET name=?, updated_at=? WHERE id=?",
                                             (updates["name"], now_ms(), existing["account_id"]))
                            record_event(conn, "REGISTRY_UPDATED", "manual", status="updated",
                                         raw={"studentId": existing["student_id"], "actor": a["username"]})
                            bump_revision(conn)
                            conn.commit()
                        return self.respond(200, {"ok": True})
                    return self.respond(400, {"error": "Unknown student action"})
                except StateError as exc:
                    conn.rollback()
                    return self.respond(exc.status, {"error": str(exc)})

            if path == "/api/admin/cameras":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                action = body.get("action", "create")
                if action == "create":
                    t = now_ms()
                    cam_id = str(body.get("id") or new_id()).strip()
                    name = str(body.get("name", "")).strip()
                    location = str(body.get("location", "")).strip()
                    device_type = body.get("deviceType") or body.get("device_type") or "bay"
                    if not name or not location:
                        return self.respond(400, {"error": "Camera name and location required"})
                    if device_type not in ("entrance", "exit", "bay", "queue", "approach"):
                        return self.respond(400, {"error": "Invalid camera type"})
                    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{1,63}", cam_id):
                        return self.respond(400, {"error": "Invalid camera ID"})
                    if conn.execute(
                        "SELECT 1 FROM camera_devices WHERE id=?", (cam_id,)
                    ).fetchone():
                        return self.respond(409, {"error": "Camera ID already exists"})
                    _plaintext, key_hash = demo_data.issue_camera_key(cam_id)
                    conn.execute(
                        """INSERT INTO camera_devices
                           (id, name, location, device_type, config_json, api_key_hash,
                            created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (cam_id, name, location, device_type,
                         body.get("configJson") or body.get("config_json"),
                         key_hash, t, t),
                    )
                    bump_revision(conn)
                    conn.commit()
                    return self.respond(201, {"ok": True, "cameraId": cam_id})
                if action == "update":
                    cam_id = body.get("id")
                    if not cam_id:
                        return self.respond(400, {"error": "Camera id required"})
                    t = now_ms()
                    for field in ("name", "location", "device_type", "config_json", "status"):
                        if field in body:
                            value = body[field]
                            if field == "device_type" and value not in ("entrance", "exit", "bay", "queue", "approach"):
                                return self.respond(400, {"error": "Invalid camera type"})
                            if field == "status" and value not in ("online", "offline", "error"):
                                return self.respond(400, {"error": "Invalid camera status"})
                            conn.execute(
                                f"UPDATE camera_devices SET {field}=?, updated_at=? WHERE id=?",
                                (value, t, cam_id),
                            )
                    bump_revision(conn)
                    conn.commit()
                    return self.respond(200, {"ok": True})
                if action == "provision_key":
                    cam_id = body.get("id")
                    if not cam_id:
                        return self.respond(400, {"error": "Camera id required"})
                    if not conn.execute(
                        "SELECT 1 FROM camera_devices WHERE id=?", (cam_id,)
                    ).fetchone():
                        return self.respond(404, {"error": "Camera not found"})
                    _plaintext, key_hash = demo_data.issue_camera_key(cam_id)
                    conn.execute(
                        """UPDATE camera_devices SET api_key_hash=?, updated_at=?
                           WHERE id=?""",
                        (key_hash, now_ms(), cam_id),
                    )
                    bump_revision(conn)
                    conn.commit()
                    return self.respond(200, {
                        "ok": True, "cameraId": cam_id, "provisioned": True,
                    })
                return self.respond(400, {"error": "Unknown camera action"})

            if path == "/api/admin/opening":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                verified_bays = body.get("bays", {})
                if not isinstance(verified_bays, dict):
                    return self.respond(400, {"error": "bays must be an object"})
                if body.get("revision") is not None:
                    try:
                        expected = _integer(body["revision"], "revision")
                    except StateError as exc:
                        return self.respond(400, {"error": str(exc)})
                    if expected != current_revision(conn):
                        return self.respond(
                            409, {"error": "Another window changed the data. Latest record loaded."}
                        )
                t = now_ms()
                conflicts = []
                for bay_id, status in verified_bays.items():
                    if bay_id not in {f"S-{i:02d}" for i in range(1, 35)}:
                        return self.respond(400, {"error": f"Unknown bay {bay_id}"})
                    if status not in ("free", "occupied", "unknown", "blocked"):
                        return self.respond(400, {"error": f"Invalid status for {bay_id}"})
                    conn.execute(
                        """INSERT OR REPLACE INTO opening_inventory
                           (bay_id, status_at_open, verified_by, verified_at)
                           VALUES (?, ?, ?, ?)""",
                        (bay_id, status, a["id"], t),
                    )
                    owner = active_visit_for_bay(conn, bay_id)
                    if owner:
                        _open_bay_discrepancy(
                            conn, bay_id, owner["id"], "BAY_STATE_CONFLICT",
                            f"Opening verification for {bay_id} conflicts with active visit {owner['id']}",
                        )
                        conflicts.append(bay_id)
                        continue
                    conn.execute(
                        """UPDATE bays SET status=?, last_confirmed_at=?,
                           last_evidence_type='opening_verification' WHERE bay_id=?""",
                        (status, t, bay_id),
                    )
                bump_revision(conn)
                conn.commit()
                return self.respond(200, {"ok": True, "conflicts": conflicts})

            if path == "/api/admin/reset":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Admin required"})
                if body.get("confirm") != "RESET_DEMO":
                    return self.respond(400, {"error": "Confirmation required"})
                _reset_demo(conn)
                return self.respond(200, {"ok": True, "message": "Demo state reset"})

            if path == "/api/admin/adjustment":
                if a["role"] != "admin":
                    return self.respond(403, {"error": "Administrator access required"})
                adj = body.get("adjustment", 0)
                reason = str(body.get("reason", "")).strip()
                if not isinstance(adj, int) or not reason:
                    return self.respond(400, {"error": "Integer adjustment and reason required"})
                t = now_ms()
                conn.execute(
                    """UPDATE movement_counters
                       SET manual_adjustments = manual_adjustments + ?, last_updated=?
                       WHERE id=1""",
                    (adj, t),
                )
                record_event(
                    conn, "MANUAL_ADJUSTMENT", "manual", status="applied",
                    raw={"adjustment": adj, "reason": reason, "actor": a["name"]},
                )
                bump_revision(conn)
                conn.commit()
                return self.respond(200, {"ok": True, "vehiclesInside": compute_vehicles_inside(conn)})

        return self.respond(404, {"error": "Unknown endpoint"})

    def do_PATCH(self):
        return self.respond(404, {"error": "Not found"})

    def do_DELETE(self):
        return self.respond(404, {"error": "Not found"})


def _reset_demo(conn: sqlite3.Connection):
    """Reset all transactional data to the approved 20-occupied demo layout."""
    t = now_ms()
    # Break circular references before deleting rows that other tables point at.
    conn.execute("UPDATE bays SET assigned_visit_id=NULL")
    for table in ("gate_authorization_events", "gate_commands",
                  "gate_authorizations", "events", "corrections",
                  "flags", "visits", "gate_passes", "queue_observations",
                  "opening_inventory", "simulated_arrivals"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('demo_queue_enabled','false')")

    for i in range(1, 35):
        bay_id = f"S-{i:02d}"
        status = "occupied" if i in demo_data.INITIAL_OCCUPIED else "free"
        conn.execute(
            """UPDATE bays SET status=?, assigned_visit_id=NULL, last_confirmed_at=?,
               last_evidence_type='demo_reset' WHERE bay_id=?""",
            (status, t, bay_id),
        )
        conn.execute(
            """INSERT INTO opening_inventory
               (bay_id, status_at_open, verified_at) VALUES (?, ?, ?)""",
            (bay_id, status, t),
        )

    conn.execute(
        """UPDATE movement_counters
           SET opening_vehicles=?, confirmed_entries=0, confirmed_exits=0,
               manual_adjustments=0, last_updated=? WHERE id=1""",
        (len(demo_data.INITIAL_OCCUPIED), t),
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('facility', 'OPEN')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('notice', '')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('capacity', '34')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('threshold', '80')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('registry_approved', 'false')"
    )
    for key, value in (("auto_confirm_parking", "true"),
                       ("auto_release_bay", "true"),
                       ("require_sticker_scan", "false")):
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value)
        )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('pilot_notes', '{}')"
    )
    conn.execute(
        """INSERT INTO queue_observations
           (id, device_id, vehicle_count, label, observed_at, dwell_window_ms)
           VALUES (?, 'CAM-QUEUE', 3, 'MODERATE', ?, 3000)""",
        (new_id(), t - 5 * 60 * 1000),
    )
    bump_revision(conn)
    conn.commit()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mapúa ParkPulse camera-automated prototype")
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "3000")))
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--db", default=None, help="SQLite database path (default: parkpulse.db)")
    return p


def main():
    args = build_arg_parser().parse_args()

    configure_db(args.db)
    get_db()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    configure_camera_manager(port=server.server_port)
    print(f"ParkPulse v7.1: http://127.0.0.1:{args.port}/", flush=True)
    print("Public: / | Student: /student | Gate kiosk: /gate | Admin: /admin", flush=True)
    print("Vision events: POST /api/vision/event", flush=True)
    print(f"Database: {DB_PATH}", flush=True)
    print("Guard portal retired — cameras supply routine observations.", flush=True)
    try:
        server.serve_forever()
    finally:
        stop_camera_manager()
        server.server_close()


if __name__ == "__main__":
    main()
