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
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:self.request("/api/state",headers=stu),range(8)))
        self.assertTrue(all(code==200 for code,_ in results))
        with server.LOCK:
            self.assertEqual(server.get_db().execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertEqual(server.get_db().execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_camera_key_and_failure_recovery(self):
        event={"type":"PLATE_READ","deviceId":"CAM-ENTRANCE","eventId":"v10-camera-1",
               "observedAt":server.now_ms(),"sourceMode":"live","source":"webcam",
               "simulated":False,"plate":"ABC1234","lane":"entrance","confidence":.99}
        self.assertEqual(self.request("/api/vision/event",event,{"X-Camera-Key":"invalid"})[0],403)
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

    def test_bridge_url_and_secret_validation(self):
        for url in ("http://example.com","https://user:pw@example.com","https://example.com/path","https://example.com/?x=1"):
            with self.assertRaises(ValueError):
                cloud_gate_bridge.validate_url(url)
        self.assertEqual(cloud_gate_bridge.validate_url("https://example.com/"),"https://example.com")
        with self.assertRaises(ValueError):
            cloud_server.validate_secrets("DemoAdmin#26",self.gate)


if __name__=="__main__":
    unittest.main()
