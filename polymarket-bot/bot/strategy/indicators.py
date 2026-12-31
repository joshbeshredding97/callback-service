from __future__ import annotations

import math


def ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    result = sum(values[:period]) / period
    for v in values[period:]:
        result += k * (v - result)
    return result


def rsi(values: list[float], period: int = 14) -> float | None:
    """Wilder's RSI."""
    if len(values) <= period:
        return None
    changes = [b - a for a, b in zip(values, values[1:])]
    gain = sum(max(c, 0) for c in changes[:period]) / period
    loss = sum(max(-c, 0) for c in changes[:period]) / period
    for c in changes[period:]:
        gain = (gain * (period - 1) + max(c, 0)) / period
        loss = (loss * (period - 1) + max(-c, 0)) / period
    if loss == 0:
        return 100.0 if gain > 0 else 50.0
    return 100 - 100 / (1 + gain / loss)


def vwap(candles: list) -> float | None:
    """candles: [ts, open, high, low, close, volume]"""
    volume = sum(c[5] for c in candles)
    if volume <= 0:
        return None
    return sum((c[2] + c[3] + c[4]) / 3 * c[5] for c in candles) / volume


def sigma_per_second(closes: list[float], floor: float = 2e-5) -> float:
    """Volatility of log returns per sqrt(second), from 1-minute closes."""
    returns = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(returns) < 5:
        return 1e-4
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return max(math.sqrt(var / 60), floor)


def normal_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))
