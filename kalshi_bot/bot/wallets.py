"""Pure functions about tracked Polymarket wallets: ranking, track record, positions."""
from __future__ import annotations

import math
import re

from .state import num, positive

PROVEN_WEIGHT = 0.5
UNPROVEN_WEIGHT = 0.2


def percentiles(values: list[float]) -> list[float]:
    ordered = sorted(values)
    n = max(1, len(ordered) - 1)
    return [ordered.index(v) / n for v in values]


def rank_wallets(candidates: list[dict], top: int = 10) -> list[dict]:
    """Largest AND most profitable: equal weight on window profit and portfolio value."""
    usable = [c for c in candidates if c["pnl"] > 0 and c.get("value") is not None]
    if not usable:
        return []
    profit = percentiles([c["pnl"] for c in usable])
    size = percentiles([c["value"] for c in usable])
    ordered = sorted(zip(usable, profit, size), key=lambda x: (-(x[1] + x[2]), -x[0]["pnl"]))
    return [{**c, "rank": i + 1} for i, (c, _, _) in enumerate(ordered[:top])]


def track_record(stats: dict | None, now: float) -> dict:
    """Weight 0.2-1.0 from realized lifetime profit, breadth and account age.

    Missing data means unproven. A good record does not predict future results.
    """
    stats = stats or {}
    lifetime = stats.get("all_time_pnl") or {}
    market, combo = num(lifetime.get("realized_market_pnl")), num(lifetime.get("realized_combo_pnl"))
    realized = None if market is None else market + (combo or 0.0)
    markets = num(stats.get("trades"))  # distinct markets traded
    joined = positive(stats.get("join_date"))
    age_days = (now - joined) / 86400 if joined else None
    record = {"realized_pnl": realized, "markets_traded": markets,
              "age_days": None if age_days is None else round(age_days)}
    if realized is None or realized <= 0 or markets is None or markets < 20 \
            or age_days is None or age_days < 30:
        return {**record, "weight": UNPROVEN_WEIGHT, "proven": False}
    weight = (0.4 + 0.2 * min(1.0, markets / 500) + 0.2 * min(1.0, age_days / 365)
              + 0.2 * min(1.0, math.log10(1 + realized) / 6))
    return {**record, "weight": round(weight, 2), "proven": True}


def parse_position(row: dict) -> dict | None:
    size, price = positive(row.get("current_size")), num(row.get("current_price"))
    if not row.get("token_id") or size is None or price is None or not 0 <= price <= 1:
        return None
    return {"token": str(row["token_id"]), "shares": size, "price": price, "value": size * price,
            "title": row.get("title") or "(untitled)", "outcome": row.get("outcome") or "?",
            "resolved": bool(row.get("redeemable"))}


def diff_positions(before: dict, after: dict, complete: bool, min_usd: float) -> list[dict]:
    """Entries, exits and size changes between two snapshots of one wallet.

    `complete` is False when the wallet has more positions than were fetched; a
    missing position then proves nothing, so entries and exits are not reported.
    """
    moves = []
    for token, now_pos in after.items():
        old = before.get(token)
        if now_pos["resolved"]:
            continue
        if old is None:
            if complete and now_pos["value"] >= min_usd:
                moves.append({"kind": "ENTRY", "usd": now_pos["value"], **now_pos})
            continue
        change = now_pos["shares"] - old["shares"]
        usd = abs(change) * now_pos["price"]
        if usd >= min_usd and abs(change) >= 0.1 * old["shares"]:
            moves.append({"kind": "INCREASED" if change > 0 else "REDUCED", "usd": usd, **now_pos})
    if complete:
        for token, old in before.items():
            if token not in after and not old["resolved"] and old["value"] >= min_usd:
                moves.append({"kind": "CLOSED", "usd": old["value"], **old})
    return moves


_ASSETS = {"bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH", "eth": "ETH",
           "solana": "SOL", "sol": "SOL", "xrp": "XRP"}
_NAME = "(" + "|".join(_ASSETS) + ")"
_UPDOWN = re.compile(rf"^{_NAME} up or down\b", re.I)
_LEVEL = re.compile(
    rf"^will (?:the price of )?{_NAME} (?:be )?(above|greater than|reach|dip to|below|less than)\b",
    re.I)


def market_view(title: str, outcome: str) -> tuple[str, int] | None:
    """(asset, +1 bullish / -1 bearish) for holding `outcome`; None unless unambiguous."""
    side = {"yes": 1, "no": -1, "up": 1, "down": -1}.get(outcome.strip().lower())
    if side is None:
        return None
    match = _UPDOWN.match(title)
    if match:
        return (_ASSETS[match[1].lower()], side) if outcome.lower() in ("up", "down") else None
    match = _LEVEL.match(title)
    if not match or outcome.lower() not in ("yes", "no"):
        return None
    bullish = match[2].lower() in ("above", "greater than", "reach")
    return _ASSETS[match[1].lower()], side if bullish else -side


def consensus(wallets: list[dict], positions: dict[str, dict], asset: str, min_usd: float,
              min_wallets: int) -> dict:
    """Weighted direction of proven wallets' open crypto positions on one asset.

    One wallet is one vote however large it is. Positions priced above 0.9 or below
    0.1 are ignored: they are nearly settled and say little about direction.
    """
    votes = []
    for wallet in wallets:
        if wallet.get("weight", 0) < PROVEN_WEIGHT:
            continue
        net = gross = 0.0
        for p in positions.get(wallet["wallet"], {}).values():
            view = market_view(p["title"], p["outcome"])
            if view and view[0] == asset and not p["resolved"] and 0.1 <= p["price"] <= 0.9:
                net += view[1] * p["value"]
                gross += p["value"]
        if gross >= min_usd and abs(net) >= 0.5 * gross:
            votes.append((1 if net > 0 else -1, wallet["weight"]))
    result = {"direction": 0, "strength": 0.0, "wallets": len(votes), "agreeing": 0}
    if len(votes) < min_wallets:
        return result
    total = sum(w for _, w in votes)
    bullish = sum(w for d, w in votes if d > 0)
    direction = 1 if bullish >= total - bullish else -1
    share = max(bullish, total - bullish) / total
    agreeing = sum(1 for d, _ in votes if d == direction)
    result["agreeing"] = agreeing
    if share >= 0.7 and agreeing >= min_wallets:
        result.update(direction=direction, strength=round(share, 2))
    return result
