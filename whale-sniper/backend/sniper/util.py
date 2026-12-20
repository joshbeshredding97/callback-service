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


def taker_fee_per_share(price: float, fee_rate: float, exponent: float) -> float:
    """Polymarket taker-fee shape for fee-enabled crypto markets:
    fee = shares * p * rate * (p * (1 - p)) ** exponent.
    Defaults live in Config (rate 0.25, exponent 2 => ~1.56% of notional at p=0.5).
    These are CONFIGURABLE ASSUMPTIONS - verify against current Polymarket docs.
    """
    p = clip(price, 0.0, 1.0)
    return p * fee_rate * (p * (1 - p)) ** exponent


def fmt_ts(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(ts))
