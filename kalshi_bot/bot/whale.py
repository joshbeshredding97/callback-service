"""Large-activity detection on anonymous public market data.

Kalshi publishes no trader identities. "Trades" below are executed prints from the
public tape; "walls", "imbalance" and "liquidity" describe RESTING orders, which have
not traded and can be cancelled at any time.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from . import indicators
from .config import Settings
from .state import MarketState, Trade

WINDOW_MS = 5 * 60 * 1000
SWEEP_GAP_MS = 50


@dataclass
class Order:
    """Fills from one aggressive order: same side, printed within milliseconds."""
    first_id: str
    ts_ms: int
    side: str | None
    contracts: float
    notional: float
    fills: int
    block: bool

    @property
    def price(self) -> float:
        return self.notional / self.contracts


def group_orders(trades: list[Trade]) -> list[Order]:
    orders: list[Order] = []
    last_ts = 0
    for t in trades:
        prev = orders[-1] if orders else None
        if (prev and t.side and prev.side == t.side and not t.block
                and t.ts_ms - last_ts <= SWEEP_GAP_MS):
            prev.contracts += t.count
            prev.notional += t.notional
            prev.fills += 1
        else:
            orders.append(Order(t.trade_id, t.ts_ms, t.side, t.count, t.notional, 1, t.block))
        last_ts = t.ts_ms
    return orders


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * pct / 100))]


@dataclass
class Event:
    kind: str
    asset: str
    ticker: str
    side: str | None
    notional: float | None
    message: str
    key: str
    ts_ms: int
    popup: bool = True  # False: listed only, no pop-up or sound


@dataclass
class _Memory:
    threshold: float | None = None
    threshold_at: float = 0.0
    imbalance_state: str = "neutral"
    imbalances: deque = field(default_factory=lambda: deque(maxlen=12))
    depths: deque = field(default_factory=deque)  # (time, total band depth)
    walls: dict = field(default_factory=dict)
    pressure_state: str = "neutral"
    spike_bar: int = 0


class WhaleEngine:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.memory: dict[str, _Memory] = {}

    def _mem(self, asset: str) -> _Memory:
        return self.memory.setdefault(asset, _Memory())

    def threshold(self, state: MarketState, now: float) -> float:
        """Notional above which an aggressive order counts as large for this market."""
        mem = self._mem(state.asset)
        if mem.threshold is None or now - mem.threshold_at >= 30:
            orders = group_orders(list(state.trades)[-20_000:])
            floor = self.settings.whale_min_notional
            if len(orders) >= 200:
                floor = max(floor, percentile([o.notional for o in orders],
                                              self.settings.whale_percentile))
            mem.threshold, mem.threshold_at = floor, now
        return mem.threshold

    def large_orders(self, state: MarketState, fresh: list[Trade], now: float) -> list[Order]:
        limit = self.threshold(state, now)
        return [o for o in group_orders(fresh) if o.notional >= limit]

    def trade_event(self, state: MarketState, order: Order, trend: int | None) -> list[Event]:
        side = {"buy": "BUY", "sell": "SELL"}.get(order.side, "BLOCK/AUCTION")
        fills = f" ({order.fills} fills)" if order.fills > 1 else ""
        text = (f"{state.asset} large {side} trade: ${order.notional:,.0f} "
                f"at {order.price:.4f}{fills}")
        events = [Event("large_trade", state.asset, state.ticker, order.side, order.notional,
                        text, f"large:{state.asset}:{order.side}", order.ts_ms)]
        direction = {"buy": 1, "sell": -1}.get(order.side)
        if direction and trend and direction != trend:
            events.append(Event(
                "contradiction", state.asset, state.ticker, order.side, order.notional,
                f"{text} - AGAINST the 5m {'up' if trend > 0 else 'down'}trend",
                f"contra:{state.asset}:{order.side}", order.ts_ms))
        return events

    def analyze(self, state: MarketState, now: float | None = None) -> tuple[dict, list[Event]]:
        now = now if now is not None else time.time()
        s, mem = self.settings, self._mem(state.asset)
        now_ms = int(now * 1000)
        events: list[Event] = []

        def event(kind, side, notional, message, key, popup=True):
            events.append(Event(kind, state.asset, state.ticker, side, notional,
                                f"{state.asset} {message}", f"{key}:{state.asset}:{side}",
                                now_ms, popup))

        limit = self.threshold(state, now)
        recent = state.trades_since(now_ms - WINDOW_MS)
        orders = group_orders(recent)
        buy = sum(t.notional for t in recent if t.side == "buy")
        sell = sum(t.notional for t in recent if t.side == "sell")
        total = buy + sell
        buy_pct = 100 * buy / total if total else None
        large = [o for o in orders if o.notional >= limit]
        large_buy = sum(o.notional for o in large if o.side == "buy")
        large_sell = sum(o.notional for o in large if o.side == "sell")

        bars = state.closed_candles(1, now)
        volume_ratio = None
        if len(bars) >= 31:
            base = sum(b.volume for b in bars[-31:-1]) / 30
            if base > 0:
                volume_ratio = bars[-1].volume / base
                if volume_ratio >= s.volume_spike_ratio and bars[-1].ts != mem.spike_bar:
                    mem.spike_bar = bars[-1].ts
                    move = (bars[-1].close / bars[-1].open - 1) * 100
                    event("volume_spike", None, None,
                          f"volume spike: {volume_ratio:.1f}x the 30-minute average, "
                          f"price {move:+.2f}% in that minute", "volume")

        imbalance = depth_change = None
        depth = state.book.band_depth(s.book_band_bps)
        walls = []
        if depth and sum(depth) > 0:
            mem.imbalances.append((depth[0] - depth[1]) / sum(depth))
            imbalance = sum(mem.imbalances) / len(mem.imbalances)
            previous = mem.imbalance_state
            if imbalance >= 0.4:
                mem.imbalance_state = "bid"
            elif imbalance <= -0.4:
                mem.imbalance_state = "ask"
            elif abs(imbalance) <= 0.15:
                mem.imbalance_state = "neutral"
            if mem.imbalance_state != previous and len(mem.imbalances) >= 6:
                label = {"bid": "shifted to resting BUY orders", "ask": "shifted to resting SELL orders",
                         "neutral": "returned to balance"}[mem.imbalance_state]
                event("imbalance", mem.imbalance_state, None,
                      f"order book {label} ({imbalance:+.0%}, not executed)", "imbalance",
                      popup=mem.imbalance_state != "neutral")

            mem.depths.append((now, sum(depth)))
            while mem.depths and now - mem.depths[0][0] > 300:
                mem.depths.popleft()
            if len(mem.depths) >= 12 and now - mem.depths[0][0] >= 60:
                average = sum(d for _, d in mem.depths) / len(mem.depths)
                depth_change = sum(depth) / average - 1
                if depth_change <= -0.4 or depth_change >= 0.8:
                    word = "pulled" if depth_change < 0 else "added"
                    event("liquidity", word, None,
                          f"liquidity {word}: resting depth {depth_change:+.0%} vs 5m average",
                          "liquidity", popup=False)
            walls = self._walls(state, mem, event)

        if buy_pct is not None and total >= 5 * s.whale_min_notional:
            previous = mem.pressure_state
            if buy_pct >= 70:
                mem.pressure_state = "buy"
            elif buy_pct <= 30:
                mem.pressure_state = "sell"
            elif 40 <= buy_pct <= 60:
                mem.pressure_state = "neutral"
            if mem.pressure_state != previous and mem.pressure_state != "neutral":
                share = buy_pct if mem.pressure_state == "buy" else 100 - buy_pct
                event("pressure", mem.pressure_state, total,
                      f"aggressive {mem.pressure_state.upper()} pressure: {share:.0f}% of "
                      f"${total:,.0f} taker volume over 5m", "pressure")

        # The same flow figures with the single largest order removed. A signal must
        # survive without it, so one transaction can never create one.
        top = max(orders, key=lambda o: o.notional, default=None)
        ex_buy = buy - (top.notional if top and top.side == "buy" else 0)
        ex_sell = sell - (top.notional if top and top.side == "sell" else 0)
        rest = [o for o in large if o is not top]
        ex_largest = {
            "buy_pct": 100 * ex_buy / (ex_buy + ex_sell) if ex_buy + ex_sell > 1e-6 else None,
            "taker_volume_5m": max(0.0, ex_buy + ex_sell),
            "large_buy_5m": sum(o.notional for o in rest if o.side == "buy"),
            "large_sell_5m": sum(o.notional for o in rest if o.side == "sell"),
            "large_count_5m": len(rest),
            "order_contracts": top.contracts if top else 0.0,
            "order_ts": top.ts_ms / 1000 if top else 0.0,
        }

        # Aggregate positioning: Kalshi shows no trader identities, only open interest.
        oi_change = None
        with_oi = [b for b in bars[-6:] if b.oi]
        if len(with_oi) >= 2:
            oi_change = with_oi[-1].oi / with_oi[0].oi - 1
            if abs(oi_change) >= 0.03 and buy_pct is not None:
                verb = "opened" if oi_change > 0 else "closed"
                event("positioning", verb, None,
                      f"open interest {oi_change:+.1%} in 5m with taker buying {buy_pct:.0f}%: "
                      f"positions being {verb} (all traders combined)", "positioning",
                      popup=False)

        score = None
        if recent:
            largest = max((o.notional for o in orders), default=0)
            score = 30 * min(1, ((large_buy + large_sell) / total / 0.5) if total else 0)
            score += 20 * min(1, largest / (3 * limit))
            if large:
                one_sided = abs(large_buy - large_sell) / max(large_buy + large_sell, 1e-9)
                score += 15 * one_sided * min(1, len(large) / 3)
            score += 15 * min(1, max(0, (volume_ratio or 1) - 1) / 2)
            score += 10 * min(1, abs(imbalance or 0) / 0.6)
            score += 10 * min(1, abs(depth_change or 0) / 0.5)
            score = round(min(100, score))

        return {
            "whale_score": score,
            "large_threshold": limit,
            "buy_pct": None if buy_pct is None else round(buy_pct, 1),
            "sell_pct": None if buy_pct is None else round(100 - buy_pct, 1),
            "taker_volume_5m": total,
            "large_buy_5m": large_buy,
            "large_sell_5m": large_sell,
            "large_count_5m": len(large),
            "volume_ratio": volume_ratio,
            "imbalance": imbalance,
            "depth_change": depth_change,
            "walls": walls,
            "ex_largest": ex_largest,
            "oi_change_5m": oi_change,
            "band_depth": None if depth is None else min(depth),
            "trend_5m": trend_of(state, now),
        }, events

    def _walls(self, state: MarketState, mem: _Memory, event) -> list[dict]:
        mid = state.book.mid
        band = self.settings.book_band_bps / 10_000
        walls = {}
        for side, levels in (("buy", state.book.bids), ("sell", state.book.asks)):
            near = [(p, p * q) for p, q in levels.items() if abs(p / mid - 1) <= band]
            if not near:
                continue
            median = percentile([n for _, n in near], 50)
            for price, notional in near:
                if notional >= max(self.settings.book_wall_min_notional, 5 * median):
                    walls[(side, price)] = notional
        for (side, price), notional in walls.items():
            if (side, price) not in mem.walls:
                event("wall", side, notional,
                      f"large resting {side.upper()} order level: ${notional:,.0f} at "
                      f"{price:.4f} (not executed, may be cancelled)", "wall", popup=False)
        mem.walls = walls
        return [{"side": s, "price": p, "notional": n}
                for (s, p), n in sorted(walls.items(), key=lambda kv: -kv[1])[:6]]


def trend_of(state: MarketState, now: float) -> int | None:
    closes = [c.close for c in state.closed_candles(5, now)]
    fast, slow = indicators.ema(closes, 9), indicators.ema(closes, 21)
    if fast is None or slow is None:
        return None
    return 1 if fast > slow else -1 if fast < slow else 0
