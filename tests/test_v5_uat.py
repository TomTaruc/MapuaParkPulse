"""V5-01 regressions for non-overlapping occupancy classifications.

These tests drive the real HTTP server and SQLite domain. They verify the
lifecycle counts that were previously overlapping: a confirmed parked visit
must not also remain reserved/held, and legacy ``occupied`` must continue to
mean unavailable rather than confirmed occupancy.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import demo_data
import server


class V5ClassificationAudit(unittest.TestCase):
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

    def admin_token(self):
        status, document = self.api("/api/auth/login", "POST", {
            "username": "admin.demo", "password": "DemoAdmin#26", "portal": "staff",
        })
        self.assertEqual(status, 200, document)
        return document["token"]

    def summary(self):
        status, document = self.api("/api/public/summary")
        self.assertEqual(status, 200, document)
        return document

    def authorize(self, plate, lane="entrance"):
        status, document = self.api("/api/gate/authorize", "POST", {
            "plate": plate, "lane": lane, "mode": "manual",
        })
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

    def assert_counts(self, summary, *, confirmed, reserved, assignable, inside):
        counts = summary["bayCounts"]
        self.assertEqual(counts["confirmedOccupied"], confirmed, counts)
        self.assertEqual(counts["physicallyOccupied"], confirmed, counts)
        self.assertEqual(counts["reserved"], reserved, counts)
        self.assertEqual(counts["held"], reserved, counts)
        self.assertEqual(counts["assignable"], assignable, counts)
        self.assertEqual(summary["available"], assignable, summary)
        self.assertEqual(counts["vehiclesInside"], inside, counts)
        self.assertEqual(summary["vehiclesInside"], inside, summary)
        self.assertEqual(counts["occupied"], counts["unavailable"])
        self.assertEqual(summary["occupied"], counts["unavailable"])
        self.assertEqual(
            sum(zone["confirmedOccupied"] for zone in summary["zones"]), confirmed
        )
        self.assertEqual(sum(zone["reserved"] for zone in summary["zones"]), reserved)
        self.assertEqual(sum(zone["free"] for zone in summary["zones"]), assignable)

    def test_v501_lifecycle_counts_are_non_overlapping(self):
        opening = self.summary()
        self.assert_counts(
            opening, confirmed=20, reserved=0, assignable=14, inside=20
        )

        entry = self.authorize("ABC1234")
        self.ack(entry)
        reserved_state = self.summary()
        self.assert_counts(
            reserved_state, confirmed=20, reserved=1, assignable=13, inside=20
        )
        self.assertEqual(reserved_state["bayCounts"]["held"], 1)

        crossed = self.cross(entry, "inward")
        self.assertEqual(crossed["parking"]["status"], "confirmed_parked")
        parked = self.summary()
        self.assert_counts(
            parked, confirmed=21, reserved=0, assignable=13, inside=21
        )

        exit_auth = self.authorize("ABC1234", lane="exit")
        self.ack(exit_auth)
        released = self.cross(exit_auth, "outward")
        self.assertTrue(released["ok"], released)
        exited = self.summary()
        self.assert_counts(
            exited, confirmed=20, reserved=0, assignable=14, inside=20
        )

        status, reports = self.api(
            "/api/admin/reports", token=self.admin_token()
        )
        self.assertEqual(status, 200, reports)
        self.assertEqual(reports["bayCounts"]["confirmedOccupied"], 20)
        self.assertEqual(reports["bayCounts"]["reserved"], 0)
        self.assertEqual(
            sum(zone["confirmedOccupied"] for zone in reports["zones"]), 20
        )

    def test_v501_auto_confirm_disabled_keeps_bay_reserved(self):
        token = self.admin_token()
        status, document = self.api("/api/admin/settings", "POST", {
            "auto_confirm_parking": False,
        }, token=token)
        self.assertEqual(status, 200, document)

        entry = self.authorize("ABC1234")
        self.ack(entry)
        crossed = self.cross(entry, "inward")
        self.assertNotIn("parking", crossed)
        state = self.summary()
        self.assert_counts(
            state, confirmed=20, reserved=1, assignable=13, inside=21
        )
        with server.LOCK:
            bay = server.get_db().execute(
                "SELECT status, assigned_visit_id FROM bays WHERE bay_id=?",
                (entry["bay"],),
            ).fetchone()
        self.assertEqual(bay["status"], "held")
        self.assertIsNotNone(bay["assigned_visit_id"])

    def test_v501_unresolved_discrepancy_stays_unavailable_after_exit(self):
        entry = self.authorize("ABC1234")
        self.ack(entry)
        self.cross(entry, "inward")
        exit_auth = self.authorize("ABC1234", lane="exit")
        self.ack(exit_auth)
        self.cross(exit_auth, "outward")

        bay = entry["bay"]
        with server.LOCK:
            conn = server.get_db()
            server._open_bay_discrepancy(
                conn, bay, None, "BAY_OBSERVATION",
                "Post-exit observation disagrees with the recorded vacancy",
            )
            conn.commit()

        state = self.summary()
        counts = state["bayCounts"]
        self.assertEqual(counts["confirmedOccupied"], 20)
        self.assertEqual(counts["reserved"], 0)
        self.assertGreaterEqual(counts["disputed"], 1)
        self.assertEqual(counts["assignable"], 13)
        self.assertEqual(counts["unavailable"], 21)
        self.assertEqual(state["occupied"], 21)

        with server.LOCK:
            row = server.get_db().execute(
                "SELECT status, assigned_visit_id FROM bays WHERE bay_id=?", (bay,)
            ).fetchone()
        self.assertIsNone(row["assigned_visit_id"])


if __name__ == "__main__":
    unittest.main()
