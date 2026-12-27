"""Hard limits. Every order passes through check(); there is no override."""
import time
from datetime import datetime
from zoneinfo import ZoneInfo


class RiskManager:
    def __init__(self, settings, db):
        self.s, self.db = settings, db

    @property
    def stopped(self) -> bool:
        return bool(self.db.get_state("emergency_stop", False))

    def set_stop(self, on: bool) -> None:
        self.db.set_state("emergency_stop", on)

    def resume(self, mode: str) -> None:
        """Clear the consecutive-loss pause. Does not reset the daily loss limit."""
        self.db.set_state(f"resumed_at_{mode}", time.time())

    def day_start(self, now: float | None = None) -> float:
        d = datetime.fromtimestamp(now or time.time(), ZoneInfo(self.s.trading_day_tz))
        return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def daily_pnl(self, mode: str, now: float | None = None) -> float:
        row = self.db.execute("SELECT SUM(pnl) FROM trades WHERE mode=? AND status IN ('settled','closed') AND settled_at>=?",
                              (mode, self.day_start(now))).fetchone()
        return row[0] or 0.0

    def open_exposure(self, mode: str) -> float:
        """Most that unsettled entries can still lose."""
        row = self.db.execute(
            "SELECT SUM(CASE WHEN status='open' THEN (contracts-COALESCE((SELECT SUM(e.contracts) FROM exits e "
            "WHERE e.trade_id=trades.id AND e.status='filled'),0))*entry_price+fees "
            "ELSE requested*limit_price*1.02+0.01 END) FROM trades "
            "WHERE mode=? AND status IN ('open','pending','unknown')", (mode,)).fetchone()
        return row[0] or 0.0

    def consecutive_losses(self, mode: str) -> int:
        since = self.db.get_state(f"resumed_at_{mode}", 0)
        n = 0
        for r in self.db.execute("SELECT pnl FROM trades WHERE mode=? AND status IN ('settled','closed') AND settled_at>? "
                                 "ORDER BY settled_at DESC, id DESC", (mode, since)):
            if r["pnl"] >= 0:
                break
            n += 1
        return n

    def check(self, mode: str, cost: float) -> list[str]:
        """Reasons this order may not be sent; empty list means allowed."""
        out = []
        if self.stopped:
            out.append("emergency stop is on")
        if cost > self.s.stake_usd + 1e-9:
            out.append("order exceeds fixed stake")
        if mode != "live" and not self.s.paper_risk_limits:
            return out  # data-collection run; real money is always limited
        if self.consecutive_losses(mode) >= self.s.max_consecutive_losses:
            out.append(f"paused after {self.s.max_consecutive_losses} consecutive losses")
        at_risk = -self.daily_pnl(mode) + self.open_exposure(mode) + cost
        if at_risk > self.s.daily_max_loss_usd + 1e-9:
            out.append(f"daily loss limit ${self.s.daily_max_loss_usd:.2f} would be exceeded")
        return out
