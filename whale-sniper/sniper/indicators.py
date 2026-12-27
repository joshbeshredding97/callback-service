"""Plain-Python indicators over 1-minute candles."""
import math
from dataclasses import dataclass


@dataclass
class Candle:
    ts: int  # start of the minute
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def typical(self) -> float:
        return (self.open + self.high + self.low + self.close) / 4


def ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    out = sum(values[:period]) / period
    for v in values[period:]:
        out += k * (v - out)
    return out


def rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder's RSI."""
    if len(closes) <= period:
        return None
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = sum(max(c, 0) for c in changes[:period]) / period
    loss = sum(max(-c, 0) for c in changes[:period]) / period
    for c in changes[period:]:
        gain = (gain * (period - 1) + max(c, 0)) / period
        loss = (loss * (period - 1) + max(-c, 0)) / period
    if loss == 0:
        return 100.0 if gain else 50.0
    return 100 - 100 / (1 + gain / loss)


def volatility(closes: list[float], window: int = 60) -> float | None:
    """Standard deviation of 1-minute log returns."""
    closes = closes[-(window + 1):]
    if len(closes) < 16:
        return None
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))


def analyse(candles: list[Candle], price: float) -> dict | None:
    closes = [c.close for c in candles[:-1]] + [price] if candles else []
    if len(closes) < 30:
        return None
    sigma = volatility(closes)
    e9, e21, r = ema(closes, 9), ema(closes, 21), rsi(closes)
    if not sigma or e9 is None or e21 is None or r is None:
        return None
    done = candles[:-1]  # the last candle is still forming
    avg_vol = sum(c.volume for c in done[-30:-5]) / len(done[-30:-5])
    recent_vol = sum(c.volume for c in done[-5:]) / len(done[-5:])
    bucket = candles[-1].ts - candles[-1].ts % 900
    first = next((c for c in candles if c.ts >= bucket), candles[-1])
    return {
        "price": price,
        "sigma_1m": sigma,
        "ema9": e9,
        "ema21": e21,
        "rsi": r,
        "momentum_5m": math.log(price / closes[-6]),
        "volume_ratio": recent_vol / avg_vol if avg_vol else 1.0,
        "candle_15m": "UP" if price >= first.open else "DOWN",
    }
