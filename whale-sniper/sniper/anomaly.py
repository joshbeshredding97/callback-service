"""Unusual market activity, from the public tape and the order book.

These are cautions, not predictions: large-trade flow did not improve forecasts
on historical data. A price or spread shock pauses new entries briefly, because
an order sent into one is the likeliest to miss or to fill badly.
"""
from collections import deque

COOLDOWN = 30.0
BLOCKING = ("price shock", "spread blowout")


class AnomalyDetector:
    def __init__(self, db, whale_min_usd: float):
        self.db, self.min_usd = db, whale_min_usd
        self.last: dict[str, float] = {}
        self.blocked_at = -1e9
        self.recent: deque = deque(maxlen=20)

    def reset(self) -> None:
        self.last.clear()
        self.blocked_at = -1e9

    def check(self, ticker: str, now: float, trades, mids, book) -> list[str]:
        found = {}
        window = [m for t, m in mids if now - t <= 10]
        if len(window) > 1 and max(window) - min(window) >= 0.10:
            found["price shock"] = f"mid moved {100 * (max(window) - min(window)):.0f}c in 10s"
        bid, ask = book.best_bid("yes"), book.best_ask("yes")
        if bid is not None and ask is not None and ask - bid >= 0.06:
            found["spread blowout"] = f"spread {100 * (ask - bid):.0f}c"
        if abs(book.imbalance()) >= 0.9:
            found["one-sided book"] = f"imbalance {book.imbalance():+.2f}"
        last10 = sum(t["contracts"] for t in trades if now - t["ts"] <= 10)
        earlier = [t for t in trades if 10 < now - t["ts"] <= 310]
        if earlier:
            span = max(min(now - 10 - min(t["ts"] for t in earlier), 300), 0)
            if span >= 60 and last10 >= 5 * sum(t["contracts"] for t in earlier) / span * 10:
                found["volume burst"] = f"{last10:,.0f} contracts in 10s"
        big = [t for t in trades if now - t["ts"] <= 20 and t["notional"] >= self.min_usd]
        if big:
            top = max(big, key=lambda t: t["notional"])
            if top["notional"] >= 10 * self.min_usd:
                found["very large trade"] = f"${top['notional']:,.0f} {'UP' if top['side'] == 'yes' else 'DOWN'}"
            for side in ("yes", "no"):
                if sum(t["side"] == side for t in big) >= 5:
                    found["whale burst"] = f"5+ large {'UP' if side == 'yes' else 'DOWN'} trades in 20s"
        if any(k in found for k in BLOCKING):
            self.blocked_at = now
        new = []
        for kind, detail in found.items():
            if now - self.last.get(kind, -1e9) >= COOLDOWN:
                self.last[kind] = now
                self.db.execute("INSERT INTO anomalies(ts,ticker,kind,detail) VALUES(?,?,?,?)",
                                (now, ticker, kind, detail))
                self.recent.appendleft({"ts": now, "kind": kind, "detail": detail})
                new.append(kind)
        return new

    def pause_reason(self, now: float, seconds: float) -> str | None:
        return "market shock moments ago" if now - self.blocked_at < seconds else None
