from __future__ import annotations
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS markets(
  slug TEXT PRIMARY KEY, asset TEXT, condition_id TEXT, up_token TEXT, down_token TEXT,
  start_ts INTEGER, end_ts INTEGER, open_price REAL, close_price REAL, outcome TEXT, meta TEXT);
CREATE TABLE IF NOT EXISTS wallets(
  addr TEXT PRIMARY KEY, name TEXT, stats TEXT, score REAL, updated REAL);
CREATE TABLE IF NOT EXISTS whale_trades(
  uid TEXT PRIMARY KEY, wallet TEXT, ts REAL, condition_id TEXT, slug TEXT, asset TEXT,
  token TEXT, side TEXT, outcome_idx INTEGER, price REAL, size REAL, usd REAL);
CREATE INDEX IF NOT EXISTS ix_wt_cond ON whale_trades(condition_id, ts);
CREATE INDEX IF NOT EXISTS ix_wt_wallet ON whale_trades(wallet, ts);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, slug TEXT, asset TEXT, remaining REAL,
  features TEXT, p_raw REAL, p_up REAL, mid_up REAL, score REAL, outcome TEXT);
CREATE INDEX IF NOT EXISTS ix_sig_slug ON signals(slug);
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, mode TEXT, slug TEXT, asset TEXT,
  side TEXT, token TEXT, entry_price REAL, shares REAL, cost REAL, fee REAL, status TEXT,
  order_id TEXT, opened_ts REAL, settled_ts REAL, payout REAL, pnl REAL, meta TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, kind TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS candles(
  symbol TEXT, tf INTEGER, ts INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL,
  PRIMARY KEY(symbol, tf, ts));
CREATE TABLE IF NOT EXISTS price_hist(token TEXT, ts INTEGER, p REAL, PRIMARY KEY(token, ts));
"""


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def execute(self, sql: str, args: Iterable = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return cur

    def executemany(self, sql: str, rows: Iterable[Iterable]) -> None:
        with self.lock:
            self.conn.executemany(sql, rows)
            self.conn.commit()

    def query(self, sql: str, args: Iterable = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def one(self, sql: str, args: Iterable = ()) -> dict | None:
        r = self.query(sql, args)
        return r[0] if r else None

    # ---- kv ----
    def kv_get(self, k: str, default: Any = None) -> Any:
        r = self.one("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(r["v"]) if r else default

    def kv_set(self, k: str, v: Any) -> None:
        self.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    # ---- events ----
    def event(self, level: str, kind: str, msg: str) -> None:
        self.execute("INSERT INTO events(ts,level,kind,msg) VALUES(?,?,?,?)", (time.time(), level, kind, msg))
