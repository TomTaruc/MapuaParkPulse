#!/usr/bin/env python3
"""Shared demonstration registry and idempotent bootstrap helpers.

The server, ``seed_demo.py`` and the vision worker all use this module so a
fresh clone has the same students, vehicles, cameras and opening inventory.

Demo identities are NOT university accounts. For class demonstration only.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import date
from pathlib import Path

import db_schema
from db_schema import new_id, now_ms

ROOT = Path(__file__).resolve().parent
CAMERA_KEYS_FILE = ROOT / "camera_keys.json"

DEMO_ADMIN = {
    "username": "admin.demo",
    "name": "Demo Admin",
    "password": "DemoAdmin#26",
}

STUDENTS = [
    {"student_id": "202600001", "name": "Demo Student", "username": "202600001", "password": "DemoStudent#26"},
    {"student_id": "202600002", "name": "Ana Reyes", "username": "202600002", "password": "DemoAna#2026"},
    {"student_id": "202600003", "name": "Ben Santos", "username": "202600003", "password": "DemoBen#2026"},
    {"student_id": "202600004", "name": "Carlo Mendoza", "username": "202600004", "password": "DemoCarlo#2026"},
    {"student_id": "202600005", "name": "Diana Cruz", "username": "202600005", "password": "DemoDiana#2026"},
    {"student_id": "202600006", "name": "Emil Torres", "username": "202600006", "password": "DemoEmil#2026"},
    {"student_id": "202600007", "name": "Faye Lim", "username": "202600007", "password": "DemoFaye#2026"},
    {"student_id": "202600008", "name": "Gino Ramos", "username": "202600008", "password": "DemoGino#2026"},
    {"student_id": "202600009", "name": "Hannah Villanueva", "username": "202600009", "password": "DemoHannah#2026"},
    {"student_id": "202600010", "name": "Ian Aquino", "username": "202600010", "password": "DemoIan#2026"},
]

# Philippine-style plates: three letters + four digits.
VEHICLES = [
    {"student_idx": 0, "plate": "ABC1234", "sticker": "STK-2026-001", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 1, "plate": "DEF5678", "sticker": "STK-2026-002", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 2, "plate": "GHI9012", "sticker": "STK-2026-003", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 3, "plate": "JKL3456", "sticker": "STK-2026-004", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 4, "plate": "MNO7890", "sticker": "STK-2026-005", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 5, "plate": "PQR1122", "sticker": "STK-2026-006", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 6, "plate": "STU3344", "sticker": "STK-2026-007", "expiry": "2027-06-30", "status": "active"},
    {"student_idx": 7, "plate": "VWX5566", "sticker": "STK-2025-008", "expiry": "2026-01-15", "status": "active"},
    {"student_idx": 8, "plate": "YZA7788", "sticker": "STK-2025-009", "expiry": "2025-12-31", "status": "active"},
    {"student_idx": 9, "plate": "BCD9900", "sticker": "STK-2026-010", "expiry": "2027-06-30", "status": "revoked"},
]

# Cameras are ordinary registry rows. Demo API keys are generated locally on
# first seed and written only to camera_keys.json (gitignored); no key literal
# is stored in tracked source.
CAMERAS = [
    {"id": "CAM-ENTRANCE", "name": "Entrance LPR camera", "location": "Basement entrance", "device_type": "entrance"},
    {"id": "CAM-EXIT", "name": "Exit LPR camera", "location": "Basement exit", "device_type": "exit"},
    {"id": "CAM-QUEUE", "name": "Entrance queue camera", "location": "Entrance approach", "device_type": "queue"},
    {"id": "CAM-BAY-UPPER", "name": "Upper zone bay camera", "location": "Upper basement", "device_type": "bay"},
]

INITIAL_OCCUPIED = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 15, 16, 19, 20, 21, 22, 27, 28}
ALL_BAYS = [f"S-{i:02d}" for i in range(1, 35)]

DEFAULT_SETTINGS = {
    "auto_confirm_parking": "true",
    "auto_release_bay": "true",
    "require_sticker_scan": "false",
    "authorization_ttl_seconds": "180",
    "registry_approved": "false",
    "pilot_notes": "{}",
}

SEED_VERSION = "seed-v2"


def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 175_000)
    return salt.hex() + ":" + hashed.hex()


def api_key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def issue_camera_key(device_id: str, path=None) -> tuple[str, str]:
    """Generate a secure camera key and persist it only in the local key file.

    The plaintext is returned solely so the caller can write/verify the hash;
    server responses never include it. The database stores the SHA-256 hash.
    """
    key_file = Path(path) if path is not None else CAMERA_KEYS_FILE
    keys: dict[str, str] = {}
    if key_file.exists():
        try:
            loaded = json.loads(key_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                keys = {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError):
            keys = {}
    secret = secrets.token_urlsafe(32)
    keys[str(device_id)] = secret
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(json.dumps(keys, indent=2), encoding="utf-8")
    return secret, api_key_hash(secret)


def _ensure_account(conn, username, name, role, password, force=False) -> str:
    row = conn.execute(
        "SELECT id FROM accounts WHERE username=? COLLATE NOCASE", (username,)
    ).fetchone()
    t = now_ms()
    if row:
        if force:
            conn.execute(
                "UPDATE accounts SET name=?, role=?, password_hash=?, active=1, updated_at=? WHERE id=?",
                (name, role, password_hash(password), t, row["id"]),
            )
        return row["id"]
    account_id = new_id()
    conn.execute(
        """INSERT INTO accounts (id, username, name, role, password_hash, active, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 1, ?, ?)""",
        (account_id, username, name, role, password_hash(password), t, t),
    )
    return account_id


def _ensure_cameras(conn, force=False) -> dict:
    keys = {}
    if CAMERA_KEYS_FILE.exists():
        try:
            loaded = json.loads(CAMERA_KEYS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                keys = {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError):
            keys = {}
    t = now_ms()
    for cam in CAMERAS:
        key = keys.get(cam["id"])
        if force or not key:
            key = secrets.token_urlsafe(24)
        keys[cam["id"]] = key
        row = conn.execute("SELECT * FROM camera_devices WHERE id=?", (cam["id"],)).fetchone()
        if row is None:
            conn.execute(
                """INSERT INTO camera_devices
                   (id, name, location, device_type, status, api_key_hash, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'offline', ?, ?, ?)""",
                (cam["id"], cam["name"], cam["location"], cam["device_type"],
                 api_key_hash(key), t, t),
            )
        elif force or not row["api_key_hash"] or row["api_key_hash"] != api_key_hash(key):
            conn.execute(
                """UPDATE camera_devices
                   SET name=?, location=?, device_type=?, api_key_hash=?, updated_at=?
                   WHERE id=?""",
                (cam["name"], cam["location"], cam["device_type"], api_key_hash(key), t, cam["id"]),
            )
    try:
        CAMERA_KEYS_FILE.write_text(json.dumps(keys, indent=2), encoding="utf-8")
    except OSError:
        pass
    return keys


def _ensure_initial_occupancy(conn, force=False) -> bool:
    """Seed the legacy 20-occupied / 14-free opening layout once."""
    has_visits = conn.execute("SELECT COUNT(*) AS c FROM visits").fetchone()["c"] > 0
    has_opening = conn.execute("SELECT COUNT(*) AS c FROM opening_inventory").fetchone()["c"] > 0
    if has_visits:
        return False
    if has_opening and not force:
        return False

    t = now_ms()
    conn.execute("UPDATE bays SET assigned_visit_id=NULL")
    for i in range(1, 35):
        bay_id = f"S-{i:02d}"
        status = "occupied" if i in INITIAL_OCCUPIED else "free"
        conn.execute(
            """UPDATE bays SET status=?, last_confirmed_at=?, last_evidence_type='demo_opening'
               WHERE bay_id=?""",
            (status, t, bay_id),
        )
        conn.execute(
            """INSERT OR REPLACE INTO opening_inventory
               (bay_id, status_at_open, verified_at) VALUES (?, ?, ?)""",
            (bay_id, status, t),
        )
    conn.execute(
        """UPDATE movement_counters
           SET opening_vehicles=?, confirmed_entries=0, confirmed_exits=0,
               manual_adjustments=0, last_updated=?
           WHERE id=1""",
        (len(INITIAL_OCCUPIED), t),
    )
    return True


def ensure_demo_data(conn, force: bool = False) -> dict:
    """Create the complete demo registry and opening state if missing.

    Safe to call on every server start. ``force`` refreshes demo credentials,
    vehicle bindings and camera keys, but never deletes visits or audit events.
    """
    db_schema.seed_default_settings(conn)
    db_schema.seed_bays(conn)

    # Extra prototype settings (also added to seed_default_settings for new DBs).
    for key, value in DEFAULT_SETTINGS.items():
        if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone() is None:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (key, value))

    admin_id = _ensure_account(
        conn, DEMO_ADMIN["username"], DEMO_ADMIN["name"], "admin",
        DEMO_ADMIN["password"], force=force,
    )

    t = now_ms()
    student_ids = []
    for s in STUDENTS:
        account_id = _ensure_account(
            conn, s["username"], s["name"], "student", s["password"], force=force
        )
        row = conn.execute(
            "SELECT id FROM students WHERE student_id=?", (s["student_id"],)
        ).fetchone()
        if row:
            student_id = row["id"]
            if force:
                conn.execute(
                    """UPDATE students SET account_id=?, name=?, enrollment_status='active',
                       effective_from='2026-08-01', effective_to=NULL, updated_at=?
                       WHERE id=?""",
                    (account_id, s["name"], t, student_id),
                )
            elif not conn.execute(
                "SELECT account_id FROM students WHERE id=?", (student_id,)
            ).fetchone()["account_id"]:
                conn.execute(
                    "UPDATE students SET account_id=?, updated_at=? WHERE id=?",
                    (account_id, t, student_id),
                )
        else:
            student_id = new_id()
            conn.execute(
                """INSERT INTO students
                   (id, student_id, account_id, name, enrollment_status, effective_from,
                    effective_to, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'active', '2026-08-01', NULL, ?, ?)""",
                (student_id, s["student_id"], account_id, s["name"], t, t),
            )
        student_ids.append(student_id)

    for v in VEHICLES:
        student_id = student_ids[v["student_idx"]]
        revoked = 1 if v["status"] == "revoked" else 0
        row = conn.execute(
            "SELECT id FROM vehicles WHERE sticker_id=?", (v["sticker"],)
        ).fetchone()
        if row:
            if force:
                conn.execute(
                    """UPDATE vehicles SET student_id=?, plate_normalized=?, sticker_issued='2026-08-01',
                       sticker_expiry=?, revoked=?, revoked_at=?, updated_at=? WHERE id=?""",
                    (student_id, v["plate"], v["expiry"], revoked,
                     t if revoked else None, t, row["id"]),
                )
        else:
            conn.execute(
                """INSERT INTO vehicles
                   (id, student_id, plate_normalized, sticker_id, sticker_issued,
                    sticker_expiry, revoked, revoked_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, '2026-08-01', ?, ?, ?, ?, ?)""",
                (new_id(), student_id, v["plate"], v["sticker"], v["expiry"],
                 revoked, t if revoked else None, t, t),
            )

    keys = _ensure_cameras(conn, force=force)

    if conn.execute("SELECT COUNT(*) AS c FROM movement_counters").fetchone()["c"] == 0:
        conn.execute(
            """INSERT INTO movement_counters
               (id, opening_vehicles, confirmed_entries, confirmed_exits,
                manual_adjustments, last_updated)
               VALUES (1, 0, 0, 0, 0, ?)""",
            (t,),
        )

    seeded_opening = _ensure_initial_occupancy(conn, force=force)

    # A qualitative entrance observation so the Student/Admin views are populated.
    if conn.execute("SELECT COUNT(*) AS c FROM queue_observations").fetchone()["c"] == 0:
        conn.execute(
            """INSERT INTO queue_observations
               (id, device_id, vehicle_count, label, observed_at, dwell_window_ms)
               VALUES (?, 'CAM-QUEUE', 3, 'MODERATE', ?, 3000)""",
            (new_id(), t - 5 * 60 * 1000),
        )

    if conn.execute("SELECT 1 FROM meta WHERE key='revision'").fetchone() is None:
        conn.execute("INSERT INTO meta (key, value) VALUES ('revision', '1')")

    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('seed_version', ?)",
        (SEED_VERSION,),
    )
    conn.commit()

    return {
        "students": len(STUDENTS),
        "vehicles": len(VEHICLES),
        "cameras": len(CAMERAS),
        "admin_id": admin_id,
        "seeded_opening": seeded_opening,
        "camera_keys": keys,
    }


def today_iso() -> str:
    return date.today().isoformat()
