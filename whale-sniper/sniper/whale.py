"""Large-order tracking from Kalshi's public trade tape.

The tape is anonymous: it shows size, price and which side took liquidity, never
who traded. So there are no per-trader statistics here. What can be measured is
whether the net large-trade direction in a market matched how it settled.
"""
import time
from collections import deque

from .kalshi import num, parse_ts


class WhaleTracker:
    def __init__(self, db, min_usd: float):
        self.db, self.min_usd = db, min_usd
        self.ticker = None
        self.trades: deque[dict] = deque()
        self.seen: set[str] = set()
        self.first_ts = 0.0

    def reset(self, ticker: str) -> None:
        self.ticker = ticker
        self.trades.clear()
        self.seen.clear()
        self.first_ts = time.time()

    def add(self, raw: dict) -> dict | None:
        """Ingest one trade (REST or WebSocket shape). Returns it if it is large."""
        tid = raw.get("trade_id")
        side = raw.get("taker_outcome_side") or raw.get("taker_side")
        if not tid or tid in self.seen or raw.get("ticker") != self.ticker or side not in ("yes", "no"):
            return None
        self.seen.add(tid)
        contracts = num(raw.get("count_fp"))
        price = num(raw.get(f"{side}_price_dollars"))
        ts = parse_ts(raw.get("ts_ms") or raw.get("created_time") or raw.get("ts")) or time.time()
        t = {"trade_id": tid, "ticker": self.ticker, "ts": ts, "side": side, "contracts": contracts,
             "price": price, "notional": contracts * price, "is_block": int(bool(raw.get("is_block_trade")))}
        self.first_ts = min(self.first_ts, ts)
        self.trades.append(t)
        if t["notional"] >= self.min_usd:
            self.db.execute("INSERT OR IGNORE INTO whale_trades VALUES(:trade_id,:ticker,:ts,:side,"
                            ":contracts,:price,:notional,:is_block)", t)
            return t
        return None

    def summary(self, now: float | None = None) -> dict:
        now = now or time.time()
        large = [t for t in self.trades if t["notional"] >= self.min_usd and now - t["ts"] <= 300]
        yes = sum(t["notional"] for t in large if t["side"] == "yes")
        no = sum(t["notional"] for t in large if t["side"] == "no")
        recent = [t["side"] for t in large if now - t["ts"] <= 120]
        streak = None
        for side in ("yes", "no"):
            if recent.count(side) >= 3 and recent.count(side) >= 0.75 * len(recent):
                streak = "UP" if side == "yes" else "DOWN"
        last_min = sum(t["contracts"] for t in self.trades if now - t["ts"] <= 60)
        earlier = sum(t["contracts"] for t in self.trades if now - t["ts"] > 60)
        earlier_minutes = (now - 60 - self.first_ts) / 60
        baseline = earlier / earlier_minutes if earlier_minutes >= 2 else 0
        ratio = last_min / baseline if baseline else 0
        return {
            "large_yes_usd": yes, "large_no_usd": no, "count": len(large),
            # shrunk toward zero so one lone trade is not read as strong flow
            "flow": (yes - no) / (yes + no + 2 * self.min_usd),
            "repeated_buying": streak,
            "volume_ratio": ratio, "volume_spike": ratio >= 3,
        }

    def close_market(self, ticker: str, close_ts: float) -> None:
        row = self.db.execute("SELECT SUM(CASE side WHEN 'yes' THEN notional ELSE -notional END) "
                              "FROM whale_trades WHERE ticker=?", (ticker,)).fetchone()
        net = row[0] or 0.0
        if net:
            self.db.execute("INSERT OR IGNORE INTO market_outcomes VALUES(?,?,?,?,NULL)",
                            (ticker, close_ts, "yes" if net > 0 else "no", net))

    def follow_through(self) -> dict:
        row = self.db.execute("SELECT COUNT(*), SUM(whale_side=result) FROM market_outcomes "
                              "WHERE result IN ('yes','no')").fetchone()
        n, hit = row[0], row[1] or 0
        return {"markets": n, "matched": hit, "rate": hit / n if n else None}
