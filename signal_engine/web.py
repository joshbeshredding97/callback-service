import base64
import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, tracker

PAGE = Path(__file__).parent / "static" / "index.html"


def make_server(store, engine):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype="application/json", headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            if not config.DASHBOARD_PASSWORD:
                return True
            try:
                raw = base64.b64decode(self.headers.get("Authorization", "")[6:]).decode()
                password = raw.split(":", 1)[1]
            except Exception:
                return False
            return hmac.compare_digest(password.encode(), config.DASHBOARD_PASSWORD.encode())

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                return self._send(200, b'{"ok":true}')
            if not self._authorized():
                return self._send(401, b"Password required", "text/plain",
                                  [("WWW-Authenticate", 'Basic realm="signals"')])
            if path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/data":
                profiled, qualified = store.profile_counts()
                signals = store.signals()
                return self._send(200, json.dumps({
                    "signals": signals[:200],
                    "stats": tracker.summary(signals),
                    "health": dict(engine.health, profiled=profiled, qualified=qualified,
                                   skips=dict(engine.skips)),
                }).encode())
            self._send(404, b"{}")

    return ThreadingHTTPServer((config.HOST, config.PORT), Handler)
