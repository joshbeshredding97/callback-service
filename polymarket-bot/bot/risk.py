"""Pre-trade risk checks. Position size is always the configured fixed size:
there is no code path that increases it after losses."""
from __future__ import annotations

from .config import Settings
from .ledger import Ledger


class RiskManager:
    def __init__(self, settings: Settings, ledger: Ledger) -> None:
        self.s = settings
        self.ledger = ledger

    def trade_budget(self) -> float:
        return min(self.s.trade_size, self.s.max_trade_size)

    def daily_loss_hit(self, unrealized: float = 0.0) -> bool:
        return self.ledger.daily_realized() + min(unrealized, 0.0) <= -self.s.max_daily_loss

    def check_entry(self, cost: float, market_slug: str, token_id: str,
                    available_cash: float, unrealized: float = 0.0) -> str | None:
        """Return the reason an entry is refused, or None if it is allowed."""
        ledger, s = self.ledger, self.s
        positions = ledger.open_positions()
        pending = [o for o in ledger.open_orders("entry")]
        if cost > self.trade_budget() + 1e-9:
            return "order cost exceeds the maximum trade size"
        if cost > available_cash + 1e-9:
            return "insufficient available balance"
        if self.daily_loss_hit(unrealized):
            return "daily loss limit reached"
        # Worst case: everything already at risk and this trade all go to zero.
        at_risk = ledger.exposure()
        realized_loss = max(-ledger.daily_realized(), 0.0)
        if realized_loss + at_risk + cost > s.max_daily_loss + 1e-9:
            return "a total loss on this trade could breach the daily loss limit"
        if ledger.daily_trades() + len(pending) >= s.max_daily_trades:
            return "daily trade limit reached"
        occupied = {p["token_id"] for p in positions} | {o["token_id"] for o in pending}
        if token_id not in occupied and len(occupied) >= s.max_open_positions:
            return "maximum open positions reached"
        equity = available_cash + at_risk
        if at_risk + cost > equity * s.max_exposure_pct / 100 + 1e-9:
            return "maximum portfolio exposure reached"
        if ledger.has_traded_market(market_slug) or ledger.position_for(token_id):
            return "already traded this market"
        return None
