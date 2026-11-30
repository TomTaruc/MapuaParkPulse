"""Regression tests for schema v4/v5 provenance and gate lifecycle storage."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import db_schema


class SchemaMigrationTests(unittest.TestCase):
    def test_fresh_database_has_v5_provenance_and_lifecycle_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db_schema.init_db(Path(tmp) / "fresh.db")
            try:
                version = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()[0]
                self.assertEqual(version, "5")
                event_cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
                gate_cols = {r[1] for r in conn.execute("PRAGMA table_info(gate_commands)")}
                auth_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(gate_authorizations)")
                }
                self.assertTrue(
                    {"evidence_type", "recognition_source", "simulated", "replay_of",
                     "source_ref"}.issubset(event_cols)
                )
                self.assertTrue(
                    {"authorization_id", "status", "expires_at", "recognition_source",
                     "simulated", "raw_data"}.issubset(gate_cols)
                )
                self.assertTrue(
                    {"request_key", "decision", "source", "evidence_type", "status",
                     "response_json"}.issubset(auth_cols)
                )
                indexes = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                self.assertIn("idx_gate_auth_one_active_lane", indexes)
                self.assertIn("idx_gate_cmd_one_active_raise_lane", indexes)
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM sqlite_master "
                        "WHERE type='table' AND name='gate_authorization_events'"
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                conn.close()

    def test_v3_database_migrates_forward_without_losing_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v3.db"
            conn = db_schema.init_db(path)

            # Recreate the v3 shape by removing only the v4 additions.
            for index in ("idx_events_dedup", "idx_gate_commands_status",
                          "idx_gate_auth_lane", "idx_gate_auth_status",
                          "idx_gate_auth_one_active_lane",
                          "idx_gate_cmd_one_active_raise_lane",
                          "idx_gate_auth_events_auth"):
                conn.execute(f"DROP INDEX IF EXISTS {index}")
            for column in ("evidence_type", "recognition_source", "simulated",
                           "replay_of", "source_ref"):
                conn.execute(f"ALTER TABLE events DROP COLUMN {column}")
            for column in ("authorization_id", "status", "expires_at",
                           "recognition_source", "simulated", "raw_data"):
                conn.execute(f"ALTER TABLE gate_commands DROP COLUMN {column}")
            conn.execute("DROP TABLE gate_authorization_events")
            conn.execute("DROP TABLE gate_authorizations")
            conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
            conn.commit()
            conn.close()

            migrated = db_schema.init_db(path)
            try:
                self.assertEqual(
                    migrated.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()[0],
                    "5",
                )
                self.assertTrue(
                    migrated.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='gate_authorizations'"
                    ).fetchone()
                )
                self.assertTrue(
                    migrated.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE name='gate_authorization_events'"
                    ).fetchone()
                )
                self.assertIn(
                    "simulated",
                    {r[1] for r in migrated.execute("PRAGMA table_info(gate_commands)")},
                )
                self.assertEqual(
                    migrated.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
                self.assertEqual(migrated.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                migrated.close()

    def test_v4_database_migrates_forward_to_v5_lifecycle_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v4.db"
            conn = db_schema.init_db(path)
            conn.execute(
                "DROP INDEX IF EXISTS idx_gate_auth_one_active_lane"
            )
            conn.execute(
                "DROP INDEX IF EXISTS idx_gate_cmd_one_active_raise_lane"
            )
            conn.execute("DROP TABLE gate_authorization_events")
            conn.execute("ALTER TABLE gate_commands DROP COLUMN simulated")
            conn.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
            conn.commit()
            conn.close()

            migrated = db_schema.init_db(path)
            try:
                self.assertEqual(
                    migrated.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()[0],
                    "5",
                )
                self.assertEqual(
                    migrated.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
                self.assertEqual(
                    migrated.execute("PRAGMA foreign_key_check").fetchall(), []
                )
                self.assertTrue(
                    migrated.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE name='idx_gate_auth_one_active_lane'"
                    ).fetchone()
                )
            finally:
                migrated.close()

    def test_authorization_ttl_setting_seeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db_schema.init_db(Path(tmp) / "settings.db")
            try:
                db_schema.seed_default_settings(conn)
                self.assertEqual(
                    db_schema.get_setting(conn, "authorization_ttl_seconds"), "180"
                )
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
