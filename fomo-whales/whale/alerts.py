import asyncio
import logging

import httpx

from . import config

log = logging.getLogger("alerts")


def short(w):
    return f"{w[:6]}…{w[-4:]}"


class Alerter:
    """Builds deduplicated alerts from events. Every alert has a unique key stored in the database."""

    def __init__(self, db, publish):
        self.db = db
        self.publish = publish
        self.queue = asyncio.Queue(maxsize=500)
        self.telegram_error = None

    def whale(self, wallet):
        return next((w for w in self.db.top() if w["wallet"] == wallet), None)

    def name(self, wallet):
        w = self.whale(wallet)
        return f"#{w['rank']} {w.get('username') or short(wallet)}" if w else short(wallet)

    def emit(self, key, kind, title, message, time, **extra):
        alert = self.db.add_alert(key, {"kind": kind, "title": title, "message": message, "time": time, **extra})
        if not alert:
            return None
        self.publish({"type": "alert", "alert": alert})
        if config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT and self.db.settings()["telegram_enabled"]:
            try:
                self.queue.put_nowait(f"{title}\n{message}\nSource: {config.DATA_SOURCE}")
            except asyncio.QueueFull:
                log.warning("telegram queue full, dropping message")
        return alert

    def recently(self, kind, wallet, coin, action, since):
        for a in self.db.alerts(200):
            if (a["kind"], a.get("wallet"), a.get("coin"), a.get("action")) == (kind, wallet, coin, action) \
                    and a["time"] >= since:
                return True
        return False

    def on_event(self, e, settings):
        action, usd = e["action"], e["notional"]
        kind = None
        if e.get("reversal") or action.startswith("REVERSE"):
            kind = "reversal"
        elif action.startswith("OPEN"):
            kind = "new_position"
        elif action.startswith("CLOSE"):
            kind = "close"
        elif usd >= settings["resize_alert_usd"]:
            kind = "resize"
        if usd >= settings["large_trade_usd"] and kind in (None, "new_position", "resize"):
            kind = "large_trade"
        if not kind or (kind != "reversal" and usd < settings["min_alert_usd"]):
            return
        if kind in ("resize", "large_trade") and not action.startswith("OPEN") and self.recently(
                kind, e["wallet"], e["coin"], action, e["time"] - settings["alert_cooldown_sec"] * 1000):
            return
        lev = f" · {e['leverage']}x" if e.get("leverage") else ""
        pnl = f" · realized ${e['closed_pnl']:+,.2f}" if e["closed_pnl"] else ""
        side = "LONG" if action.endswith("LONG") else "SHORT"
        if kind == "reversal":
            label = "DIRECTION CHANGE"
        elif action.startswith("OPEN"):
            label = f"LARGE {side} OPENED" if kind == "large_trade" else f"{side} OPENED"
        else:
            label = {"close": "POSITION CLOSED", "large_trade": "LARGE TRADE"}.get(kind)
        title = f"{label + ': ' if label else ''}{action} {e['coin']} — {self.name(e['wallet'])}"
        msg = f"${usd:,.0f} @ {e['price']:,.6g}{lev}{pnl}" + (" · LIQUIDATION" if e["liquidation"] else "")
        w = self.whale(e["wallet"]) or {}
        if w.get("win_rate") is not None and w.get("roi") is not None:
            msg += f" · trader win rate {w['win_rate']:.0%}, ROI {w['roi']:.0%}"
        self.emit(f"ev:{e['id']}", kind, title, msg, e["time"], wallet=e["wallet"], coin=e["coin"], action=action)

    def on_clusters(self, events, settings):
        """Several whales entering one asset, or several whales entering one direction at once."""
        entries = [e for e in events if e["action"].startswith(("OPEN", "REVERSE")) and e["notional"] >= settings["min_alert_usd"]]
        if not entries:
            return
        newest = max(e["time"] for e in entries)

        def side(e):
            return "LONG" if e["action"].endswith("LONG") else "SHORT"

        groups = {}
        window = newest - settings["consensus_window_min"] * 60_000
        for e in entries:
            if e["time"] >= window:
                groups.setdefault((e["coin"], side(e)), set()).add(e["wallet"])
        for (coin, s), wallets in groups.items():
            if len(wallets) >= settings["consensus_min_whales"]:
                bucket = newest // (settings["consensus_window_min"] * 60_000)
                self.emit(f"cluster:{coin}:{s}:{len(wallets)}:{bucket}", "cluster", f"{len(wallets)} whales entering {coin} {s}",
                          ", ".join(self.name(w) for w in sorted(wallets)), newest, coin=coin)
        window = newest - settings["surge_window_min"] * 60_000
        for s in ("LONG", "SHORT"):
            wallets = {e["wallet"] for e in entries if e["time"] >= window and side(e) == s}
            if len(wallets) >= settings["surge_min_whales"]:
                bucket = newest // (settings["surge_window_min"] * 60_000)
                coins = sorted({e["coin"] for e in entries if e["time"] >= window and side(e) == s})
                self.emit(f"surge:{s}:{len(wallets)}:{bucket}", "surge",
                          f"{len(wallets)} whales going {s} within {settings['surge_window_min']} min", ", ".join(coins), newest)

    async def telegram_worker(self):
        async with httpx.AsyncClient(timeout=15) as http:
            while True:
                text = await self.queue.get()
                try:
                    r = await http.post(f"https://api.telegram.org/bot{config.TELEGRAM_TOKEN}/sendMessage",
                                        json={"chat_id": config.TELEGRAM_CHAT, "text": text})
                    self.telegram_error = None if r.status_code == 200 else f"Telegram returned {r.status_code}"
                except httpx.HTTPError as exc:
                    # never log the URL: it contains the bot token
                    self.telegram_error = f"Telegram unreachable ({type(exc).__name__})"
                await asyncio.sleep(1.1)
