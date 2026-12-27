"""Signal engine: a volatility-based probability plus small, bounded tilts.

This is a transparent statistical model, not a language model. The base number
answers "how likely is BTC to finish at or above the target, given where it is
now, how volatile it is and how much time is left". Momentum, trend, RSI, large
trades and book pressure may shift that by a limited amount. Nothing here has a
proven edge until your own backtest and paper results show one.
"""
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "model.json"

# logit-space weights applied to features that are each clipped to [-1, 1]
WEIGHTS = {"momentum": 0.15, "trend": 0.10, "rsi": 0.05, "volume": 0.05,
           "whale": 0.20, "book": 0.10, "contract": 0.05}
MAX_TILT = 0.5


def clip(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-clip(x, -30, 30)))


def logit(p: float) -> float:
    p = clip(p, 0.001, 0.999)
    return math.log(p / (1 - p))


def fair_probability(price: float, target: float, sigma_1m: float, seconds_left: float) -> float:
    """P(final 60s average >= target) under a driftless random walk."""
    if seconds_left > 60:
        minutes = (seconds_left - 60) / 60 + 1 / 3
    else:
        minutes = (max(seconds_left, 1) / 60) ** 3 / 3
    z = math.log(price / target) / (sigma_1m * math.sqrt(minutes))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def features(ta: dict, target: float, seconds_left: float, whale: dict | None = None,
             book_imbalance: float = 0.0, contract_move: float = 0.0) -> dict:
    sigma, price = ta["sigma_1m"], ta["price"]
    momentum = clip(ta["momentum_5m"] / (2 * sigma * math.sqrt(5)))
    return {
        "base": logit(fair_probability(price, target, sigma, seconds_left)),
        "momentum": momentum,
        "trend": clip((ta["ema9"] - ta["ema21"]) / (price * sigma * 3)),
        "rsi": clip((ta["rsi"] - 50) / 30),
        "volume": clip((ta["volume_ratio"] - 1) / 2, 0, 1) * momentum,
        "whale": clip(whale["flow"]) if whale else 0.0,
        "book": clip(book_imbalance),
        "contract": clip(contract_move / 0.10),
    }


def features_from_probability(p_up: float) -> dict:
    """A feature set that probability_up() maps back to p_up (used to replay recorded signals)."""
    return dict.fromkeys(WEIGHTS, 0.0) | {"base": logit(p_up)}


def load_model(path: Path = MODEL_PATH) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def probability_up(f: dict, model: dict | None = None) -> float:
    weights = dict(WEIGHTS)
    intercept, base_weight = 0.0, 1.0
    if model:  # fitted on BTC history by `python -m sniper train`
        w = model["weights"]
        intercept, base_weight = w.get("intercept", 0.0), w.get("base", 1.0)
        weights |= {k: w[k] for k in ("momentum", "trend", "rsi", "volume") if k in w}
    tilt = clip(sum(weights[k] * f[k] for k in weights), -MAX_TILT, MAX_TILT)
    return sigmoid(intercept + base_weight * f["base"] + tilt)


@dataclass
class Signal:
    ticker: str
    direction: str  # UP or DOWN
    side: str       # yes or no
    confidence: float
    p_up: float
    ask: float | None
    edge: float | None
    contracts: int
    tradable: bool
    blockers: list = field(default_factory=list)
    features: dict = field(default_factory=dict)

    def dict(self) -> dict:
        return asdict(self)


def taker_fee(contracts: float, price: float, rate: float, multiplier: float = 1.0) -> float:
    """Rounded up to $0.0001, the balance precision for direct Kalshi members."""
    return math.ceil(rate * multiplier * contracts * price * (1 - price) * 10_000 - 1e-7) / 10_000


def size_order(stake: float, price: float, rate: float, multiplier: float = 1.0) -> int:
    """Most whole contracts whose cost plus fee stays within the stake."""
    n = int(stake / price)
    while n > 0 and n * price + taker_fee(n, price, rate, multiplier) > stake + 1e-9:
        n -= 1
    return n


def evaluate(s, *, ticker: str, f: dict, book, seconds_left: float, volume: float,
             fee_multiplier: float = 1.0, model: dict | None = None, extra_blockers=()) -> Signal:
    p_up = probability_up(f, model)
    best = None
    for side, p in (("yes", p_up), ("no", 1 - p_up)):
        ask = book.best_ask(side)
        if ask is None or not 0 < ask < 1:
            continue
        edge = p - ask - s.fee_rate * fee_multiplier * ask * (1 - ask)
        if best is None or edge > best[3]:
            best = (side, p, ask, edge)
    blockers = list(extra_blockers)
    if best is None:
        side, p = ("yes", p_up) if p_up >= 0.5 else ("no", 1 - p_up)
        ask = edge = None
        contracts = 0
        blockers.append("no offers in book")
    else:
        side, p, ask, edge = best
        contracts = size_order(s.stake_usd, ask, s.fee_rate, fee_multiplier)
        bid = book.best_bid(side)
        if p < s.min_confidence:
            blockers.append(f"confidence {p:.0%} below {s.min_confidence:.0%}")
        if edge < s.min_edge:
            blockers.append(f"edge {edge:+.3f} below {s.min_edge}")
        if not s.min_price <= ask <= s.max_price:
            blockers.append(f"price {ask:.2f} outside range")
        if bid is None or ask - bid > s.max_spread + 1e-9:
            blockers.append("spread too wide")
        elif abs(p - (ask + bid) / 2) > s.max_market_disagreement:
            blockers.append("model disagrees too much with market")
        if book.depth(side, ask) < max(s.min_depth_contracts, contracts):
            blockers.append("not enough depth")
        if contracts < 1:
            blockers.append("stake buys no contracts")
    if volume < s.min_market_volume:
        blockers.append("market volume too low")
    if not s.min_seconds_left <= seconds_left <= s.max_seconds_left:
        blockers.append("outside entry time window")
    return Signal(ticker, "UP" if side == "yes" else "DOWN", side, p, p_up, ask, edge,
                  contracts, not blockers, blockers, f)
