"""Technical indicators (pure numpy, no lookahead: every value at index i uses data <= i)."""
from __future__ import annotations
import numpy as np


def ema(x: np.ndarray, n: int) -> np.ndarray:
    x = np.asarray(x, float)
    out = np.empty_like(x)
    if len(x) == 0:
        return out
    a = 2.0 / (n + 1)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def rsi(close: np.ndarray, n: int = 14) -> float:
    c = np.asarray(close, float)
    if len(c) < n + 1:
        return 50.0
    d = np.diff(c)
    up, dn = np.clip(d, 0, None), np.clip(-d, 0, None)
    au, ad = up[:n].mean(), dn[:n].mean()
    for i in range(n, len(d)):  # Wilder smoothing
        au = (au * (n - 1) + up[i]) / n
        ad = (ad * (n - 1) + dn[i]) / n
    if ad == 0:
        return 100.0 if au > 0 else 50.0
    return float(100 - 100 / (1 + au / ad))


def macd(close: np.ndarray, fast=12, slow=26, sig=9) -> tuple[float, float, float]:
    c = np.asarray(close, float)
    if len(c) < 2:
        return 0.0, 0.0, 0.0
    line = ema(c, fast) - ema(c, slow)
    signal = ema(line, sig)
    return float(line[-1]), float(signal[-1]), float(line[-1] - signal[-1])


def vwap(high, low, close, vol) -> float:
    tp = (np.asarray(high, float) + np.asarray(low, float) + np.asarray(close, float)) / 3
    v = np.asarray(vol, float)
    s = v.sum()
    return float((tp * v).sum() / s) if s > 0 else float(tp[-1]) if len(tp) else 0.0


def bollinger(close: np.ndarray, n: int = 20, k: float = 2.0) -> tuple[float, float, float, float]:
    """returns (mid, upper, lower, %b)"""
    c = np.asarray(close, float)
    w = c[-n:] if len(c) >= 2 else c
    if len(w) < 2:
        p = float(c[-1]) if len(c) else 0.0
        return p, p, p, 0.5
    m, s = w.mean(), w.std()
    up, lo = m + k * s, m - k * s
    pb = (c[-1] - lo) / (up - lo) if up > lo else 0.5
    return float(m), float(up), float(lo), float(pb)


def realized_vol(close: np.ndarray, n: int = 30) -> float:
    """std of 1-bar log returns over the last n bars (per bar)."""
    c = np.asarray(close, float)
    if len(c) < 3:
        return 0.0
    r = np.diff(np.log(c[-(n + 1):]))
    return float(r.std(ddof=1)) if len(r) > 1 else 0.0


def tf_features(o, h, l, c, v) -> dict:
    """Directional technical features for one timeframe. Each in roughly [-1, 1] (positive = bullish)."""
    c = np.asarray(c, float)
    if len(c) < 5:
        return {"rsi": 0.0, "macd": 0.0, "ema": 0.0, "vwap": 0.0, "bb": 0.0, "score": 0.0, "vol": 0.0}
    sd = max(realized_vol(c, 30), 1e-6)
    price = c[-1]
    e9, e21 = ema(c, 9)[-1], ema(c, 21)[-1]
    _, _, hist = macd(c)
    vw = vwap(h[-30:], l[-30:], c[-30:], v[-30:])
    _, _, _, pb = bollinger(c)
    f = {
        "rsi": float(np.clip((rsi(c) - 50) / 25, -1, 1)),
        "macd": float(np.tanh(hist / price / sd)) if price else 0.0,
        "ema": float(np.tanh((e9 - e21) / price / sd / 2)) if price else 0.0,
        "vwap": float(np.tanh((price - vw) / price / sd / 2)) if price else 0.0,
        "bb": float(np.clip((pb - 0.5) * 2, -1, 1)),
        "vol": sd,
    }
    f["score"] = float(np.mean([f["rsi"], f["macd"], f["ema"], f["vwap"], f["bb"]]))
    return f


def aggregate(candles: list[list[float]], tf_min: int) -> list[list[float]]:
    """Aggregate 1-minute candles [ts,o,h,l,c,v] into tf_min-minute candles aligned to epoch.
    The last (still forming) bucket is included."""
    if tf_min == 1:
        return candles
    out: dict[int, list[float]] = {}
    step = tf_min * 60
    for ts, o, h, l, c, v in candles:
        b = int(ts // step * step)
        if b not in out:
            out[b] = [b, o, h, l, c, v]
        else:
            x = out[b]
            x[2] = max(x[2], h); x[3] = min(x[3], l); x[4] = c; x[5] += v
    return [out[k] for k in sorted(out)]
