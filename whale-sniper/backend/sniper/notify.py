from __future__ import annotations
import logging
import time
from collections import deque
import httpx
from .db import DB
from .config import Env

log = logging.getLogger("notify")

# kinds: whale_entry, whale_multi, opportunity, strong_signal, trade_exec, trade_settled, win, loss, daily_limit, conn_fail, proposal, info
ICON = {"info": "ℹ️", "good": "✅", "warn": "⚠️", "bad": "🛑"}


class Notifier:
    def __init__(self, env: Env, db: DB):
        self.env, self.db = env, db
        self.feed: deque = deque(maxlen=200)
        self.http = httpx.AsyncClient(timeout=8)
        self._recent: dict[str, float] = {}

    async def send(self, kind: str, msg: str, level: str = "info", dedupe: str | None = None, ttl: float = 120) -> None:
        if dedupe:
            now = time.time()
            if now - self._recent.get(dedupe, 0) < ttl:
                return
            self._recent[dedupe] = now
            if len(self._recent) > 2000:
                self._recent = {k: v for k, v in self._recent.items() if now - v < ttl}
        item = {"ts": time.time(), "kind": kind, "level": level, "msg": msg}
        self.feed.appendleft(item)
        self.db.event(level, kind, msg)
        text = f"{ICON.get(level, '')} WHALE AI SNIPER · {msg}"
        e = self.env
        try:
            if e.telegram_token and e.telegram_chat:
                await self.http.post(f"https://api.telegram.org/bot{e.telegram_token}/sendMessage", json={"chat_id": e.telegram_chat, "text": text})
            if e.discord_webhook:
                await self.http.post(e.discord_webhook, json={"content": text})
            if e.generic_webhook:
                await self.http.post(e.generic_webhook, json=item)
        except Exception as ex:
            log.warning("notification delivery failed: %s", ex)
