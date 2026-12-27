"""Dashboard notification centre with duplicate suppression that survives restarts.

Every notification names its source so live data, simulated (paper) results and test
messages can never be mistaken for one another.
"""
from __future__ import annotations

import time

from .db import Database

SOURCES = ("kalshi", "polymarket", "paper", "test")
SOUNDS = (None, "buy", "sell", "warning", "whale")


class Notifications:
    def __init__(self, db: Database, cooldown_s: int = 300):
        self.db = db
        self.cooldown_s = cooldown_s

    def publish(self, key: str, category: str, message: str, *, source: str = "kalshi",
                sound: str | None = None, popup: bool = True, cooldown_s: int | None = None,
                now: float | None = None) -> bool:
        """Stores a notification unless the same key fired within the cooldown."""
        if source not in SOURCES or sound not in SOUNDS:
            raise ValueError(f"unknown source or sound: {source!r}, {sound!r}")
        now = now if now is not None else time.time()
        cooldown = self.cooldown_s if cooldown_s is None else cooldown_s
        if self.db.query("SELECT 1 FROM notifications WHERE key=? AND ts > ? LIMIT 1",
                         (key, now - cooldown)):
            return False
        self.db.insert("notifications", {
            "ts": now, "key": key, "category": category, "source": source,
            "sound": sound if popup else None, "popup": int(popup), "message": message,
            "read": 0})
        return True

    def recent(self, limit: int = 60) -> list[dict]:
        return self.db.query(
            "SELECT id, ts, category, source, sound, popup, message, read FROM notifications "
            "ORDER BY id DESC LIMIT ?", (limit,))

    def unread(self) -> int:
        return self.db.query("SELECT COUNT(*) n FROM notifications WHERE read=0 AND popup=1")[0]["n"]

    def mark_all_read(self) -> None:
        self.db.execute("UPDATE notifications SET read=1 WHERE read=0")
