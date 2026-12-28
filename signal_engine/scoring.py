"""Smart Score 0-100. Deterministic and itemized, so every point can be audited."""
import math

from . import config


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def smart_score(profile, usd, confirming, opposing, slippage, fam=None):
    pnl = max(profile["lifetime_pnl"], 1)
    large = profile.get("p90_cost") or 0
    fam_stats = profile.get("families", {}).get(fam)
    parts = {
        "skill_vs_prices": 20 * _clamp(profile["edge_z"] / 4),
        "return_on_cost": 10 * _clamp(profile["roi"] / 0.20),
        "lifetime_profit": 15 * _clamp((math.log10(pnl) - 4) / 2),  # $10k -> 0, $1M -> full
        "sample_size": 10 * _clamp(profile["resolved_markets"] / 200),
        "recent_form": 10 * _clamp(profile["recent_pnl"] / (0.05 * pnl)),
        "conviction": 10 * _clamp(usd / large / 2) if large else 0,
        "whale_confirmation": 20 * _clamp(confirming / 4),
        "category_record": 5 * _clamp(fam_stats["edge"] / 0.10) if fam_stats else 0,
        "opposing_whales": -7.0 * opposing,
        "price_already_moved": -200 * _clamp(slippage, 0, config.MAX_SLIPPAGE),
    }
    parts = {k: round(v, 1) for k, v in parts.items()}
    return int(round(_clamp(sum(parts.values()), 0, 100))), parts
