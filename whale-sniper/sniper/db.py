"""SQLite storage. All timestamps are Unix seconds (UTC)."""
import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY, mode TEXT NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL,
  client_order_id TEXT NOT NULL UNIQUE, order_id TEXT,
  status TEXT NOT NULL,  -- pending|unknown|open|settled|unfilled|rejected|failed
  requested INTEGER NOT NULL, contracts REAL DEFAULT 0, limit_price REAL NOT NULL,
  signal_price REAL NOT NULL, entry_price REAL, slippage REAL, fees REAL DEFAULT 0,
  confidence REAL, edge REAL, close_ts REAL, result TEXT, pnl REAL,
  created_at REAL NOT NULL, settled_at REAL, note TEXT DEFAULT '',
  UNIQUE(mode, ticker));  -- one entry attempt per market: no duplicates, no averaging down
-- every order attempt, entry or exit, filled or not: the execution-quality record
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, ticker TEXT, trade_id INTEGER, kind TEXT, side TEXT,
  signal_price REAL, limit_price REAL, requested REAL, filled REAL, price REAL, status TEXT,
  latency_ms REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS anomalies(id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, direction TEXT, confidence REAL,
  p_up REAL, edge REAL, tradable INTEGER, reason TEXT, features TEXT);
CREATE TABLE IF NOT EXISTS whale_trades(
  trade_id TEXT PRIMARY KEY, ticker TEXT, ts REAL, side TEXT, contracts REAL,
  price REAL, notional REAL, is_block INTEGER);
CREATE TABLE IF NOT EXISTS market_outcomes(
  ticker TEXT PRIMARY KEY, close_ts REAL, whale_side TEXT, whale_net REAL, result TEXT);
CREATE TABLE IF NOT EXISTS exits(
  id INTEGER PRIMARY KEY, trade_id INTEGER NOT NULL, client_order_id TEXT NOT NULL UNIQUE, order_id TEXT,
  status TEXT NOT NULL,  -- pending|unknown|filled|unfilled|rejected|failed
  requested REAL NOT NULL, contracts REAL DEFAULT 0, limit_price REAL NOT NULL, price REAL,
  fees REAL DEFAULT 0, reason TEXT, note TEXT DEFAULT '', created_at REAL NOT NULL);
-- at most one unverified exit order per position
CREATE UNIQUE INDEX IF NOT EXISTS one_live_exit ON exits(trade_id) WHERE status IN ('pending','unknown');
CREATE TABLE IF NOT EXISTS price_checks(
  ticker TEXT PRIMARY KEY, close_ts REAL, official REAL, coinbase REAL, estimate REAL,
  error_bps REAL, wrong_winner INTEGER);
CREATE TABLE IF NOT EXISTS snapshots(
  ts REAL, ticker TEXT, seconds_left REAL, bid REAL, ask REAL, imbalance REAL, bid_size REAL,
  ask_size REAL, flow REAL, p_v1 REAL, p_v2 REAL, features TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS whale_ts ON whale_trades(ts);
CREATE INDEX IF NOT EXISTS signal_ts ON signals(ts);
"""


class DB:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(trades)")}
        # upgrade a database from an earlier version
        for name, kind in (("entry_seconds_left", "REAL"), ("attempts", "INTEGER DEFAULT 1"),
                           ("attempted_at", "REAL")):
            if name not in columns:
                self.conn.execute(f"ALTER TABLE trades ADD COLUMN {name} {kind}")

    def execute(self, sql: str, args=()):
        return self.conn.execute(sql, args)

    def rows(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args)]

    def exited(self, trade_id: int) -> tuple[float, float, float]:
        """(contracts sold, sale proceeds, exit fees) from verified exit fills."""
        r = self.conn.execute("SELECT COALESCE(SUM(contracts),0), COALESCE(SUM(contracts*price),0), "
                              "COALESCE(SUM(fees),0) FROM exits WHERE trade_id=? AND status='filled'",
                              (trade_id,)).fetchone()
        return r[0], r[1], r[2]

    def log_order(self, **o) -> None:
        o.setdefault("ts", time.time())
        self.execute(f"INSERT INTO orders({','.join(o)}) VALUES({','.join('?' * len(o))})", tuple(o.values()))

    def get_state(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, key: str, value) -> None:
        self.execute("INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))

    def insert_trade(self, **t) -> int | None:
        """Returns None when an entry for this (mode, market) already exists."""
        t.setdefault("created_at", time.time())
        cols = ",".join(t)
        marks = ",".join("?" * len(t))
        try:
            return self.execute(f"INSERT INTO trades({cols}) VALUES({marks})", tuple(t.values())).lastrowid
        except sqlite3.IntegrityError:
            return None

    def update_trade(self, trade_id: int, **t) -> None:
        sets = ",".join(f"{k}=?" for k in t)
        self.execute(f"UPDATE trades SET {sets} WHERE id=?", (*t.values(), trade_id))
