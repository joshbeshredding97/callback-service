"""Execution simulator on real prints: fees, spread, slippage, partial fills.

All prices inside are for the side being traded (Up or Down).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from bot.models import floor_size, round_price, taker_fee

TICK = 0.01
MIN_SHARES = 5.0
STAKE = 5.0
FEE_RATE = 0.05


@dataclass(frozen=True)
class Costs:
    decision_delay: int = 3  # s before any print can fill us
    slippage: float = 0.005  # extra per share on every taker fill


@dataclass(frozen=True)
class Exit:
    take_profit: float | None = None  # resting sell at entry + this
    stop: float | None = None  # trigger when the bid falls this far below entry
    stop_style: str = "cross"  # "cross" (marketable limit) or "passive" (post-only chase)
    model_margin: float | None = None  # sell when the bid exceeds the model's value by this
    time_exit: int | None = None  # sell with a marketable limit this many seconds before expiry


HOLD = Exit()


@dataclass
class Trade:
    market: int
    elapsed: int
    side: str
    shares: float
    entry: float
    pnl: float
    fees: float
    exit: str  # "resolution", "take_profit", "stop", "model", "time"
    partial: bool


class Tape:
    """One market's prints viewed from one side."""

    def __init__(self, prints, side: str) -> None:
        self.ts = prints.ts
        self.size = prints.size
        if side == "UP":
            self.price, self.buy = prints.up_price, prints.up_buy
        else:
            self.price, self.buy = 1 - prints.up_price, ~prints.up_buy

    def window(self, start: float, end: float) -> range:
        return range(int(np.searchsorted(self.ts, start, side="left")), int(np.searchsorted(self.ts, end, side="right")))


def enter(tape: Tape, decided: int, ask: float, limit: float, style: str, costs: Costs, last_entry: int,
          ttl: int = 30) -> tuple[float, float, float, int, float] | None:
    """Returns (shares, average price, fees, time of last fill, requested shares) or None."""
    size = floor_size(STAKE / limit)
    if size < MIN_SHARES:
        return None
    first = decided + costs.decision_delay
    until = min(first + (10 if style == "taker" else ttl), last_entry)
    filled = cost = fees = 0.0
    when = 0
    for i in tape.window(first, until):
        price = tape.price[i]
        if style == "taker":
            if not tape.buy[i] or price > limit + 1e-9:
                continue
            paid = min(price + costs.slippage, 0.999)
        else:  # post-only: someone must sell strictly through our bid
            if tape.buy[i] or price >= limit - 1e-9:
                continue
            paid = limit
        take = floor_size(min(tape.size[i], size - filled))
        if take <= 0:
            continue
        filled += take
        cost += take * paid
        if style == "taker":
            fees += taker_fee(take, paid, FEE_RATE)
        when = int(tape.ts[i])
        if filled >= size - 0.005:
            break
    if filled <= 0:
        return None
    return filled, cost / filled, fees, when, size


def manage(tape: Tape, shares: float, entry: float, since: int, end: int, won: bool, rule: Exit,
           costs: Costs, value_at=None) -> tuple[float, float, str]:
    """Returns (proceeds, exit fees, how). Unsold shares settle at 1 or 0."""
    proceeds = fees = 0.0
    how = "resolution"
    remaining = shares
    if rule != HOLD and shares >= MIN_SHARES:
        target = None if rule.take_profit is None else round_price(entry + rule.take_profit, TICK, down=False)
        active: tuple[float, str] | None = None  # resting exit order: (limit, reason)
        pending: tuple[float, int, str] | None = None  # replacement: (limit, sent at, reason)
        bid = None
        for i in tape.window(since + 1, end - 4):
            price, ts, buy = float(tape.price[i]), int(tape.ts[i]), bool(tape.buy[i])
            if not buy:
                bid = price
            sold = 0.0
            if target is not None and buy and price > target + 1e-9:
                sold = floor_size(min(tape.size[i], remaining))
                proceeds += sold * target
                how = "take_profit"
            else:
                if pending and ts >= pending[1] + costs.decision_delay:
                    active = (pending[0], pending[2])
                if active:
                    limit, reason = active
                    if (rule.stop_style == "cross" or reason == "time") and not buy and price >= limit - 1e-9:
                        got = max(price - costs.slippage, 0.001)
                        sold = floor_size(min(tape.size[i], remaining))
                        proceeds += sold * got
                        fees += taker_fee(sold, got, FEE_RATE)
                        how = reason
                    elif rule.stop_style == "passive" and reason != "time" and buy and price > limit + 1e-9:
                        sold = floor_size(min(tape.size[i], remaining))
                        proceeds += sold * limit
                        how = reason
            remaining = round(remaining - sold, 2)
            if remaining <= 0:
                break
            if bid is None:
                continue
            reason = None
            if rule.stop is not None and bid <= entry - rule.stop:
                reason = "stop"
            elif rule.time_exit is not None and ts >= end - rule.time_exit:
                reason = "time"
            elif rule.model_margin is not None and value_at is not None:
                value = value_at(ts)
                if value is not None and bid - value >= rule.model_margin:
                    reason = "model"
            if reason and (pending is None or ts - pending[1] >= 5):
                limit = max(bid - 2 * TICK, TICK) if rule.stop_style == "cross" or reason == "time" else min(bid + TICK, 1 - TICK)
                pending = (round(limit, 2), ts, reason)
    if remaining > 0 and won:
        proceeds += remaining
    return proceeds, fees, how
