"""Cloud adapter for the existing SQLite parking engine.

PostgreSQL stores a durable, standalone SQLite snapshot. All API requests
execute under a PostgreSQL row lock; a response is sent only after commit.
This intentionally targets small classroom demos, not a high-load service.
"""
from __future__ import annotations
import hashlib
import hmac
import os
import re
import json
import secrets
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from http.server import ThreadingHTTPServer

import db_schema
import demo_data
import server
import ocr_assets

GATE_HEADER = "X-ParkPulse-Gate-Key"
CAMERA_IDS = tuple(c["id"] for c in demo_data.CAMERAS)
GATE_ROUTES = {"/api/gate/state", "/api/gate/pending", "/api/gate/demo-plates",
               "/api/gate/authorize", "/api/gate/ack", "/api/gate/cross"}


def camera_key(secret, device_id):
    return hmac.new(secret.encode(), ("parkpulse-camera:"+device_id).encode(), hashlib.sha256).hexdigest()


def validate_secrets(admin_password, gate_key):
    defaults = {demo_data.DEMO_ADMIN["password"], *(s["password"] for s in demo_data.STUDENTS)}
    if not 12 <= len(admin_password) <= 128 or admin_password in defaults:
        raise ValueError("Set a unique PARKPULSE_ADMIN_PASSWORD (12–128 characters)")
    if len(gate_key) < 32 or gate_key == admin_password:
        raise ValueError("Set a separate PARKPULSE_GATE_KEY of at least 32 characters")


class SnapshotStore:
    def __init__(self, dsn, admin_password, gate_key, directory):
        validate_secrets(admin_password, gate_key)
        if not dsn:
            raise ValueError("DATABASE_URL is required")
        self.dsn, self.admin_password, self.gate_key = dsn, admin_password, gate_key
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "cloud.db"
        self.generation = None
        self.pg = None

    def connect(self):
        import psycopg
        if self.pg is None or self.pg.closed:
            self.pg = psycopg.connect(self.dsn, connect_timeout=10, autocommit=True)
        return self.pg

    def initialize(self):
        pg = self.connect()
        with pg.transaction():
            pg.execute("""CREATE TABLE IF NOT EXISTS parkpulse_snapshot (
                id INTEGER PRIMARY KEY CHECK (id=1), generation BIGINT NOT NULL,
                payload BYTEA)""")
            pg.execute("INSERT INTO parkpulse_snapshot(id,generation) VALUES(1,0) ON CONFLICT DO NOTHING")
        self.run(self.sync_credentials)

    def sync_credentials(self):
        # Environment values control the bootstrap administrator and built-in
        # camera keys. Rotate sessions only if the admin password changes.
        conn = server.get_db()
        row = conn.execute("SELECT * FROM accounts WHERE username=? COLLATE NOCASE",
                           (demo_data.DEMO_ADMIN["username"],)).fetchone()
        if not row or row["role"] != "admin":
            raise RuntimeError("Cloud administrator record missing")
        if not server.check_password(self.admin_password, row["password_hash"]):
            conn.execute("UPDATE accounts SET password_hash=?,updated_at=? WHERE id=?",
                         (server.password_hash(self.admin_password), server.now_ms(), row["id"]))
            conn.execute("DELETE FROM sessions WHERE account_id=?", (row["id"],))
        for device in CAMERA_IDS:
            digest = hashlib.sha256(camera_key(self.gate_key, device).encode()).hexdigest()
            conn.execute("UPDATE camera_devices SET api_key_hash=?,updated_at=? WHERE id=? AND api_key_hash<>?",
                         (digest, server.now_ms(), device, digest))
        conn.commit()

    def restore(self, payload):
        server.configure_db(self.path)
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(self.path)+suffix).unlink(missing_ok=True)
        if payload is not None:
            self.path.write_bytes(bytes(payload))
            server._db = db_schema.init_db(self.path)
            return
        original_admin, original_students, original_keys = demo_data.DEMO_ADMIN, demo_data.STUDENTS, demo_data.CAMERA_KEYS_FILE
        try:
            demo_data.DEMO_ADMIN = {**original_admin, "password": self.admin_password}
            demo_data.STUDENTS = [{**s, "password": secrets.token_urlsafe(32)} for s in original_students]
            demo_data.CAMERA_KEYS_FILE = self.directory / "seed-camera-keys.json"
            server.get_db()
        finally:
            demo_data.DEMO_ADMIN, demo_data.STUDENTS, demo_data.CAMERA_KEYS_FILE = original_admin, original_students, original_keys
            (self.directory / "seed-camera-keys.json").unlink(missing_ok=True)

    def snapshot(self, conn):
        fd, name = tempfile.mkstemp(dir=self.directory, suffix=".snapshot")
        os.close(fd)
        try:
            target = sqlite3.connect(name)
            try:
                conn.backup(target)
            finally:
                target.close()
            return Path(name).read_bytes()
        finally:
            Path(name).unlink(missing_ok=True)

    def run(self, operation):
        with server.LOCK:
            try:
                pg = self.connect()
                with pg.transaction():
                    generation, = pg.execute(
                        "SELECT generation FROM parkpulse_snapshot WHERE id=1 FOR UPDATE").fetchone()
                    changed = self.generation != generation or server._db is None or server.DB_PATH != self.path.resolve()
                    if changed:
                        payload, = pg.execute("SELECT payload FROM parkpulse_snapshot WHERE id=1").fetchone()
                        self.restore(payload)
                    conn = server.get_db()
                    before = conn.total_changes
                    result = operation()
                    # Domain functions explicitly commit valid writes.
                    if conn.in_transaction:
                        conn.rollback()
                    if changed or conn.total_changes != before:
                        snapshot = self.snapshot(conn)
                        generation += 1
                        pg.execute("UPDATE parkpulse_snapshot SET generation=%s,payload=%s WHERE id=1",
                                   (generation, snapshot))
                self.generation = generation
                return result
            except Exception:
                self.generation = None
                server.configure_db(self.path)
                if self.pg is not None:
                    try:
                        self.pg.close()
                    except Exception:
                        pass
                    self.pg = None
                raise

    def close(self):
        server.configure_db(self.path)
        self.generation = None
        if self.pg is not None:
            self.pg.close()
            self.pg = None


class CloudHandler(server.Handler):
    server_version = "ParkPulse/12"

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def require_local_demo(self, path=""):
        if getattr(self,"_browser_authorized",False) and path in GATE_ROUTES:
            return
        supplied = self.headers.get(GATE_HEADER, "")
        if path not in GATE_ROUTES or not hmac.compare_digest(supplied.encode(), self.server.store.gate_key.encode()):
            raise server.StateError("Authorized local gate bridge required", 403)

    def respond(self, status, body):
        if getattr(self, "_capture", False):
            self._response = (status, body)
            return
        super().respond(status, body)

    def json_body(self):
        if hasattr(self,"_browser_body"):
            return self._browser_body
        return super().json_body()

    def browser_gate(self, path, method):
        # Passwordless classroom kiosk: the random browser capability scopes
        # transactions only. It is not an administrator account or camera key.
        kiosk = self.headers.get("X-ParkPulse-Kiosk", "")
        if not re.fullmatch(r"[a-f0-9-]{36}", kiosk):
            return self.respond(403, {"error":"Open the Gate kiosk to start a browser session"})
        prefix = "bk-" + hmac.new(self.server.store.gate_key.encode(), kiosk.encode(), hashlib.sha256).hexdigest()[:24] + "-"
        conn = server.get_db()
        def owns(row):
            return row is not None and row["request_key"].startswith(prefix)
        def scoped_auth(row):
            if not owns(row):
                return None
            view = server._authorization_view(conn, row)
            view.pop("student", None)
            view["requestId"] = view["requestId"][len(prefix):]
            return view
        target = {"/api/browser-gate/state":"/api/gate/state",
                  "/api/browser-gate/ack":"/api/gate/ack",
                  "/api/browser-gate/cross":"/api/gate/cross",
                  "/api/browser-gate/read":"/api/vision/event"}.get(path)
        if not target or method != ("GET" if path.endswith("/state") else "POST"):
            return self.respond(404,{"error":"Unknown browser Gate operation"})
        old_path = self.path
        self._browser_authorized = True
        try:
            self.require_same_origin("/api/gate/browser")
            if path.endswith("/state"):
                lane = parse_qs(urlsplit(old_path).query).get("lane", ["entrance"])[0]
                state = server.build_gate_state(conn, lane)
                latest = conn.execute(
                    "SELECT * FROM gate_authorizations WHERE lane=? AND request_key LIKE ? ORDER BY issued_at DESC LIMIT 1",
                    (lane, prefix+"%")).fetchone()
                view = scoped_auth(latest)
                active = state.get("actionableAuthorization")
                relevant = bool(view and active and view["id"] == active["id"])
                return self.respond(200, {"lane":lane, "barrier":state["barrier"] if relevant else "closed",
                    "authorization":view, "authorizationHistory":[view] if view else [],
                    "canAck":relevant and state["canAck"], "canCross":relevant and state["canCross"]})
            if path.endswith("/ack"):
                body=super().json_body()
                if not isinstance(body,dict):
                    return self.respond(400,{"error":"Invalid acknowledgment"})
                row=conn.execute("SELECT a.* FROM gate_commands c JOIN gate_authorizations a ON c.authorization_id=a.id WHERE c.id=?", (body.get("commandId"),)).fetchone()
                if not owns(row):
                    return self.respond(403,{"error":"This transaction belongs to another kiosk"})
                self._browser_body=body
            if path.endswith("/cross"):
                body=super().json_body()
                if not isinstance(body,dict):
                    return self.respond(400,{"error":"Invalid crossing"})
                auth=conn.execute("SELECT * FROM gate_authorizations WHERE id=?",
                                             (body.get("authorizationId"),)).fetchone()
                if not owns(auth):
                    return self.respond(403,{"error":"This transaction belongs to another kiosk"})
                if auth["status"]=="acknowledged" and auth["ack_at"] and server.now_ms()-auth["ack_at"]<5000:
                    return self.respond(409,{"error":"Wait for the five-second simulated crossing countdown"})
                self._browser_body=body
            if path.endswith("/read"):
                body = super().json_body()
                if not isinstance(body,dict):
                    return self.respond(400,{"error":"Invalid observation"})
                lane,plate=body.get("lane"),body.get("plate")
                confidence=body.get("confidence")
                if lane not in ("entrance","exit") or not isinstance(plate,str) or not re.fullmatch(r"[A-Z]{3}[0-9]{4}",plate):
                    return self.respond(400,{"error":"Read a complete three-letter, four-digit plate"})
                if isinstance(confidence,bool) or not isinstance(confidence,(float,int)) or not .80<=confidence<=1:
                    return self.respond(400,{"error":"OCR confidence too low"})
                scores=body.get("confirmationScores")
                if (not isinstance(scores,list) or len(scores) not in (2,3)
                        or any(isinstance(v,bool) or not isinstance(v,(float,int)) or not .80<=v<=1 for v in scores)
                        or abs(min(scores)-confidence)>1e-6
                        or (len(scores)==2 and confidence<.85)):
                    return self.respond(400,{"error":"OCR requires two matching readings at 85% or three at 80% confidence"})
                event_id=body.get("eventId")
                if not isinstance(event_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",event_id):
                    return self.respond(400,{"error":"Invalid observation identity"})
                device="CAM-ENTRANCE" if lane=="entrance" else "CAM-EXIT"
                # A classroom browser observation is unverified physical evidence.
                # It cannot bypass
                # the existing enrollment, sticker and allocation checks.
                self._browser_body={"type":"PLATE_READ","deviceId":device,
                  "eventId":prefix+event_id,"observedAt":body.get("observedAt"),
                  "sourceMode":"live","source":"webcam","simulated":False,
                  "sourceRef":"browser-ocr","lane":lane,"plate":plate,"confidence":confidence,
                  "stickerId":body.get("stickerId","")}
                if "X-Camera-Key" in self.headers:
                    self.headers.replace_header("X-Camera-Key",camera_key(self.server.store.gate_key,device))
                else:
                    self.headers["X-Camera-Key"]=camera_key(self.server.store.gate_key,device)
            suffix=urlsplit(old_path).query
            self.path=target+("?" + suffix if suffix else "")
            if method=="GET":
                return super().do_GET()
            super().do_POST()
            if self._response and path.endswith("/read"):
                status, result = self._response
                auth_id = result.get("authorizationId")
                row = conn.execute("SELECT * FROM gate_authorizations WHERE id=?", (auth_id,)).fetchone() if auth_id else None
                if auth_id and not owns(row):
                    return self.respond(409, {"error":"Another kiosk is processing this vehicle; wait for the transaction to finish"})
                safe = {k:result[k] for k in ("ok","authorizationId","reason","detail","display","bay","error") if k in result}
                if row and owns(row):
                    view=scoped_auth(row)
                    if view.get("visitId"):
                        safe["visit"]={"id":view["visitId"],"bay":view.get("bay")}
                    if view.get("commandId"):
                        safe["gate_command"]={"id":view["commandId"]}
                return self.respond(status,safe)
            if self._response and path in ("/api/browser-gate/ack", "/api/browser-gate/cross"):
                status, result = self._response
                return self.respond(status, {k:result[k] for k in ("ok","reason","error","detail") if k in result})
            return
        except server.StateError as exc:
            return self.respond(exc.status,{"error":str(exc)})
        finally:
            self.path=old_path
            self._browser_authorized=False
            if hasattr(self,"_browser_body"):
                del self._browser_body

    def _dispatch(self, method):
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            if method == "POST":
                return super().respond(404, {"error":"Not found"})
            if path in ("/gate","/gate.html","/kiosk"):
                return self.serve_file(server.ROOT / "cloud_gate.html")
            if path.startswith(ocr_assets.URL_PREFIX):
                try:
                    asset, content_type = ocr_assets.get_asset(path)
                    raw = asset.read_bytes()
                except KeyError:
                    return self.respond(404, {"error":"Unknown OCR asset"})
                except (OSError, ValueError, RuntimeError):
                    return self.respond(503, {"error":"OCR asset temporarily unavailable; retry the camera"})
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(raw)
                return
            if path=="/browser-ocr-frame":
                return self.serve_file(server.ROOT / "browser_ocr_frame.html")
            if path=="/browser-gate.js":
                return self.serve_file(server.ROOT / "browser_gate.js","application/javascript; charset=utf-8")
            return super().do_GET()
        # Reject the request before acquiring the persistent database lock.
        if path.startswith("/api/gate/"):
            try:
                self.require_local_demo(path)
            except server.StateError as exc:
                return super().respond(exc.status, {"error":str(exc)})
        self._capture = True
        self._response = None
        try:
            def operation():
                if path.startswith("/api/browser-gate/"):
                    self.browser_gate(path,method)
                elif path == "/api/health":
                    self.respond(200, {"status":"ok","version":"12","ocrRevision":"fast-scan-4","mode":"cloud","storage":"postgresql-snapshot"})
                elif method == "GET":
                    super(CloudHandler,self).do_GET()
                else:
                    super(CloudHandler,self).do_POST()
                if self._response is None:
                    raise RuntimeError("No API response")
                return self._response
            status, body = self.server.store.run(operation)
        except Exception as exc:
            # Do not echo database credentials, raw payloads or request headers.
            print("Cloud request failed:",type(exc).__name__,flush=True)
            status, body = 503, {"error":"Cloud database unavailable; no successful write acknowledged"}
        finally:
            self._capture = False
        return super().respond(status, body)

    def do_GET(self):
        return self._dispatch("GET")

    def do_POST(self):
        return self._dispatch("POST")

    def do_HEAD(self):
        # Render probes HEAD /; keep other API authorization semantics intact.
        if urlsplit(self.path).path!="/":
            self.send_response(405)
        else:
            self.send_response(200)
        self.send_header("Cache-Control","no-store")
        self.end_headers()


def main():
    with tempfile.TemporaryDirectory(prefix="parkpulse-cloud-") as directory:
        store = SnapshotStore(os.environ.get("DATABASE_URL",""),
                              os.environ.get("PARKPULSE_ADMIN_PASSWORD",""),
                              os.environ.get("PARKPULSE_GATE_KEY",""), directory)
        store.initialize()
        httpd = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT","10000"))),CloudHandler)
        httpd.store = store
        print("ParkPulse V12 cloud ready",flush=True)
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
            store.close()


if __name__ == "__main__":
    main()
