import pytest

from bot import indicators, signals
from bot.state import parse_candle, parse_market, parse_trade
from bot.whale import WhaleEngine, group_orders

from conftest import NOW, make_state, raw_trade, set_book


def test_invalid_records_are_dropped():
    assert parse_trade(raw_trade(1, price="nan")) is None
    assert parse_trade(raw_trade(1, count="-5")) is None
    assert parse_candle({"end_period_ts": 60, "price": {}, "volume": "0"}) is None
    assert parse_market({"ticker": "KXBTCPERP", "asset_class": "Equity"}) is None
    state = make_state()
    assert state.add_trades([raw_trade(1), raw_trade(1), {"junk": 1}]) and len(state.trades) == 1
    assert state.invalid_records == 1


def test_block_and_auction_trades_have_no_aggressor():
    assert parse_trade(raw_trade(1, is_block_trade=True)).side is None
    assert parse_trade(raw_trade(2, is_auction_trade=True)).side is None
    assert parse_trade(raw_trade(3, side="ask")).side == "sell"


def test_no_trade_minute_becomes_flat_zero_volume_bar():
    bar = parse_candle({"end_period_ts": 60, "volume": "0.00",
                        "price": {"close": None, "previous": "0.80"}})
    assert (bar.open, bar.close, bar.volume) == (0.8, 0.8, 0.0)


def test_only_completed_aggregate_bars_are_used():
    state = make_state(bars=17)
    five = state.closed_candles(5, NOW)
    assert all(b.ts % 300 == 0 and b.ts <= NOW and b.volume == 500 for b in five)
    assert len(five) == 3


def test_indicators():
    assert indicators.ema([1, 2, 3, 4, 5], 3) == pytest.approx(4.0)
    assert indicators.rsi(list(range(1, 40))) == 100.0
    assert indicators.rsi([5.0] * 30) == 50.0
    assert indicators.ema([1, 2], 9) is None and indicators.macd([1.0] * 20) is None
    assert indicators.macd([float(i) for i in range(100)])["macd"] == pytest.approx(7.0)


def test_sweep_is_one_order():
    state = make_state()
    state.add_trades([raw_trade(i, count=100, ts=NOW + i * 0.001) for i in range(5)]
                     + [raw_trade(9, ts=NOW + 5)])
    orders = group_orders(list(state.trades))
    assert [o.fills for o in orders] == [5, 1] and orders[0].notional == pytest.approx(2500)


def test_whale_detection_and_contradiction(settings):
    engine, state = WhaleEngine(settings), make_state()
    state.add_trades([raw_trade(i, count=1, ts=NOW - 300 + i) for i in range(250)])
    state.add_trades([raw_trade("big", count=5000, side="ask", ts=NOW - 1)])  # $25,000
    flow, _ = engine.analyze(state, NOW)
    assert flow["large_count_5m"] == 1 and flow["sell_pct"] > 90 and 0 <= flow["whale_score"] <= 100
    events = engine.trade_event(state, engine.large_orders(state, list(state.trades), NOW)[0], 1)
    assert [e.kind for e in events] == ["large_trade", "contradiction"]


def test_resting_walls_are_never_called_trades(settings):
    engine, state = WhaleEngine(settings), make_state()
    state.book.asks[5.0004] = 100_000.0
    flow, events = engine.analyze(state, NOW)
    wall = next(e for e in events if e.kind == "wall")
    assert "not executed" in wall.message and not wall.popup
    assert flow["buy_pct"] is None and flow["whale_score"] is None  # nothing traded


def bullish_flow(**extra):
    return {"buy_pct": 85.0, "taker_volume_5m": 500_000, "imbalance": 0.5, "large_buy_5m": 90_000,
            "large_sell_5m": 0, "large_count_5m": 3, "whale_score": 70, "sell_pct": 15.0, **extra}


def rising_state():
    state = make_state(price=6.0, step=0.0004)
    for bar in list(state.candles.values()):
        if bar.ts > NOW - 300:
            bar.volume = 300.0
    return state


def test_strong_long_needs_agreement(settings):
    result = signals.evaluate(rising_state(), bullish_flow(), settings, True, 12.0, NOW)
    assert result["signal"] == "STRONG LONG", result
    plan = result["plan"]
    assert plan["stop"] < plan["entry"] < plan["tp1"] < plan["tp2"]
    assert plan["net_risk_reward"] < plan["risk_reward"]  # fees are counted
    assert 0 <= result["confidence"] <= 100

    against = bullish_flow(buy_pct=20.0, imbalance=-0.5, large_buy_5m=0, large_sell_5m=90_000)
    assert signals.evaluate(rising_state(), against, settings, True, 12.0, NOW)["signal"] \
        not in ("STRONG LONG", "LONG")


def test_price_action_alone_is_not_a_signal(settings):
    quiet = {"buy_pct": None, "imbalance": None}
    result = signals.evaluate(rising_state(), quiet, settings, True, 12.0, NOW)
    assert result["signal"] == "WAIT" and result["plan"] is None and 0 <= result["confidence"] <= 100


@pytest.mark.parametrize("breakage", ["stale_book", "closed", "unknown_status", "wide", "inactive"])
def test_unreliable_data_forces_wait(settings, breakage):
    state, active = rising_state(), True
    if breakage == "stale_book":
        state.book.updated = NOW - 60
    elif breakage == "closed":
        active = False
    elif breakage == "unknown_status":
        active = None
    elif breakage == "wide":
        state.book.replace([["5.9", "1"]], [["6.1", "1"]], NOW)
    else:
        state.meta.status = "inactive"
    result = signals.evaluate(state, bullish_flow(), settings, active, 12.0, NOW)
    assert result["signal"] == "WAIT" and not result["data_ok"] and result["plan"] is None


def test_one_whale_transaction_never_creates_a_signal(settings):
    """A flat market plus one enormous buy must stay WAIT."""
    engine, state = WhaleEngine(settings), make_state(price=6.0)
    state.add_trades([raw_trade(i, price=6.0, count=20, side="bid" if i % 2 else "ask",
                                ts=NOW - 290 + i) for i in range(280)])
    state.add_trades([raw_trade("huge", price=6.0, count=500_000, ts=NOW - 1)])  # $3M
    flow, _ = engine.analyze(state, NOW)
    assert flow["buy_pct"] > 95 and flow["large_count_5m"] == 1
    assert flow["ex_largest"]["buy_pct"] < 60 and flow["ex_largest"]["large_count_5m"] == 0
    result = signals.evaluate(state, flow, settings, True, 12.0, NOW)
    assert result["signal"] == "WAIT"
    assert result["factors"]["large_trades"] == 0  # one large order is not a pattern


def test_signal_that_needs_the_largest_order_is_rejected(settings):
    one_order = bullish_flow(ex_largest={
        "buy_pct": 20.0, "taker_volume_5m": 100_000, "large_buy_5m": 0, "large_sell_5m": 90_000,
        "large_count_5m": 3, "order_contracts": 0, "order_ts": 0}, imbalance=-0.3)
    state = make_state(price=6.0, step=0.00004)
    result = signals.evaluate(state, one_order, settings, True, 12.0, NOW)
    assert result["signal"] == "WAIT"
    assert "single transaction" in result["rejected"]


def test_costs_and_liquidity_are_accounted_for(settings):
    cheap = signals.evaluate(rising_state(), bullish_flow(), settings, True, 1.0, NOW)["plan"]
    dear = signals.evaluate(rising_state(), bullish_flow(), settings, True, 12.0, NOW)["plan"]
    assert dear["round_trip_cost_bps"] > cheap["round_trip_cost_bps"]
    assert dear["net_tp1_pct"] < (dear["tp1"] / dear["entry"] - 1) * 100
    assert dear["slippage_bps"] >= settings.slippage_bps
    state = rising_state()
    state.funding_rate, state.next_funding_ms = 0.001, (NOW + 3600) * 1000
    paying = signals.evaluate(state, bullish_flow(), settings, True, 12.0, NOW)["plan"]
    assert paying["funding_bps"] == pytest.approx(10.0)
    thin = signals.evaluate(rising_state(), bullish_flow(band_depth=1000), settings, True, 12.0, NOW)
    assert thin["signal"] == "WAIT" and "too thin" in thin["rejected"]


def test_hysteresis_keeps_an_active_signal_through_a_wobble(settings):
    soft = bullish_flow(buy_pct=50.0, imbalance=0.0, large_buy_5m=0, large_count_5m=0)
    state = make_state(price=6.0, step=0.00004)
    fresh = signals.evaluate(state, soft, settings, True, 12.0, NOW)
    held = signals.evaluate(state, soft, settings, True, 12.0, NOW, held=1)
    assert fresh["signal"] == "WAIT" and fresh["score"] >= settings.signal_exit_score
    assert held["signal"] == "LONG" and held["held"] and held["plan"] is None
