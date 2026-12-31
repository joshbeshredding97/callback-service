from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from bot.api import create_app
from bot.backtest import outcome_view, passive_fill, summarise
from bot.config import Settings
from bot.db import Database
from bot.feeds.btc import BtcState
from bot.feeds.polymarket import BookFeed, parse_market, slug_for, winner_of
from bot.feeds.whales import WhaleTracker, direction_sign
from bot.strategy.indicators import ema, rsi, vwap
from bot.strategy.signals import Features, evaluate, fair_probability

from conftest import START, Clock, make_market


def test_indicators():
    assert ema([1, 2, 3], 3) == 2
    assert rsi(list(range(20))) == 100
    assert rsi(list(range(20, 0, -1))) == 0
    assert vwap([[0, 1, 3, 1, 2, 10]]) == 2


def candles(step):
    return [[i * 60, 50000 + step * i, 50005 + step * i, 49995 + step * i, 50000 + step * i, 5] for i in range(40)]


def features(step, **kw):
    rows = candles(step)
    price = rows[-1][4]
    base = dict(now=2400, price=price, candles=rows, time_left=200, strike=price - step,
                price_1m=price - step, price_3m=price - 3 * step, price_5m=price - 5 * step,
                buy_volume=3 if step > 0 else 1, sell_volume=1 if step > 0 else 3,
                btc_imbalance=0.3 if step > 0 else -0.3)
    return Features(**{**base, **kw})


@pytest.mark.parametrize("step,direction", [(10, "UP"), (-10, "DOWN")])
def test_aligned_signals_give_direction(step, direction):
    signal = evaluate(features(step))
    assert signal.direction == direction and signal.agreeing >= 3


def test_one_group_alone_is_not_enough():
    signal = evaluate(features(10, buy_volume=0, sell_volume=0, btc_imbalance=None, candles=candles(10)), min_groups=3)
    assert signal.direction is None


def test_whales_alone_cannot_trigger():
    flat = evaluate(features(0, whale_score=1.0, btc_imbalance=None, buy_volume=0, sell_volume=0))
    assert flat.direction is None


def test_fair_probability_behaviour():
    assert fair_probability(50000, 50000, 200, 1e-4) == pytest.approx(0.5)
    assert fair_probability(50050, 50000, 200, 1e-4) > 0.75
    assert fair_probability(50050, 50000, 250, 1e-4) < fair_probability(50050, 50000, 70, 1e-4)
    assert fair_probability(49000, 50000, 30, 1e-4, final_known=49000 * 30, final_seconds=30) == 0.02


def test_twap_needs_real_coverage():
    clock = Clock(1000)
    btc = BtcState(clock)
    for second in range(940, 1001):
        btc.add_trade("coinbase", 100 if second < 970 else 200, 1, True, second)
    assert btc.twap(940, 1000, "coinbase") == pytest.approx(150)
    assert btc.twap(700, 760, "coinbase") is None


def test_large_trades_aggregate_a_sweep():
    clock = Clock(1000)
    btc = BtcState(clock)
    for _ in range(3):
        btc.add_trade("coinbase", 50000, 1, True, 999)
    assert btc.large_trades(100_000)[0]["usd"] == 150_000


def test_whale_direction_and_weight():
    assert direction_sign("Up", "BUY") == 1 and direction_sign("Down", "BUY") == -1
    assert direction_sign("Down", "SELL") == 1
    clock = Clock(1000)
    tracker = WhaleTracker(None, BtcState(clock), 500, 100_000, ["0xAA"], clock)
    tracker.add_trade("0xaa", "Up", "BUY", 100, 0.5, 999)  # small, but a watched wallet
    tracker.add_trade("0xbb", "Down", "BUY", 100, 0.5, 999)  # small and unknown: ignored
    assert tracker.score() > 0
    assert len(tracker.activity) == 1


def sdk_market(**state):
    end = NS(timestamp=lambda: START + 300)
    base = dict(end_date=end, accepting_orders=True, active=True, closed=False)
    up = NS(label="Up", position_id="1", price=0.5)
    down = NS(label="Down", position_id="2", price=0.5)
    return NS(slug=f"btc-updown-5m-{START}", version="v2", condition_id="0xabc", question="q",
              state=NS(**{**base, **state}), outcomes=NS(yes=down, no=up),  # deliberately swapped
              trading=NS(minimum_tick_size="0.01", minimum_order_size="5", fee_schedule=NS(rate="0.05")))


def test_market_parsing_uses_outcome_labels():
    market = parse_market(sdk_market())
    assert (market.up_id, market.down_id, market.start_ts) == ("1", "2", START)
    assert market.tradable(START + 1) and not market.tradable(START + 300) and not market.tradable(START - 1)
    assert not parse_market(sdk_market(closed=True)).accepting
    assert slug_for(START + 299) == f"btc-updown-5m-{START}"


def test_winner_only_when_closed():
    m = sdk_market()
    m.outcomes.no.price = 1.0
    assert winner_of(m) is None
    m.state.closed = True
    assert winner_of(m) == "UP"


def test_book_feed_handles_unsorted_levels_and_updates():
    books, market = {}, make_market()
    prints = []
    feed = BookFeed(None, books, on_trade=lambda *a: prints.append(a))
    feed.set_market(market)
    level = lambda p, s: NS(price=p, size=s)
    feed.handle(NS(type="book", payload=NS(asset_id=market.up_id, bids=[level("0.01", 5), level("0.49", 5)],
                                           asks=[level("0.99", 5), level("0.51", 5)])))
    assert (books[market.up_id].best_bid, books[market.up_id].best_ask) == (0.49, 0.51)
    feed.handle(NS(type="price_change", payload=NS(price_changes=[
        NS(asset_id=market.up_id, side="BUY", price="0.49", size="0"),
        NS(asset_id=market.up_id, side="SELL", price="0.50", size="7")])))
    assert (books[market.up_id].best_bid, books[market.up_id].best_ask) == (0.01, 0.50)
    feed.handle(NS(type="last_trade_price", payload=NS(asset_id=market.up_id, price="0.5", size="3", side="BUY")))
    assert prints == [(market.up_id, 0.5, 3.0, "BUY")]


def test_backtest_fills_need_trade_through():
    prints = [(10, "SELL", 0.50, 100), (20, "BUY", 0.40, 100), (30, "SELL", 0.49, 4)]
    assert passive_fill(prints, 0, 60, "BUY", 0.50, 10) == (4, 30)
    assert outcome_view(prints, "DOWN")[0] == (10, "BUY", 0.5, 100)
    trades = [{"start": 0, "shares": 10, "entry": 0.5, "pnl": -5}] * 6
    assert summarise(trades, Settings())["trades"] == 3  # stops at the daily loss limit


class FakeBot:
    geoblock = {"blocked": None}

    def __init__(self, engine):
        self.engine = engine

    async def start(self):
        pass

    async def stop(self):
        pass


def test_api_auth_csrf_and_controls(rig):
    rig.settings.dashboard_token = "tok"
    rig.tick()
    app = create_app(rig.settings, FakeBot(rig.engine))
    auth = {"Authorization": "Bearer tok"}
    write = {**auth, "X-Bot-Request": "1"}
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.get("/api/state").status_code == 401
        state = c.get("/api/state", headers=auth).json()
        assert state["mode"] == "paper" and len(state["orders"]) == 1
        assert c.post("/api/control/stop", headers=auth).status_code == 403  # no CSRF header
        assert c.post("/api/control/stop", headers=write).json()["halted"] is True
        assert rig.ledger.open_orders() == []
        assert c.post("/api/control/resume", headers=write).json()["halted"] is False
        assert c.post("/api/control/cancel-all", headers=write).status_code == 200
        assert c.post("/api/settings", headers=write, json={"trade_size": 50}).status_code == 422
        assert c.post("/api/settings", headers=write, json={"private_key": "x"}).status_code == 422
        assert c.post("/api/settings", headers=write, json={"trade_size": 7}).json()["trade_size"] == 7
        assert c.get("/api/state", headers={**auth, "Host": "evil.example"}).status_code == 400
