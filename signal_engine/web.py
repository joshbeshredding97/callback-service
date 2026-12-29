import base64
import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, tracker
from .copytrader import connect

PAGE = Path(__file__).parent / "static" / "index.html"
COPY_PAGE = Path(__file__).parent / "static" / "copy.html"
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def copy_state(copier):
    ledger = copier.ledger
    a = copier.account()
    return {
        "mode": a["mode"], "stopped": copier.stopped, "flatten": ledger.get("flatten", False),
        "halted": a["halted"], "cash": a["cash"], "equity": a["equity"],
        "day_pnl": a["day_pnl"], "realized": a["realized"],
        "limits": {"bankroll": config.BANKROLL, "max_trade": config.MAX_TRADE_USD,
                   "max_positions": config.MAX_OPEN_POSITIONS,
                   "max_daily_loss": config.MAX_DAILY_LOSS},
        "positions": list(a["positions"].values()),
        "orders": ledger.orders(a["mode"], limit=30), "events": ledger.events(40),
        "leaders": copier.leaders(), "health": copier.health,
        "wallet": ledger.get("wallet", ""), "connection": connect.status(),
        "live_phrase": "ENABLE LIVE TRADING",
    }


def copy_action(copier, action, body):
    """Returns a list of problems (empty = done) or a dict to send back."""
    if action == "stop":
        copier.emergency_stop(sell_all=bool(body.get("sell_all")))
    elif action == "resume":
        copier.resume()
    elif action == "live":
        return copier.enable_live(body.get("phrase", ""))
    elif action == "paper":
        return copier.disable_live()
    elif action == "wallet":
        copier.ledger.set("wallet", connect.check_address(body.get("wallet")))
    elif action == "leaders":
        chosen = [w for w in body.get("wallets", []) if w.strip()]
        if not chosen:
            copier.pick_again()
            return []
        if len(chosen) > config.LEADER_COUNT:
            return [f"at most {config.LEADER_COUNT} wallets"]
        chosen = list(dict.fromkeys(connect.check_address(w).lower() for w in chosen))
        copier.set_leaders([{"wallet": w, "name": "", "source": "manual"} for w in chosen])
    elif action == "connect/prepare":
        return connect.prepare(body.get("wallet"), body.get("owner"), body.get("relayer_key"))
    elif action == "connect/submit":
        copier.ledger.set("wallet", connect.submit(body.get("id"),
                                                   body.get("signature"))["wallet"])
        copier.live = None
    elif action == "disconnect":
        problems = copier.disable_live()
        if problems:
            return problems
        connect.disconnect()
    else:
        return ["unknown action"]
    return []


def make_server(store, engine, copier=None):
    connecting = threading.Lock()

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

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode())

        def _allowed_copy(self):
            """Controls move money: never open to a network without a password."""
            if copier is None:
                return False
            if config.HOST in LOOPBACK:
                # a web page elsewhere could point its own domain name at 127.0.0.1
                host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]")
                return host in LOOPBACK
            return bool(config.DASHBOARD_PASSWORD)

        def do_POST(self):
            # browsers refuse to add this header cross-site without permission we never give
            if (not self._authorized() or not self._allowed_copy()
                    or self.headers.get("X-Copybot") != "1"):
                return self._json(403, {"problems": ["not allowed; on a network, "
                                                     "set DASHBOARD_PASSWORD"]})
            if not self.path.startswith("/api/copy/"):
                return self._json(404, {})
            action = self.path[len("/api/copy/"):]
            try:
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(size, 20000)) or b"{}")
                if action.startswith("connect"):
                    with connecting:
                        result = copy_action(copier, action, body)
                else:
                    result = copy_action(copier, action, body)
            except connect.ConnectError as exc:
                result = [str(exc)]
            except Exception as exc:
                logging.getLogger("web").exception("%s failed", action)
                result = [f"failed: {type(exc).__name__}"]
            if isinstance(result, dict):
                return self._json(200, result)
            self._json(400 if result else 200, {"problems": result})

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                return self._send(200, b'{"ok":true}')
            if not self._authorized():
                return self._send(401, b"Password required", "text/plain",
                                  [("WWW-Authenticate", 'Basic realm="signals"')])
            if path in ("/copy", "/api/copy"):
                if not self._allowed_copy():
                    return self._json(403, {"problems": ["set DASHBOARD_PASSWORD"]})
                if path == "/copy":
                    return self._send(200, COPY_PAGE.read_bytes(), "text/html; charset=utf-8",
                                      [("X-Frame-Options", "DENY")])
                return self._json(200, copy_state(copier))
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
