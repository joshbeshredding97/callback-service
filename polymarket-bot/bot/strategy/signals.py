"""Multi-signal engine.

Two separate outputs:
* confidence (0-100): how strongly the signals agree. It is a score, not a
  probability, and it has not been calibrated.
* fair_up: a simple volatility model of the chance the market resolves Up
  (60-second average at the end >= 60-second average at the start). It is an
  estimate built from exchange prices, not from the Chainlink settlement feed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..models import Signal
from .indicators import ema, normal_cdf, rsi, sigma_per_second, vwap

GROUP_WEIGHTS = {"momentum": 0.40, "volume": 0.25, "book": 0.15, "whale": 0.20}
AGREE = 0.15
OPPOSE = 0.40
BASIS_SD_USD = 5.0  # uncertainty between exchange prices and the settlement oracle


@dataclass
class Features:
    now: float
    price: float
    candles: list  # 1-minute [ts, o, h, l, c, v], last one in progress
    time_left: float
    strike: float | None = None
    price_1m: float | None = None
    price_3m: float | None = None
    price_5m: float | None = None
    price_10s: float | None = None
    buy_volume: float = 0.0  # last 60s
    sell_volume: float = 0.0
    candle_volume_60s: float | None = None  # same venue as the candles, for spike detection
    btc_imbalance: float | None = None
    poly_imbalance: float | None = None  # Up book imbalance minus Down book imbalance, /2
    whale_score: float | None = None
    final_known: float = 0.0  # sum of per-second prices already inside the closing window
    final_seconds: int = 0
    extra: dict = field(default_factory=dict)


def clamp(x: float) -> float:
    return max(-1.0, min(1.0, x))


def fair_probability(price: float, strike: float, time_left: float, sigma: float,
                     final_known: float = 0.0, final_seconds: int = 0) -> float:
    if time_left >= 60:
        expected = price
        variance_time = time_left - 40  # averaging the last 60s removes 2/3 of its variance
    else:
        remaining = 60 - final_seconds
        expected = (final_known + price * remaining) / 60
        variance_time = max(time_left, 0) ** 3 / 10800
    sd = math.hypot(sigma * price * math.sqrt(max(variance_time, 0)), BASIS_SD_USD)
    return max(0.02, min(0.98, normal_cdf((expected - strike) / sd)))


def evaluate(f: Features, min_confidence: float = 60, min_groups: int = 3) -> Signal:
    closes = [c[4] for c in f.candles]
    if len(closes) < 22 or not f.price:
        return Signal(None, reasons=["not enough price history yet"])
    sigma = sigma_per_second(closes[-31:])
    comp: dict[str, float] = {}
    groups: dict[str, list[str]] = {"momentum": [], "volume": [], "book": [], "whale": []}

    def add(group: str, name: str, value: float | None) -> None:
        if value is not None:
            comp[name] = round(clamp(value), 4)
            groups[group].append(name)

    def momentum(past: float | None, seconds: float) -> float | None:
        if not past:
            return None
        return math.tanh(math.log(f.price / past) / (sigma * math.sqrt(seconds)))

    add("momentum", "momentum_1m", momentum(f.price_1m, 60))
    add("momentum", "momentum_3m", momentum(f.price_3m, 180))
    add("momentum", "trend_5m", momentum(f.price_5m, 300))
    fast, slow = ema(closes, 9), ema(closes, 21)
    if fast and slow:
        add("momentum", "ema_9_21", math.tanh((fast - slow) / (f.price * sigma * math.sqrt(60))))
    strength = rsi(closes)
    if strength is not None:
        value = (strength - 50) / 20
        if strength > 80 or strength < 20:  # stretched: treat as weak evidence
            value *= 0.3
        add("momentum", "rsi", value)
    if f.price_1m and f.price_3m:  # acceleration: last minute vs the pace of the two before
        now_rate = math.log(f.price / f.price_1m)
        before = math.log(f.price_1m / f.price_3m) / 2
        add("momentum", "acceleration", math.tanh((now_rate - before) / (sigma * math.sqrt(60))) * 0.5)
    if f.price_10s:
        z = math.log(f.price / f.price_10s) / (sigma * math.sqrt(10))
        if abs(z) >= 3:
            add("momentum", "sudden_move", math.copysign(1.0, z))

    average = vwap(f.candles[-30:])
    if average:
        add("volume", "vwap", math.tanh((f.price - average) / (f.price * sigma * math.sqrt(300))))
    total = f.buy_volume + f.sell_volume
    if total > 0:
        pressure = (f.buy_volume - f.sell_volume) / total
        add("volume", "buy_sell_pressure", pressure * 2)
        usual = [c[5] for c in f.candles[-21:-1]]
        typical = sum(usual) / len(usual) if usual else 0
        if typical > 0 and f.price_1m:
            spike = (total if f.candle_volume_60s is None else f.candle_volume_60s) / typical
            if spike > 1.5:  # volume confirms the direction of the last minute
                add("volume", "volume_spike", math.copysign(min((spike - 1) / 2, 1), f.price - f.price_1m))
    elif len(f.candles) >= 2:  # candle-only fallback used by the backtest
        usual = [c[5] for c in f.candles[-21:-1]]
        typical = sum(usual) / len(usual)
        last = f.candles[-2]
        if typical > 0:
            add("volume", "volume_confirmation", math.copysign(min(last[5] / typical / 2, 1), last[4] - last[1]))

    add("book", "btc_book_imbalance", None if f.btc_imbalance is None else f.btc_imbalance * 2)
    add("book", "polymarket_imbalance", None if f.poly_imbalance is None else f.poly_imbalance * 2)
    add("whale", "whales", None if f.whale_score is None else f.whale_score * 2)

    scores = {g: sum(comp[n] for n in names) / len(names) for g, names in groups.items() if names}
    weight = sum(GROUP_WEIGHTS[g] for g in scores)
    composite = sum(scores[g] * GROUP_WEIGHTS[g] for g in scores) / weight if weight else 0.0
    signal = Signal(None, confidence_up=round(50 + 50 * composite, 1),
                    confidence_down=round(50 - 50 * composite, 1), components=comp,
                    groups={g: round(v, 4) for g, v in scores.items()})
    if f.strike:
        signal.fair_up = round(fair_probability(f.price, f.strike, f.time_left, sigma,
                                                f.final_known, f.final_seconds), 4)

    direction = "UP" if composite > 0 else "DOWN"
    sign = 1 if composite > 0 else -1
    signal.agreeing = sum(1 for v in scores.values() if v * sign >= AGREE)
    confidence = signal.confidence_up if direction == "UP" else signal.confidence_down
    if confidence < min_confidence:
        signal.reasons.append(f"score {confidence:.0f} below {min_confidence:.0f}")
    if signal.agreeing < min_groups:
        signal.reasons.append(f"only {signal.agreeing} of {min_groups} signal groups agree")
    if any(v * sign <= -OPPOSE for v in scores.values()):
        signal.reasons.append("a signal group strongly disagrees")
    if not signal.reasons:
        signal.direction = direction
    return signal
