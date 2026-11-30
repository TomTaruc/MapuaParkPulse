"""Cloud adapter for the existing SQLite parking engine.

PostgreSQL stores a durable, standalone SQLite snapshot. All API requests
execute under a PostgreSQL row lock; a response is sent only after commit.
This intentionally targets small classroom demos, not a high-load service.
"""
from __future__ import annotations
import hashlib
import hmac
import os
import secrets
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from http.server import ThreadingHTTPServer

import db_schema
import demo_data
import server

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
    server_version = "ParkPulse/10"

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def require_local_demo(self, path=""):
        supplied = self.headers.get(GATE_HEADER, "")
        if path not in GATE_ROUTES or not hmac.compare_digest(supplied.encode(), self.server.store.gate_key.encode()):
            raise server.StateError("Authorized local gate bridge required", 403)

    def respond(self, status, body):
        if getattr(self, "_capture", False):
            self._response = (status, body)
            return
        super().respond(status, body)

    def _dispatch(self, method):
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            if method == "POST":
                return super().respond(404, {"error":"Not found"})
            if path in ("/gate","/gate.html","/kiosk"):
                return self.serve_file(server.ROOT / "cloud_gate.html")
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
                if path == "/api/health":
                    self.respond(200, {"status":"ok","version":"10","mode":"cloud","storage":"postgresql-snapshot"})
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


def main():
    with tempfile.TemporaryDirectory(prefix="parkpulse-cloud-") as directory:
        store = SnapshotStore(os.environ.get("DATABASE_URL",""),
                              os.environ.get("PARKPULSE_ADMIN_PASSWORD",""),
                              os.environ.get("PARKPULSE_GATE_KEY",""), directory)
        store.initialize()
        httpd = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT","10000"))),CloudHandler)
        httpd.store = store
        print("ParkPulse V10 cloud ready",flush=True)
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
            store.close()


if __name__ == "__main__":
    main()
