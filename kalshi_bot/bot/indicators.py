"""Technical indicators over completed candles. Each returns None when history is too short."""
from __future__ import annotations


def ema_series(values: list[float], period: int) -> list[float]:
    """EMA seeded with the SMA of the first `period` values; output aligns with values[period-1:]."""
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    out = [sum(values[:period]) / period]
    for value in values[period:]:
        out.append(value * k + out[-1] * (1 - k))
    return out


def ema(values, period):
    series = ema_series(values, period)
    return series[-1] if series else None


def rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder's RSI."""
    if len(closes) < period + 1:
        return None
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = sum(max(c, 0) for c in changes[:period]) / period
    loss = sum(max(-c, 0) for c in changes[:period]) / period
    for change in changes[period:]:
        gain = (gain * (period - 1) + max(change, 0)) / period
        loss = (loss * (period - 1) + max(-change, 0)) / period
    if loss == 0:
        return 50.0 if gain == 0 else 100.0
    return 100 - 100 / (1 + gain / loss)


def macd(closes: list[float], fast=12, slow=26, signal=9) -> dict | None:
    if len(closes) < slow + signal:
        return None
    slow_series = ema_series(closes, slow)
    fast_series = ema_series(closes, fast)[slow - fast:]
    line = [f - s for f, s in zip(fast_series, slow_series)]
    sig = ema_series(line, signal)
    histogram = [a - b for a, b in zip(line[signal - 1:], sig)]
    previous = histogram[-2] if len(histogram) > 1 else histogram[-1]
    return {"macd": line[-1], "signal": sig[-1], "histogram": histogram[-1],
            "previous_histogram": previous}


def atr(candles, period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    ranges = [max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
              for p, c in zip(candles, candles[1:])]
    value = sum(ranges[:period]) / period
    for tr in ranges[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def vwap(candles) -> float | None:
    volume = sum(c.volume for c in candles)
    if volume <= 0:
        return None
    return sum((c.high + c.low + c.close) / 3 * c.volume for c in candles) / volume


def swings(candles, wing: int = 2) -> tuple[list[float], list[float]]:
    """Confirmed swing highs and lows (a bar extreme versus `wing` bars on each side)."""
    highs, lows = [], []
    for i in range(wing, len(candles) - wing):
        window = candles[i - wing:i + wing + 1]
        bar = candles[i]
        if bar.high == max(c.high for c in window) and bar.high > window[0].high:
            highs.append(bar.high)
        if bar.low == min(c.low for c in window) and bar.low < window[0].low:
            lows.append(bar.low)
    return highs, lows


def market_structure(candles) -> int | None:
    """+1 higher highs and higher lows, -1 lower highs and lower lows, 0 mixed."""
    highs, lows = swings(candles[-60:])
    if len(highs) < 2 or len(lows) < 2:
        return None
    if highs[-1] > highs[-2] and lows[-1] > lows[-2]:
        return 1
    if highs[-1] < highs[-2] and lows[-1] < lows[-2]:
        return -1
    return 0
