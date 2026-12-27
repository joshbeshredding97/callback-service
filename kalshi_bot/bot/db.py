"""SQLite storage."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles(
  ticker TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL, volume REAL,
  PRIMARY KEY(ticker, ts));
CREATE TABLE IF NOT EXISTS market_snapshots(
  ts INTEGER, ticker TEXT, price REAL, bid REAL, ask REAL, reference_price REAL,
  volume_24h_notional REAL, open_interest_notional REAL, funding_rate REAL);
CREATE TABLE IF NOT EXISTS large_trades(
  trade_id TEXT PRIMARY KEY, ts_ms INTEGER, ticker TEXT, side TEXT, price REAL,
  contracts REAL, notional REAL, block INTEGER, fills INTEGER);
CREATE TABLE IF NOT EXISTS whale_events(
  id INTEGER PRIMARY KEY, ts_ms INTEGER, ticker TEXT, asset TEXT, kind TEXT,
  side TEXT, notional REAL, message TEXT);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, ts_ms INTEGER, ticker TEXT, asset TEXT, signal TEXT,
  price REAL, entry REAL, stop REAL, tp1 REAL, tp2 REAL, confidence REAL,
  whale_score REAL, payload TEXT);
CREATE TABLE IF NOT EXISTS paper_trades(
  id INTEGER PRIMARY KEY, signal_id INTEGER, ticker TEXT, asset TEXT, direction TEXT,
  status TEXT, opened_ms INTEGER, closed_ms INTEGER, entry REAL, exit REAL,
  contracts REAL, remaining REAL, stop REAL, initial_stop REAL, tp1 REAL, tp2 REAL,
  tp1_done INTEGER, gross_pnl REAL, fees REAL, funding REAL, net_pnl REAL,
  exit_reason TEXT, fee_bps REAL, last_funding_ms INTEGER, last_seen_ms INTEGER);
CREATE TABLE IF NOT EXISTS paper_fills(
  id INTEGER PRIMARY KEY, trade_id INTEGER, ts_ms INTEGER, kind TEXT,
  contracts REAL, price REAL, fee REAL);
CREATE TABLE IF NOT EXISTS performance(
  ts INTEGER, equity REAL, realized REAL, unrealized REAL);
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY, ts REAL, key TEXT, category TEXT, source TEXT, sound TEXT,
  popup INTEGER, message TEXT, read INTEGER);
CREATE TABLE IF NOT EXISTS poly_trades(
  key TEXT PRIMARY KEY, ts INTEGER, wallet TEXT, name TEXT, side TEXT, outcome TEXT,
  title TEXT, shares REAL, price REAL, usd REAL, rank INTEGER);
CREATE TABLE IF NOT EXISTS poly_moves(
  id INTEGER PRIMARY KEY, ts INTEGER, wallet TEXT, name TEXT, kind TEXT, title TEXT,
  outcome TEXT, usd REAL, shares REAL, price REAL);
CREATE INDEX IF NOT EXISTS idx_note_key ON notifications(key, ts);
CREATE INDEX IF NOT EXISTS idx_poly_ts ON poly_trades(ts);
CREATE INDEX IF NOT EXISTS idx_whale_ts ON whale_events(ts_ms);
CREATE INDEX IF NOT EXISTS idx_large_ts ON large_trades(ts_ms);
CREATE INDEX IF NOT EXISTS idx_snap ON market_snapshots(ticker, ts);
"""


class Database:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def query(self, sql: str, params=()) -> list[dict]:
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def insert(self, table: str, row: dict, replace: bool = False) -> int:
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        cols = ",".join(row)
        marks = ",".join("?" * len(row))
        return self.conn.execute(f"{verb} INTO {table}({cols}) VALUES({marks})",
                                 tuple(row.values())).lastrowid

    def update(self, table: str, row_id: int, changes: dict) -> None:
        assignments = ",".join(f"{c}=?" for c in changes)
        self.conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?",
                          (*changes.values(), row_id))

    def save_candles(self, ticker: str, candles) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?,?)",
            [(ticker, c.ts, c.open, c.high, c.low, c.close, c.volume) for c in candles])

    def save_signal(self, row: dict, payload: dict) -> int:
        return self.insert("signals", {**row, "payload": json.dumps(payload)})

    def prune(self, now: float, keep_days: int = 30) -> None:
        cutoff = now - keep_days * 86400
        self.conn.execute("DELETE FROM market_snapshots WHERE ts < ?", (int(cutoff),))
        self.conn.execute("DELETE FROM candles WHERE ts < ?", (int(cutoff),))
