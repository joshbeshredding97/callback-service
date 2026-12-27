"""Rule-based multi-factor signal engine.

This is a transparent weighted ensemble, not a trained model. The "confidence" figure
measures how strongly independent factors agree. It is NOT a probability of profit.
"""
from __future__ import annotations

import time

from . import indicators
from .config import Settings
from .state import MarketState

STRONG_LONG, LONG, WAIT, SHORT, STRONG_SHORT = "STRONG LONG", "LONG", "WAIT", "SHORT", "STRONG SHORT"

WEIGHTS = {"trend": 0.23, "momentum": 0.16, "vwap": 0.09, "structure": 0.11,
           "volume": 0.08, "trade_flow": 0.17, "book": 0.08, "large_trades": 0.08}
PRICE_FACTORS = {"trend", "momentum", "vwap", "structure", "volume"}
FLOW_FACTORS = {"trade_flow", "book", "large_trades"}


def clip(value: float) -> float:
    return max(-1.0, min(1.0, value))


def sign(value: float) -> int:
    return (value > 0) - (value < 0)


ACTIONS = {STRONG_LONG: "STRONG BUY", LONG: "BUY", WAIT: "WAIT", SHORT: "SELL",
           STRONG_SHORT: "STRONG SELL"}


def action(signal: str) -> str:
    """BUY opens a long position, SELL opens a short one."""
    return ACTIONS[signal]


def direction_of(signal: str) -> int:
    return 1 if signal.endswith("LONG") else -1 if signal.endswith("SHORT") else 0


def data_issues(state: MarketState, settings: Settings, exchange_active: bool | None,
                now: float, stream_alive_at: float = 0.0) -> list[str]:
    """Reasons the current data cannot be trusted. Any entry forces WAIT."""
    issues = []
    # On a healthy, gap-free WebSocket a quiet market is not a stale one.
    for label, stamp, limit in (("order book", state.book.updated, 10),
                                ("ticker", state.ticker_updated, 15),
                                ("trade feed", state.trades_updated, 15)):
        age = now - max(stamp, stream_alive_at)
        if not stamp or age > limit:
            issues.append(f"{label} stale")
    bars = state.closed_candles(1, now)
    if not bars or now - bars[-1].ts > 180:
        issues.append("candles stale")
    if len(state.closed_candles(15, now)) < 50:
        issues.append("not enough candle history")
    if exchange_active is not True:
        issues.append("exchange not confirmed open")
    if state.meta.status != "active":
        issues.append(f"market status is {state.meta.status}")
    spread = state.book.spread_bps
    if spread is None:
        issues.append("order book is one-sided")
    elif spread <= 0:
        issues.append("order book is crossed")
    elif spread > settings.max_spread_bps:
        issues.append(f"spread too wide ({spread:.1f} bps)")
    mid, reference = state.book.mid, state.reference_price
    if mid and reference and abs(mid / reference - 1) > 0.01:
        issues.append("price is more than 1% from the reference index")
    return issues


def compute_indicators(state: MarketState, now: float) -> dict:
    out = {}
    for minutes in (1, 5, 15):
        bars = state.closed_candles(minutes, now)
        closes = [b.close for b in bars]
        out[f"{minutes}m"] = {
            "close": closes[-1] if closes else None,
            "rsi": indicators.rsi(closes), "macd": indicators.macd(closes),
            "ema9": indicators.ema(closes, 9), "ema21": indicators.ema(closes, 21),
            "ema50": indicators.ema(closes, 50), "atr": indicators.atr(bars),
        }
    one = state.closed_candles(1, now)
    out["vwap_24h"] = indicators.vwap([b for b in one if b.ts > now - 86400])
    five = state.closed_candles(5, now)
    out["structure"] = indicators.market_structure(five)
    out["momentum_15m_pct"] = ((one[-1].close / one[-16].close - 1) * 100
                               if len(one) >= 16 else None)
    return out


def compute_factors(ind: dict, flow: dict, price: float, min_flow: float = 10_000.0,
                    volume_ratio: float | None = None, price_move: float = 0.0,
                    min_large: int = 3) -> dict[str, float | None]:
    """Each factor runs from -1 (bearish) to +1 (bullish); None means unavailable."""
    factors: dict[str, float | None] = dict.fromkeys(WEIGHTS)

    trends = []
    for tf in ("5m", "15m"):
        x = ind[tf]
        if None not in (x["ema9"], x["ema21"], x["ema50"]):
            trends.append(0.6 * sign(x["ema9"] - x["ema21"]) + 0.4 * sign(x["close"] - x["ema50"]))
    if len(trends) == 2:
        factors["trend"] = sum(trends) / 2

    five, one = ind["5m"], ind["1m"]
    parts = []
    if five["rsi"] is not None:
        value = clip((five["rsi"] - 50) / 20)
        # Stretched conditions stop counting in favour of chasing the move.
        if five["rsi"] > 75 or five["rsi"] < 25:
            value = 0.0
        parts.append(value)
    if five["macd"]:
        m = five["macd"]
        parts.append(0.5 * sign(m["histogram"]) + 0.5 * sign(m["histogram"] - m["previous_histogram"]))
    if ind["momentum_15m_pct"] is not None and five["atr"]:
        parts.append(clip(ind["momentum_15m_pct"] / 100 * price / (2 * five["atr"])))
    if one["ema9"] is not None and one["ema21"] is not None:
        parts.append(float(sign(one["ema9"] - one["ema21"])))
    if len(parts) == 4:
        factors["momentum"] = sum(parts) / 4

    if ind["vwap_24h"] and five["atr"]:
        factors["vwap"] = clip((price - ind["vwap_24h"]) / (2 * five["atr"]))
    if ind["structure"] is not None:
        factors["structure"] = float(ind["structure"])
    # A handful of tiny prints is not "buying pressure".
    traded = flow.get("buy_pct") is not None and flow.get("taker_volume_5m", 0) >= min_flow
    if traded:
        factors["trade_flow"] = clip((flow["buy_pct"] - 50) / 20)
    if flow.get("imbalance") is not None:
        factors["book"] = clip(flow["imbalance"] / 0.5)
    buy, sell = flow.get("large_buy_5m", 0), flow.get("large_sell_5m", 0)
    if volume_ratio is not None:
        # Above-average volume counts in the direction price moved on it.
        factors["volume"] = sign(price_move) * clip(max(0.0, volume_ratio - 1.0))
    if traded:
        # Fewer than `min_large` large orders is noise, not a pattern.
        enough = flow.get("large_count_5m", 0) >= min_large
        factors["large_trades"] = clip((buy - sell) / (buy + sell)) if enough and buy + sell else 0.0
    return factors


def score_of(factors: dict) -> float:
    return sum(WEIGHTS[k] * (v or 0.0) for k, v in factors.items())


def agreement(factors: dict, direction: int) -> tuple[list, list]:
    agree = [k for k, v in factors.items() if v is not None and v * direction >= 0.25]
    oppose = [k for k, v in factors.items() if v is not None and v * direction <= -0.25]
    return agree, oppose


def confidence_for(direction: int, factors: dict, consensus: dict | None = None,
                   depth_change: float | None = None, max_points: int = 8) -> int:
    """0-100 agreement score. For WAIT it measures how undecided the evidence is."""
    score = score_of(factors)
    if not direction:
        return round(100 * max(0.0, 1.0 - abs(score) / 0.55))
    agree, oppose = agreement(factors, direction)
    value = 100 * (0.5 * max(0.0, score * direction) + 0.5 * len(agree) / len(WEIGHTS)
                   - 0.07 * len(oppose))
    if consensus and consensus.get("direction"):
        value += max_points * consensus["strength"] * consensus["direction"] * direction
    if depth_change is not None and depth_change <= -0.4:
        value -= 10  # liquidity is being pulled
    return round(max(0.0, min(100.0, value)))


def classify(factors: dict, ind: dict, volume_ratio_5m: float | None,
             entry_score: float = 0.30) -> tuple[str, float, list, list]:
    score = score_of(factors)
    direction = sign(score)
    agree, oppose = agreement(factors, direction)
    signal = WAIT
    independent = PRICE_FACTORS & set(agree) and FLOW_FACTORS & set(agree)
    if abs(score) >= entry_score and len(agree) >= 3 and independent and len(oppose) <= 2:
        signal = LONG if direction > 0 else SHORT
        fifteen = ind["15m"]
        higher_ok = (fifteen["ema9"] is not None and fifteen["ema21"] is not None
                     and sign(fifteen["ema9"] - fifteen["ema21"]) == direction)
        if (abs(score) >= 0.55 and len(agree) >= 5 and not oppose and "trend" in agree
                and higher_ok and volume_ratio_5m is not None and volume_ratio_5m >= 1.0):
            signal = STRONG_LONG if direction > 0 else STRONG_SHORT
    return signal, score, agree, oppose


def volume_ratio_5m(state: MarketState, now: float) -> float | None:
    bars = state.closed_candles(5, now)
    if len(bars) < 21:
        return None
    base = sum(b.volume for b in bars[-21:-1]) / 20
    return bars[-1].volume / base if base else None


def estimate_slippage(state: MarketState, settings: Settings, notional: float) -> float:
    """Entry-side cost beyond the best price for an order of `notional`, in bps (worst side)."""
    worst = settings.slippage_bps
    for side, best in (("buy", state.book.best_ask), ("sell", state.book.best_bid)):
        if best is None:
            continue
        fill = state.book.fill_price(side, notional / best)
        if fill is not None:
            worst = max(worst, abs(fill / best - 1) * 10_000 + settings.slippage_bps)
    return worst


def funding_cost_bps(state: MarketState, settings: Settings, direction: int, now: float) -> float:
    """Estimated funding this side would PAY at the next funding time within the hold limit."""
    rate, when = state.funding_rate, state.next_funding_ms
    if rate is None or not when or not 0 <= when / 1000 - now <= settings.max_hold_hours * 3600:
        return 0.0
    return max(0.0, rate * direction) * 10_000


def build_plan(state: MarketState, settings: Settings, direction: int, atr_15m: float,
               fee_bps: float, now: float) -> dict | None:
    entry = state.book.best_ask if direction > 0 else state.book.best_bid
    if entry is None:
        return None
    spread = state.book.spread_bps or 0.0
    size_usd = settings.account_size * settings.max_position_pct / 100
    slippage = estimate_slippage(state, settings, size_usd)
    funding = funding_cost_bps(state, settings, direction, now)
    cost_bps = 2 * (fee_bps + slippage) + spread + funding
    cost = entry * cost_bps / 10_000  # round trip, dollars per contract
    distance = max(settings.atr_stop_multiple * atr_15m, settings.min_stop_cost_multiple * cost)
    stop = entry - direction * distance
    tp1 = entry + direction * 1.5 * distance
    tp2 = entry + direction * 3.0 * distance
    # Half the position exits at TP1 and half at TP2; costs hit both wins and losses.
    gross_rr = 2.25
    net_rr = (2.25 * distance - cost) / (distance + cost)
    percent = 100 / entry
    return {"entry": round(entry, 4), "stop": round(stop, 4), "tp1": round(tp1, 4),
            "tp2": round(tp2, 4), "risk_reward": gross_rr, "net_risk_reward": round(net_rr, 2),
            "stop_distance_pct": round(distance * percent, 2),
            "fee_bps": round(fee_bps, 1), "slippage_bps": round(slippage, 2),
            "spread_bps": round(spread, 2), "funding_bps": round(funding, 2),
            "round_trip_cost_bps": round(cost_bps, 1),
            "net_tp1_pct": round((1.5 * distance - cost) * percent, 2),
            "net_tp2_pct": round((3.0 * distance - cost) * percent, 2),
            "net_stop_pct": round(-(distance + cost) * percent, 2)}


def evaluate(state: MarketState, flow: dict, settings: Settings, exchange_active: bool | None,
             fee_bps: float, now: float | None = None, stream_alive_at: float = 0.0,
             held: int = 0, consensus: dict | None = None) -> dict:
    """`held` is the direction of the active confirmed signal (for hysteresis)."""
    now = now if now is not None else time.time()
    result = {
        "asset": state.asset, "ticker": state.ticker, "ts_ms": int(now * 1000),
        "signal": WAIT, "price": state.book.mid, "confidence": 0, "score": None,
        "held": False, "agree_count": 0, "bar_ts": None, "components": {},
        "whale_consensus": consensus, "rejected": None,
        "plan": None, "whale_score": flow.get("whale_score"), "buy_pct": flow.get("buy_pct"),
        "sell_pct": flow.get("sell_pct"), "factors": {}, "explanation": [],
        "data_ok": False,
    }
    issues = data_issues(state, settings, exchange_active, now, stream_alive_at)
    if issues:
        result["explanation"] = ["Data unreliable, no signal: " + ", ".join(issues)]
        return result
    result["data_ok"] = True
    ind = compute_indicators(state, now)
    ratio = volume_ratio_5m(state, now)
    five_bars = state.closed_candles(5, now)
    move = five_bars[-1].close - five_bars[-1].open
    one = state.closed_candles(1, now)
    result["bar_ts"] = one[-1].ts

    def factors_from(values: dict, volume: float | None) -> dict:
        return compute_factors(ind, {**flow, **values}, state.book.mid, settings.whale_min_notional,
                               volume, move, settings.whale_min_confirming_trades)

    factors = factors_from({}, ratio)
    missing = [k for k in ("trend", "momentum", "trade_flow") if factors[k] is None]
    result["factors"] = factors
    if missing:
        result["explanation"] = ["Not enough data for: " + ", ".join(missing)]
        return result
    signal, score, agree, oppose = classify(factors, ind, ratio, settings.signal_entry_score)

    # Leave-one-out: would this still be a signal without the single largest order?
    ex = flow.get("ex_largest")
    if ex and direction_of(signal):
        ex_ratio = ratio
        if ratio is not None and ex["order_ts"] > five_bars[-1].ts - 300 \
                and ex["order_ts"] <= five_bars[-1].ts and five_bars[-1].volume > 0:
            ex_ratio = ratio * max(0.0, 1 - ex["order_contracts"] / five_bars[-1].volume)
        without = classify(factors_from(ex, ex_ratio), ind, ex_ratio, settings.signal_entry_score)[0]
        if direction_of(without) != direction_of(signal):
            result["rejected"] = f"{action(signal)} depended on a single transaction"
            signal = WAIT

    # Hysteresis: an active signal is not dropped for a small wobble.
    if held and not direction_of(signal) and score * held >= settings.signal_exit_score \
            and len(agreement(factors, held)[1]) <= 2:
        signal = LONG if held > 0 else SHORT
        result["held"] = True
        agree, oppose = agreement(factors, held)

    result["score"] = round(score, 3)
    result["components"] = {
        "order_flow": factors["trade_flow"], "volume": factors["volume"],
        "momentum": factors["momentum"], "liquidity": factors["book"],
        "band_depth_usd": flow.get("band_depth"), "volume_ratio": ratio,
        "open_interest_change": flow.get("oi_change_5m")}
    explanation = [f"Composite {score:+.2f}; agreeing: {', '.join(agree) or 'none'}; "
                   f"opposing: {', '.join(oppose) or 'none'}"]
    five = ind["5m"]
    detail = []
    if five["rsi"] is not None:
        detail.append(f"RSI(5m) {five['rsi']:.0f}")
    if five["macd"]:
        detail.append(f"MACD(5m) histogram {'+' if five['macd']['histogram'] > 0 else '-'}")
    if five["ema9"] is not None and five["ema21"] is not None:
        detail.append(f"EMA9 {'above' if five['ema9'] > five['ema21'] else 'below'} EMA21")
    if ind["vwap_24h"]:
        detail.append(f"price {'above' if state.book.mid > ind['vwap_24h'] else 'below'} 24h VWAP")
    if flow.get("buy_pct") is not None:
        detail.append(f"taker buying {flow['buy_pct']:.0f}%")
    if ratio is not None:
        detail.append(f"volume {ratio:.1f}x average")
    explanation.append(", ".join(detail))

    direction = direction_of(signal)
    depth = flow.get("band_depth")
    if direction and not result["held"]:
        atr_15m = ind["15m"]["atr"]
        plan = build_plan(state, settings, direction, atr_15m, fee_bps, now) if atr_15m else None
        if depth is not None and depth < settings.min_book_depth_usd:
            result["rejected"] = f"{action(signal)} rejected: order book too thin (${depth:,.0f})"
            signal = WAIT
        elif plan is None or plan["net_risk_reward"] < settings.min_net_reward_risk \
                or plan["stop_distance_pct"] > 8:
            result["rejected"] = f"{action(signal)} rejected: poor reward after fees and slippage"
            signal = WAIT
        else:
            result["plan"] = plan
    if result["rejected"]:
        explanation.append(result["rejected"])
    if consensus and consensus.get("direction"):
        explanation.append(
            f"Polymarket proven-trader positions lean {'bullish' if consensus['direction'] > 0 else 'bearish'} "
            f"({consensus['agreeing']} of {consensus['wallets']} wallets); affects confidence only")
    direction = direction_of(signal)
    result["agree_count"] = len(agreement(factors, direction)[0]) if direction else 0
    result["confidence"] = confidence_for(direction, factors, consensus, flow.get("depth_change"),
                                          settings.poly_consensus_max_points)
    result["signal"] = signal
    result["explanation"] = explanation
    return result
