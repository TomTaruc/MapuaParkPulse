#!/usr/bin/env python3
"""One-time import of legacy JSON state and accounts into ParkPulse SQLite.

Safe to re-run: checks for a version marker before importing.
Preserves historical log entries and opening inventory.
Does NOT fabricate student identities for pre-occupied bays.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import uuid
from pathlib import Path

import db_schema

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "parkpulse_live_state.json"
ACCOUNTS_FILE = ROOT / "parkpulse_demo_accounts.json"
DB_FILE = Path(os.getenv("PARKPULSE_DB", str(ROOT / "parkpulse.db")))

IMPORT_VERSION = "legacy-json-v1"


def now_ms() -> int:
    return int(time.time() * 1000)


def main():
    conn = db_schema.init_db(DB_FILE)

    # Check if already imported
    cur = conn.execute("SELECT value FROM meta WHERE key='import_version'")
    row = cur.fetchone()
    if row and row["value"] == IMPORT_VERSION:
        print(f"Already imported ({IMPORT_VERSION}). Safe to re-run; no changes made.")
        return

    t = now_ms()

    # ── Import accounts ───────────────────────────────────────────────
    if ACCOUNTS_FILE.exists():
        accounts_doc = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        users = accounts_doc.get("users", [])
    else:
        users = []

    imported_accounts = 0
    for u in users:
        role = u.get("role", "")
        # Guard accounts are preserved as historical records but marked inactive
        if role == "guard":
            # Store in legacy_log instead
            conn.execute(
                "INSERT OR IGNORE INTO legacy_log (id, entry_json, imported_at) VALUES (?, ?, ?)",
                (
                    f"guard-account-{u.get('id', uuid.uuid4())}",
                    json.dumps(
                        {
                            "type": "LEGACY_GUARD_ACCOUNT",
                            "username": u.get("username"),
                            "name": u.get("name"),
                            "active": u.get("active"),
                            "createdAt": u.get("createdAt"),
                        }
                    ),
                    t,
                ),
            )
            continue

        if role not in ("student", "admin"):
            continue

        cur = conn.execute(
            "SELECT 1 FROM accounts WHERE username=? COLLATE NOCASE",
            (u.get("username", ""),),
        )
        if cur.fetchone():
            continue

        conn.execute(
            """INSERT INTO accounts (id, username, name, role, password_hash, active, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                u.get("id", str(uuid.uuid4())),
                u["username"],
                u["name"],
                role,
                u["passwordHash"],
                1 if u.get("active", True) else 0,
                u.get("createdAt", t),
                u.get("updatedAt", t),
            ),
        )
        imported_accounts += 1

    print(f"Imported {imported_accounts} accounts (guard accounts archived in legacy_log)")

    # ── Import state ──────────────────────────────────────────────────
    if STATE_FILE.exists():
        state_doc = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        state = state_doc.get("state", {})
    else:
        state = {}

    # Import settings
    setting_map = {
        "facility": str(state.get("facility", "OPEN")),
        "capacity": str(state.get("capacity", 34)),
        "threshold": str(state.get("threshold", 80)),
        "stale_minutes": str(state.get("staleMinutes", 60)),
        "queue_stale_minutes": str(state.get("queueStaleMinutes", 45)),
        "notice": str(state.get("notice", "")),
    }
    for key, value in setting_map.items():
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )

    # Seed bays
    db_schema.seed_bays(conn)

    # Import bay state as opening inventory
    bay_map = state.get("bay", {})
    initial_occupied = state.get("initialOccupied", [])

    for bay_id, bay_status in bay_map.items():
        db_status = "occupied" if bay_status == "occupied" else "free"
        conn.execute(
            "UPDATE bays SET status=?, last_confirmed_at=?, last_evidence_type='legacy_import' WHERE bay_id=?",
            (db_status, t, bay_id),
        )
        conn.execute(
            "INSERT OR IGNORE INTO opening_inventory (bay_id, status_at_open, verified_at) VALUES (?, ?, ?)",
            (bay_id, db_status, state.get("lastVerifiedAt", t)),
        )

    # Set movement counters from opening state
    occupied_count = sum(1 for s in bay_map.values() if s == "occupied")
    conn.execute(
        """INSERT OR REPLACE INTO movement_counters
           (id, opening_vehicles, confirmed_entries, confirmed_exits, manual_adjustments, last_updated)
           VALUES (1, ?, 0, 0, 0, ?)""",
        (occupied_count, t),
    )

    # Import log entries
    log = state.get("log", [])
    for entry in log:
        entry_id = entry.get("id", f"legacy-{uuid.uuid4()}")
        conn.execute(
            "INSERT OR IGNORE INTO legacy_log (id, entry_json, imported_at) VALUES (?, ?, ?)",
            (entry_id, json.dumps(entry), t),
        )

    # Import flags
    flags = state.get("flags", [])
    for flag in flags:
        flag_id = flag.get("id", str(uuid.uuid4()))
        conn.execute(
            "INSERT OR IGNORE INTO flags (id, flag_type, description, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                flag_id,
                flag.get("type", "LEGACY"),
                json.dumps(flag),
                flag.get("status", "open").lower(),
                flag.get("time", t),
            ),
        )

    # Mark import complete
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('import_version', ?)",
        (IMPORT_VERSION,),
    )
    conn.commit()

    print(f"Imported {len(log)} legacy log entries, {len(flags)} flags")
    print(f"Opening inventory: {occupied_count} occupied, {34 - occupied_count} free")
    print(f"Database: {DB_FILE}")
    print("Import complete.")


if __name__ == "__main__":
    main()
