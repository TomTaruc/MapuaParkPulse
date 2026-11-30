"""ParkPulse SQLite schema and helpers.

Creates all tables, indexes and triggers for the camera-automated prototype.
Call init_db(path) once at startup to get a connection with WAL mode and
foreign-key enforcement enabled.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

SCHEMA_VERSION = 5

DDL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ── Meta ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ── Settings ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ── Accounts (student + admin only) ──────────────────────────────────
CREATE TABLE IF NOT EXISTS accounts (
    id            TEXT PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name          TEXT NOT NULL,
    role          TEXT NOT NULL CHECK(role IN ('student','admin')),
    password_hash TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

-- ── Sessions ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

-- ── Students (enrollment registry) ───────────────────────────────────
CREATE TABLE IF NOT EXISTS students (
    id                TEXT PRIMARY KEY,
    student_id        TEXT NOT NULL UNIQUE,
    account_id        TEXT REFERENCES accounts(id),
    name              TEXT NOT NULL,
    enrollment_status TEXT NOT NULL CHECK(enrollment_status IN ('active','inactive','graduated','suspended')),
    effective_from    TEXT NOT NULL,
    effective_to      TEXT,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);

-- ── Vehicles (sticker + plate binding) ───────────────────────────────
CREATE TABLE IF NOT EXISTS vehicles (
    id               TEXT PRIMARY KEY,
    student_id       TEXT NOT NULL REFERENCES students(id),
    plate_normalized TEXT NOT NULL,
    sticker_id       TEXT NOT NULL UNIQUE,
    sticker_issued   TEXT NOT NULL,
    sticker_expiry   TEXT NOT NULL,
    revoked          INTEGER NOT NULL DEFAULT 0,
    revoked_at       INTEGER,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vehicles_plate ON vehicles(plate_normalized);
CREATE INDEX IF NOT EXISTS idx_vehicles_student ON vehicles(student_id);

-- ── Camera devices ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS camera_devices (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    location       TEXT NOT NULL,
    device_type    TEXT NOT NULL CHECK(device_type IN ('entrance','exit','bay','queue','approach')),
    status         TEXT NOT NULL DEFAULT 'offline' CHECK(status IN ('online','offline','error')),
    last_heartbeat INTEGER,
    config_json    TEXT,
    api_key_hash   TEXT,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL
);

-- ── Bays ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bays (
    bay_id           TEXT PRIMARY KEY,
    zone             TEXT NOT NULL,
    bay_type         TEXT NOT NULL DEFAULT 'student' CHECK(bay_type IN ('student','employee','motorcycle')),
    status           TEXT NOT NULL DEFAULT 'free' CHECK(status IN ('free','occupied','held','unknown','blocked')),
    assigned_visit_id TEXT REFERENCES visits(id),
    last_confirmed_at INTEGER,
    last_evidence_type TEXT,
    camera_id        TEXT REFERENCES camera_devices(id),
    polygon_json     TEXT,
    display_order    INTEGER NOT NULL DEFAULT 0
);

-- ── Visits ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS visits (
    id              TEXT PRIMARY KEY,
    student_id      TEXT NOT NULL REFERENCES students(id),
    vehicle_plate   TEXT NOT NULL,
    vehicle_id      TEXT REFERENCES vehicles(id),
    assigned_bay    TEXT REFERENCES bays(bay_id),
    observed_bay    TEXT,
    status          TEXT NOT NULL CHECK(status IN ('hold','active','exiting','closed','review','cancelled')),
    hold_at         INTEGER,
    entry_at        INTEGER,
    parked_at       INTEGER,
    exit_request_at INTEGER,
    exit_at         INTEGER,
    closed_at       INTEGER,
    gate_pass_id    TEXT REFERENCES gate_passes(id),
    sticker_id      TEXT,
    entry_event_id  TEXT,
    exit_event_id   TEXT,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visits_student ON visits(student_id);
CREATE INDEX IF NOT EXISTS idx_visits_plate ON visits(vehicle_plate);
CREATE INDEX IF NOT EXISTS idx_visits_bay ON visits(assigned_bay);
CREATE INDEX IF NOT EXISTS idx_visits_status ON visits(status);

-- ── Gate passes ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gate_passes (
    id         TEXT PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES students(id),
    visit_id   TEXT,
    code       TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at    INTEGER,
    one_time   INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_gate_passes_student ON gate_passes(student_id);
CREATE INDEX IF NOT EXISTS idx_gate_passes_code ON gate_passes(code);

-- ── Events ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    event_type    TEXT NOT NULL,
    source_mode   TEXT NOT NULL CHECK(source_mode IN ('live','replay','synthetic','test','manual')),
    device_id     TEXT REFERENCES camera_devices(id),
    lane          TEXT,
    zone          TEXT,
    bay           TEXT,
    observed_at   INTEGER NOT NULL,
    received_at   INTEGER NOT NULL,
    direction     TEXT,
    status        TEXT,
    confidence    REAL,
    attempt_id    TEXT,
    visit_id      TEXT REFERENCES visits(id),
    evidence_type TEXT NOT NULL DEFAULT 'observation',
    recognition_source TEXT NOT NULL DEFAULT 'unknown',
    simulated     INTEGER NOT NULL DEFAULT 0,
    replay_of     TEXT,
    source_ref    TEXT,
    raw_data      TEXT,
    processed     INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_device ON events(device_id);
CREATE INDEX IF NOT EXISTS idx_events_visit ON events(visit_id);
CREATE INDEX IF NOT EXISTS idx_events_observed ON events(observed_at);
-- Deduplication index
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedup
    ON events(device_id, event_type, observed_at, raw_data)
    WHERE raw_data IS NOT NULL;

-- ── Gate commands ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gate_commands (
    id                TEXT PRIMARY KEY,
    lane              TEXT NOT NULL,
    command           TEXT NOT NULL CHECK(command IN ('raise','lower')),
    visit_id          TEXT REFERENCES visits(id),
    source_mode       TEXT NOT NULL DEFAULT 'live'
                      CHECK(source_mode IN ('live','replay','synthetic','test','manual')),
    issued_at         INTEGER NOT NULL,
    ack_at            INTEGER,
    authorization_id  TEXT,
    status            TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active','acknowledged','completed','expired','cancelled')),
    expires_at        INTEGER,
    recognition_source TEXT NOT NULL DEFAULT 'camera',
    simulated         INTEGER NOT NULL DEFAULT 0,
    raw_data          TEXT
);
-- ── Authoritative kiosk decisions ───────────────────────────────────
-- One row per plate-read decision, whether it came from the webcam worker or
-- from the manual/synthetic kiosk. The gate page renders this server state;
-- the client never decides whether a vehicle is authorized.
CREATE TABLE IF NOT EXISTS gate_authorizations (
    id              TEXT PRIMARY KEY,
    request_key     TEXT NOT NULL UNIQUE,
    lane            TEXT NOT NULL CHECK(lane IN ('entrance','exit')),
    plate           TEXT NOT NULL,
    student_id      TEXT REFERENCES students(id),
    visit_id        TEXT REFERENCES visits(id),
    decision        TEXT NOT NULL CHECK(decision IN ('approved','denied')),
    reason          TEXT NOT NULL,
    detail          TEXT,
    source_mode     TEXT NOT NULL CHECK(source_mode IN ('live','replay','synthetic','test','manual')),
    source          TEXT NOT NULL,
    evidence_type   TEXT NOT NULL,
    device_id       TEXT,
    confidence      REAL,
    observed_at     INTEGER,
    issued_at       INTEGER NOT NULL,
    expires_at      INTEGER NOT NULL,
    ack_at          INTEGER,
    crossing_at     INTEGER,
    status          TEXT NOT NULL CHECK(status IN ('pending','acknowledged','crossed','expired','cancelled')),
    display         TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    raw_data        TEXT
);
CREATE INDEX IF NOT EXISTS idx_gate_auth_lane ON gate_authorizations(lane, issued_at DESC);
CREATE INDEX IF NOT EXISTS idx_gate_auth_status ON gate_authorizations(lane, status, expires_at);
-- One actionable approval per lane. Expired, crossed and cancelled rows are
-- excluded so the next observation can own the lane cleanly.
CREATE UNIQUE INDEX IF NOT EXISTS idx_gate_auth_one_active_lane
    ON gate_authorizations(lane)
    WHERE decision='approved' AND status IN ('pending','acknowledged');
-- The gate_commands partial index is created after migration because a v3
-- table has no `status` column when this DDL first runs.
-- A new event ID that repeats a plate/lane references the existing decision.
-- The mapping preserves event identity without issuing a second raise command.
CREATE TABLE IF NOT EXISTS gate_authorization_events (
    event_key        TEXT PRIMARY KEY,
    authorization_id TEXT NOT NULL REFERENCES gate_authorizations(id),
    event_type       TEXT NOT NULL,
    lane             TEXT NOT NULL,
    plate            TEXT NOT NULL,
    source_mode      TEXT NOT NULL,
    source           TEXT NOT NULL,
    device_id        TEXT,
    confidence       REAL,
    observed_at      INTEGER,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gate_auth_events_auth
    ON gate_authorization_events(authorization_id);

-- ── Corrections ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS corrections (
    id            TEXT PRIMARY KEY,
    bay_id        TEXT NOT NULL REFERENCES bays(bay_id),
    visit_id      TEXT REFERENCES visits(id),
    before_status TEXT NOT NULL,
    after_status  TEXT NOT NULL,
    reason        TEXT NOT NULL,
    observed_at   INTEGER NOT NULL,
    approver_id   TEXT NOT NULL REFERENCES accounts(id),
    approved_at   INTEGER NOT NULL,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corrections_bay ON corrections(bay_id);

-- ── Flags (discrepancies) ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS flags (
    id           TEXT PRIMARY KEY,
    flag_type    TEXT NOT NULL,
    bay_id       TEXT REFERENCES bays(bay_id),
    visit_id     TEXT REFERENCES visits(id),
    description  TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved','dismissed')),
    created_at   INTEGER NOT NULL,
    resolved_at  INTEGER,
    resolver_id  TEXT REFERENCES accounts(id),
    resolution   TEXT
);
CREATE INDEX IF NOT EXISTS idx_flags_status ON flags(status);

-- ── Queue observations ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS queue_observations (
    id              TEXT PRIMARY KEY,
    device_id       TEXT NOT NULL REFERENCES camera_devices(id),
    vehicle_count   INTEGER NOT NULL,
    label           TEXT NOT NULL CHECK(label IN ('LOW','MODERATE','HEAVY')),
    observed_at     INTEGER NOT NULL,
    dwell_window_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_queue_obs_time ON queue_observations(observed_at);

-- V9 demonstration queue: separate from actual camera observations.
CREATE TABLE IF NOT EXISTS simulated_arrivals (
    student_id TEXT PRIMARY KEY REFERENCES students(id),
    plate TEXT NOT NULL UNIQUE,
    arrived_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
-- ── Opening inventory ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS opening_inventory (
    bay_id          TEXT PRIMARY KEY REFERENCES bays(bay_id),
    status_at_open  TEXT NOT NULL,
    verified_by     TEXT REFERENCES accounts(id),
    verified_at     INTEGER
);

-- ── Legacy log (imported from JSON) ──────────────────────────────────
CREATE TABLE IF NOT EXISTS legacy_log (
    id          TEXT PRIMARY KEY,
    entry_json  TEXT NOT NULL,
    imported_at INTEGER NOT NULL
);

-- ── Movement counters ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS movement_counters (
    id                   INTEGER PRIMARY KEY CHECK(id = 1),
    opening_vehicles     INTEGER NOT NULL DEFAULT 0,
    confirmed_entries    INTEGER NOT NULL DEFAULT 0,
    confirmed_exits      INTEGER NOT NULL DEFAULT 0,
    manual_adjustments   INTEGER NOT NULL DEFAULT 0,
    last_updated         INTEGER NOT NULL
);
"""


def new_id() -> str:
    """Generate a short unique ID."""
    return str(uuid.uuid4())


def now_ms() -> int:
    """Current time in milliseconds since epoch."""
    import time
    return int(time.time() * 1000)


def _table_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row["sql"] if row and row["sql"] else ""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


EVENT_COLUMNS = [
    "id", "event_type", "source_mode", "device_id", "lane", "zone", "bay",
    "observed_at", "received_at", "direction", "status", "confidence",
    "attempt_id", "visit_id", "raw_data", "processed", "created_at",
]

# Added in schema v4. Kept separate so the v1 events-table rebuild, which only
# knows the original columns, remains valid for old databases.
EVENT_V4_COLUMNS = [
    ("evidence_type", "TEXT NOT NULL DEFAULT 'observation'"),
    ("recognition_source", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("simulated", "INTEGER NOT NULL DEFAULT 0"),
    ("replay_of", "TEXT"),
    ("source_ref", "TEXT"),
]

GATE_COMMAND_V4_COLUMNS = [
    ("authorization_id", "TEXT"),
    ("status", "TEXT NOT NULL DEFAULT 'active'"),
    ("expires_at", "INTEGER"),
    ("recognition_source", "TEXT NOT NULL DEFAULT 'camera'"),
    ("raw_data", "TEXT"),
]

GATE_COMMAND_V5_COLUMNS = [
    ("simulated", "INTEGER NOT NULL DEFAULT 0"),
]

GATE_AUTHORIZATION_DDL = """
CREATE TABLE IF NOT EXISTS gate_authorizations (
    id              TEXT PRIMARY KEY,
    request_key     TEXT NOT NULL UNIQUE,
    lane            TEXT NOT NULL CHECK(lane IN ('entrance','exit')),
    plate           TEXT NOT NULL,
    student_id      TEXT REFERENCES students(id),
    visit_id        TEXT REFERENCES visits(id),
    decision        TEXT NOT NULL CHECK(decision IN ('approved','denied')),
    reason          TEXT NOT NULL,
    detail          TEXT,
    source_mode     TEXT NOT NULL CHECK(source_mode IN ('live','replay','synthetic','test','manual')),
    source          TEXT NOT NULL,
    evidence_type   TEXT NOT NULL,
    device_id       TEXT,
    confidence      REAL,
    observed_at     INTEGER,
    issued_at       INTEGER NOT NULL,
    expires_at      INTEGER NOT NULL,
    ack_at          INTEGER,
    crossing_at     INTEGER,
    status          TEXT NOT NULL CHECK(status IN ('pending','acknowledged','crossed','expired','cancelled')),
    display         TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    raw_data        TEXT
);
CREATE INDEX IF NOT EXISTS idx_gate_auth_lane ON gate_authorizations(lane, issued_at DESC);
CREATE INDEX IF NOT EXISTS idx_gate_auth_status ON gate_authorizations(lane, status, expires_at);
CREATE INDEX IF NOT EXISTS idx_gate_commands_status ON gate_commands(lane, status, issued_at);
"""

GATE_V5_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_gate_auth_one_active_lane
    ON gate_authorizations(lane)
    WHERE decision='approved' AND status IN ('pending','acknowledged');
CREATE UNIQUE INDEX IF NOT EXISTS idx_gate_cmd_one_active_raise_lane
    ON gate_commands(lane)
    WHERE command='raise' AND status IN ('active','acknowledged');
CREATE TABLE IF NOT EXISTS gate_authorization_events (
    event_key        TEXT PRIMARY KEY,
    authorization_id TEXT NOT NULL REFERENCES gate_authorizations(id),
    event_type       TEXT NOT NULL,
    lane             TEXT NOT NULL,
    plate            TEXT NOT NULL,
    source_mode      TEXT NOT NULL,
    source           TEXT NOT NULL,
    device_id        TEXT,
    confidence       REAL,
    observed_at      INTEGER,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gate_auth_events_auth
    ON gate_authorization_events(authorization_id);
"""

EVENT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_device ON events(device_id);
CREATE INDEX IF NOT EXISTS idx_events_visit ON events(visit_id);
CREATE INDEX IF NOT EXISTS idx_events_observed ON events(observed_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedup
    ON events(device_id, event_type, observed_at, raw_data)
    WHERE raw_data IS NOT NULL;
"""

EVENTS_DDL = """
CREATE TABLE events (
    id            TEXT PRIMARY KEY,
    event_type    TEXT NOT NULL,
    source_mode   TEXT NOT NULL CHECK(source_mode IN ('live','replay','synthetic','test','manual')),
    device_id     TEXT REFERENCES camera_devices(id),
    lane          TEXT,
    zone          TEXT,
    bay           TEXT,
    observed_at   INTEGER NOT NULL,
    received_at   INTEGER NOT NULL,
    direction     TEXT,
    status        TEXT,
    confidence    REAL,
    attempt_id    TEXT,
    visit_id      TEXT REFERENCES visits(id),
    raw_data      TEXT,
    processed     INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL
);
"""


def _migrate(conn: sqlite3.Connection):
    """Apply small, forward-only migrations to databases created by v1.

    SQLite cannot alter a CHECK constraint, so the events table is rebuilt once
    to admit the ``manual`` source mode. Later versions add provenance columns
    and the authoritative gate-authorization table.
    """
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    version = int(row["value"]) if row else 0

    if version < 2:
        sql = _table_sql(conn, "events")
        if sql and "'manual'" not in sql:
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("ALTER TABLE events RENAME TO events_v1")
            conn.execute(EVENTS_DDL)
            cols = ", ".join(EVENT_COLUMNS)
            conn.execute(
                f"INSERT INTO events ({cols}) SELECT {cols} FROM events_v1"
            )
            conn.execute("DROP TABLE events_v1")
            conn.executescript(EVENT_INDEX_DDL)
            conn.execute("PRAGMA foreign_keys=ON")
        gate_sql = _table_sql(conn, "gate_commands")
        if gate_sql and "source_mode" not in _columns(conn, "gate_commands"):
            conn.execute(
                "ALTER TABLE gate_commands ADD COLUMN source_mode TEXT NOT NULL DEFAULT 'live'"
            )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '2')"
        )
        conn.commit()
        version = 2

    if version < 3:
        # New prototype settings are inserted by seed_default_settings(); this
        # step only records the version bump for existing databases.
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '3')"
        )
        conn.commit()

    if version < 4:
        # Provenance columns make evidence classes auditable, and the new
        # authorization table is the server-side source of truth for the kiosk.
        for table, columns in (
            ("events", EVENT_V4_COLUMNS),
            ("gate_commands", GATE_COMMAND_V4_COLUMNS),
        ):
            present = _columns(conn, table)
            for name, declaration in columns:
                if name not in present:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        if not _table_sql(conn, "gate_authorizations"):
            conn.executescript(GATE_AUTHORIZATION_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '4')"
        )
        conn.commit()
        version = 4

    if version < 5:
        # v5 separates recognition provenance from barrier execution mode,
        # enforces one active approval per lane, and binds repeat observation
        # IDs to the authorization they reference.
        present = _columns(conn, "gate_commands")
        for name, declaration in GATE_COMMAND_V5_COLUMNS:
            if name not in present:
                conn.execute(f"ALTER TABLE gate_commands ADD COLUMN {name} {declaration}")
        conn.execute(
            """UPDATE gate_commands SET simulated=1
               WHERE source_mode IN ('replay','synthetic','test','manual')"""
        )
        conn.executescript(GATE_V5_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '5')"
        )
        conn.commit()


def init_db(db_path: str | Path) -> sqlite3.Connection:
    """Create or open the ParkPulse database with full schema."""
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(DDL)

    # Check/set schema version
    cur = conn.execute("SELECT value FROM meta WHERE key='schema_version'")
    row = cur.fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    else:
        _migrate(conn)

    # Created after migration: an existing v3 gate_commands table does not yet
    # have the `status` column when the DDL above is executed.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_gate_commands_status "
        "ON gate_commands(lane, status, issued_at)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_gate_cmd_one_active_raise_lane "
        "ON gate_commands(lane) "
        "WHERE command='raise' AND status IN ('active','acknowledged')"
    )
    conn.commit()
    return conn


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    cur = conn.execute("SELECT value FROM settings WHERE key=?", (key,))
    row = cur.fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str):
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, value),
    )
    conn.commit()


def seed_default_settings(conn: sqlite3.Connection):
    """Insert default settings if not already present."""
    defaults = {
        "facility": "OPEN",
        "capacity": "34",
        "threshold": "80",
        "stale_minutes": "60",
        "queue_stale_minutes": "45",
        "notice": "",
        "queue_bands": json.dumps({"LOW": [0, 1], "MODERATE": [2, 3], "HEAVY": [4, 999]}),
        "queue_dwell_ms": "3000",
        "demo_queue_enabled": "false",
        "hold_timeout_seconds": "300",
        "pass_ttl_seconds": "300",
        "authorization_ttl_seconds": "180",
        # Camera-automation prototype switches. These are simulation aids,
        # not claims about real sensors.
        "auto_confirm_parking": "true",
        "auto_release_bay": "true",
        "require_sticker_scan": "false",
        "registry_approved": "false",
        "pilot_notes": "{}",
    }
    for key, value in defaults.items():
        cur = conn.execute("SELECT 1 FROM settings WHERE key=?", (key,))
        if cur.fetchone() is None:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)", (key, value)
            )
    conn.commit()


ZONES = {
    "Upper": list(range(1, 13)),
    "Inner": list(range(13, 19)),
    "West": list(range(19, 27)),
    "Central": list(range(27, 35)),
}
ZONE_FOR_BAY = {}
for zone_name, bay_nums in ZONES.items():
    for n in bay_nums:
        ZONE_FOR_BAY[f"S-{n:02d}"] = zone_name


def seed_bays(conn: sqlite3.Connection):
    """Create the 34 student bays if they don't exist."""
    cur = conn.execute("SELECT COUNT(*) as c FROM bays")
    if cur.fetchone()["c"] > 0:
        return
    t = now_ms()
    for i in range(1, 35):
        bay_id = f"S-{i:02d}"
        zone = ZONE_FOR_BAY[bay_id]
        conn.execute(
            """INSERT INTO bays (bay_id, zone, bay_type, status, display_order)
               VALUES (?, ?, 'student', 'free', ?)""",
            (bay_id, zone, i),
        )
    conn.commit()
