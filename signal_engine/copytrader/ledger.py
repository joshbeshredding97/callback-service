"""Durable state. The order log is the only source of truth: positions, cash and P&L are
computed from it, so a failed or partially filled order can never leave them out of step."""
import json
import sqlite3
import threading
import time

DUST = 0.01  # shares below this are a closed position
OPEN_STATES = ("pending", "settling", "unknown")


class Ledger:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS seen(
                key TEXT PRIMARY KEY, leader TEXT, token TEXT, side TEXT,
                size REAL, price REAL, ts REAL);
            CREATE TABLE IF NOT EXISTS orders(
                id INTEGER PRIMARY KEY, mode TEXT, key TEXT, leader TEXT, token TEXT,
                condition TEXT, side TEXT, title TEXT, outcome TEXT, req_usd REAL,
                req_shares REAL, limit_price REAL, status TEXT, result TEXT,
                shares REAL DEFAULT 0, usd REAL DEFAULT 0, fee REAL DEFAULT 0,
                order_id TEXT, meta TEXT, note TEXT, created REAL, UNIQUE(mode, key));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, level TEXT, text TEXT);
        """)

    def _run(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).fetchall()

    # ---- settings ----
    def get(self, key, default=None):
        rows = self._run("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0][0]) if rows else default

    def set(self, key, value):
        self._run("REPLACE INTO kv VALUES(?,?)", (key, json.dumps(value)))

    def log(self, text, level="info"):
        self._run("INSERT INTO events(ts,level,text) VALUES(?,?,?)", (time.time(), level, text))

    def events(self, limit=50):
        return [dict(r) for r in self._run("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    # ---- leader trades already processed ----
    def see(self, key, t):
        """True only the first time a leader fill is seen."""
        with self.lock, self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?,?,?,?,?)", (
                key, t["proxy_wallet"], t["token_id"], t["side"], t["size"], t["price"],
                t["timestamp"]))
            return cur.rowcount == 1

    def leader_bought_usd(self, leader, token, since):
        return self._run("SELECT COALESCE(SUM(size*price),0) FROM seen WHERE leader=? AND token=? "
                         "AND side='BUY' AND ts>=?", (leader, token, since))[0][0]

    def prune_seen(self, before):
        self._run("DELETE FROM seen WHERE ts<?", (before,))

    # ---- orders ----
    def new_order(self, **o):
        """Record intent BEFORE anything is sent. Returns the id, or None if this key exists."""
        o.setdefault("created", time.time())
        o.setdefault("status", "pending")
        o["meta"] = json.dumps(o.get("meta") or {})
        cols = ",".join(o)
        with self.lock, self.db:
            cur = self.db.execute(
                f"INSERT OR IGNORE INTO orders({cols}) VALUES({','.join('?' * len(o))})",
                tuple(o.values()))
            return cur.lastrowid if cur.rowcount == 1 else None

    def update_order(self, order_id_, **fields):
        sets = ",".join(f"{k}=?" for k in fields)
        self._run(f"UPDATE orders SET {sets} WHERE id=?", (*fields.values(), order_id_))

    def orders(self, mode, limit=None, open_only=False):
        sql, args = "SELECT * FROM orders WHERE mode=?", [mode]
        if open_only:
            sql += f" AND status IN ({','.join('?' * len(OPEN_STATES))})"
            args += OPEN_STATES
        sql += " ORDER BY id DESC" if limit else " ORDER BY id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        out = [dict(r) for r in self._run(sql, args)]
        for o in out:
            o["meta"] = json.loads(o["meta"] or "{}")
        return out

    def claimed_order_ids(self):
        return {r[0] for r in self._run("SELECT order_id FROM orders WHERE order_id IS NOT NULL")}

    # ---- derived state ----
    def book(self, mode):
        """(positions by token, realized P&L). Average-cost accounting over every fill."""
        positions, realized = {}, 0.0
        for o in self.orders(mode):
            if o["shares"] <= 0:
                continue
            p = positions.get(o["token"])
            if o["side"] == "BUY":
                if p is None:
                    p = positions[o["token"]] = {
                        "token": o["token"], "condition": o["condition"], "title": o["title"],
                        "outcome": o["outcome"], "leader": o["leader"], "shares": 0.0,
                        "cost": 0.0, "opened": o["created"], "meta": o["meta"]}
                p["shares"] += o["shares"]
                p["cost"] += o["usd"] + o["fee"]
            elif p:
                sold = min(o["shares"], p["shares"])
                basis = p["cost"] * sold / p["shares"]
                realized += o["usd"] - o["fee"] - basis
                p["shares"] -= sold
                p["cost"] -= basis
                if p["shares"] < DUST:
                    realized -= p["cost"]
                    del positions[o["token"]]
        return positions, realized
