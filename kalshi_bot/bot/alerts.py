"""Alert log with duplicate suppression that survives restarts."""
from __future__ import annotations

import time
from collections import deque

from .db import Database
from .telegram import Telegram


class Alerts:
    MAX_PHONE_PER_HOUR = 60  # safety valve against a noisy market

    def __init__(self, db: Database, telegram: Telegram, cooldown_s: int = 300):
        self.db = db
        self.telegram = telegram
        self.cooldown_s = cooldown_s
        self._phone_times: deque[float] = deque()

    def publish(self, key: str, category: str, message: str, phone: bool = True,
                cooldown_s: int | None = None, urgent: bool = False,
                now: float | None = None) -> bool:
        """Records and delivers an alert unless the same key fired within the cooldown.

        `urgent` alerts (stop and exit warnings) bypass the hourly phone cap.
        """
        now = now if now is not None else time.time()
        cooldown = self.cooldown_s if cooldown_s is None else cooldown_s
        if self.db.query("SELECT 1 FROM alerts WHERE key=? AND ts > ? LIMIT 1",
                         (key, now - cooldown)):
            return False
        delivery = "dashboard"
        if phone and self.telegram.enabled:
            while self._phone_times and now - self._phone_times[0] > 3600:
                self._phone_times.popleft()
            if urgent or len(self._phone_times) < self.MAX_PHONE_PER_HOUR:
                if self.telegram.enqueue(message):
                    self._phone_times.append(now)
                    delivery = "telegram"
            else:
                delivery = "dashboard (hourly phone limit)"
        self.db.insert("alerts", {"ts": now, "key": key, "category": category,
                                  "message": message, "delivery": delivery})
        return True

    def recent(self, limit: int = 60) -> list[dict]:
        return self.db.query("SELECT ts, category, message, delivery FROM alerts "
                             "ORDER BY id DESC LIMIT ?", (limit,))
