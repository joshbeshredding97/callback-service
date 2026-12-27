"""Upgraded model (v2): start from the Kalshi price and let indicators correct it.

p_up = sigmoid(logit(market mid) + intercept + sum(weight * feature))

With every weight at zero this is exactly the market's own estimate, so a weight
only matters if the indicator carries information the price does not. Pure
Python, so the live bot needs no extra dependency; fitting lives in research.py.
"""
import json
import math
from pathlib import Path

from . import signals

PATH = Path(__file__).resolve().parent.parent / "models" / "strategy_v2.json"

# name -> what is being tested
FEATURES = {
    "contract_price": "favourite / long-shot bias in the price itself",
    "contract_momentum": "Kalshi mid change over 2 minutes",
    "vol_model": "disagreement between the volatility fair value and the price",
    "momentum": "BTC 5-minute momentum",
    "ema": "EMA 9 minus EMA 21",
    "rsi": "RSI 14",
    "volume": "BTC volume spike in the direction of momentum",
    "volatility": "whether high volatility makes the price over-confident",
    "time": "whether the price's reliability changes with time remaining",
}


def features(ta: dict, target: float, seconds_left: float, mid: float, mid_before: float | None) -> dict:
    f = signals.features(ta, target, seconds_left)
    market = signals.logit(mid)
    sigma_bp = ta["sigma_1m"] * 1e4
    return {
        "market": market,
        "contract_price": market / 3,
        "contract_momentum": signals.clip((mid - mid_before) / 0.2) if mid_before is not None else 0.0,
        "vol_model": signals.clip((f["base"] - market) / 2),
        "momentum": f["momentum"],
        "ema": f["trend"],
        "rsi": f["rsi"],
        "volume": f["volume"],
        "volatility": signals.clip(math.log(max(sigma_bp, 0.1) / 5)) * market / 3,
        "time": (seconds_left - 450) / 450 * market / 3,
    }


def probability(f: dict, weights: dict) -> float:
    z = f["market"] + weights.get("intercept", 0.0)
    z += sum(w * f[k] for k, w in weights.items() if k != "intercept")
    return signals.sigmoid(z)


def choose(bid: float, ask: float, p_up: float, cfg: dict, fee_rate: float, max_spread: float):
    """The v2 entry rule, shared by the backtest and the live bot. (side, confidence, edge) or None."""
    lo, hi = cfg["band"]
    best = None
    for side, p, b, a in (("yes", p_up, bid, ask), ("no", 1 - p_up, round(1 - ask, 4), round(1 - bid, 4))):
        edge = p - a - fee_rate * a * (1 - a)
        if lo <= a <= hi and a - b <= max_spread + 1e-9 and edge >= cfg["min_edge"]:
            if best is None or edge > best[2]:
                best = (side, p, edge)
    return best


def load(path: Path = PATH) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None
