from __future__ import annotations
import math
import time

WINDOW = 900  # 15-minute markets


def now() -> float:
    return time.time()


def window_start(ts: float) -> int:
    return int(ts // WINDOW * WINDOW)


def clip(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def logit(p: float) -> float:
    p = clip(p, 1e-6, 1 - 1e-6)
    return math.log(p / (1 - p))


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def taker_fee_per_share(price: float, fee_rate: float, exponent: float = 1.0) -> float:
    """Polymarket taker fee per share (USDC), from the official fee docs and each market's Gamma `feeSchedule`:
        fee = shares * rate * (p * (1 - p)) ** exponent        (exponent is 1 for the 15-minute up/down markets)
    BTC 15m: rate 0.05 -> 1.25c/share at p=0.50 (verified against the published 100-share fee table).  SOL 15m: rate 0.01.
    Makers pay nothing. Per-market values are read live from Gamma; Config holds only fallbacks."""
    p = clip(price, 0.0, 1.0)
    return fee_rate * (p * (1 - p)) ** exponent


def fmt_ts(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(ts))
