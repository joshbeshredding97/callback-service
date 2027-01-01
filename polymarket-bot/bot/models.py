"""Plain data types shared by all modules."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

TAKER_FEE_RATE = 0.05  # BTC 5m markets; the live market's fee schedule overrides this.
OPEN_STATUSES = ("PENDING", "LIVE", "DELAYED", "UNKNOWN")
WINDOW = 300


@dataclass(frozen=True)
class Market:
    slug: str
    condition_id: str
    up_id: str
    down_id: str
    start_ts: float  # start of the 5-minute price window
    end_ts: float
    tick: float = 0.01
    min_size: float = 5.0
    fee_rate: float = TAKER_FEE_RATE
    accepting: bool = True
    title: str = ""
    price_to_beat: float | None = None  # published by the exchange (Polymarket US)

    def token(self, outcome: str) -> str:
        return self.up_id if outcome == "UP" else self.down_id

    def outcome_of(self, token: str) -> str:
        return "UP" if token == self.up_id else "DOWN"

    def tradable(self, now: float) -> bool:
        return self.accepting and self.start_ts <= now < self.end_ts


class Book:
    """Order book for one outcome token."""

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.updated = 0.0

    def snapshot(self, bids, asks, now: float) -> None:
        self.bids = {float(p): float(s) for p, s in bids if float(s) > 0}
        self.asks = {float(p): float(s) for p, s in asks if float(s) > 0}
        self.updated = now

    def change(self, side: str, price: float, size: float, now: float) -> None:
        levels = self.bids if side == "BUY" else self.asks
        if size <= 0:
            levels.pop(price, None)
        else:
            levels[price] = size
        self.updated = now

    @property
    def best_bid(self) -> float | None:
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return min(self.asks) if self.asks else None

    @property
    def spread(self) -> float | None:
        if not self.bids or not self.asks:
            return None
        return round(self.best_ask - self.best_bid, 6)

    def depth(self, levels: int = 5) -> tuple[float, float]:
        bids = sum(self.bids[p] for p in sorted(self.bids, reverse=True)[:levels])
        asks = sum(self.asks[p] for p in sorted(self.asks)[:levels])
        return bids, asks

    def imbalance(self, levels: int = 5) -> float:
        bids, asks = self.depth(levels)
        return (bids - asks) / (bids + asks) if bids + asks else 0.0


@dataclass
class Signal:
    direction: str | None  # "UP", "DOWN" or None
    confidence_up: float = 50.0  # 0-100 agreement score, NOT a probability
    confidence_down: float = 50.0
    fair_up: float | None = None  # model estimate of P(Up)
    components: dict[str, float] = field(default_factory=dict)
    groups: dict[str, float] = field(default_factory=dict)
    agreeing: int = 0
    reasons: list[str] = field(default_factory=list)

    def fair(self, outcome: str) -> float | None:
        if self.fair_up is None:
            return None
        return self.fair_up if outcome == "UP" else 1 - self.fair_up


@dataclass
class OrderRequest:
    market: Market
    outcome: str
    side: str  # BUY or SELL
    price: float
    size: float
    intent: str  # entry or exit
    post_only: bool = True
    order_type: str = "GTC"
    expiration: int | None = None


def floor_size(shares: float) -> float:
    """Polymarket order sizes have 2 decimals; never round up."""
    return math.floor(shares * 100 + 1e-6) / 100


def round_price(price: float, tick: float, down: bool = True) -> float:
    steps = price / tick
    steps = math.floor(steps + 1e-6) if down else math.ceil(steps - 1e-6)
    return round(min(max(steps * tick, tick), 1 - tick), 6)


def taker_fee(shares: float, price: float, rate: float = TAKER_FEE_RATE) -> float:
    return round(shares * rate * price * (1 - price), 5)
