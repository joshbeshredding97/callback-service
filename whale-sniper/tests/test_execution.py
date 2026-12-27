"""Execution, fees, replay, anomalies and settlement estimates. Offline; numbers are invented."""
import asyncio
import random
import sqlite3
import time
from collections import deque

import httpx
import pytest

from sniper import replay, signals, stats
from sniper.anomaly import AnomalyDetector
from sniper.db import DB
from sniper.engine import Engine
from sniper.kalshi import OrderBook

from .test_sniper import FakeKalshi, make, settings, sig


def later():
    return time.time() + 600


def test_fees_follow_kalshi_rounding_across_fills():
    # 0.07 * 10 * .5 * .5 = 0.175 exactly
    assert signals.taker_fee(10, 0.5, 0.07) == 0.175
    # one order in several fills pays about what one fill would, not a round-up per fill
    split = signals.fill_fees([(1, 0.33)] * 10, 0.07)
    whole = signals.fill_fees([(10, 0.33)], 0.07)
    assert 0 <= split - whole <= 0.0001 + 1e-9
    assert round(whole * 10_000, 6) == int(round(whole * 10_000))


def test_entry_limit_chases_only_while_an_edge_remains():
    s = settings(entry_chase=0.02, min_fill_edge=0.01)
    assert signals.entry_limit(s, 0.80, 0.50, 0.07) == 0.52
    assert signals.entry_limit(s, 0.54, 0.50, 0.07) == 0.51
    assert signals.entry_limit(s, 0.50, 0.50, 0.07) == 0.50
    assert signals.entry_limit(s, 0.99, 0.89, 0.07) == 0.90  # never above the price cap


def missing_then_present():
    s, db, fake, ex = make()
    good = dict(fake.book)
    fake.book = {"yes_dollars": good["yes_dollars"], "no_dollars": [["0.1000", "500.00"]]}  # ask 0.90
    return s, db, fake, ex, good


def test_unfilled_order_is_retried_then_abandoned():
    s, db, fake, ex, good = missing_then_present()
    s.retry_seconds = 0
    for _ in range(3):
        assert asyncio.run(ex.execute("paper", sig(), later()))["status"] == "unfilled"
    assert "gave up" in asyncio.run(ex.execute("paper", sig(), later()))["reason"]
    assert len(db.rows("SELECT * FROM orders")) == 3 and len(db.rows("SELECT * FROM trades")) == 1


def test_retry_fills_once_and_never_again():
    s, db, fake, ex, good = missing_then_present()
    asyncio.run(ex.execute("paper", sig(), later()))
    assert "waiting" in asyncio.run(ex.execute("paper", sig(), later()))["reason"]
    s.retry_seconds, fake.book = 0, good
    assert asyncio.run(ex.execute("paper", sig(), later()))["status"] == "open"
    assert "already entered" in asyncio.run(ex.execute("paper", sig(), later()))["reason"]
    assert stats.execution(db)[0]["filled"] == 1 and stats.execution(db)[0]["unfilled"] == 1


def test_lost_live_response_is_not_retried():
    s, db, fake, ex = make(True)
    s.retry_seconds = 0
    fake.post_behaviour = "timeout"
    asyncio.run(ex.execute("live", sig(), later()))
    assert not asyncio.run(ex.execute("live", sig(), later()))["ok"] and fake.posts == 1


def test_stop_loss_concedes_more_after_each_miss():
    s, db, fake, ex = make()
    first = ex.exit_limit(1, 0.40, "stop loss")
    db.execute("INSERT INTO exits(trade_id,client_order_id,status,requested,limit_price,created_at) "
               "VALUES(1,'a','unfilled',1,0.4,0)")
    assert ex.exit_limit(1, 0.40, "stop loss") < first
    assert ex.exit_limit(1, 0.96, "take profit") >= s.exit_take_profit


def test_position_mismatch_is_reported():
    s, db, fake, ex = make(True)
    asyncio.run(ex.execute("live", sig(), later()))
    base = fake.handler
    held = {"value": "0"}

    def handler(req):
        if req.url.path.endswith("/positions"):
            return httpx.Response(200, json={"market_positions": [{"ticker": "T1", "position_fp": held["value"]}]})
        return base(req)

    fake.handler = handler
    ex.client = fake.client()
    assert "Kalshi holds 0" in asyncio.run(ex.position_mismatches())[0]
    held["value"] = str(db.rows("SELECT contracts FROM trades")[0]["contracts"])
    assert asyncio.run(ex.position_mismatches()) == []


def test_paper_limits_can_be_off_for_data_collection_but_never_for_live():
    s, db, fake, ex = make()
    s.paper_risk_limits = False
    for i in range(3):
        db.insert_trade(mode="paper", ticker=f"L{i}", side="yes", client_order_id=f"l{i}", status="settled",
                        requested=1, limit_price=0.5, signal_price=0.5, pnl=-5, settled_at=time.time())
        db.insert_trade(mode="live", ticker=f"L{i}", side="yes", client_order_id=f"v{i}", status="settled",
                        requested=1, limit_price=0.5, signal_price=0.5, pnl=-5, settled_at=time.time())
    assert ex.risk.check("paper", 1) == []
    assert ex.risk.check("live", 1)


def prints(*rows):
    return [(100 + t, side, n, p) for t, side, n, p in rows]


def test_replay_fills_partially_or_misses_from_real_prints():
    tape = prints((0.5, "yes", 100, 0.50), (1.2, "yes", 8, 0.51), (1.5, "yes", 400, 0.53), (1.6, "no", 9, 0.52))
    assert replay.take(tape, "yes", 101, 10, 0.53) == [(2, 0.51), (8, 0.53)]
    assert replay.take(tape, "yes", 101, 10, 0.51) == [(2, 0.51)]  # partial: little traded at that price
    assert replay.take(tape, "yes", 101, 10, 0.50) == []  # price moved past the limit before we arrived
    assert replay.take(tape, "yes", 200, 10, 0.53) is None
    assert replay.take(tape, "no", 101, 2, 0.60) == [(2, 0.48)]


def test_replay_entry_uses_latency_and_rejections():
    s = settings()
    tape = prints((0.2, "yes", 999, 0.50), (1.5, "yes", 999, 0.58))
    rng = random.Random(0)
    fast = replay.entry(s, tape, "yes", 100, 0.7, 0.50, 0.07, rng, latency=0.1)
    slow = replay.entry(s, tape, "yes", 100, 0.7, 0.50, 0.07, rng, latency=1.0)
    assert fast["status"] == "filled" and slow["status"] == "unfilled"
    statuses = {replay.entry(s, tape, "yes", 100, 0.7, 0.50, 0.07, rng, latency=0.1)["status"]
                for _ in range(600)}
    assert "rejected" in statuses


def test_replay_stop_loss_sells_into_later_prints(monkeypatch):
    monkeypatch.setattr(replay, "REJECT_RATE", 0.0)
    s = settings()
    db = sqlite3.connect(":memory:")
    store = replay.Prints(db)
    market = {"ticker": "M", "open_ts": 0, "result": "no", "quotes": {3: (0.20, 0.22)}}
    for at, side, price in ((120, "yes", 0.50), (180, "no", 0.20)):
        db.execute("INSERT INTO prints VALUES('M',?,?,?,999,?)", (at, at + 1.5, side, price))
        db.execute("INSERT INTO print_windows VALUES('M',?)", (at,))
    grouped = {"M": {2: {"bid": 0.49, "ask": 0.50}}}
    choose = lambda r: ("yes", 0.7, 0.1)  # noqa: E731
    held, _ = asyncio.run(replay.run_strategy(s, store, [market], grouped, choose, (2, 2)))
    stopped, orders = asyncio.run(replay.run_strategy(s, store, [market], grouped, choose, (2, 2), stop=0.4))
    assert held[0]["exit"] == "settlement" and stopped[0]["exit"] == "stop loss"
    assert held[0]["pnl"] < stopped[0]["pnl"] < 0 and orders[0]["status"] == "filled"


def test_settlement_estimate_counts_the_part_already_known():
    p = signals.settlement_probability
    assert p(100, 100.0, 0.001, 30) == pytest.approx(0.5, abs=0.01)
    assert p(100, 100.0, 0.001, 30, realized=100.05) > 0.8
    assert p(100, 100.0, 0.001, 5, realized=99.0) < 0.001
    assert p(100, 100.0, 0.001, 300, realized=99.0) == signals.fair_probability(100, 100, 0.001, 300)


def test_anomalies_are_recorded_and_pause_entries_briefly():
    db = DB(":memory:")
    d = AnomalyDetector(db, 500)
    book = OrderBook()
    book.load([["0.40", "100"]], [["0.45", "100"]])
    now = 1000.0
    mids = deque([(995.0, 0.40), (999.0, 0.55)])
    trades = [{"ts": now - 1, "contracts": 20000, "notional": 9000, "side": "yes"}]
    kinds = d.check("T", now, trades, mids, book)
    assert {"price shock", "spread blowout", "very large trade"} <= set(kinds)
    assert d.pause_reason(now + 5, 20) and not d.pause_reason(now + 30, 20)
    assert d.check("T", now + 1, trades, mids, book) == []  # not logged again within the cooldown


def test_probe_book_and_paper_report():
    s = settings(execution_probe=True)
    engine = Engine(s, DB(":memory:"), client=FakeKalshi().client(signer=False))
    engine.book = OrderBook()
    engine.book.load([["0.52", "100"]], [["0.47", "100"]])
    engine.signal = signals.Signal("T1", "UP", "yes", 0.52, 0.52, 0.53, -0.02, 9, False, ["edge"], {})
    probe = engine._probe(300, 600)
    assert probe.tradable and engine._probe(100, 800) is None
    assert asyncio.run(engine.executor.execute("paper_probe", sig("T9"), later()))["ok"]
    text = stats.paper_report(s, engine.db)
    assert "Order execution" in text and "0 completed paper trades" in text
    with pytest.raises(ValueError):
        engine.set_mode("live", "ENABLE LIVE TRADING")
    assert engine.mode == "paper"


def test_archived_markets_use_the_historical_trades_endpoint():
    db = sqlite3.connect(":memory:")
    store = replay.Prints(db)
    db.execute("INSERT INTO markets VALUES('OLD',0,900,1,1,'yes',1,1)")
    seen = []

    class Client:
        async def request(self, method, path, **kw):
            seen.append(path)
            return {"trades": []}

    store.client = Client()
    asyncio.run(store.fetch([("OLD", 60), ("NEW", 60)], pace=0))
    assert sorted(seen) == ["/historical/trades", "/markets/trades"]
