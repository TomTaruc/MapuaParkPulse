"""Loopback-only camera kiosk for a hosted V10 server.

The existing managed OpenCV worker and browser continue talking to localhost.
Only validated JSON requests and recognized plate events go to the HTTPS host.
No video frames or server credentials are exposed to the cloud browser.
"""
from __future__ import annotations
import getpass
import hmac
import json
import os
import secrets
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from http.server import ThreadingHTTPServer

import camera_manager
import server
from cloud_server import CAMERA_IDS, GATE_HEADER, GATE_ROUTES, camera_key


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_url(value):
    url = urlsplit(value.strip())
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.path not in ("","/") or url.query or url.fragment or url.port not in (None,443):
        raise ValueError("Use the HTTPS origin only, for example https://your-service.onrender.com")
    return value.strip().rstrip("/")


class BridgeHandler(server.Handler):
    server_version = "ParkPulseBridge/10"

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def local_request(self):
        self.require_local_demo()
        expected = "127.0.0.1:"+str(self.server.server_port)
        if self.headers.get("Host","").lower() not in (expected,"localhost:"+str(self.server.server_port)):
            raise server.StateError("Use the local bridge address",403)
        self.require_same_origin("/api/gate/bridge")

    def proxy(self, path, method, body=None):
        headers = {"Content-Type":"application/json",GATE_HEADER:self.server.gate_key}
        if path == "/api/vision/event":
            device = body.get("deviceId")
            if device not in CAMERA_IDS:
                return self.respond(403,{"error":"Unknown bridge camera"})
            if not hmac.compare_digest(self.headers.get("X-Camera-Key","").encode(), self.server.local_key.encode()):
                return self.respond(403,{"error":"Local camera authentication required"})
            headers.pop(GATE_HEADER)
            headers["X-Camera-Key"] = camera_key(self.server.gate_key,device)
        req = Request(self.server.cloud_url+self.path, method=method,headers=headers,
                      data=json.dumps(body).encode() if body is not None else None)
        try:
            with build_opener(NoRedirect()).open(req, timeout=12) as res:
                status,payload=res.status,json.loads(res.read(2_500_000))
        except HTTPError as exc:
            status=exc.code
            try: payload=json.loads(exc.read(2_500_000))
            except (ValueError,OSError): payload={"error":"Cloud request rejected"}
        except (URLError,OSError,ValueError):
            status,payload=503,{"error":"Cloud connection unavailable. Check Render and retry."}
        return self.respond(status,payload)

    def do_GET(self):
        try:
            self.local_request()
            path=urlsplit(self.path).path
            if path in ("/","/gate","/gate.html","/kiosk"):
                return self.serve_file(server.ROOT/"gate.html")
            if path=="/parkpulse.css":
                return self.serve_file(server.ROOT/"parkpulse.css","text/css; charset=utf-8")
            if path=="/api/gate/camera/devices":
                return self.respond(200,self.server.manager.devices_payload())
            if path=="/api/gate/camera/status":
                return self.respond(200,self.server.manager.status_payload())
            if path=="/api/gate/camera/preview.mjpg":
                from urllib.parse import parse_qs
                return self.stream_camera_preview(self.server.manager,parse_qs(urlsplit(self.path).query))
            if path in GATE_ROUTES or path in ("/api/public/summary","/api/health"):
                return self.proxy(path,"GET")
            return self.respond(404,{"error":"Open the hosted website for Student and Admin"})
        except server.StateError as exc:
            return self.respond(exc.status,{"error":str(exc)})

    def do_POST(self):
        try:
            self.local_request()
            path=urlsplit(self.path).path
            body=self.json_body()
            if body is None:
                return self.respond(400,{"error":"Invalid JSON"})
            if path=="/api/gate/camera/start":
                status,data=self.server.manager.start(body)
                return self.respond(status,data)
            if path=="/api/gate/camera/stop":
                return self.respond(200,self.server.manager.stop())
            if path in GATE_ROUTES or path=="/api/vision/event":
                return self.proxy(path,"POST",body)
            return self.respond(404,{"error":"Not found"})
        except server.StateError as exc:
            return self.respond(exc.status,{"error":str(exc)})
        except camera_manager.CameraManagerError as exc:
            return self.respond(exc.status,exc.payload())


def main():
    origin=validate_url(os.getenv("PARKPULSE_CLOUD_URL") or input("Render HTTPS website URL: "))
    gate_key=os.getenv("PARKPULSE_GATE_KEY") or getpass.getpass("Render gate key: ")
    if len(gate_key)<32:
        raise ValueError("Gate key must contain at least 32 characters")
    # Warm the free service and verify the private key before opening a camera.
    request=Request(origin+"/api/gate/state?lane=entrance",headers={GATE_HEADER:gate_key})
    try:
        with build_opener(NoRedirect()).open(request,timeout=90) as response:
            state=json.loads(response.read(2_500_000))
            if response.status!=200 or state.get("lane")!="entrance":
                raise ValueError("Unexpected Gate response")
    except (HTTPError,URLError,OSError,ValueError):
        raise SystemExit("Cannot connect to the cloud Gate. Verify the Render URL, service health and gate key.")
    httpd=ThreadingHTTPServer(("127.0.0.1",3001),BridgeHandler)
    httpd.cloud_url, httpd.gate_key=origin,gate_key
    httpd.local_key=secrets.token_urlsafe(32)
    def worker_env(base):
        env=camera_manager.default_env_builder(base)
        env.pop("PARKPULSE_GATE_KEY",None)
        env["PARKPULSE_BRIDGE_CAMERA_KEY"]=httpd.local_key
        return env
    httpd.manager=camera_manager.CameraWorkerManager(server_port=3001,env_builder=worker_env)
    print("Cloud gate bridge ready: http://127.0.0.1:3001/gate",flush=True)
    print("Student and Admin dashboards: "+origin,flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.manager.stop()
        httpd.server_close()


if __name__=="__main__":
    main()
