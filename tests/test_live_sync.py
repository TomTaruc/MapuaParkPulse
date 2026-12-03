"""Regression tests for the camera-automated ParkPulse prototype.

These tests exercise the real SQLite-backed server over HTTP. They cover the
legacy Student/Admin state adapter, enrollment/sticker authorization, paper
plates without a physical sticker scan, the simulated barrier lifecycle,
camera authentication, denial auditing, and retirement of presentation boards.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import demo_data
import server


class ParkPulseAudit(unittest.TestCase):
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
        req = Request(
            self.base_url + path,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers=all_headers,
            method=method,
        )
        try:
            with urlopen(req, timeout=10) as response:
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
        return document

    def counts(self, document):
        state = document["state"]
        occupied = sum(
            state["bay"][f"S-{n:02d}"] == "occupied"
            for n in range(1, state["capacity"] + 1)
        )
        return occupied, state["capacity"] - occupied

    def camera_key(self, device_id):
        keys = json.loads(demo_data.CAMERA_KEYS_FILE.read_text(encoding="utf-8"))
        return keys[device_id]

    def gate_pending(self, lane):
        status, document = self.api(f"/api/gate/state?lane={lane}")
        self.assertEqual(status, 200, document)
        return document

    def authorize(self, plate, lane="entrance", mode="manual", sticker=None,
                  request_id=None):
        body = {"plate": plate, "lane": lane, "mode": mode}
        if sticker is not None:
            body["stickerId"] = sticker
        if request_id is not None:
            body["requestId"] = request_id
        status, document = self.api("/api/gate/authorize", "POST", body)
        self.assertEqual(status, 200, document)
        return document

    def cross(self, authorization, direction, simulated=True, **extra):
        body = {
            "visitId": authorization["visit"]["id"],
            "direction": direction,
            "simulated": simulated,
            "authorizationId": authorization["authorizationId"],
            "requestId": uuid.uuid4().hex,
        }
        body.update(extra)
        return self.api("/api/gate/cross", "POST", body)

    def camera_event(self, event_type, device_id, key=None, **fields):
        body = {
            "type": event_type,
            "deviceId": device_id,
            "eventId": uuid.uuid4().hex,
            "observedAt": server.now_ms(),
            "sourceMode": "live",
            "source": "webcam",
            "simulated": False,
        }
        body.update(fields)
        headers = {"X-Camera-Key": key or self.camera_key(device_id)}
        return self.api("/api/vision/event", "POST", body, headers=headers)

    def db_count(self, sql, params=()):
        with server.LOCK:
            return server.get_db().execute(sql, params).fetchone()["c"]

    def side_effects(self):
        """Snapshot all domain writes a transport replay must not repeat."""
        with server.LOCK:
            conn = server.get_db()
            event_counts = {
                row["event_type"]: row["c"]
                for row in conn.execute(
                    "SELECT event_type, COUNT(*) c FROM events GROUP BY event_type"
                )
            }
            command_counts = {
                row["command"]: row["c"]
                for row in conn.execute(
                    "SELECT command, COUNT(*) c FROM gate_commands GROUP BY command"
                )
            }
            return {
                "visits": conn.execute("SELECT COUNT(*) c FROM visits").fetchone()["c"],
                "holds": conn.execute(
                    "SELECT COUNT(*) c FROM visits WHERE status='hold'"
                ).fetchone()["c"],
                "held_bays": conn.execute(
                    "SELECT COUNT(*) c FROM bays WHERE status='held'"
                ).fetchone()["c"],
                "occupied_bays": conn.execute(
                    "SELECT COUNT(*) c FROM bays WHERE status='occupied'"
                ).fetchone()["c"],
                "authorizations": conn.execute(
                    "SELECT COUNT(*) c FROM gate_authorizations"
                ).fetchone()["c"],
                "authorization_events": conn.execute(
                    "SELECT COUNT(*) c FROM gate_authorization_events"
                ).fetchone()["c"],
                "commands": command_counts,
                "events": event_counts,
                "flags": conn.execute("SELECT COUNT(*) c FROM flags").fetchone()["c"],
                "counters": dict(conn.execute(
                    "SELECT confirmed_entries, confirmed_exits FROM movement_counters WHERE id=1"
                ).fetchone()),
            }

    def ack_authorization(self, auth):
        status, response = self.api("/api/gate/ack", "POST", {
            "commandId": auth["gate_command"]["id"]
        })
        self.assertEqual(status, 200, response)
        return response

    def registry_record(self, admin, plate):
        status, document = self.api("/api/admin/students", token=admin)
        self.assertEqual(status, 200, document)
        for record in document["students"]:
            if record.get("plate_normalized") == plate:
                return record
        self.fail(f"No registry record for {plate}")

    def update_student(self, admin, record_id, **fields):
        status, response = self.api("/api/admin/students", "POST", {
            "action": "update", "id": record_id, **fields,
        }, admin)
        self.assertEqual(status, 200, response)

    def ack_latest(self, lane):
        gate = self.gate_pending(lane)
        self.assertTrue(gate["pending"], gate)
        status, ack = self.api("/api/gate/ack", "POST", {
            "commandId": gate["pending"][0]["id"],
        })
        self.assertEqual(status, 200, ack)

    # ── tests ─────────────────────────────────────────────────────────

    def test_bootstrap_routes_and_retired_guard(self):
        status, health = self.api("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        for route in ("/", "/student", "/admin", "/gate"):
            with urlopen(self.base_url + route, timeout=10) as response:
                self.assertEqual(response.status, 200, route)
                self.assertIn(b"<html", response.read(200).lower())

        with self.assertRaises(HTTPError) as retired:
            urlopen(self.base_url + "/guard", timeout=10)
        self.assertEqual(retired.exception.code, 410)

        status, _ = self.api("/api/state")
        self.assertEqual(status, 401)

        admin = self.admin_token()
        document = self.state(admin)
        self.assertEqual(self.counts(document), (20, 14))
        self.assertEqual(document["state"]["version"], 4)
        self.assertEqual(document["state"]["facility"], "OPEN")
        self.assertEqual(document["state"]["bay"]["S-01"], "occupied")
        self.assertEqual(document["state"]["bay"]["S-11"], "available")

    def test_presentation_boards_retired(self):
        for route in ("/flowboard", "/FlowBoard.html", "/StageBoard.html",
                      "/stageboard", "/board", "/legacy-board", "/flowboard/"):
            status, body = self.api(route)
            self.assertEqual(status, 410, route)
            self.assertIn("Presentation board retired", body["error"])
        for route in ("/", "/gate", "/student", "/admin"):
            with urlopen(self.base_url + route, timeout=10) as response:
                self.assertEqual(response.status, 200)
                html = response.read().decode("utf-8")
                for link in ('href="/flowboard"', 'href="/legacy-board"', 'href="/board"'):
                    self.assertNotIn(link, html)
        with urlopen(self.base_url + "/Basement_Map_Vector.svg", timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"<svg", response.read())

    def test_v9_registry_login_and_reset(self):
        admin = self.admin_token()
        student = self.student_token()
        body = {"action":"create","studentId":"202600099","name":"V9 Registry Test",
                "effectiveFrom":"2026-01-01","plate":"VTT9099","stickerId":"STK-2026-099",
                "stickerExpiry":"2027-06-30","password":"RegistryDemo#26",
                "passwordConfirmation":"incorrect"}
        self.assertEqual(self.api("/api/admin/students","POST",body,student)[0],403)
        self.assertEqual(self.api("/api/admin/students","POST",body,admin)[0],400)
        self.assertEqual(self.db_count("SELECT COUNT(*) c FROM students WHERE student_id='202600099'"),0)
        body["passwordConfirmation"] = body["password"]
        status, result = self.api("/api/admin/students","POST",body,admin)
        self.assertEqual(status,201,result)
        record = result["studentId"]
        self.assertEqual(self.registry_record(admin,"VTT9099")["parking_eligibility"],"ELIGIBLE")
        token = self.login("202600099",body["password"],"student")
        self.assertEqual(self.counts(self.state(token)),(20,14))
        self.assertEqual(self.api("/api/admin/students","POST",body,admin)[0],409)
        with server.LOCK:
            row = server.get_db().execute("SELECT * FROM accounts WHERE username='202600099'").fetchone()
            self.assertNotEqual(row["password_hash"],body["password"])
            self.assertTrue(server.check_password(body["password"],row["password_hash"]))
        change = {"action":"password","id":record,"password":"RegistryNew#26","passwordConfirmation":"RegistryNew#26"}
        self.assertEqual(self.api("/api/admin/students","POST",change,admin)[0],200)
        self.assertEqual(self.api("/api/state",token=token)[0],401)
        token = self.login("202600099","RegistryNew#26","student")
        status_body = {"action":"account-status","id":record,"active":False}
        self.assertEqual(self.api("/api/admin/students","POST",status_body,admin)[0],200)
        self.assertEqual(self.api("/api/state",token=token)[0],401)
        status_body["active"] = True
        self.assertEqual(self.api("/api/admin/students","POST",status_body,admin)[0],200)
        token = self.login("202600099","RegistryNew#26","student")
        auth = self.authorize("VTT9099")
        self.assertTrue(auth["ok"],auth)
        self.assertEqual(self.api("/api/gate/ack","POST",{"commandId":auth["gate_command"]["id"]})[0],200)
        self.assertTrue(self.cross(auth,"inward")[1]["ok"])
        self.assertEqual(self.state(token)["state"]["myVisit"]["plate"],"VTT9099")
        exit_auth = self.authorize("VTT9099",lane="exit")
        self.assertTrue(exit_auth["ok"],exit_auth)
        self.assertEqual(self.api("/api/gate/ack","POST",{"commandId":exit_auth["gate_command"]["id"]})[0],200)
        self.assertTrue(self.cross(exit_auth,"outward")[1]["ok"])
        self.assertIsNone(self.state(token)["state"]["myVisit"])
        self.assertEqual(self.counts(self.state(token)),(20,14))
        self.assertEqual(self.api("/api/admin/students","POST",{"action":"update","id":record,"revoked":True},admin)[0],200)
        self.assertEqual(self.authorize("VTT9099")["reason"],"STICKER_REVOKED")
        self.assertNotIn("RegistryNew#26",json.dumps(self.state(admin)))
        with server.LOCK:
            conn = server.get_db()
            conn.execute("DELETE FROM sessions WHERE account_id=(SELECT account_id FROM students WHERE id=?)",(record,))
            conn.commit()
        # Transaction records are retained until normal test reset.

    def test_v9_shared_demo_queue(self):
        admin = self.admin_token()
        tokens = [self.student_token(),
                  self.login("202600002","DemoAna#2026","student"),
                  self.login("202600003","DemoBen#2026","student"),
                  self.login("202600004","DemoCarlo#2026","student")]
        mode = "/api/admin/demo-queue"
        path = "/api/student/demo-queue"
        self.assertEqual(self.api(path,"POST",{"action":"join"},tokens[0])[0],409)
        self.assertEqual(self.api(mode,"POST",{"enabled":True},tokens[0])[0],403)
        self.assertEqual(self.api(mode,"POST",{"enabled":True},admin)[0],200)
        for i,token in enumerate(tokens):
            self.assertEqual(self.api(path,"POST",{"action":"join"},token)[0],200)
            state = self.state(admin)["state"]
            self.assertEqual(state["queueCount"],i+1)
            self.assertEqual(state["queue"],["LOW","MODERATE","MODERATE","HEAVY"][i])
            self.assertEqual(state["queueSource"],"simulation")
            self.assertTrue(self.state(token)["state"]["myQueued"])
        revision = self.state(admin)["revision"]
        self.assertEqual(self.api(path,"POST",{"action":"join"},tokens[0])[0],200)
        self.assertEqual(self.state(admin)["revision"],revision)
        self.assertEqual(self.counts(self.state(admin)),(20,14))
        auth = self.authorize("ABC1234")
        self.assertTrue(auth["ok"])
        self.assertEqual(self.api("/api/gate/ack","POST",{"commandId":auth["gate_command"]["id"]})[0],200)
        self.assertTrue(self.cross(auth,"inward")[1]["ok"])
        self.assertFalse(self.state(tokens[0])["state"]["myQueued"])
        self.assertEqual(self.state(admin)["state"]["queueCount"],3)
        self.assertEqual(self.api(path,"POST",{"action":"cancel"},tokens[1])[0],200)
        self.assertEqual(self.state(admin)["state"]["queueCount"],2)
        with server.LOCK:
            conn = server.get_db()
            conn.execute("UPDATE simulated_arrivals SET expires_at=0")
            conn.commit()
        self.assertEqual(self.state(admin)["state"]["queueCount"],0)
        self.assertEqual(self.api(mode,"POST",{"enabled":False},admin)[0],200)
        self.assertEqual(self.state(admin)["state"]["queueSource"],"camera_observation")
        self.assertEqual(self.counts(self.state(admin)),(21,13))

    def test_student_view_and_no_student_writes(self):
        student = self.student_token()
        document = self.state(student)
        self.assertEqual(self.counts(document), (20, 14))
        self.assertNotIn("log", document["state"])
        self.assertNotIn("flags", document["state"])
        self.assertIn("myVisit", document["state"])
        status, _ = self.api("/api/state", "POST", {
            "state": document["state"], "revision": document["revision"],
        }, student)
        self.assertEqual(status, 403)

    def test_legacy_admin_correction_settings_flags_and_pilot(self):
        admin = self.admin_token()
        before = self.state(admin)
        state = before["state"]
        state["bay"]["S-11"] = "occupied"
        state["log"].insert(0, {
            "id": "EV-TEST", "time": server.now_ms(), "type": "CORRECTION",
            "space": "S-11", "before": "available", "after": "occupied",
            "actor": "Demo Admin", "note": "Physical check during regression test",
            "countAfter": 21,
        })
        status, saved = self.api("/api/state", "POST", {
            "state": state, "revision": before["revision"],
        }, admin)
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["state"]["bay"]["S-11"], "occupied")
        self.assertEqual(self.counts(saved), (21, 13))
        self.assertGreater(saved["revision"], before["revision"])

        status, stale = self.api("/api/state", "POST", {
            "state": state, "revision": before["revision"],
        }, admin)
        self.assertEqual(status, 409, stale)

        current = self.state(admin)
        state = current["state"]
        state["threshold"] = 85
        state["facility"] = "CLOSED"
        state["notice"] = "Regression test notice"
        state["pilot"]["accuracy"] = "92% demo note"
        status, saved = self.api("/api/state", "POST", {
            "state": state, "revision": current["revision"],
        }, admin)
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["state"]["threshold"], 85)
        self.assertEqual(saved["state"]["facility"], "CLOSED")
        self.assertEqual(saved["state"]["notice"], "Regression test notice")
        self.assertEqual(saved["state"]["pilot"]["accuracy"], "92% demo note")

        # A denied vehicle creates a discrepancy record that Admin can resolve.
        denied = self.authorize("ZZZ9999")
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "PLATE_NOT_REGISTERED")
        current = self.state(admin)
        flag = next(f for f in current["state"]["flags"] if f["status"] == "OPEN")
        flag["status"] = "RESOLVED"
        flag["resolution"] = "Checked by physical guard and recorded by Admin"
        status, saved = self.api("/api/state", "POST", {
            "state": current["state"], "revision": current["revision"],
        }, admin)
        self.assertEqual(status, 200, saved)
        resolved = next(f for f in saved["state"]["flags"] if f["id"] == flag["id"])
        self.assertEqual(resolved["status"], "RESOLVED")

        # Capacity cannot be reduced over an occupied inactive bay.
        status, blocked = self.api("/api/admin/settings", "POST", {"capacity": 10}, admin)
        self.assertEqual(status, 409, blocked)

        # A true reset restores the approved opening layout and clears notes.
        status, _ = self.api("/api/admin/reset", "POST", {"confirm": "RESET_DEMO"}, admin)
        self.assertEqual(status, 200)
        reset = self.state(admin)
        self.assertEqual(self.counts(reset), (20, 14))
        self.assertEqual(reset["state"]["facility"], "OPEN")
        self.assertEqual(reset["state"]["pilot"]["accuracy"], None)

    def test_paper_plate_entry_assigns_slot_and_raises_barrier(self):
        admin = self.admin_token()
        result = self.authorize("ABC1234")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["bay"], "S-11")
        self.assertTrue(result["simulated"])
        visit_id = result["visit"]["id"]

        gate = self.gate_pending("entrance")
        self.assertEqual(gate["barrier"], "raising")
        self.assertEqual(len(gate["pending"]), 1)
        self.assertEqual(gate["pending"][0]["command"], "raise")
        self.assertTrue(gate["pending"][0]["simulated"])

        status, ack = self.api("/api/gate/ack", "POST", {
            "commandId": gate["pending"][0]["id"],
        })
        self.assertEqual(status, 200, ack)
        self.assertEqual(self.gate_pending("entrance")["barrier"], "open")

        status, crossed = self.cross(result, "inward")
        self.assertEqual(status, 200, crossed)
        self.assertTrue(crossed["ok"], crossed)
        self.assertEqual(crossed["visit"]["status"], "active")
        self.assertEqual(crossed["parking"]["status"], "confirmed_parked")

        document = self.state(admin)
        self.assertEqual(document["state"]["bay"]["S-11"], "occupied")
        self.assertEqual(self.counts(document), (21, 13))
        # The server completes the lower command as part of the authoritative
        # crossing, so the kiosk no longer waits for a second human acknowledgement.
        self.assertEqual(self.gate_pending("entrance")["barrier"], "closed")

    def test_exit_releases_bay_and_repeated_cycles_do_not_leak(self):
        admin = self.admin_token()
        for cycle in range(2):
            entry = self.authorize("ABC1234")
            self.assertTrue(entry["ok"], entry)
            visit_id = entry["visit"]["id"]
            raise_cmd = self.gate_pending("entrance")["pending"][0]["id"]
            self.api("/api/gate/ack", "POST", {"commandId": raise_cmd})
            status, crossed = self.cross(entry, "inward")
            self.assertEqual(status, 200, crossed)
            self.assertEqual(self.counts(self.state(admin)), (21, 13))

            exit_result = self.authorize("ABC1234", lane="exit")
            self.assertTrue(exit_result["ok"], exit_result)
            raise_cmd = self.gate_pending("exit")["pending"][0]["id"]
            self.api("/api/gate/ack", "POST", {"commandId": raise_cmd})
            status, exited = self.cross(exit_result, "outward")
            self.assertEqual(status, 200, exited)
            self.assertTrue(exited["bayReleased"])
            self.assertEqual(self.counts(self.state(admin)), (20, 14))

    def test_v20_registry_parking_eligibility_matches_gate_independently_of_login(self):
        admin = self.admin_token()
        for plate, reason in (("VWX5566","STICKER_EXPIRED"),
                              ("YZA7788","STICKER_EXPIRED"),
                              ("BCD9900","STICKER_REVOKED")):
            record = self.registry_record(admin, plate)
            self.assertEqual(record["parking_eligibility"], reason)
            self.assertTrue(record["account_active"], "Parking denial does not disable login")
            self.assertEqual(self.authorize(plate)["reason"], reason)
        valid = self.registry_record(admin, "ABC1234")
        self.assertEqual(valid["parking_eligibility"], "ELIGIBLE")
        self.update_student(admin, valid["id"], enrollment_status="suspended")
        self.assertEqual(self.registry_record(admin,"ABC1234")["parking_eligibility"],"ENROLLMENT_INACTIVE")
        self.assertEqual(self.authorize("ABC1234")["reason"],"ENROLLMENT_INACTIVE")
        self.update_student(admin, valid["id"], enrollment_status="active")
        self.assertEqual(self.registry_record(admin,"ABC1234")["parking_eligibility"],"ELIGIBLE")
        expired = self.registry_record(admin,"VWX5566")
        self.update_student(admin,expired["id"],revoked=True)
        self.assertEqual(self.registry_record(admin,"VWX5566")["parking_eligibility"],"STICKER_REVOKED")
        self.update_student(admin,expired["id"],revoked=False)
        self.assertEqual(self.registry_record(admin,"VWX5566")["parking_eligibility"],"STICKER_EXPIRED")
        self.assertEqual(self.counts(self.state(admin)),(20,14))

    def test_denied_vehicles_get_no_slot_and_no_barrier(self):
        admin = self.admin_token()
        cases = {
            "ZZZ9999": "PLATE_NOT_REGISTERED",
            "VWX5566": "STICKER_EXPIRED",
            "YZA7788": "STICKER_EXPIRED",
            "BCD9900": "STICKER_REVOKED",
        }
        for plate, reason in cases.items():
            result = self.authorize(plate)
            self.assertFalse(result["ok"], result)
            self.assertEqual(result["reason"], reason, result)
            gate = self.gate_pending("entrance")
            self.assertEqual(gate["barrier"], "closed")
            self.assertEqual(gate["pending"], [])

        status, flags = self.api("/api/admin/flags", token=admin)
        self.assertEqual(status, 200)
        denied = [f for f in flags["flags"] if f["flag_type"] == "ENTRY_DENIED"]
        self.assertEqual(len(denied), len(cases))

    def test_camera_authentication_and_live_event_path(self):
        key = self.camera_key("CAM-ENTRANCE")
        status, _ = self.api("/api/vision/event", "POST", {
            "type": "HEARTBEAT", "deviceId": "CAM-ENTRANCE",
        })
        self.assertEqual(status, 401)

        status, heartbeat = self.api("/api/vision/event", "POST", {
            "type": "HEARTBEAT", "deviceId": "CAM-ENTRANCE",
        }, headers={"X-Camera-Key": key})
        self.assertEqual(status, 200, heartbeat)

        status, unknown = self.api("/api/vision/event", "POST", {
            "type": "HEARTBEAT", "deviceId": "CAM-NOPE",
        }, headers={"X-Camera-Key": "wrong"})
        self.assertEqual(status, 401, unknown)

        status, read = self.api("/api/vision/event", "POST", {
            "type": "PLATE_READ", "deviceId": "CAM-ENTRANCE",
            "eventId": "LIVE-PATH-1", "observedAt": server.now_ms(),
            "plate": "ABC1234", "lane": "entrance",
            "sourceMode": "live", "source": "webcam", "simulated": False,
            "confidence": 0.95,
        }, headers={"X-Camera-Key": key})
        self.assertEqual(status, 200, read)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["bay"], "S-11")

        gate = self.gate_pending("entrance")
        # Recognition evidence remains live OCR; the kiosk barrier is simulated.
        self.assertEqual(gate["pending"][0]["sourceMode"], "live")
        self.assertTrue(gate["pending"][0]["simulated"])
        self.assertEqual(gate["authorization"]["evidenceType"], "live_ocr")
        self.assertFalse(gate["authorization"]["simulated"])
        self.assertTrue(gate["authorization"]["barrierSimulated"])

    def test_duplicate_plate_read_replays_hold(self):
        first = self.authorize("ABC1234")
        second = self.authorize("ABC1234")
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(second["reason"], "REPLAY")
        self.assertEqual(second["bay"], first["bay"])
        status, visits = self.api("/api/admin/visits", token=self.admin_token())
        self.assertEqual(status, 200)
        self.assertEqual(len([v for v in visits["visits"] if v["status"] == "hold"]), 1)



    def test_enrollment_status_and_effective_dates_are_enforced(self):
        admin = self.admin_token()
        record = self.registry_record(admin, "ABC1234")
        cases = (
            ({"enrollment_status": "suspended"}, "ENROLLMENT_INACTIVE"),
            ({"enrollment_status": "active", "effective_from": "2099-01-01"},
             "ENROLLMENT_NOT_STARTED"),
            ({"effective_from": "2019-01-01", "effective_to": "2020-01-01"},
             "ENROLLMENT_EXPIRED"),
        )
        for fields, reason in cases:
            with self.subTest(reason=reason):
                self.update_student(admin, record["id"], **fields)
                result = self.authorize("ABC1234")
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["reason"], reason, result)
                gate = self.gate_pending("entrance")
                self.assertEqual(gate["barrier"], "closed")
                self.assertEqual(gate["pending"], [])

        self.update_student(admin, record["id"], enrollment_status="active",
                            effective_from="2026-01-01", effective_to="2027-06-30")
        restored = self.authorize("ABC1234")
        self.assertTrue(restored["ok"], restored)

    def test_sticker_policy_and_mismatch(self):
        admin = self.admin_token()
        mismatch = self.authorize("ABC1234", sticker="STK-WRONG")
        self.assertFalse(mismatch["ok"], mismatch)
        self.assertEqual(mismatch["reason"], "STICKER_MISMATCH")

        status, saved = self.api("/api/admin/settings", "POST", {
            "require_sticker_scan": "true",
        }, admin)
        self.assertEqual(status, 200, saved)
        required = self.authorize("ABC1234")
        self.assertFalse(required["ok"], required)
        self.assertEqual(required["reason"], "STICKER_REQUIRED")

        allowed = self.authorize("ABC1234", sticker="STK-2026-001")
        self.assertTrue(allowed["ok"], allowed)
        self.assertEqual(self.gate_pending("entrance")["pending"][0]["sourceMode"], "manual")

    def test_simulation_aid_settings_control_crossing(self):
        admin = self.admin_token()
        status, saved = self.api("/api/admin/settings", "POST", {
            "auto_confirm_parking": "false",
        }, admin)
        self.assertEqual(status, 200, saved)
        entry = self.authorize("ABC1234")
        self.assertTrue(entry["ok"], entry)
        self.ack_latest("entrance")
        status, crossed = self.cross(entry, "inward")
        self.assertEqual(status, 200, crossed)
        self.assertNotIn("parking", crossed)
        with server.LOCK:
            bay = server.get_db().execute(
                "SELECT status FROM bays WHERE bay_id='S-11'"
            ).fetchone()
        self.assertEqual(bay["status"], "held")

        exit_auth = self.authorize("ABC1234", lane="exit")
        self.assertTrue(exit_auth["ok"], exit_auth)
        self.ack_latest("exit")
        status, exited = self.cross(exit_auth, "outward")
        self.assertEqual(status, 200, exited)
        self.assertTrue(exited["bayReleased"])
        self.assertEqual(self.counts(self.state(admin)), (20, 14))

        status, saved = self.api("/api/admin/settings", "POST", {
            "auto_confirm_parking": "true", "auto_release_bay": "false",
        }, admin)
        self.assertEqual(status, 200, saved)
        entry = self.authorize("ABC1234")
        self.ack_latest("entrance")
        status, crossed = self.cross(entry, "inward")
        self.assertEqual(status, 200, crossed)
        self.assertIn("parking", crossed)
        self.assertEqual(self.counts(self.state(admin)), (21, 13))

        exit_auth = self.authorize("ABC1234", lane="exit")
        self.assertTrue(exit_auth["ok"], exit_auth)
        self.ack_latest("exit")
        status, exited = self.cross(exit_auth, "outward")
        self.assertEqual(status, 200, exited)
        self.assertFalse(exited["bayReleased"])
        self.assertEqual(self.counts(self.state(admin)), (21, 13))
        status, settings = self.api("/api/admin/settings", token=admin)
        self.assertEqual(status, 200, settings)
        self.assertEqual(settings["settings"]["auto_release_bay"], "false")

    def test_cross_preserves_authorized_source_mode(self):
        entry = self.authorize("ABC1234", mode="manual")
        self.assertTrue(entry["ok"], entry)
        self.ack_latest("entrance")
        status, crossed = self.cross(entry, "inward", sourceMode=entry["mode"])
        self.assertEqual(status, 200, crossed)
        state = self.gate_pending("entrance")
        self.assertEqual(state["lastCommand"]["sourceMode"], "manual")
        self.assertTrue(state["lastCommand"]["simulated"])

    # ── A03–A09 audit coverage ────────────────────────────────────────

    def test_server_authorization_state_autosync_contract(self):
        result = self.authorize("ABC1234")
        self.assertTrue(result["ok"], result)
        gate = self.gate_pending("entrance")
        auth = gate["authorization"]
        self.assertIsNotNone(auth)
        self.assertEqual(auth["id"], result["authorizationId"])
        self.assertEqual(auth["decision"], "approved")
        self.assertEqual(auth["sourceMode"], "manual")
        self.assertEqual(auth["evidenceType"], "manual_entry")
        self.assertEqual(auth["status"], "pending")
        self.assertTrue(gate["canAck"])
        self.assertFalse(gate["canCross"])
        self.assertIsInstance(gate["stateVersion"], int)
        self.assertEqual(len(gate["authorizationHistory"]), 1)
        self.assertNotIn("response_json", auth)
        self.assertNotIn("raw_data", auth)

        ack = self.api("/api/gate/ack", "POST", {
            "commandId": auth["commandId"],
        })
        self.assertEqual(ack[0], 200, ack)
        gate = self.gate_pending("entrance")
        self.assertEqual(gate["authorization"]["status"], "acknowledged")
        self.assertFalse(gate["canAck"])
        self.assertTrue(gate["canCross"])

    def test_live_camera_plate_read_appears_in_gate_state(self):
        admin = self.admin_token()
        status, read = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="LIVE-READ-1",
            plate="ABC1234", lane="entrance", confidence=0.95,
        )
        self.assertEqual(status, 200, read)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["sourceMode"], "live")
        self.assertEqual(read["evidenceType"], "live_ocr")
        self.assertFalse(read["simulated"])
        gate = self.gate_pending("entrance")
        self.assertEqual(gate["authorization"]["sourceMode"], "live")
        self.assertEqual(gate["authorization"]["source"], "webcam")
        self.assertEqual(gate["authorization"]["evidenceType"], "live_ocr")
        self.assertEqual(gate["pending"][0]["sourceMode"], "live")
        status, events = self.api("/api/admin/events", token=admin)
        self.assertEqual(status, 200)
        entry_event = next(
            e for e in events["events"] if e["event_type"] == "ENTRY_AUTHORIZED"
        )
        self.assertEqual(entry_event["evidence_type"], "live_ocr")
        self.assertEqual(entry_event["attempt_id"], "LIVE-READ-1")

        status, denied = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="LIVE-DENY-1",
            plate="ZZZ9999", lane="entrance", confidence=0.8,
        )
        self.assertEqual(status, 200, denied)
        self.assertFalse(denied["ok"])
        gate = self.gate_pending("entrance")
        # A later denial is history, not a reason to hide the valid approval.
        self.assertEqual(gate["actionableAuthorization"]["id"], read["authorizationId"])
        self.assertEqual(gate["lastPlateDecision"]["decision"], "denied")
        self.assertEqual(gate["authorization"]["decision"], "approved")

    def test_duplicate_event_id_and_request_id_are_idempotent(self):
        admin = self.admin_token()
        body = {
            "type": "PLATE_READ", "deviceId": "CAM-ENTRANCE",
            "eventId": "DUP-CAMERA-1", "observedAt": server.now_ms(),
            "sourceMode": "live", "source": "webcam", "simulated": False,
            "plate": "ABC1234", "lane": "entrance", "confidence": 0.9,
        }
        headers = {"X-Camera-Key": self.camera_key("CAM-ENTRANCE")}
        first = self.api("/api/vision/event", "POST", body, headers=headers)
        second = self.api("/api/vision/event", "POST", body, headers=headers)
        self.assertEqual(first[0], 200, first)
        self.assertEqual(second[0], 200, second)
        # Transport replay labels differ, but the original decision is intact.
        for field in ("ok", "authorizationId", "reason", "bay", "plate",
                      "sourceMode", "evidenceType", "visit"):
            self.assertEqual(first[1].get(field), second[1].get(field), field)
        self.assertTrue(second[1]["transportReplay"])
        self.assertEqual(second[1]["replayEventId"], "DUP-CAMERA-1")

        manual = self.authorize("ABC1234", request_id="DUP-KIOSK-1")
        replay = self.authorize("ABC1234", request_id="DUP-KIOSK-1")
        self.assertTrue(manual["ok"], manual)
        for field in ("ok", "authorizationId", "reason", "bay", "plate"):
            self.assertEqual(manual.get(field), replay.get(field), field)
        self.assertTrue(replay["transportReplay"])
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM visits WHERE status='hold'"), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM events WHERE event_type='ENTRY_AUTHORIZED'"
            ), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_authorizations WHERE request_key='DUP-CAMERA-1'"
            ), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_authorization_events "
                "WHERE event_key='DUP-KIOSK-1'"
            ), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_authorizations "
                "WHERE request_key='DUP-CAMERA-1'"
            ), 1
        )
        with server.LOCK:
            counters = server.get_db().execute(
                "SELECT confirmed_entries, confirmed_exits FROM movement_counters WHERE id=1"
            ).fetchone()
        self.assertEqual(counters["confirmed_entries"], 0)
        self.assertEqual(counters["confirmed_exits"], 0)
        status, events = self.api("/api/admin/events", token=admin)
        self.assertEqual(status, 200)
        self.assertEqual(
            len([e for e in events["events"] if e["event_type"] == "GATE_RAISE"]), 0
        )

    def test_duplicate_ack_is_idempotent_and_logs_one_gate_raise(self):
        admin = self.admin_token()
        auth = self.authorize("ABC1234")
        command_id = auth["gate_command"]["id"]
        first = self.api("/api/gate/ack", "POST", {"commandId": command_id})
        second = self.api("/api/gate/ack", "POST", {"commandId": command_id})
        self.assertEqual(first[0], 200, first)
        self.assertEqual(second[0], 200, second)
        self.assertEqual(second[1]["reason"], "ALREADY_ACKNOWLEDGED")
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM events WHERE event_type='GATE_RAISE'"
            ), 1
        )
        status, events = self.api("/api/admin/events", token=admin)
        self.assertEqual(status, 200)
        raise_event = next(
            e for e in events["events"] if e["event_type"] == "GATE_RAISE"
        )
        self.assertEqual(raise_event["evidence_type"], "simulated_barrier")
        self.assertEqual(raise_event["recognition_source"], "manual")
        self.assertEqual(raise_event["attempt_id"], command_id)

    def test_expired_authorization_cannot_ack_or_cross(self):
        auth = self.authorize("ABC1234")
        past = server.now_ms() - 1000
        with server.LOCK:
            conn = server.get_db()
            conn.execute(
                "UPDATE gate_authorizations SET expires_at=? WHERE id=?",
                (past, auth["authorizationId"]),
            )
            conn.execute(
                "UPDATE gate_commands SET expires_at=? WHERE id=?",
                (past, auth["gate_command"]["id"]),
            )
            conn.commit()
        gate = self.gate_pending("entrance")
        self.assertEqual(gate["authorization"]["status"], "expired")
        self.assertFalse(gate["canAck"])
        self.assertFalse(gate["canCross"])
        status, denied = self.api("/api/gate/ack", "POST", {
            "commandId": auth["gate_command"]["id"],
        })
        self.assertEqual(status, 409, denied)
        status, denied = self.cross(auth, "inward")
        self.assertEqual(status, 409, denied)

    def test_cross_rejects_lane_direction_and_replays_crossed(self):
        admin = self.admin_token()
        entry = self.authorize("ABC1234")
        self.ack_latest("entrance")
        status, wrong = self.cross(entry, "outward")
        self.assertEqual(status, 409, wrong)
        status, crossed = self.cross(entry, "inward")
        self.assertEqual(status, 200, crossed)
        with server.LOCK:
            counters = server.get_db().execute(
                "SELECT confirmed_entries FROM movement_counters WHERE id=1"
            ).fetchone()
        entries_after = counters["confirmed_entries"]
        status, replay = self.cross(entry, "inward")
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["reason"], "ALREADY_CROSSED")
        with server.LOCK:
            counters = server.get_db().execute(
                "SELECT confirmed_entries FROM movement_counters WHERE id=1"
            ).fetchone()
        self.assertEqual(counters["confirmed_entries"], entries_after)
        self.assertEqual(self.counts(self.state(admin)), (21, 13))

    def test_cross_rejects_invalid_visit_status(self):
        entry = self.authorize("ABC1234")
        self.ack_latest("entrance")
        with server.LOCK:
            conn = server.get_db()
            conn.execute(
                "UPDATE visits SET status='active' WHERE id=?",
                (entry["visit"]["id"],),
            )
            conn.commit()
        status, rejected = self.cross(entry, "inward")
        self.assertEqual(status, 409, rejected)

    def test_exit_from_hold_is_rejected_without_cancelling_hold(self):
        entry = self.authorize("ABC1234")
        self.assertTrue(entry["ok"], entry)
        status, denied = self.api("/api/gate/authorize", "POST", {
            "plate": "ABC1234", "lane": "exit", "mode": "manual",
            "requestId": "EXIT-FROM-HOLD",
        })
        self.assertEqual(status, 200, denied)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "INVALID_STATUS_hold")
        gate = self.gate_pending("exit")
        self.assertEqual(gate["pending"], [])
        self.assertEqual(gate["authorization"]["decision"], "denied")
        with server.LOCK:
            visit = server.get_db().execute(
                "SELECT status FROM visits WHERE id=?", (entry["visit"]["id"],)
            ).fetchone()
        self.assertEqual(visit["status"], "hold")

    def test_vision_event_validation_rejects_bad_time_and_source_claims(self):
        base = {
            "type": "PLATE_READ", "deviceId": "CAM-ENTRANCE",
            "eventId": "TIME-VALIDATION", "observedAt": server.now_ms(),
            "sourceMode": "live", "source": "webcam", "simulated": False,
            "plate": "ABC1234", "lane": "entrance", "confidence": 0.9,
        }
        headers = {"X-Camera-Key": self.camera_key("CAM-ENTRANCE")}
        bad_times = [
            server.now_ms() - 600_001,
            server.now_ms() + 120_000,
            "not-a-time",
            1.5,
            10**15,
        ]
        for observed in bad_times:
            with self.subTest(observedAt=observed):
                payload = dict(base, observedAt=observed)
                status, response = self.api(
                    "/api/vision/event", "POST", payload, headers=headers
                )
                self.assertEqual(status, 400, response)

        mismatches = (
            {"sourceMode": "replay", "source": "webcam"},
            {"sourceMode": "live", "source": "video"},
            {"sourceMode": "live", "replayOf": "clip.mp4"},
            {"sourceMode": "live", "sourceRef": "x" * 201},
            {"sourceMode": "live", "simulated": "yes"},
        )
        for changes in mismatches:
            with self.subTest(changes=changes):
                payload = dict(base, **changes)
                status, response = self.api(
                    "/api/vision/event", "POST", payload, headers=headers
                )
                self.assertEqual(status, 400, response)

        # A live recognition observation is not simulated. A contradictory
        # `simulated=true` claim must be rejected before any domain mutation.
        contradictory = dict(
            base, eventId="DECOUPLED-LIVE-BAD", simulated=True,
            barrierSimulated=True,
        )
        status, rejected = self.api(
            "/api/vision/event", "POST", contradictory, headers=headers
        )
        self.assertEqual(status, 400, rejected)
        self.assertIn("simulated provenance", rejected["error"])
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM gate_commands"), 0
        )

        # Simulated barrier execution remains independent of live recognition.
        decoupled = dict(
            base, eventId="DECOUPLED-LIVE-1", simulated=False,
            barrierSimulated=True,
        )
        status, response = self.api(
            "/api/vision/event", "POST", decoupled, headers=headers
        )
        self.assertEqual(status, 200, response)
        self.assertEqual(response["sourceMode"], "live")
        self.assertEqual(response["evidenceType"], "live_ocr")
        self.assertFalse(response["simulated"])
        self.assertTrue(response["barrierSimulated"])

    def test_camera_events_require_auth_known_type_and_correct_device(self):
        status, unknown = self.api("/api/vision/event", "POST", {
            "type": "UNKNOWN", "deviceId": "CAM-ENTRANCE",
        }, headers={"X-Camera-Key": self.camera_key("CAM-ENTRANCE")})
        self.assertEqual(status, 400, unknown)
        status, unauth = self.api("/api/vision/event", "POST", {
            "type": "HEARTBEAT", "deviceId": "CAM-ENTRANCE",
        })
        self.assertEqual(status, 401, unauth)
        status, unauth_turn = self.api("/api/vision/event", "POST", {
            "type": "TURN_AWAY", "deviceId": "CAM-ENTRANCE",
            "visitId": "some-visit",
        })
        self.assertEqual(status, 401, unauth_turn)
        status, wrong_device = self.camera_event(
            "PLATE_READ", "CAM-QUEUE", plate="ABC1234", lane="entrance",
            confidence=0.9,
        )
        self.assertEqual(status, 400, wrong_device)

        entry = self.authorize("ABC1234")
        status, turned = self.camera_event(
            "TURN_AWAY", "CAM-ENTRANCE", visitId=entry["visit"]["id"]
        )
        self.assertEqual(status, 200, turned)
        self.assertTrue(turned["ok"], turned)
        with server.LOCK:
            visit = server.get_db().execute(
                "SELECT status FROM visits WHERE id=?", (entry["visit"]["id"],)
            ).fetchone()
        self.assertEqual(visit["status"], "cancelled")

    def test_json_content_type_and_same_origin_writes_are_enforced(self):
        payload = {
            "type": "HEARTBEAT", "deviceId": "CAM-ENTRANCE",
            "eventId": "CONTENT-TYPE",
        }
        status, response = self.api(
            "/api/vision/event", "POST", payload,
            headers={"Content-Type": "text/plain",
                     "X-Camera-Key": self.camera_key("CAM-ENTRANCE")},
        )
        self.assertEqual(status, 415, response)
        for header in ("Origin", "Referer"):
            with self.subTest(header=header):
                status, denied = self.api(
                    "/api/gate/authorize", "POST",
                    {"plate": "ABC1234", "requestId": "CROSS-SITE"},
                    headers={header: "http://evil.example"},
                )
                self.assertEqual(status, 403, denied)
        status, allowed = self.api(
            "/api/gate/authorize", "POST",
            {"plate": "ABC1234", "requestId": "SAME-ORIGIN"},
            headers={"Origin": self.base_url},
        )
        self.assertEqual(status, 200, allowed)
        self.assertTrue(allowed["ok"], allowed)

    def test_demo_plates_are_reduced_and_local_only_helper(self):
        status, document = self.api("/api/gate/demo-plates")
        self.assertEqual(status, 200, document)
        self.assertTrue(document["demoOnly"])
        self.assertGreaterEqual(len(document["plates"]), 10)
        for plate in document["plates"]:
            self.assertNotIn("name", plate)
            self.assertIn("studentId", plate)
            self.assertIn("sticker", plate)
            self.assertIn("enrollment", plate)
        self.assertTrue(server._is_loopback(("127.0.0.1", 1234)))
        self.assertTrue(server._is_loopback(("::1", 1234)))
        self.assertFalse(server._is_loopback(("203.0.113.9", 1234)))

    def test_default_host_is_loopback_and_health_hides_db_path(self):
        parser = server.build_arg_parser()
        self.assertEqual(parser.parse_args([]).host, "127.0.0.1")
        self.assertEqual(
            parser.parse_args(["--host", "0.0.0.0"]).host, "0.0.0.0"
        )
        status, health = self.api("/api/health")
        self.assertEqual(status, 200)
        self.assertNotIn("database", health)
        self.assertNotIn("DB_PATH", health)

    def test_synthetic_bay_observation_is_not_labelled_camera(self):
        admin = self.admin_token()
        status, observed = self.camera_event(
            "BAY_OBSERVATION", "CAM-BAY-UPPER",
            bayId="S-11", status="free", confidence=0.9,
            sourceMode="synthetic", source="synthetic", simulated=True,
        )
        self.assertEqual(status, 200, observed)
        with server.LOCK:
            conn = server.get_db()
            bay = conn.execute(
                "SELECT last_evidence_type FROM bays WHERE bay_id='S-11'"
            ).fetchone()
            event = conn.execute(
                """SELECT evidence_type, recognition_source, simulated
                   FROM events WHERE event_type='BAY_VACANCY'
                   ORDER BY created_at DESC LIMIT 1"""
            ).fetchone()
        self.assertNotIn("camera", str(bay["last_evidence_type"]))
        self.assertEqual(event["evidence_type"], "synthetic_plate")
        self.assertEqual(event["recognition_source"], "synthetic")
        self.assertEqual(event["simulated"], 1)
        status, events = self.api("/api/admin/events", token=admin)
        self.assertEqual(status, 200)
        self.assertTrue(
            all(
                "camera" not in str(e["evidence_type"])
                for e in events["events"]
                if e["event_type"] == "BAY_VACANCY"
            )
        )

    def test_authorization_ttl_setting_is_admin_controlled(self):
        admin = self.admin_token()
        status, saved = self.api("/api/admin/settings", "POST", {
            "authorization_ttl_seconds": 30,
        }, admin)
        self.assertEqual(status, 200, saved)
        for invalid in (10, 3601):
            with self.subTest(value=invalid):
                status, rejected = self.api("/api/admin/settings", "POST", {
                    "authorization_ttl_seconds": invalid,
                }, admin)
                self.assertEqual(status, 400, rejected)
        status, settings = self.api("/api/admin/settings", token=admin)
        self.assertEqual(status, 200)
        self.assertEqual(settings["settings"]["authorization_ttl_seconds"], "30")


    # ── V2 lifecycle corrections ──────────────────────────────────────

    def test_live_camera_authorization_crosses_simulated_lifecycle(self):
        status, read = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="LIVE-LIFECYCLE-READ-1",
            plate="ABC1234", lane="entrance", confidence=0.97,
        )
        self.assertEqual(status, 200, read)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["evidenceType"], "live_ocr")
        self.assertEqual(read["sourceMode"], "live")
        self.assertTrue(read["barrierSimulated"])

        self.ack_latest("entrance")
        gate = self.gate_pending("entrance")
        auth_id = gate["authorization"]["id"]
        visit_id = gate["visit"]["id"]

        status, crossed = self.camera_event(
            "CROSSING", "CAM-ENTRANCE", eventId="LIVE-LIFECYCLE-IN-1",
            visitId=visit_id, direction="inward", authorizationId=auth_id,
            simulated=True,
        )
        self.assertEqual(status, 200, crossed)
        self.assertTrue(crossed["ok"], crossed)
        self.assertTrue(crossed["simulated"])
        self.assertEqual(crossed["parking"]["bay"], "S-11")

        status, exit_read = self.camera_event(
            "PLATE_READ", "CAM-EXIT", eventId="LIVE-LIFECYCLE-READ-2",
            plate="ABC1234", lane="exit", confidence=0.96,
        )
        self.assertEqual(status, 200, exit_read)
        self.assertTrue(exit_read["ok"], exit_read)
        self.ack_latest("exit")
        gate = self.gate_pending("exit")
        exit_auth_id = gate["authorization"]["id"]
        exit_visit_id = gate["visit"]["id"]

        status, exited = self.camera_event(
            "CROSSING", "CAM-EXIT", eventId="LIVE-LIFECYCLE-OUT-1",
            visitId=exit_visit_id, direction="outward",
            authorizationId=exit_auth_id, simulated=True,
        )
        self.assertEqual(status, 200, exited)
        self.assertTrue(exited["ok"], exited)
        self.assertTrue(exited["bayReleased"])

        admin = self.admin_token()
        self.assertEqual(self.counts(self.state(admin)), (20, 14))
        status, events = self.api("/api/admin/events", token=admin)
        self.assertEqual(status, 200)
        confirmed = [
            e for e in events["events"]
            if e["event_type"] in ("ENTRY_CONFIRMED", "EXIT_CONFIRMED")
            and e["attempt_id"].startswith("LIVE-LIFECYCLE")
        ]
        self.assertEqual(len(confirmed), 2)
        for event in confirmed:
            self.assertEqual(event["evidence_type"], "simulated_crossing")
            self.assertEqual(event["recognition_source"], "webcam")
            self.assertEqual(event["simulated"], 1)

    def test_later_denial_does_not_hide_actionable_approval(self):
        status, read = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="SPLIT-STATE-READ-1",
            plate="ABC1234", lane="entrance", confidence=0.94,
        )
        self.assertEqual(status, 200, read)
        status, denied = self.api("/api/gate/authorize", "POST", {
            "plate": "ZZZ9999", "lane": "entrance", "mode": "manual",
            "requestId": "SPLIT-STATE-DENY-1",
        })
        self.assertEqual(status, 200, denied)
        self.assertFalse(denied["ok"])

        # Force a timestamp tie to exercise the exact regression seen in CI.
        with server.LOCK:
            conn = server.get_db()
            issued = conn.execute("SELECT issued_at FROM gate_authorizations WHERE id=?",
                                  (read["authorizationId"],)).fetchone()["issued_at"]
            conn.execute("UPDATE gate_authorizations SET issued_at=? WHERE id=?",
                         (issued, denied["authorizationId"]))
            conn.commit()

        gate = self.gate_pending("entrance")
        self.assertEqual(gate["actionableAuthorization"]["id"], read["authorizationId"])
        self.assertEqual(gate["actionableAuthorization"]["decision"], "approved")
        self.assertEqual(gate["lastPlateDecision"]["decision"], "denied")
        self.assertEqual(gate["authorization"]["decision"], "approved")
        self.assertEqual(len(gate["authorizationHistory"]), 2)
        self.assertEqual(gate["authorizationHistory"][0]["id"], denied["authorizationId"])
        self.assertEqual(len(gate["queue"]), 1)
        self.assertEqual(gate["queue"][0]["sourceMode"], "live")
        self.assertTrue(gate["barrierCommand"]["simulated"])

    def test_concurrent_authorizations_leave_one_lane_owner(self):
        started = threading.Barrier(2)
        results = {}

        def request(plate, key):
            started.wait()
            results[key] = self.api("/api/gate/authorize", "POST", {
                "plate": plate, "lane": "entrance", "mode": "manual",
                "confidence": 0.99, "requestId": key,
            })

        threads = [
            threading.Thread(target=request, args=("ABC1234", "RACE-ABC")),
            threading.Thread(target=request, args=("DEF5678", "RACE-DEF")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(sorted(item[0] for item in results.values()), [200, 409])
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_authorizations "
                "WHERE lane='entrance' AND decision='approved' "
                "AND status IN ('pending','acknowledged')"
            ), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_commands "
                "WHERE lane='entrance' AND command='raise' AND status='active'"
            ), 1
        )
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM visits WHERE status='hold'"), 1
        )

    def test_expired_authorization_recovers_lane_idempotently(self):
        unrelated_entry = self.authorize("DEF5678")
        self.ack_latest("entrance")
        status, crossed = self.cross(unrelated_entry, "inward")
        self.assertEqual(status, 200, crossed)
        unrelated_exit = self.authorize("DEF5678", lane="exit")

        primary = self.authorize("ABC1234")
        past = server.now_ms() - 1000
        with server.LOCK:
            conn = server.get_db()
            conn.execute(
                "UPDATE gate_authorizations SET expires_at=? WHERE id=?",
                (past, primary["authorizationId"]),
            )
            conn.execute(
                "UPDATE gate_commands SET expires_at=? WHERE id=?",
                (past, primary["gate_command"]["id"]),
            )
            conn.commit()

        gate = self.gate_pending("entrance")
        self.assertEqual(gate["barrier"], "closed")
        self.assertIsNone(gate["actionableAuthorization"])
        with server.LOCK:
            conn = server.get_db()
            visit = conn.execute(
                "SELECT status FROM visits WHERE id=?", (primary["visit"]["id"],)
            ).fetchone()
            bay = conn.execute(
                "SELECT status FROM bays WHERE bay_id=?", (primary["bay"],)
            ).fetchone()
            raise_command = conn.execute(
                "SELECT status FROM gate_commands WHERE id=?",
                (primary["gate_command"]["id"],),
            ).fetchone()
            recovery = conn.execute(
                """SELECT COUNT(*) c FROM gate_commands
                   WHERE command='lower' AND raw_data LIKE ?""",
                ('%recoveryOf%',),
            ).fetchone()["c"]
            exit_row = conn.execute(
                "SELECT status FROM gate_authorizations WHERE id=?",
                (unrelated_exit["authorizationId"],),
            ).fetchone()

        self.assertEqual(visit["status"], "cancelled")
        self.assertEqual(bay["status"], "free")
        self.assertEqual(raise_command["status"], "expired")
        self.assertEqual(recovery, 1)
        self.assertEqual(exit_row["status"], "pending")

        self.gate_pending("entrance")
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM events WHERE event_type='GATE_RECOVERY' "
                "AND attempt_id=?", (primary["authorizationId"],)
            ), 1
        )

    def test_new_event_id_repeats_decision_without_new_reservation(self):
        status, first = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="REPEAT-EVENT-1",
            plate="ABC1234", lane="entrance", confidence=0.95,
        )
        self.assertEqual(status, 200, first)
        status, repeat = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="REPEAT-EVENT-2",
            plate="ABC1234", lane="entrance", confidence=0.95,
        )
        self.assertEqual(status, 200, repeat)
        self.assertEqual(repeat["reason"], "REPLAY")
        self.assertEqual(repeat["duplicateOf"], first["authorizationId"])
        self.assertEqual(repeat["requestId"], "REPEAT-EVENT-2")
        self.assertEqual(repeat["sourceMode"], "live")
        self.assertEqual(repeat["evidenceType"], "live_ocr")
        self.assertFalse(repeat["simulated"])
        self.assertTrue(repeat["barrierSimulated"])

        status, again = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="REPEAT-EVENT-2",
            plate="ABC1234", lane="entrance", confidence=0.95,
        )
        self.assertEqual(status, 200, again)
        for field in ("ok", "authorizationId", "reason", "duplicateOf",
                      "domainReplay", "sourceMode", "evidenceType"):
            self.assertEqual(again.get(field), repeat.get(field), field)
        self.assertTrue(again["transportReplay"])
        self.assertEqual(again["replayEventId"], "REPEAT-EVENT-2")

        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM visits WHERE status='hold'"), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM events WHERE event_type='ENTRY_AUTHORIZED'"
            ), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_commands "
                "WHERE command='raise' AND status='active'"
            ), 1
        )
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_authorization_events "
                "WHERE event_key IN ('REPEAT-EVENT-1','REPEAT-EVENT-2')"
            ), 2
        )

    def test_conflicting_request_reuse_and_provenance_are_rejected(self):
        first = self.authorize("ABC1234", request_id="CONFLICT-1")
        self.assertTrue(first["ok"], first)
        status, conflict = self.api("/api/gate/authorize", "POST", {
            "plate": "DEF5678", "lane": "entrance", "mode": "manual",
            "requestId": "CONFLICT-1",
        })
        self.assertEqual(status, 409, conflict)
        self.assertIn("reused", conflict["error"])
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM visits WHERE status='hold'"), 1
        )

        with server.LOCK:
            conn = server.get_db()
            with self.assertRaises(server.StateError):
                server.record_authorization(
                    conn, "PROVENANCE-1", "entrance", "ABC1234",
                    {"ok": True, "sourceMode": "manual", "source": "manual",
                     "evidenceType": "manual_entry"},
                    source_mode="live", source="webcam",
                    evidence_type="live_ocr", commit=False,
                )
            conn.rollback()

    def test_authorization_failure_injection_rolls_back_every_write(self):
        real_new_id = server.new_id
        calls = {"count": 0}

        def flaky_new_id():
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("injected command failure")
            return real_new_id()

        with patch.object(server, "new_id", side_effect=flaky_new_id):
            status, response = self.api("/api/gate/authorize", "POST", {
                "plate": "ABC1234", "lane": "entrance", "mode": "manual",
                "requestId": "FAIL-INJECT-AUTH",
            })
        self.assertEqual(status, 500, response)
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM visits WHERE status='hold'"), 0
        )
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM gate_commands"), 0
        )
        self.assertEqual(
            self.db_count("SELECT COUNT(*) c FROM gate_authorizations"), 0
        )
        with server.LOCK:
            bay = server.get_db().execute(
                "SELECT status FROM bays WHERE bay_id='S-11'"
            ).fetchone()
        self.assertEqual(bay["status"], "free")

    def test_crossing_failure_injection_rolls_back_every_write(self):
        entry = self.authorize("ABC1234")
        self.ack_latest("entrance")
        real_bump = server.bump_revision
        calls = {"count": 0}

        def flaky_bump(conn):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("injected crossing failure")
            return real_bump(conn)

        with patch.object(server, "bump_revision", side_effect=flaky_bump):
            status, response = self.cross(entry, "inward")
        self.assertEqual(status, 500, response)
        with server.LOCK:
            conn = server.get_db()
            visit = conn.execute(
                "SELECT status FROM visits WHERE id=?", (entry["visit"]["id"],)
            ).fetchone()
            auth = conn.execute(
                "SELECT status FROM gate_authorizations WHERE id=?",
                (entry["authorizationId"],),
            ).fetchone()
            lower_count = conn.execute(
                "SELECT COUNT(*) c FROM gate_commands WHERE command='lower'"
            ).fetchone()["c"]
        self.assertEqual(visit["status"], "hold")
        self.assertEqual(auth["status"], "acknowledged")
        self.assertEqual(lower_count, 0)

    # ── V3-01: early transport replay resolution ──────────────────────────────

    def test_v3_approved_event_replay_before_ack_after_ack_and_after_crossing(self):
        event_id = "V3-APPROVED-1"
        status, entry = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId=event_id,
            plate="ABC1234", lane="entrance", confidence=0.96,
        )
        self.assertEqual(status, 200, entry)
        self.assertTrue(entry["ok"], entry)
        auth_id = entry["authorizationId"]
        before_ack = self.side_effects()

        for stage in ("before_ack", "after_ack", "after_crossing"):
            if stage == "after_ack":
                self.ack_authorization(entry)
            if stage == "after_crossing":
                status, crossing = self.cross(entry, "inward")
                self.assertEqual(status, 200, crossing)
                self.assertTrue(crossing["ok"], crossing)
            snapshot = self.side_effects()
            status, replay = self.camera_event(
                "PLATE_READ", "CAM-ENTRANCE", eventId=event_id,
                plate="ABC1234", lane="entrance", confidence=0.96,
            )
            self.assertEqual(status, 200, replay)
            self.assertTrue(replay["transportReplay"], replay)
            self.assertEqual(replay["authorizationId"], auth_id)
            self.assertEqual(replay["reason"], entry["reason"])
            self.assertEqual(replay["bay"], entry["bay"])
            self.assertEqual(self.side_effects(), snapshot, stage)

        after = self.side_effects()
        self.assertEqual(after["visits"], 1)
        self.assertEqual(after["authorizations"], 1)
        self.assertEqual(after["commands"].get("raise"), 1)
        self.assertEqual(after["commands"].get("lower"), 1)
        self.assertEqual(after["events"].get("ENTRY_AUTHORIZED"), 1)
        self.assertEqual(after["events"].get("ENTRY_CONFIRMED"), 1)
        self.assertEqual(after["counters"]["confirmed_entries"], 1)
        self.assertEqual(after["counters"]["confirmed_exits"], 0)

    def test_v3_original_entry_replay_after_completed_exit_and_new_event(self):
        status, entry = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-LIFECYCLE-ENTRY",
            plate="ABC1234", lane="entrance", confidence=0.96,
        )
        self.assertEqual(status, 200, entry)
        self.ack_authorization(entry)
        status, crossed = self.cross(entry, "inward")
        self.assertEqual(status, 200, crossed)

        status, exit_auth = self.camera_event(
            "PLATE_READ", "CAM-EXIT", eventId="V3-LIFECYCLE-EXIT",
            plate="ABC1234", lane="exit", confidence=0.96,
        )
        self.assertEqual(status, 200, exit_auth)
        self.ack_authorization(exit_auth)
        status, released = self.cross(exit_auth, "outward")
        self.assertEqual(status, 200, released)

        after_exit = self.side_effects()
        gate = self.gate_pending("entrance")
        self.assertEqual(gate["barrier"], "closed")
        self.assertIsNone(gate["actionableAuthorization"])

        status, replay = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-LIFECYCLE-ENTRY",
            plate="ABC1234", lane="entrance", confidence=0.96,
        )
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["authorizationId"], entry["authorizationId"])
        self.assertTrue(replay["transportReplay"])
        self.assertEqual(self.side_effects(), after_exit)

        status, exit_replay = self.camera_event(
            "PLATE_READ", "CAM-EXIT", eventId="V3-LIFECYCLE-EXIT",
            plate="ABC1234", lane="exit", confidence=0.96,
        )
        self.assertEqual(status, 200, exit_replay)
        self.assertEqual(exit_replay["authorizationId"], exit_auth["authorizationId"])
        self.assertTrue(exit_replay["transportReplay"])
        self.assertEqual(self.side_effects(), after_exit)

        status, new_event = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-LIFECYCLE-NEW",
            plate="ABC1234", lane="entrance", confidence=0.96,
        )
        self.assertEqual(status, 200, new_event)
        self.assertTrue(new_event["ok"], new_event)
        self.assertNotEqual(new_event["authorizationId"], entry["authorizationId"])
        after_new = self.side_effects()
        self.assertEqual(after_new["visits"], after_exit["visits"] + 1)
        self.assertEqual(after_new["holds"], after_exit["holds"] + 1)
        self.assertEqual(after_new["held_bays"], after_exit["held_bays"] + 1)
        self.assertEqual(
            after_new["authorizations"], after_exit["authorizations"] + 1
        )
        self.assertEqual(
            after_new["authorization_events"],
            after_exit["authorization_events"] + 1,
        )
        self.assertEqual(
            after_new["events"].get("ENTRY_AUTHORIZED"),
            after_exit["events"].get("ENTRY_AUTHORIZED", 0) + 1,
        )
        self.assertEqual(
            after_new["counters"], after_exit["counters"]
        )

    def test_v3_event_mapping_conflicts_and_concurrent_replay(self):
        status, first = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-MAP-1",
            plate="ABC1234", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, first)
        status, mapped = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-MAP-2",
            plate="ABC1234", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, mapped)
        self.assertTrue(mapped["domainReplay"], mapped)
        self.assertEqual(
            self.db_count(
                "SELECT COUNT(*) c FROM gate_authorization_events "
                "WHERE event_key='V3-MAP-2' AND authorization_id=?",
                (first["authorizationId"],),
            ),
            1,
        )
        before = self.side_effects()
        status, mapped_replay = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-MAP-2",
            plate="ABC1234", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, mapped_replay)
        self.assertTrue(mapped_replay["transportReplay"])
        self.assertTrue(mapped_replay["domainReplay"])
        self.assertEqual(mapped_replay["authorizationId"], first["authorizationId"])
        self.assertEqual(self.side_effects(), before)

        conflicts = [
            dict(device_id="CAM-ENTRANCE", lane="entrance", plate="DEF5678",
                 sourceMode="live", source="webcam", simulated=False),
            dict(device_id="CAM-EXIT", lane="exit", plate="ABC1234",
                 sourceMode="live", source="webcam", simulated=False),
            dict(device_id="CAM-ENTRANCE", lane="entrance", plate="ABC1234",
                 sourceMode="synthetic", source="synthetic", simulated=True),
        ]
        for conflict in conflicts:
            with self.subTest(conflict=conflict):
                status, response = self.camera_event(
                    "PLATE_READ", conflict.pop("device_id"),
                    eventId="V3-MAP-1", confidence=0.9, **conflict,
                )
                self.assertEqual(status, 409, response)
                self.assertIn("reused", response["error"])
                self.assertEqual(self.side_effects(), before)
            conflict["device_id"] = "CAM-ENTRANCE"

        manual = self.authorize("ABC1234", request_id="V3-MANUAL-1")
        self.assertTrue(manual["ok"], manual)
        after_manual = self.side_effects()
        status, replay_manual = self.api("/api/gate/authorize", "POST", {
            "plate": "ABC1234", "lane": "entrance", "mode": "manual",
            "requestId": "V3-MANUAL-1",
        })
        self.assertEqual(status, 200, replay_manual)
        self.assertTrue(replay_manual["transportReplay"])
        self.assertEqual(replay_manual["authorizationId"], manual["authorizationId"])
        self.assertEqual(self.side_effects(), after_manual)
        for body in (
            {"plate": "DEF5678", "lane": "entrance", "mode": "manual",
             "requestId": "V3-MANUAL-1"},
            {"plate": "ABC1234", "lane": "exit", "mode": "manual",
             "requestId": "V3-MANUAL-1"},
        ):
            status, response = self.api("/api/gate/authorize", "POST", body)
            self.assertEqual(status, 409, response)
            self.assertEqual(self.side_effects(), after_manual)

        before_concurrent = self.side_effects()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.camera_event(
                "PLATE_READ", "CAM-ENTRANCE", eventId="V3-CONCURRENT",
                plate="ABC1234", lane="entrance", confidence=0.9,
            ), range(8)))
        self.assertTrue(all(status == 200 for status, _ in results), results)
        auth_ids = {body["authorizationId"] for _, body in results}
        self.assertEqual(auth_ids, {first["authorizationId"]})
        self.assertEqual(
            sum(1 for _, body in results if body.get("transportReplay")), 7
        )
        after_concurrent = self.side_effects()
        self.assertEqual(
            after_concurrent["authorization_events"],
            before_concurrent["authorization_events"] + 1,
        )
        for field in ("visits", "authorizations", "commands", "events", "flags",
                      "counters"):
            self.assertEqual(
                after_concurrent[field], before_concurrent[field], field
            )

    # ── V3-02: denial replay ──────────────────────────────────────────────────

    def test_v3_denied_event_retries_return_original_without_new_side_effects(self):
        status, busy = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-BUSY-OWNER",
            plate="ABC1234", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, busy)
        cases = [
            ("V3-DENY-UNREGISTERED", "ZZZ9999", 200, "PLATE_NOT_REGISTERED"),
            ("V3-DENY-EXPIRED", "VWX5566", 200, "STICKER_EXPIRED"),
            ("V3-DENY-REVOKED", "BCD9900", 200, "STICKER_REVOKED"),
            ("V3-DENY-LANE-BUSY", "GHI9012", 409, "LANE_BUSY"),
        ]
        for event_id, plate, expected_status, reason in cases:
            with self.subTest(reason=reason):
                status, denied = self.camera_event(
                    "PLATE_READ", "CAM-ENTRANCE", eventId=event_id,
                    plate=plate, lane="entrance", confidence=0.9,
                )
                self.assertEqual(status, expected_status, denied)
                self.assertEqual(denied["reason"], reason, denied)
                self.assertFalse(denied["ok"])
                snapshot = self.side_effects()
                status, replay = self.camera_event(
                    "PLATE_READ", "CAM-ENTRANCE", eventId=event_id,
                    plate=plate, lane="entrance", confidence=0.9,
                )
                self.assertEqual(status, expected_status, replay)
                self.assertTrue(replay["transportReplay"])
                for field in ("reason", "detail", "eventId", "flagId",
                              "authorizationId", "decision", "denied", "display"):
                    self.assertEqual(
                        replay.get(field), denied.get(field), field
                    )
                self.assertEqual(self.side_effects(), snapshot)

        denied_state = self.side_effects()
        self.assertEqual(denied_state["events"].get("ENTRY_DENIED"), 4)
        self.assertEqual(denied_state["flags"], 3)
        self.assertEqual(denied_state["authorizations"], 5)
        self.assertEqual(denied_state["visits"], 1)
        self.assertEqual(denied_state["commands"].get("raise"), 1)

        # A genuinely new event ID reevaluates the temporarily busy lane.
        self.ack_authorization(busy)
        status, crossed = self.cross(busy, "inward")
        self.assertEqual(status, 200, crossed)
        before_new = self.side_effects()
        status, reevaluated = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-LANE-FREE",
            plate="GHI9012", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, reevaluated)
        self.assertTrue(reevaluated["ok"], reevaluated)
        self.assertEqual(reevaluated["reason"], "ASSIGNED")
        self.assertNotEqual(
            reevaluated["authorizationId"], busy["authorizationId"]
        )
        after_new = self.side_effects()
        self.assertEqual(after_new["visits"], before_new["visits"] + 1)
        self.assertEqual(
            after_new["authorizations"], before_new["authorizations"] + 1
        )
        self.assertEqual(
            after_new["events"].get("ENTRY_AUTHORIZED"),
            before_new["events"].get("ENTRY_AUTHORIZED", 0) + 1,
        )

    # ── V3-03: identity and provenance ────────────────────────────────────────

    def test_v3_state_changing_events_require_explicit_identity_and_provenance(self):
        cases = [
            ("PLATE_READ", "CAM-ENTRANCE", {"plate": "ABC1234", "lane": "entrance",
                                            "confidence": 0.9}),
            ("CROSSING", "CAM-ENTRANCE", {"direction": "inward"}),
            ("BAY_OBSERVATION", "CAM-BAY-UPPER", {"bayId": "S-11", "status": "free"}),
            ("QUEUE_OBSERVATION", "CAM-QUEUE", {"vehicleCount": 1}),
            ("TURN_AWAY", "CAM-ENTRANCE", {"visitId": "unknown"}),
        ]
        before = self.side_effects()
        for event_type, device_id, fields in cases:
            base = {
                "type": event_type, "deviceId": device_id,
                "eventId": "V3-ID-CHECK", "observedAt": server.now_ms(),
                "sourceMode": "live", "source": "webcam", "simulated": False,
                **fields,
            }
            for missing in ("eventId", "observedAt"):
                with self.subTest(event_type=event_type, missing=missing):
                    payload = dict(base)
                    payload.pop(missing)
                    status, response = self.api(
                        "/api/vision/event", "POST", payload,
                        headers={"X-Camera-Key": self.camera_key(device_id)},
                    )
                    self.assertEqual(status, 400, response)
                    self.assertIn(missing, response["error"])
            status, response = self.api(
                "/api/vision/event", "POST",
                dict(base, observedAt="not-a-time"),
                headers={"X-Camera-Key": self.camera_key(device_id)},
            )
            self.assertEqual(status, 400, response)
        self.assertEqual(self.side_effects(), before)

        live_contradiction = {
            "type": "PLATE_READ", "deviceId": "CAM-ENTRANCE",
            "eventId": "V3-LIVE-SIMULATED", "observedAt": server.now_ms(),
            "sourceMode": "live", "source": "webcam", "simulated": True,
            "plate": "ABC1234", "lane": "entrance", "confidence": 0.9,
        }
        status, response = self.api(
            "/api/vision/event", "POST", live_contradiction,
            headers={"X-Camera-Key": self.camera_key("CAM-ENTRANCE")},
        )
        self.assertEqual(status, 400, response)
        self.assertIn("simulated provenance", response["error"])
        self.assertEqual(self.side_effects(), before)

        status, entry = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-LIVE-CROSS-ENTRY",
            plate="ABC1234", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, entry)
        self.ack_authorization(entry)
        before_cross = self.side_effects()
        status, invalid_cross = self.camera_event(
            "CROSSING", "CAM-ENTRANCE", eventId="V3-CROSS-NOT-SIMULATED",
            simulated=False, direction="inward",
            visitId=entry["visit"]["id"],
            authorizationId=entry["authorizationId"],
        )
        self.assertEqual(status, 400, invalid_cross)
        self.assertEqual(self.side_effects(), before_cross)
        status, crossing = self.camera_event(
            "CROSSING", "CAM-ENTRANCE", eventId="V3-CROSS-SIMULATED",
            simulated=True, direction="inward",
            visitId=entry["visit"]["id"],
            authorizationId=entry["authorizationId"],
        )
        self.assertEqual(status, 200, crossing)
        self.assertTrue(crossing["ok"], crossing)
        self.assertTrue(crossing["simulated"])
        with server.LOCK:
            auth = server.get_db().execute(
                "SELECT status FROM gate_authorizations WHERE id=?",
                (entry["authorizationId"],),
            ).fetchone()
        self.assertEqual(auth["status"], "crossed")

    def test_v3_disabled_simulation_assistance_is_not_claimed(self):
        admin = self.admin_token()
        status, saved = self.api("/api/admin/settings", "POST", {
            "auto_confirm_parking": "false",
        }, admin)
        self.assertEqual(status, 200, saved)
        status, entry = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-NO-ASSIST-ENTRY",
            plate="ABC1234", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, entry)
        self.ack_authorization(entry)
        status, crossed = self.cross(entry, "inward")
        self.assertEqual(status, 200, crossed)
        self.assertNotIn("parking", crossed)
        self.assertEqual(crossed["visit"]["status"], "active")
        with server.LOCK:
            bay = server.get_db().execute(
                "SELECT status FROM bays WHERE bay_id=?", (entry["bay"],)
            ).fetchone()
        self.assertEqual(bay["status"], "held")

        status, exit_auth = self.camera_event(
            "PLATE_READ", "CAM-EXIT", eventId="V3-NO-ASSIST-EXIT",
            plate="ABC1234", lane="exit", confidence=0.9,
        )
        self.assertEqual(status, 200, exit_auth)
        self.ack_authorization(exit_auth)
        status, released = self.cross(exit_auth, "outward")
        self.assertEqual(status, 200, released)
        self.assertTrue(released.get("bayReleased"), "held bay must still be released")

        status, saved = self.api("/api/admin/settings", "POST", {
            "auto_confirm_parking": "true", "auto_release_bay": "false",
        }, admin)
        self.assertEqual(status, 200, saved)
        status, parked_entry = self.camera_event(
            "PLATE_READ", "CAM-ENTRANCE", eventId="V3-NO-RELEASE-ENTRY",
            plate="DEF5678", lane="entrance", confidence=0.9,
        )
        self.assertEqual(status, 200, parked_entry)
        self.ack_authorization(parked_entry)
        status, parked_cross = self.cross(parked_entry, "inward")
        self.assertEqual(status, 200, parked_cross)
        self.assertEqual(parked_cross["parking"]["status"], "confirmed_parked")
        with server.LOCK:
            bay = server.get_db().execute(
                "SELECT status FROM bays WHERE bay_id=?", (parked_entry["bay"],)
            ).fetchone()
        self.assertEqual(bay["status"], "occupied")

        status, parked_exit = self.camera_event(
            "PLATE_READ", "CAM-EXIT", eventId="V3-NO-RELEASE-EXIT",
            plate="DEF5678", lane="exit", confidence=0.9,
        )
        self.assertEqual(status, 200, parked_exit)
        self.ack_authorization(parked_exit)
        status, no_release = self.cross(parked_exit, "outward")
        self.assertEqual(status, 200, no_release)
        self.assertFalse(no_release.get("bayReleased"))
        with server.LOCK:
            bay = server.get_db().execute(
                "SELECT status FROM bays WHERE bay_id=?", (parked_entry["bay"],)
            ).fetchone()
        self.assertEqual(bay["status"], "occupied")


if __name__ == "__main__":
    unittest.main()
