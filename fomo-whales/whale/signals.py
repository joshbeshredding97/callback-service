"""Transparent weighted-evidence model. It is rule-based, not machine learning.

Confidence = |sum(weight * factor)| / total weight, factor in [-1, 1]. Unavailable inputs add nothing,
so missing data lowers confidence. It measures agreement between inputs, NOT probability of profit."""
import statistics

WEIGHTS = {"whale_positions": .35, "whale_flow": .15, "asset_momentum": .15, "btc_momentum": .10,
           "order_book": .10, "funding": .05, "open_interest": .05, "volume": .05}
UNAVAILABLE = ["Market-wide liquidation data (Hyperliquid's public API has no feed for it)"]
RISK = ("Not financial advice. Perpetual futures can liquidate your whole margin. Whales may hedge elsewhere, "
        "exit without notice, or have entered at much better prices.")


def clamp(x):
    return max(-1.0, min(1.0, x))


def momentum(candles):
    """Blend of ~1h and ~4h return on 15m candles, scaled by volatility. Returns (factor, atr, ret4h, vol_ratio)."""
    if len(candles) < 30:
        return None
    c = [float(k["c"]) for k in candles]
    tr = [max(float(k["h"]) - float(k["l"]), abs(float(k["h"]) - prev), abs(float(k["l"]) - prev))
          for k, prev in zip(candles[1:], c[:-1])]
    atr = statistics.mean(tr[-14:])
    if atr <= 0:
        return None
    r1 = (c[-1] - c[-5]) / (atr * 2)
    r4 = (c[-1] - c[-17]) / (atr * 4)
    vols = [float(k["v"]) for k in candles[:-1]]  # last candle is still forming
    base = statistics.mean(vols[:-4]) if len(vols) > 8 else 0
    ratio = statistics.mean(vols[-4:]) / base if base else None
    return clamp((r1 + r4) / 2), atr, (c[-1] / c[-17] - 1), ratio


def book_imbalance(book, depth=10):
    bids, asks = book["levels"]
    b = sum(float(x["px"]) * float(x["sz"]) for x in bids[:depth])
    a = sum(float(x["px"]) * float(x["sz"]) for x in asks[:depth])
    return (b - a) / (a + b) if a + b else None


def build_signal(row, price, candles, btc_candles, book, ctx, oi_change, min_whales, min_score):
    coin = row["coin"]
    factors, evidence = {}, []
    n_long, n_short = row["long_whales"], row["short_whales"]
    held = n_long + n_short
    whale = (n_long - n_short) / held * min(1, max(n_long, n_short) / 3)
    new_bias = row["long_new"] - row["short_new"]
    factors["whale_positions"] = clamp(whale + 0.15 * new_bias)
    evidence.append(f"{n_long} top whales long (${row['long_exposure']:,.0f}), {n_short} short "
                    f"(${row['short_exposure']:,.0f}); new entries: {row['long_new']} long, {row['short_new']} short")
    gross = row["long_exposure"] + row["short_exposure"]
    factors["whale_flow"] = clamp(row["net_change_usd"] / gross * 4) if gross else 0.0
    evidence.append(f"Net whale position change in window: ${row['net_change_usd']:+,.0f}")

    mom = momentum(candles or [])
    atr = None
    if mom:
        factors["asset_momentum"], atr, ret4, ratio = mom
        evidence.append(f"{coin} 4h move {ret4:+.2%}; 15m ATR {atr / price:.2%} of price")
        if ratio is not None:
            factors["volume"] = clamp(ratio - 1) * (1 if factors["asset_momentum"] >= 0 else -1)
            evidence.append(f"Last hour volume {ratio:.1f}x the recent average")
    btc = momentum(btc_candles or [])
    if btc:
        factors["btc_momentum"] = btc[0]
        if coin != "BTC":
            evidence.append(f"BTC 4h move {btc[2]:+.2%}")
    if book:
        imb = book_imbalance(book)
        if imb is not None:
            factors["order_book"] = clamp(imb * 1.5)
            evidence.append(f"Top-10 order book imbalance {imb:+.0%} (positive = more bids)")
    if ctx:
        funding = float(ctx["funding"])
        factors["funding"] = clamp(-funding / 0.0001)  # crowded side pays: mildly contrarian
        evidence.append(f"Hourly funding {funding * 100:+.4f}%")
    if oi_change is not None and mom:
        factors["open_interest"] = clamp(oi_change * 50) * (1 if factors["asset_momentum"] >= 0 else -1)
        evidence.append(f"Open interest {oi_change:+.2%} over the last hour")

    score = sum(WEIGHTS[k] * v for k, v in factors.items()) / sum(WEIGHTS.values())
    confidence = round(abs(score) * 100)
    direction = "WAIT"
    reason = None
    side = "long" if score > 0 else "short"
    if atr is None:
        reason = "no price history"
    elif row[f"{side}_whales"] < min_whales:
        reason = f"fewer than {min_whales} whales on the {side} side"
    elif row[f"{side}_whales"] / held < 0.6:
        reason = "whales are split"
    elif row[f"{side}_exposure"] < 0.4 * (row["long_exposure"] + row["short_exposure"]):
        reason = f"most whale money is on the other side of the {side} headcount"
    elif confidence < min_score:
        reason = f"evidence score {confidence} below threshold {min_score}"
    else:
        direction = side.upper()

    out = {"coin": coin, "direction": direction, "price": price, "confidence": confidence,
           "whale_entry": row[f"{side}_avg_entry"], "entry": None, "stop": None, "target": None,
           "evidence": evidence, "unavailable": UNAVAILABLE, "factors": {k: round(v, 2) for k, v in factors.items()},
           "wait_reason": reason, "risk": RISK}
    if direction != "WAIT":
        sign = 1 if direction == "LONG" else -1
        whale_entry = out["whale_entry"]
        entry = whale_entry if whale_entry and abs(price - whale_entry) <= atr else price - sign * 0.5 * atr
        out.update(entry=entry, stop=entry - sign * 2 * atr, target=entry + sign * 4 * atr)
        if whale_entry and sign * (price - whale_entry) > 2 * atr:
            out["risk"] = "LATE ENTRY: price has already moved well past the whales' average entry. " + RISK
    return out
