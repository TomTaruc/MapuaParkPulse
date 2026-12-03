"""V10 integration tests using a real isolated PostgreSQL service in CI."""
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from urllib.request import Request,urlopen
from urllib.error import HTTPError

import cloud_server
import cloud_gate_bridge
import server


class CloudAudit(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.dsn=os.environ["PARKPULSE_TEST_DATABASE_URL"]
        with psycopg.connect(self.dsn) as db:
            db.execute("DROP TABLE IF EXISTS parkpulse_snapshot")
        self.temp=tempfile.TemporaryDirectory()
        self.admin="Classroom-Test-Only#26"
        self.gate="test-only-"+("x"*40)
        self.store=cloud_server.SnapshotStore(self.dsn,self.admin,self.gate,self.temp.name)
        self.store.initialize()
        self.start()

    def start(self):
        self.http=ThreadingHTTPServer(("127.0.0.1",0),cloud_server.CloudHandler)
        self.http.store=self.store
        self.thread=threading.Thread(target=self.http.serve_forever,daemon=True)
        self.thread.start()
        self.base="http://127.0.0.1:"+str(self.http.server_port)

    def stop(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)
        self.store.close()

    def tearDown(self):
        self.stop()
        self.temp.cleanup()

    def request(self,path,body=None,headers=None):
        req=Request(self.base+path,data=json.dumps(body).encode() if body is not None else None,
                    headers={"Content-Type":"application/json",**(headers or {})})
        try:
            with urlopen(req,timeout=15) as res:
                return res.status,json.loads(res.read())
        except HTTPError as exc:
            return exc.code,json.loads(exc.read())

    def login(self,user,password,portal):
        return self.request("/api/auth/login",{"username":user,"password":password,"portal":portal})

    def test_presentation_routes_retired_without_affecting_portals(self):
        for route in ("/flowboard", "/FlowBoard.html", "/StageBoard.html",
                      "/stageboard", "/board", "/legacy-board", "/flowboard/"):
            self.assertEqual(self.request(route)[0], 410, route)
        for route in ("/", "/student", "/admin", "/gate", "/Basement_Map_Vector.svg"):
            with urlopen(self.base + route, timeout=15) as response:
                self.assertEqual(response.status, 200, route)
                html = response.read()
                for link in (b'href="/flowboard"', b'href="/legacy-board"', b'href="/board"'):
                    self.assertNotIn(link, html)
        self.assertEqual(self.request("/api/public/summary")[0], 200)

    def test_cloud_security_and_restart(self):
        self.assertEqual(self.request("/api/health")[0],200)
        self.assertEqual(self.login("admin.demo","DemoAdmin#26","staff")[0],401)
        self.assertEqual(self.login("202600001","DemoStudent#26","student")[0],401)
        status,auth=self.login("admin.demo",self.admin,"staff")
        self.assertEqual(status,200)
        bearer={"Authorization":"Bearer "+auth["token"]}
        self.assertEqual(self.request("/api/gate/state")[0],403)
        self.assertEqual(self.request("/api/gate/state",headers=bearer)[0],403)
        gate_headers={cloud_server.GATE_HEADER:self.gate}
        self.assertEqual(self.request("/api/gate/state",headers=gate_headers)[0],200)
        self.assertEqual(self.request("/api/gate/camera/status",headers=gate_headers)[0],403)
        self.assertEqual(self.request("/api/gate/camera/start",{},gate_headers)[0],403)
        body={"action":"create","studentId":"202600099","name":"Cloud test",
              "effectiveFrom":"2026-01-01","plate":"VTT9099","stickerId":"STK-2026-099",
              "stickerExpiry":"2027-06-30","password":"ClassroomStudent#26",
              "passwordConfirmation":"ClassroomStudent#26"}
        self.assertEqual(self.request("/api/admin/students",body,bearer)[0],201)
        status,student=self.login("202600099",body["password"],"student")
        self.assertEqual(status,200)
        stu={"Authorization":"Bearer "+student["token"]}
        self.assertEqual(self.request("/api/state",headers=stu)[0],200)
        self.assertEqual(self.request("/api/admin/students",headers=stu)[0],403)
        self.assertEqual(self.request("/api/admin/demo-queue",{"enabled":True},bearer)[0],200)
        self.assertEqual(self.request("/api/student/demo-queue",{"action":"join"},stu)[0],200)
        self.assertEqual(self.request("/api/state",headers=stu)[1]["state"]["queueCount"],1)
        auth_status,entry=self.request("/api/gate/authorize",{"plate":"VTT9099","lane":"entrance","mode":"manual"},gate_headers)
        self.assertEqual(auth_status,200)
        self.assertTrue(entry["ok"],entry)
        self.assertEqual(self.request("/api/gate/ack",{"commandId":entry["gate_command"]["id"]},gate_headers)[0],200)
        crossing={"visitId":entry["visit"]["id"],"direction":"inward","simulated":True,
                  "authorizationId":entry["authorizationId"],"requestId":"cloud-test-cross"}
        self.assertTrue(self.request("/api/gate/cross",crossing,gate_headers)[1]["ok"])
        self.assertEqual(self.request("/api/state",headers=stu)[1]["state"]["queueCount"],0)
        self.stop()
        # Recreate the complete local filesystem cache, just like Render restart.
        self.temp.cleanup()
        self.temp=tempfile.TemporaryDirectory()
        self.store=cloud_server.SnapshotStore(self.dsn,self.admin,self.gate,self.temp.name)
        self.store.initialize()
        self.start()
        state=self.request("/api/state",headers=stu)[1]["state"]
        self.assertEqual(state["myVisit"]["plate"],"VTT9099")
        self.assertEqual(state["bayCounts"]["assignable"],13)
        self.assertEqual(self.request("/api/gate/cross",crossing,gate_headers)[0],200)
        self.assertEqual(self.request("/api/state",headers=stu)[1]["state"]["bayCounts"]["assignable"],13)
        # A complete exit after restarting the service must restore inventory.
        code,exit_auth=self.request("/api/gate/authorize",{"plate":"VTT9099","lane":"exit","mode":"manual"},gate_headers)
        self.assertEqual(code,200)
        self.assertTrue(exit_auth["ok"],exit_auth)
        self.assertEqual(self.request("/api/gate/ack",{"commandId":exit_auth["gate_command"]["id"]},gate_headers)[0],200)
        exit_cross={"visitId":exit_auth["visit"]["id"],"direction":"outward","simulated":True,
                    "authorizationId":exit_auth["authorizationId"],"requestId":"cloud-test-exit"}
        self.assertTrue(self.request("/api/gate/cross",exit_cross,gate_headers)[1]["ok"])
        self.assertIsNone(self.request("/api/state",headers=stu)[1]["state"]["myVisit"])
        self.assertEqual(self.request("/api/state",headers=stu)[1]["state"]["bayCounts"]["assignable"],14)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:self.request("/api/state",headers=stu),range(8)))
        self.assertTrue(all(code==200 for code,_ in results))
        with server.LOCK:
            self.assertEqual(server.get_db().execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertEqual(server.get_db().execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_parallel_students_share_congestion(self):
        code,admin=self.login("admin.demo",self.admin,"staff")
        self.assertEqual(code,200)
        admin_headers={"Authorization":"Bearer "+admin["token"]}
        tokens=[]
        for i in range(1,5):
            sid=f"2026000{i:02d}"
            rows=self.request("/api/admin/students",headers=admin_headers)[1]
            row=next(row for row in rows["students"] if row["student_id"]==sid)
            password="ClassroomStudent#"+str(i)
            self.assertEqual(self.request("/api/admin/students",{"action":"password","id":row["id"],
                             "password":password,"passwordConfirmation":password},admin_headers)[0],200)
            code,student=self.login(sid,password,"student")
            self.assertEqual(code,200)
            tokens.append({"Authorization":"Bearer "+student["token"]})
        self.assertEqual(self.request("/api/admin/demo-queue",{"enabled":True},admin_headers)[0],200)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda headers:self.request("/api/student/demo-queue",{"action":"join"},headers),tokens))
        self.assertTrue(all(code==200 for code,_ in results),results)
        for headers in tokens:
            state=self.request("/api/state",headers=headers)[1]["state"]
            self.assertEqual(state["queueCount"],4)
            self.assertEqual(state["queue"],"HEAVY")
            self.assertTrue(state["myQueued"])
            self.assertEqual(state["bayCounts"]["assignable"],14)

    def test_camera_key_and_failure_recovery(self):
        event={"type":"PLATE_READ","deviceId":"CAM-ENTRANCE","eventId":"v10-camera-1",
               "observedAt":server.now_ms(),"sourceMode":"live","source":"webcam",
               "simulated":False,"plate":"ABC1234","lane":"entrance","confidence":.99}
        self.assertEqual(self.request("/api/vision/event",event,{"X-Camera-Key":"invalid"})[0],401)
        key=cloud_server.camera_key(self.gate,"CAM-ENTRANCE")
        status,result=self.request("/api/vision/event",event,{"X-Camera-Key":key})
        self.assertEqual(status,200,result)
        self.assertTrue(result["ok"],result)
        def fail():
            conn=server.get_db()
            conn.execute("UPDATE settings SET value='CLOSED' WHERE key='facility'")
            conn.commit()
            raise RuntimeError("simulated persistence failure")
        with self.assertRaises(RuntimeError):
            self.store.run(fail)
        self.assertEqual(self.request("/api/health")[0],200)
        self.assertEqual(self.store.run(lambda:server.get_db().execute("SELECT value FROM settings WHERE key='facility'").fetchone()[0]),"OPEN")

    def test_bridge_forwarding_and_local_origin(self):
        # The integration server is loopback HTTP solely for deterministic CI.
        # Production startup always requires HTTPS and verifies the gate key.
        bridge=ThreadingHTTPServer(("127.0.0.1",0),cloud_gate_bridge.BridgeHandler)
        bridge.cloud_url,bridge.gate_key,bridge.local_key=self.base,self.gate,"local-test-key"
        thread=threading.Thread(target=bridge.serve_forever,daemon=True)
        thread.start()
        original=self.base
        self.base="http://127.0.0.1:"+str(bridge.server_port)
        try:
            self.assertEqual(self.request("/api/gate/state")[0],200)
            self.assertEqual(self.request("/api/gate/state",headers={"Host":"attacker.example"})[0],403)
            self.assertEqual(self.request("/api/gate/state",headers={"Origin":"https://attacker.example"})[0],403)
            self.assertEqual(self.request("/api/admin/students")[0],404)
            event={"type":"PLATE_READ","deviceId":"CAM-ENTRANCE","eventId":"bridge-plate-1",
                   "observedAt":server.now_ms(),"sourceMode":"live","source":"webcam",
                   "simulated":False,"plate":"ABC1234","lane":"entrance","confidence":.99}
            self.assertEqual(self.request("/api/vision/event",event)[0],403)
            status,reply=self.request("/api/vision/event",event,{"X-Camera-Key":"local-test-key"})
            self.assertEqual(status,200,reply)
            self.assertTrue(reply["ok"],reply)
            status,state=self.request("/api/gate/state?lane=entrance")
            self.assertEqual(status,200)
            self.assertEqual(state["authorization"]["plate"],"ABC1234")
            self.assertNotIn(self.gate,json.dumps(state))
            self.assertNotIn(bridge.local_key,json.dumps(state))
        finally:
            self.base=original
            bridge.shutdown()
            bridge.server_close()
            thread.join(timeout=2)

    def test_v12_browser_gate_and_bulk_passwords(self):
        code,admin=self.login("admin.demo",self.admin,"staff")
        self.assertEqual(code,200)
        headers={"Authorization":"Bearer "+admin["token"]}
        rows=self.request("/api/admin/students",headers=headers)[1]["students"]
        for i in (1,2):
            record=next(r for r in rows if r["student_id"]==f"2026000{i:02d}")
            pw="PreserveDemo#"+str(i)
            self.assertEqual(self.request("/api/admin/students",{"action":"password","id":record["id"],"password":pw,"passwordConfirmation":pw},headers)[0],200)
        record=next(r for r in rows if r["student_id"]=="202600001")
        self.assertEqual(self.request("/api/admin/students",{"action":"account-status","id":record["id"],"active":False},headers)[0],200)
        self.assertEqual(self.login("202600001","PreserveDemo#1","student")[0],401)
        status, reset=self.request("/api/admin/students",{"action":"password","id":record["id"],"password":"V12ResetDemo#1","passwordConfirmation":"V12ResetDemo#1"},headers)
        self.assertEqual(status,200,reset)
        self.assertEqual(reset["username"],"202600001")
        self.assertTrue(reset["accountActive"])
        self.assertEqual(self.login("202600001","PreserveDemo#1","student")[0],401)
        code,student=self.login("202600001","V12ResetDemo#1","student")
        self.assertEqual(code,200)
        student_headers={"Authorization":"Bearer "+student["token"]}
        prefix="PrivateClassroom#"
        bulk={"action":"demo-passwords","prefix":prefix,"confirmation":prefix}
        self.assertEqual(self.request("/api/admin/students",bulk,student_headers)[0],403)
        status,result=self.request("/api/admin/students",bulk,headers)
        self.assertEqual(status,200,result)
        self.assertEqual(result["updated"],8)
        self.assertEqual(self.login("202600002","PreserveDemo#2","student")[0],200)
        self.assertEqual(self.request("/api/state",headers=student_headers)[0],200)
        for i in range(3,11):
            self.assertEqual(self.login(f"2026000{i:02d}",prefix+str(i),"student")[0],200)
        self.assertEqual(self.request("/api/browser-gate/state")[0],403)
        self.assertEqual(self.request("/api/browser-gate/state",headers=student_headers)[0],403)
        kiosk={"X-ParkPulse-Kiosk":"a1111111-1111-4111-8111-111111111111"}
        other={"X-ParkPulse-Kiosk":"b2222222-2222-4222-8222-222222222222"}
        self.assertEqual(self.request("/api/browser-gate/state",headers=headers)[0],403)
        self.assertEqual(self.request("/api/browser-gate/state",headers=kiosk)[0],200)
        self.assertEqual(self.request("/api/public/summary")[1]["queue"]["source"],"demonstration_record")
        plate={"plate":"ABC1234","lane":"entrance","confidence":.98,"eventId":"browser-test-entry","observedAt":server.now_ms()}
        self.assertEqual(self.request("/api/browser-gate/read",plate,student_headers)[0],403)
        self.assertEqual(self.request("/api/browser-gate/read",plate,{**kiosk,"Origin":"https://other.example"})[0],403)
        self.assertEqual(self.request("/api/browser-gate/read",{**plate,"confidence":.50},kiosk)[0],400)
        self.assertEqual(self.request("/api/browser-gate/read",{**plate,"confidence":.73},kiosk)[0],400)
        self.assertEqual(self.request("/api/browser-gate/read",{**plate,"confidence":.73,"confirmationScores":[.73,.72,.74]},kiosk)[0],400)
        self.assertEqual(self.request("/api/browser-gate/read",{**plate,"confidence":.98},kiosk)[0],400)
        self.assertEqual(self.request("/api/browser-gate/read",{**plate,"confidence":.83,"confirmationScores":[.83,.84]},kiosk)[0],400)
        self.assertEqual(self.request("/api/browser-gate/read",{**plate,"confidence":.83,"confirmationScores":[.83,.82,.84]},kiosk)[0],400)
        plate={**plate,"confidence":.83,"confirmationScores":[.83,.85,.84]}
        status,entry=self.request("/api/browser-gate/read",plate,kiosk)
        self.assertEqual(status,200,entry)
        self.assertTrue(entry["ok"],entry)
        self.assertIsNone(self.request("/api/browser-gate/state",headers=other)[1]["authorization"])
        self.assertEqual(self.request("/api/browser-gate/ack",{"commandId":entry["gate_command"]["id"]},other)[0],403)
        self.assertNotIn("student", self.request("/api/browser-gate/state",headers=kiosk)[1]["authorization"])
        replay=self.request("/api/browser-gate/read",plate,kiosk)[1]
        self.assertEqual(replay["authorizationId"],entry["authorizationId"])
        self.assertEqual(self.request("/api/browser-gate/ack",{"commandId":entry["gate_command"]["id"]},kiosk)[0],200)
        cross={"visitId":entry["visit"]["id"],"direction":"inward","simulated":True,
               "authorizationId":entry["authorizationId"],"requestId":"browser-test-cross"}
        self.assertEqual(self.request("/api/browser-gate/cross",cross,other)[0],403)
        self.assertEqual(self.request("/api/browser-gate/cross",cross,kiosk)[0],409)
        import time
        time.sleep(5.05)
        status,result=self.request("/api/browser-gate/cross",cross,kiosk)
        self.assertEqual(status,200,result)
        self.assertTrue(result["ok"],result)
        self.assertEqual(self.request("/api/state",headers=student_headers)[1]["state"]["myVisit"]["plate"],"ABC1234")
        duplicate=self.request("/api/browser-gate/read",{**plate,"eventId":"browser-test-return","observedAt":server.now_ms()},kiosk)[1]
        self.assertEqual(duplicate["reason"],"ACTIVE_VISIT_EXISTS")
        self.assertEqual(self.request("/api/public/summary")[1]["available"],13)

    def test_bridge_url_and_secret_validation(self):
        for url in ("http://example.com","https://user:pw@example.com","https://example.com/path","https://example.com/?x=1"):
            with self.assertRaises(ValueError):
                cloud_gate_bridge.validate_url(url)
        self.assertEqual(cloud_gate_bridge.validate_url("https://example.com/"),"https://example.com")
        with self.assertRaises(ValueError):
            cloud_server.validate_secrets("DemoAdmin#26",self.gate)


if __name__=="__main__":
    unittest.main()
