import json
import sqlite3
import time

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS whales(wallet TEXT PRIMARY KEY, rank INTEGER, score REAL, stats TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS aliases(wallet TEXT PRIMARY KEY, username TEXT);
CREATE TABLE IF NOT EXISTS seen_fills(wallet TEXT, tid INTEGER, time INTEGER, PRIMARY KEY(wallet, tid));
CREATE TABLE IF NOT EXISTS trade_fills(wallet TEXT, tid INTEGER, coin TEXT, oid INTEGER, time INTEGER, direction TEXT,
    px REAL, sz REAL, closed_pnl REAL, fee REAL, PRIMARY KEY(wallet, tid));
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, time INTEGER, wallet TEXT, coin TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_time ON events(time);
CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, time INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY AUTOINCREMENT, time INTEGER, coin TEXT, direction TEXT,
    price REAL, stop REAL, target REAL, confidence REAL, outcome TEXT, closed_time INTEGER);
CREATE TABLE IF NOT EXISTS kv(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value REAL);
"""


def now_ms():
    return int(time.time() * 1000)


class DB:
    def __init__(self, path=None):
        self.conn = sqlite3.connect(path or config.DB_PATH, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def q(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def x(self, sql, *args):
        return self.conn.execute(sql, args)

    # settings
    def settings(self):
        out = {k: v[0] for k, v in config.SETTINGS.items()}
        for r in self.q("SELECT name,value FROM settings"):
            if r["name"] in out:
                out[r["name"]] = int(r["value"])
        return out

    def set_settings(self, values):
        for name, value in values.items():
            if name not in config.SETTINGS:
                raise ValueError(f"unknown setting {name}")
            _, lo, hi = config.SETTINGS[name]
            if not lo <= value <= hi:
                raise ValueError(f"{name} must be between {lo} and {hi}")
        for name, value in values.items():
            self.x("INSERT OR REPLACE INTO settings VALUES(?,?)", name, int(value))

    def set_kv(self, name, value):
        self.x("INSERT OR REPLACE INTO kv VALUES(?,?)", name, json.dumps(value))

    def get_kv(self, name, default=None):
        rows = self.q("SELECT value FROM kv WHERE name=?", name)
        return json.loads(rows[0]["value"]) if rows else default

    # whales
    def save_top(self, whales):
        self.x("BEGIN")
        self.x("DELETE FROM whales")
        for w in whales:
            self.x("INSERT INTO whales VALUES(?,?,?,?,?)", w["wallet"], w["rank"], w["score"], json.dumps(w), now_ms())
        self.x("COMMIT")

    def top(self):
        names = {r["wallet"]: r["username"] for r in self.q("SELECT * FROM aliases")}
        out = []
        for r in self.q("SELECT * FROM whales ORDER BY rank"):
            w = json.loads(r["stats"])
            w["username"] = names.get(w["wallet"])
            w["ranked_at"] = r["updated"]
            out.append(w)
        return out

    def closing_trades(self, wallet=None, limit=200):
        """Closing fills merged per order."""
        where, args = ("WHERE wallet=?", [wallet]) if wallet else ("", [])
        return [dict(r) for r in self.q(
            "SELECT wallet, coin, oid, MAX(time) time, direction, SUM(px*sz)/SUM(sz) px, SUM(sz) sz, SUM(px*sz) notional, "
            f"SUM(closed_pnl) closed_pnl, SUM(fee) fee FROM trade_fills {where} "
            "GROUP BY wallet, coin, oid ORDER BY time DESC LIMIT ?", *args, limit)]

    def closed_recently(self, wallet, coin, side, since, until):
        return any(json.loads(r["data"])["action"] == f"CLOSE {side}" for r in self.q(
            "SELECT data FROM events WHERE wallet=? AND coin=? AND time BETWEEN ? AND ?", wallet, coin, since, until))

    # events / alerts
    def add_event(self, e):
        cur = self.x("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)", e["id"], e["time"], e["wallet"], e["coin"], json.dumps(e))
        return cur.rowcount == 1

    def events(self, limit=200, since=0):
        return [json.loads(r["data"]) for r in self.q(
            "SELECT data FROM events WHERE time>=? ORDER BY time DESC LIMIT ?", since, limit)]

    def add_alert(self, key, data):
        cur = self.x("INSERT OR IGNORE INTO alerts(key,time,data) VALUES(?,?,?)", key, data["time"], json.dumps(data))
        if cur.rowcount != 1:
            return None
        return {**data, "id": cur.lastrowid}

    def alerts(self, limit=100):
        return [{**json.loads(r["data"]), "id": r["id"]} for r in self.q("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", limit)]

    def prune(self):
        cutoff = now_ms() - 30 * 86_400_000
        # seen_fills outlives the alert age limit by far; the websocket only replays recent fills
        self.x("DELETE FROM seen_fills WHERE time<?", cutoff)
        self.x("DELETE FROM trade_fills WHERE time<?", now_ms() - 90 * 86_400_000)
        self.x("DELETE FROM events WHERE time<?", cutoff)
        self.x("DELETE FROM alerts WHERE time<?", cutoff)
