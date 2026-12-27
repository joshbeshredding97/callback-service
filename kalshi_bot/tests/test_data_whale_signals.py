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
    assert result["signal"] == "WAIT" and result["plan"] is None and result["confidence"] is None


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
