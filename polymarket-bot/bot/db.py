"""SQLite persistence. All access happens on the asyncio thread."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, exchange_id TEXT UNIQUE, market_slug TEXT, condition_id TEXT,
  token_id TEXT, outcome TEXT, side TEXT, intent TEXT, price REAL, size REAL,
  filled REAL NOT NULL DEFAULT 0, status TEXT, order_type TEXT, post_only INTEGER,
  expiration INTEGER, note TEXT DEFAULT '', created REAL, updated REAL);
-- Database-level duplicate protection: one working order per token and intent.
CREATE UNIQUE INDEX IF NOT EXISTS one_working_order ON orders(token_id, intent)
  WHERE status IN ('PENDING','LIVE','DELAYED','UNKNOWN');
CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY, order_id INTEGER, ts REAL, market_slug TEXT, outcome TEXT,
  side TEXT, price REAL, shares REAL, fee REAL);
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY, market_slug TEXT, condition_id TEXT, token_id TEXT,
  outcome TEXT, market_end REAL, shares REAL, cost REAL, bought_shares REAL,
  bought_cost REAL, proceeds REAL, fees REAL, realized REAL, status TEXT,
  close_reason TEXT, opened REAL, closed REAL);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_position ON positions(token_id)
  WHERE status IN ('OPEN','SETTLING');
CREATE TABLE IF NOT EXISTS pnl_events(id INTEGER PRIMARY KEY, ts REAL, position_id INTEGER, amount REAL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, level TEXT, message TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS resolutions(
  market_slug TEXT PRIMARY KEY, winner TEXT, proxy_winner TEXT, ts REAL);
"""


class Database:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def execute(self, sql: str, args=()) -> sqlite3.Cursor:
        return self.conn.execute(sql, args)

    def all(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args=()) -> dict | None:
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def get(self, key: str, default=None):
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))

    def log(self, level: str, message: str, data: dict | None = None, ts: float | None = None) -> None:
        self.execute("INSERT INTO events(ts,level,message,data) VALUES(?,?,?,?)",
                     (ts or time.time(), level, message, json.dumps(data) if data else None))

    def close(self) -> None:
        self.conn.close()
