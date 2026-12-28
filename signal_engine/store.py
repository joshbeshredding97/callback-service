import json
import sqlite3
import threading
import time


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS trades(
                key TEXT PRIMARY KEY, wallet TEXT, market TEXT, token TEXT, side TEXT,
                size REAL, price REAL, ts INTEGER);
            CREATE INDEX IF NOT EXISTS trades_who ON trades(wallet, market, ts);
            CREATE TABLE IF NOT EXISTS profiles(wallet TEXT PRIMARY KEY, at REAL, data TEXT);
            CREATE TABLE IF NOT EXISTS signals(
                id INTEGER PRIMARY KEY, created REAL, wallet TEXT, market TEXT,
                status TEXT, data TEXT);
        """)

    def _run(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).fetchall()

    def add_trade(self, t):
        key = "|".join(str(t[k]) for k in
                       ("transaction_hash", "proxy_wallet", "token_id", "side", "size", "price"))
        with self.lock, self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO trades VALUES(?,?,?,?,?,?,?,?)", (
                key, t["proxy_wallet"], t["condition_id"], t["token_id"], t["side"], t["size"], t["price"],
                t["timestamp"]))
            return cur.rowcount == 1

    def position_flow(self, wallet, market, token, side, since):
        """(usd for, shares for, usd against) this direction in one market since `since`."""
        usd = shares = against = 0.0
        for tok, sd, value, size in self._run(
                "SELECT token, side, SUM(size*price), SUM(size) FROM trades "
                "WHERE wallet=? AND market=? AND ts>=? GROUP BY token, side",
                (wallet, market, since)):
            if tok == token and sd == side:
                usd, shares = value, size
            elif (tok == token) != (sd == side):
                against += value
        return usd, shares, against

    def prune(self, before):
        self._run("DELETE FROM trades WHERE ts<?", (before,))

    def get_profile(self, wallet, max_age):
        rows = self._run("SELECT data FROM profiles WHERE wallet=? AND at>?",
                         (wallet, time.time() - max_age))
        return json.loads(rows[0][0]) if rows else None

    def put_profile(self, p):
        self._run("REPLACE INTO profiles VALUES(?,?,?)", (p["wallet"], time.time(), json.dumps(p)))

    def recently_signaled(self, wallet, market, hours):
        return bool(self._run("SELECT 1 FROM signals WHERE wallet=? AND market=? AND created>?",
                              (wallet, market, time.time() - hours * 3600)))

    def signal_count(self, wallet, hours):
        return self._run("SELECT COUNT(*) FROM signals WHERE wallet=? AND created>?",
                         (wallet, time.time() - hours * 3600))[0][0]

    def add_signal(self, s):
        with self.lock, self.db:
            cur = self.db.execute(
                "INSERT INTO signals(created,wallet,market,status,data) VALUES(?,?,?,?,?)",
                (s["created"], s["wallet"], s["condition_id"], s["status"], json.dumps(s)))
            s["id"] = cur.lastrowid
        self.update_signal(s)
        return s

    def update_signal(self, s):
        self._run("UPDATE signals SET status=?, data=? WHERE id=?",
                  (s["status"], json.dumps(s), s["id"]))

    def signals(self, status=None, limit=None):
        sql, args = "SELECT data FROM signals", []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [json.loads(r[0]) for r in self._run(sql, args)]

    def profile_counts(self):
        rows = self._run("SELECT data FROM profiles")
        return len(rows), sum(1 for r in rows if json.loads(r[0]).get("qualified"))
