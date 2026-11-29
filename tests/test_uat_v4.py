"""V4 UAT acceptance regressions over the real HTTP server and SQLite domain.

Covers UAT-01 (bay ownership), UAT-02 (authoritative availability), UAT-04
(camera key auth), UAT-05 (registry validation), UAT-06 (settings validation),
UAT-07 (non-plate event identity) and UAT-08 (Student assignment payload).
UAT-03 CLI integration lives in tests/test_vision_worker.py.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import demo_data
import server


class V4UatAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        demo_data.CAMERA_KEYS_FILE = Path(cls.temp.name) / "camera_keys.json"
        server.configure_db(Path(cls.temp.name) / "parkpulse.db")
        server.get_db()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.worker = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.worker.start()
        cls.base_url = "http://127.0.0.1:" + str(cls.httpd.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.worker.join(timeout=2)
        server.configure_db(Path(cls.temp.name) / "parkpulse.db")
        cls.temp.cleanup()

    def setUp(self):
        with server.LOCK:
            conn = server.get_db()
            server._reset_demo(conn)
            conn.execute(
                "UPDATE students SET enrollment_status='active', "
                "effective_from='2026-08-01', effective_to=NULL"
            )
            conn.execute("DELETE FROM sessions")
            conn.commit()
        server.LOGIN_FAILURES.clear()

    # ── helpers ───────────────────────────────────────────────────────

    def api(self, path, method="GET", body=None, token=None, headers=None):
        all_headers = {"Content-Type": "application/json"}
        if token is not None:
            all_headers["Authorization"] = "Bearer " + token
        if headers:
            all_headers.update(headers)
        request = Request(
            self.base_url + path,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers=all_headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            try:
                return error.code, json.loads(error.read())
            except ValueError:
                return error.code, {}

    def login(self, username, password, portal):
        status, document = self.api("/api/auth/login", "POST", {
            "username": username, "password": password, "portal": portal,
        })
        self.assertEqual(status, 200, document)
        return document["token"]

    def admin_token(self):
        return self.login("admin.demo", "DemoAdmin#26", "staff")

    def student_token(self):
        return self.login("202600001", "DemoStudent#26", "student")

    def state(self, token):
        status, document = self.api("/api/state", token=token)
        self.assertEqual(status, 200, document)
        return document["state"]

    def summary(self):
        status, document = self.api("/api/public/summary")
        self.assertEqual(status, 200, document)
        return document

    def camera_key(self, device_id):
        keys = json.loads(demo_data.CAMERA_KEYS_FILE.read_text(encoding="utf-8"))
        return keys[device_id]

    def vision(self, event_type, device_id, **fields):
        key = fields.pop("key", self.camera_key(device_id))
        body = {
            "type": event_type,
            "deviceId": device_id,
            "eventId": fields.pop("eventId", uuid.uuid4().hex),
            "observedAt": fields.pop("observedAt", server.now_ms()),
            "sourceMode": fields.pop("sourceMode", "live"),
            "source": fields.pop("source", "webcam"),
            "simulated": fields.pop("simulated", False),
        }
        body.update(fields)
        headers = {"X-Camera-Key": key} if key else {}
        return self.api("/api/vision/event", "POST", body, headers=headers)

    def authorize(self, plate, lane="entrance", mode="manual", request_id=None):
        body = {"plate": plate, "lane": lane, "mode": mode}
        if request_id:
            body["requestId"] = request_id
        status, document = self.api("/api/gate/authorize", "POST", body)
        self.assertEqual(status, 200, document)
        return document

    def ack(self, authorization):
        status, document = self.api("/api/gate/ack", "POST", {
            "commandId": authorization["gate_command"]["id"],
        })
        self.assertEqual(status, 200, document)
        return document

    def cross(self, authorization, direction):
        status, document = self.api("/api/gate/cross", "POST", {
            "visitId": authorization["visit"]["id"],
            "direction": direction,
            "simulated": True,
            "authorizationId": authorization["authorizationId"],
            "requestId": uuid.uuid4().hex,
        })
        self.assertEqual(status, 200, document)
        return document

    def complete_entry(self, plate):
        authorization = self.authorize(plate)
        self.ack(authorization)
        self.cross(authorization, "inward")
        return authorization

    def complete_exit(self, plate):
        authorization = self.authorize(plate, lane="exit")
        self.ack(authorization)
        self.cross(authorization, "outward")
        return authorization

    def db_one(self, sql, params=()):
        with server.LOCK:
            row = server.get_db().execute(sql, params).fetchone()
        return dict(row) if row else None

    def db_all(self, sql, params=()):
        with server.LOCK:
            return [dict(r) for r in server.get_db().execute(sql, params).fetchall()]

    def flags(self):
        status, document = self.api("/api/admin/flags?status=all", token=self.admin_token())
        self.assertEqual(status, 200, document)
        return document["flags"]

    # ── UAT-01 ────────────────────────────────────────────────────────

    def test_uat01_ownership_survives_corrections_and_observations(self):
        admin = self.admin_token()
        first = self.complete_entry("ABC1234")
        bay = first["bay"]
        first_visit = first["visit"]["id"]

        state = self.state(admin)
        status, response = self.api("/api/admin/correction", "POST", {
            "bayId": bay, "after": "free", "reason": "Attempt to release an occupied bay",
            "observedAt": server.now_ms(), "revision": state["revision"],
        }, admin)
        self.assertEqual(status, 409, response)
        self.assertIn("Active visit", response["error"])

        status, document = self.api("/api/state", token=admin)
        self.assertEqual(status, 200, document)
        legacy_state = document["state"]
        legacy_state["bay"][bay] = "available"
        legacy_state["log"].insert(0, {
            "id": "EV-UAT01", "time": server.now_ms(), "type": "CORRECTION",
            "space": bay, "before": "occupied", "after": "available",
            "actor": "Demo Admin", "note": "Legacy release attempt", "countAfter": 20,
        })
        status, saved = self.api("/api/state", "POST", {
            "state": legacy_state, "revision": document["revision"],
        }, admin)
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["state"]["bay"][bay], "occupied")

        observed = self.vision(
            "BAY_OBSERVATION", "CAM-BAY-UPPER", bayId=bay, status="free"
        )
        self.assertEqual(observed[0], 200, observed[1])
        self.assertTrue(observed[1].get("flagged"), observed[1])

        bay_row = self.db_one(
            "SELECT status, assigned_visit_id FROM bays WHERE bay_id=?", (bay,)
        )
        self.assertEqual(bay_row["assigned_visit_id"], first_visit)
        self.assertNotEqual(bay_row["status"], "free")
        owned_flags = [
            f for f in self.flags()
            if f.get("bay_id") == bay and f.get("status") == "open"
        ]
        self.assertTrue(any(
            f.get("flag_type") in ("MANUAL_RELEASE_ACTIVE_VISIT", "BAY_STATE_CONFLICT")
            for f in owned_flags
        ))

        # Dedicated opening verification and discrepancy reconciliation must
        # respect the same ownership rule.
        status, opening_doc = self.api("/api/state", token=admin)
        self.assertEqual(status, 200, opening_doc)
        status, opening = self.api("/api/admin/opening", "POST", {
            "bays": {bay: "free"}, "revision": opening_doc["revision"],
        }, admin)
        self.assertEqual(status, 200, opening)
        self.assertIn(bay, opening.get("conflicts", []))
        bay_after_opening = self.db_one(
            "SELECT status, assigned_visit_id FROM bays WHERE bay_id=?", (bay,)
        )
        self.assertEqual(bay_after_opening["assigned_visit_id"], first_visit)

        status, resolved = self.api("/api/admin/resolve-flag", "POST", {
            "flagId": owned_flags[0]["id"], "resolution": "Attempted release during UAT",
            "after": "free",
        }, admin)
        self.assertEqual(status, 409, resolved)
        self.assertIn("Active visit owns", resolved["error"])
        self.assertEqual(
            self.db_one(
                "SELECT assigned_visit_id FROM bays WHERE bay_id=?", (bay,)
            )["assigned_visit_id"],
            first_visit,
        )

        second = self.complete_entry("DEF5678")
        self.assertNotEqual(second["bay"], bay)
        active = self.db_all(
            "SELECT id, assigned_bay FROM visits WHERE status IN ('active','hold')"
        )
        self.assertEqual(len(active), 2)
        self.assertEqual(
            {row["assigned_bay"] for row in active}, {bay, second["bay"]}
        )
        self.assertEqual(
            self.db_one("SELECT assigned_visit_id FROM bays WHERE bay_id=?", (bay,))[
                "assigned_visit_id"
            ],
            first_visit,
        )

        counters_before = self.db_one(
            "SELECT confirmed_entries, confirmed_exits FROM movement_counters WHERE id=1"
        )
        self.complete_exit("ABC1234")
        self.complete_exit("DEF5678")
        counters_after = self.db_one(
            "SELECT confirmed_entries, confirmed_exits FROM movement_counters WHERE id=1"
        )
        self.assertEqual(
            counters_after["confirmed_exits"] - counters_before["confirmed_exits"], 2
        )
        for bay_id in (bay, second["bay"]):
            released = self.db_one(
                "SELECT status, assigned_visit_id FROM bays WHERE bay_id=?", (bay_id,)
            )
            self.assertEqual(released["status"], "free")
            self.assertIsNone(released["assigned_visit_id"])
        self.assertEqual(self.db_one(
            "SELECT COUNT(*) AS c FROM visits WHERE status='closed'"
        )["c"], 2)

        # Force a lost reservation race: the candidate list still advertises a
        # free bay, but the authoritative row is already occupied. The denied
        # attempt must leave no provisional visit behind.
        with server.LOCK:
            conn = server.get_db()
            rows = server._bay_availability_rows(conn, server._capacity(conn))
            target = next(
                row["bay_id"] for row in rows if server._bay_is_assignable(row)
            )
            conn.execute(
                "UPDATE bays SET status='occupied' WHERE bay_id=?", (target,)
            )
            conn.commit()
            fake_rows = [dict(row) for row in rows]
            for row in fake_rows:
                if row["bay_id"] == target:
                    row["status"] = "free"
                    row["active_visit"] = 0
                    row["open_flag"] = 0
            with patch.object(server, "_bay_availability_rows", return_value=fake_rows):
                result = server.attempt_entry(
                    conn, "ABC1234", "", None, "CAM-ENTRANCE", "manual", 0.99
                )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "BAY_ASSIGNMENT_CONFLICT")
        self.assertEqual(
            self.db_all(
                "SELECT id FROM visits WHERE status='hold' AND assigned_bay=?",
                (target,),
            ),
            [],
        )
        self.assertEqual(
            self.db_one("SELECT status FROM bays WHERE bay_id=?", (target,))["status"],
            "occupied",
        )

    # ── UAT-02 ────────────────────────────────────────────────────────

    def test_uat02_single_availability_contract_across_consumers(self):
        admin = self.admin_token()
        student = self.student_token()

        summary = self.summary()
        legacy = self.state(admin)
        counts = legacy["bayCounts"]
        available_map = sum(1 for value in legacy["bay"].values() if value == "available")
        self.assertEqual(summary["available"], counts["assignable"])
        self.assertEqual(summary["available"], available_map)
        self.assertEqual(summary["occupied"], counts["unavailable"])
        self.assertEqual(summary["capacity"] - summary["available"], summary["occupied"])
        self.assertEqual(summary["available"], sum(z["free"] for z in summary["zones"]))
        self.assertEqual(
            counts["vehiclesInside"], summary["vehiclesInside"]
        )

        entry = self.complete_entry("ABC1234")
        summary_after = self.summary()
        legacy_after = self.state(admin)
        student_after = self.state(student)
        counts_after = legacy_after["bayCounts"]
        available_after = sum(
            1 for value in legacy_after["bay"].values() if value == "available"
        )
        self.assertEqual(summary_after["available"], counts_after["assignable"])
        self.assertEqual(summary_after["available"], available_after)
        self.assertEqual(summary_after["available"], summary["available"] - 1)
        self.assertEqual(
            summary_after["available"],
            sum(z["free"] for z in summary_after["zones"]),
        )
        self.assertEqual(legacy_after["bay"][entry["bay"]], "occupied")
        # A completed crossing confirms parking; the same visit must not remain
        # in the reserved/held class (V5-01 non-overlapping classification).
        self.assertEqual(counts_after["reserved"], 0)
        self.assertEqual(counts_after["held"], 0)
        self.assertEqual(
            counts_after["confirmedOccupied"],
            counts["confirmedOccupied"] + 1,
        )
        self.assertIsNotNone(student_after["myVisit"])
        self.assertEqual(student_after["myVisit"]["bay"], entry["bay"])

        gate = self.gate_state("entrance")
        self.assertEqual(gate["visit"]["bay"], entry["bay"])

        status, reports = self.api("/api/admin/reports", token=admin)
        self.assertEqual(status, 200, reports)
        self.assertTrue(any(
            event["event_type"] == "ENTRY_AUTHORIZED"
            for event in reports["movements"]
        ))

        # Exhaust assignable bays; authorization must deny without reserving.
        with server.LOCK:
            conn = server.get_db()
            conn.execute(
                """UPDATE bays SET status='blocked' WHERE bay_type='student'
                   AND status='free' AND assigned_visit_id IS NULL"""
            )
            conn.commit()
        exhausted = self.summary()
        self.assertEqual(exhausted["available"], 0)
        status, denied = self.api("/api/gate/authorize", "POST", {
            "plate": "GHI9012", "lane": "entrance", "mode": "manual",
        })
        self.assertEqual(status, 200, denied)
        self.assertFalse(denied["ok"])
        self.assertIn(denied["reason"], ("NO_BAYS_AVAILABLE", "NO_ELIGIBLE_BAY"))

    def gate_state(self, lane):
        status, document = self.api(f"/api/gate/state?lane={lane}")
        self.assertEqual(status, 200, document)
        return document

    # ── UAT-04 ────────────────────────────────────────────────────────

    def test_uat04_camera_events_require_secure_key_and_never_leak_it(self):
        admin = self.admin_token()
        status, created = self.api("/api/admin/cameras", "POST", {
            "id": "CAM-UAT", "name": "UAT entrance camera",
            "location": "Test entrance", "deviceType": "entrance",
            "configJson": json.dumps({"apiKey": "should-not-leak", "roi": "0,0,1,1"}),
        }, admin)
        self.assertEqual(status, 201, created)
        self.assertNotIn("key", json.dumps(created).lower())

        key = self.camera_key("CAM-UAT")
        self.assertGreaterEqual(len(key), 24)
        base = {
            "type": "HEARTBEAT", "deviceId": "CAM-UAT",
            "eventId": uuid.uuid4().hex, "observedAt": server.now_ms(),
            "sourceMode": "live", "source": "webcam", "simulated": False,
        }
        status, keyless = self.api(
            "/api/vision/event", "POST", base, headers={"Content-Type": "application/json"}
        )
        self.assertEqual(status, 401, keyless)
        status, wrong = self.api(
            "/api/vision/event", "POST", base, headers={"X-Camera-Key": "wrong-key"}
        )
        self.assertEqual(status, 401, wrong)
        status, accepted = self.api(
            "/api/vision/event", "POST", base, headers={"X-Camera-Key": key}
        )
        self.assertEqual(status, 200, accepted)

        status, duplicate = self.api("/api/admin/cameras", "POST", {
            "id": "CAM-UAT", "name": "Duplicate", "location": "Nowhere",
            "deviceType": "entrance",
        }, admin)
        self.assertEqual(status, 409, duplicate)

        status, mismatch = self.vision(
            "BAY_OBSERVATION", "CAM-UAT", bayId="S-11", status="free"
        )
        self.assertEqual(status, 400, mismatch)
        self.assertIn("bay camera", mismatch["error"].lower())

        status, seeded = self.vision(
            "QUEUE_OBSERVATION", "CAM-QUEUE", vehicleCount=2, dwellWindowMs=3000
        )
        self.assertEqual(status, 200, seeded)

        status, cameras = self.api("/api/admin/cameras", token=admin)
        self.assertEqual(status, 200, cameras)
        payload = json.dumps(cameras)
        self.assertNotIn("api_key_hash", payload)
        self.assertNotIn("should-not-leak", payload)
        self.assertNotIn(key, payload)
        self.assertIn("[redacted]", payload)

    # ── UAT-05 ────────────────────────────────────────────────────────

    def test_uat05_registry_dates_vehicles_and_account_separation(self):
        admin = self.admin_token()
        invalid_cases = (
            {"studentId": "TST0001", "name": "Bad Date", "effectiveFrom": "not-a-date"},
            {"studentId": "TST0002", "name": "Bad Calendar", "effectiveFrom": "2026-02-30"},
            {"studentId": "TST0003", "name": "Reversed", "effectiveFrom": "2027-01-01",
             "effectiveTo": "2026-01-01"},
            {"studentId": "TST0004", "name": "Plate Only", "plate": "TST1234"},
            {"studentId": "TST0005", "name": "Sticker Only", "stickerId": "STK-2026-901"},
            {"studentId": "TST0006", "name": "Bad Plate", "plate": "ABC12",
             "stickerId": "STK-2026-902"},
            {"studentId": "TST0007", "name": "Bad Sticker", "plate": "TST4321",
             "stickerId": "STK-2026-XX"},
            {"studentId": "TST0008", "name": "Reversed Sticker", "plate": "TST4322",
             "stickerId": "STK-2026-904", "stickerIssued": "2027-01-01",
             "stickerExpiry": "2026-01-01"},
        )
        for body in invalid_cases:
            with self.subTest(studentId=body["studentId"]):
                status, response = self.api("/api/admin/students", "POST", body, admin)
                self.assertEqual(status, 400, response)

        status, created = self.api("/api/admin/students", "POST", {
            "studentId": "TST1234", "name": "UAT Student",
            "effectiveFrom": "2026-01-01", "effectiveTo": "2027-12-31",
            "plate": "TST1234", "stickerId": "STK-2026-900",
            "stickerIssued": "2026-08-01", "stickerExpiry": "2027-06-30",
        }, admin)
        self.assertEqual(status, 201, created)

        status, duplicate_plate = self.api("/api/admin/students", "POST", {
            "studentId": "TST1235", "name": "Duplicate Plate",
            "plate": "TST1234", "stickerId": "STK-2026-903",
        }, admin)
        self.assertEqual(status, 409, duplicate_plate)
        status, duplicate_sticker = self.api("/api/admin/students", "POST", {
            "studentId": "TST1236", "name": "Duplicate Sticker",
            "plate": "TST5678", "stickerId": "STK-2026-900",
        }, admin)
        self.assertEqual(status, 409, duplicate_sticker)

        status, registry = self.api("/api/admin/students", token=admin)
        self.assertEqual(status, 200, registry)
        record = next(
            r for r in registry["students"] if r["student_id"] == "TST1234"
        )
        self.assertEqual(record["plate_normalized"], "TST1234")
        self.assertFalse(record["account_linked"])

        status, bad_update = self.api("/api/admin/students", "POST", {
            "action": "update", "id": record["id"], "effective_to": "2025-01-01",
        }, admin)
        self.assertEqual(status, 400, bad_update)
        after = self.db_one("SELECT effective_to FROM students WHERE id=?", (record["id"],))
        self.assertEqual(after["effective_to"], "2027-12-31")

        status, bad_partial = self.api("/api/admin/students", "POST", {
            "action": "update", "id": record["id"], "effective_from": "2026-13-01",
        }, admin)
        self.assertEqual(status, 400, bad_partial)

    # ── UAT-06 ────────────────────────────────────────────────────────

    def test_uat06_settings_validation_is_controlled_and_non_destructive(self):
        admin = self.admin_token()
        status, before = self.api("/api/admin/settings", token=admin)
        self.assertEqual(status, 200, before)

        malformed_queue = {
            "queue_bands": {
                "LOW": "0-1", "MODERATE": "2-3", "HEAVY": "4-999",
            }
        }
        status, response = self.api(
            "/api/admin/settings", "POST", malformed_queue, admin
        )
        self.assertEqual(status, 400, response)
        status, bad_bool = self.api(
            "/api/admin/settings", "POST", {"auto_release_bay": "maybe"}, admin
        )
        self.assertEqual(status, 400, bad_bool)
        status, bad_pilot = self.api(
            "/api/admin/settings", "POST", {"pilot_notes": []}, admin
        )
        self.assertEqual(status, 400, bad_pilot)

        status, after = self.api("/api/admin/settings", token=admin)
        self.assertEqual(status, 200, after)
        self.assertEqual(after["settings"], before["settings"])

        observation = self.vision(
            "QUEUE_OBSERVATION", "CAM-QUEUE", vehicleCount=3, dwellWindowMs=2500
        )
        self.assertEqual(observation[0], 200, observation[1])

        status, normalized = self.api(
            "/api/admin/settings", "POST", {"auto_release_bay": "ON"}, admin
        )
        self.assertEqual(status, 200, normalized)
        status, final = self.api("/api/admin/settings", token=admin)
        self.assertEqual(final["settings"]["auto_release_bay"], "true")
        self.api(
            "/api/admin/settings", "POST", {"auto_release_bay": "false"}, admin
        )

    # ── UAT-07 ────────────────────────────────────────────────────────

    def test_uat07_non_plate_event_replays_and_conflicts(self):
        # Bay observation: exact replay is a receipt, not another flag.
        bay_id = "S-11"
        identity = {
            "eventId": "UAT7-BAY-1", "observedAt": server.now_ms(),
        }
        first = self.vision(
            "BAY_OBSERVATION", "CAM-BAY-UPPER", bayId=bay_id, status="free", **identity
        )
        self.assertEqual(first[0], 200, first[1])
        flags_before = len(self.flags())
        replay = self.vision(
            "BAY_OBSERVATION", "CAM-BAY-UPPER", bayId=bay_id, status="free", **identity
        )
        self.assertEqual(replay[0], 200, replay[1])
        self.assertTrue(replay[1].get("transportReplay"), replay[1])
        self.assertEqual(len(self.flags()), flags_before)
        conflict = self.vision(
            "BAY_OBSERVATION", "CAM-BAY-UPPER", bayId="S-12", status="free", **identity
        )
        self.assertEqual(conflict[0], 409, conflict[1])

        # Queue observation: exact replay must not add another queue sample.
        queue_identity = {"eventId": "UAT7-QUEUE-1", "observedAt": server.now_ms()}
        first_queue = self.vision(
            "QUEUE_OBSERVATION", "CAM-QUEUE", vehicleCount=4,
            dwellWindowMs=3000, **queue_identity
        )
        self.assertEqual(first_queue[0], 200, first_queue[1])
        samples_before = self.db_one("SELECT COUNT(*) AS c FROM queue_observations")["c"]
        replay_queue = self.vision(
            "QUEUE_OBSERVATION", "CAM-QUEUE", vehicleCount=4,
            dwellWindowMs=3000, **queue_identity
        )
        self.assertEqual(replay_queue[0], 200, replay_queue[1])
        self.assertTrue(replay_queue[1].get("transportReplay"))
        self.assertEqual(
            self.db_one("SELECT COUNT(*) AS c FROM queue_observations")["c"],
            samples_before,
        )
        bad_queue = self.vision(
            "QUEUE_OBSERVATION", "CAM-QUEUE", vehicleCount=5,
            dwellWindowMs=3000, **queue_identity
        )
        self.assertEqual(bad_queue[0], 409, bad_queue[1])

        # Turn-away: exact replay must not cancel another hold or mutate state.
        hold = self.authorize("GHI9012")
        turn_identity = {"eventId": "UAT7-TURN-1", "observedAt": server.now_ms()}
        turn = self.vision(
            "TURN_AWAY", "CAM-ENTRANCE", visitId=hold["visit"]["id"], **turn_identity
        )
        self.assertEqual(turn[0], 200, turn[1])
        visits_before = self.db_one("SELECT COUNT(*) AS c FROM visits")["c"]
        replay_turn = self.vision(
            "TURN_AWAY", "CAM-ENTRANCE", visitId=hold["visit"]["id"], **turn_identity
        )
        self.assertEqual(replay_turn[0], 200, replay_turn[1])
        self.assertTrue(replay_turn[1].get("transportReplay"))
        self.assertEqual(self.db_one("SELECT COUNT(*) AS c FROM visits")["c"], visits_before)
        bad_turn = self.vision(
            "TURN_AWAY", "CAM-ENTRANCE", visitId="someone-else", **turn_identity
        )
        self.assertEqual(bad_turn[0], 409, bad_turn[1])

        # Release the unacknowledged hold authorization so the entrance lane
        # can legitimately accept the next plate.
        with server.LOCK:
            conn = server.get_db()
            conn.execute(
                "UPDATE gate_authorizations SET expires_at=0 WHERE id=?",
                (hold["authorizationId"],),
            )
            conn.commit()
            server._expire_gate_state(conn, "entrance")
            conn.commit()

        # Crossing: exact replay must not double-count the movement.
        entry = self.authorize("JKL3456")
        self.ack(entry)
        cross_identity = {"eventId": "UAT7-CROSS-1", "observedAt": server.now_ms()}
        crossing = self.vision(
            "CROSSING", "CAM-ENTRANCE", sourceMode="manual", source="manual",
            simulated=True, direction="inward", lane="entrance",
            visitId=entry["visit"]["id"],
            authorizationId=entry["authorizationId"], **cross_identity
        )
        self.assertEqual(crossing[0], 200, crossing[1])
        counters = self.db_one(
            "SELECT confirmed_entries, confirmed_exits FROM movement_counters WHERE id=1"
        )
        replay_cross = self.vision(
            "CROSSING", "CAM-ENTRANCE", sourceMode="manual", source="manual",
            simulated=True, direction="inward", lane="entrance",
            visitId=entry["visit"]["id"],
            authorizationId=entry["authorizationId"], **cross_identity
        )
        self.assertEqual(replay_cross[0], 200, replay_cross[1])
        self.assertTrue(replay_cross[1].get("transportReplay"))
        self.assertEqual(
            self.db_one(
                "SELECT confirmed_entries, confirmed_exits FROM movement_counters WHERE id=1"
            ),
            counters,
        )
        bad_cross = self.vision(
            "CROSSING", "CAM-ENTRANCE", sourceMode="manual", source="manual",
            simulated=True, direction="inward", lane="entrance",
            visitId="other-visit", authorizationId=entry["authorizationId"],
            **cross_identity
        )
        self.assertEqual(bad_cross[0], 409, bad_cross[1])

    # ── UAT-08 ────────────────────────────────────────────────────────

    def test_uat08_student_assignment_payload_and_automatic_clearing(self):
        student = self.student_token()
        before = self.state(student)
        self.assertIsNone(before["myVisit"])

        hold = self.authorize("ABC1234")
        holding = self.state(student)
        visit = holding["myVisit"]
        self.assertIsNotNone(visit)
        self.assertEqual(visit["bay"], hold["bay"])
        self.assertEqual(visit["plate"], "ABC1234")
        self.assertEqual(visit["status"], "hold")
        self.assertIsNone(visit["entryAt"])
        self.assertEqual(holding["bay"][hold["bay"]], "occupied")

        self.ack(hold)
        self.cross(hold, "inward")
        parked = self.state(student)["myVisit"]
        self.assertEqual(parked["status"], "active")
        self.assertIsNotNone(parked["entryAt"])
        self.assertIsNotNone(parked["parkedAt"])

        self.complete_exit("ABC1234")
        after = self.state(student)
        self.assertIsNone(after["myVisit"])
        self.assertEqual(after["bay"][hold["bay"]], "available")


if __name__ == "__main__":
    unittest.main()
