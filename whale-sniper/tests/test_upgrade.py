"""Tests for the upgrade: exits, price health, the live gate and the walk-forward research code.
All offline. Numbers here are made up to exercise code paths; they are not trading results."""
import asyncio
import json
import sqlite3
import time

import httpx
import numpy as np
import pytest

from sniper import backtest, gate, model, research, signals, stats
from sniper.db import DB
from sniper.engine import Engine
from sniper.execution import tick_down
from sniper.feeds import BrtiFeed, BtcFeed
from sniper.indicators import Candle

from .test_sniper import PEM, FakeKalshi, candles, make, settings, sig
from sniper.kalshi import Signer


def later():
    return time.time() + 600


def open_position(ex, mode="paper", side="yes"):
    assert asyncio.run(ex.execute(mode, sig(side=side), later()))["ok"]
    return ex.db.rows("SELECT * FROM trades")[0]


def test_paper_exit_closes_position_and_books_pnl_after_fees():
    s, db, fake, ex = make()
    t = open_position(ex)
    r = asyncio.run(ex.exit(t["id"], "manual"))
    assert r["ok"] and r["contracts"] == t["contracts"]
    t2 = db.rows("SELECT * FROM trades")[0]
    e = db.rows("SELECT * FROM exits")[0]
    assert t2["status"] == "closed" and e["price"] == pytest.approx(0.50)
    assert t2["pnl"] == pytest.approx(t["contracts"] * (0.50 - t["entry_price"]) - t["fees"] - e["fees"], abs=1e-4)
    assert not asyncio.run(ex.exit(t["id"], "again"))["ok"]
    assert stats.performance(db, "paper")["trades"] == 1


def test_partial_exit_then_settlement():
    s, db, fake, ex = make()
    t = open_position(ex)
    fake.book["yes_dollars"] = [["0.5000", "3.00"]]
    assert asyncio.run(ex.exit(t["id"], "manual"))["contracts"] == 3
    assert db.rows("SELECT status FROM trades")[0]["status"] == "open"
    assert ex.risk.open_exposure("paper") < t["contracts"] * t["entry_price"]
    db.execute("UPDATE trades SET close_ts=?", (time.time() - 1,))
    fake.result = "yes"
    asyncio.run(ex.settle())
    t2 = db.rows("SELECT * FROM trades")[0]
    fees = t["fees"] + db.rows("SELECT fees FROM exits")[0]["fees"]
    assert t2["status"] == "settled"
    assert t2["pnl"] == pytest.approx(3 * 0.5 + (t["contracts"] - 3) - t["contracts"] * t["entry_price"] - fees,
                                      abs=1e-4)


@pytest.mark.parametrize("side,wire_side,wire_price", [("yes", "ask", "0.4900"), ("no", "bid", "0.5300")])
def test_live_exit_is_reduce_only_and_verified(side, wire_side, wire_price):
    s, db, fake, ex = make(True)
    base = fake.handler
    held = {"yes": "1", "no": "-1"}[side]

    def handler(req):
        if req.url.path.endswith("/positions") and fake.posts:
            return httpx.Response(200, json={"market_positions": [{"ticker": "T1", "position_fp": f"{held}00.00"}]})
        if req.url.path.endswith("/fills") and fake.posts > 1:
            o = fake.orders[-1]
            y = float(o["body"]["price"])
            return httpx.Response(200, json={"fills": [{"count_fp": o["fill_count_fp"], "fee_cost": "0.1000",
                                                        "yes_price_dollars": f"{y}", "no_price_dollars": f"{1 - y}"}]})
        return base(req)

    fake.handler = handler
    ex.client = fake.client()
    t = open_position(ex, "live", side)
    assert asyncio.run(ex.exit(t["id"], "stop loss"))["ok"]
    body = fake.orders[-1]["body"]
    assert body["reduce_only"] is True and body["time_in_force"] == "immediate_or_cancel"
    assert (body["side"], body["price"]) == (wire_side, wire_price)
    assert db.rows("SELECT status FROM trades")[0]["status"] == "closed"


def test_lost_exit_response_is_never_resubmitted():
    s, db, fake, ex = make(True)
    base = fake.handler

    def handler(req):
        if req.url.path.endswith("/positions") and fake.posts:
            return httpx.Response(200, json={"market_positions": [{"ticker": "T1", "position_fp": "100.00"}]})
        return base(req)

    fake.handler = handler
    ex.client = fake.client()
    t = open_position(ex, "live")
    fake.post_behaviour = "timeout"
    asyncio.run(ex.exit(t["id"], "manual"))
    assert db.rows("SELECT status FROM exits")[0]["status"] == "unknown"
    assert "unverified" in asyncio.run(ex.exit(t["id"], "manual"))["reason"]
    assert fake.posts == 2  # one entry, one exit
    with pytest.raises(sqlite3.IntegrityError):  # the database refuses a second pending exit too
        db.execute("INSERT INTO exits(trade_id,client_order_id,status,requested,limit_price,created_at) "
                   "VALUES(?,'x','pending',1,0.5,0)", (t["id"],))
    fake.orders = [fake.orders[-1]]
    asyncio.run(ex.reconcile())
    assert db.rows("SELECT status FROM exits")[0]["status"] == "filled" and fake.posts == 2


def test_emergency_stop_blocks_entries_but_allows_closing():
    s, db, fake, ex = make()
    open_position(ex)
    ex.risk.set_stop(True)
    assert "emergency stop" in asyncio.run(ex.execute("paper", sig("T2"), later()))["reason"]
    assert asyncio.run(ex.close_all())[0]["ok"]


def test_guard_blocks_order_when_data_goes_stale():
    s, db, fake, ex = make()
    r = asyncio.run(ex.execute("paper", sig(), later(), guard=lambda: ["Coinbase price is stale"]))
    assert not r["ok"] and "stale" in r["reason"] and not db.rows("SELECT * FROM trades")


def test_ticks():
    assert tick_down(0.4899999) == 0.48 and tick_down(0.49) == 0.49 and tick_down(0.0555) == 0.055


def test_feed_health_uses_exchange_time_and_flags_jumps():
    feed = BtcFeed(settings())
    now = time.time()
    feed.add_tick("coinbase", 100.0, now - 60)  # received now, but the exchange's stamp is old
    assert feed.price() is None
    feed.add_tick("coinbase", 100.0, now)
    feed.add_tick("coinbase", 99.0, now - 1)  # out of order: ignored
    feed.add_tick("binance", 100.0)
    feed.candles = {int(now // 60 * 60): Candle(int(now // 60 * 60), 1, 1, 1, 1, 1)}
    feed.candles_at = now
    assert feed.price() == 100.0 and feed.problems(0.003) == []
    feed.add_tick("coinbase", 102.0, now + 0.1)
    assert {"price jumped over 1% between ticks", "BTC feeds disagree"} <= set(feed.problems(0.003))


def test_brti_messages_and_staleness():
    feed = BrtiFeed("wss://x", Signer("k", PEM))
    stamp = int(time.time() * 1000)
    feed.handle({"type": "cfbenchmarks_value", "msg": {
        "index_id": "BRTI", "data": json.dumps({"value": "68000.12", "time": stamp}),
        "last_60s_windowed_average_15min": {"value": "68000.23"}}})
    assert feed.price() == 68000.12 and feed.final_average == 68000.23
    feed.stamp -= 30
    assert feed.price() is None
    with pytest.raises(ConnectionError):
        feed.handle({"type": "error", "msg": {"code": 1}})


def add_trades(db, mode, pnls):
    for i, p in enumerate(pnls):
        db.insert_trade(mode=mode, ticker=f"{mode}{i}", side="yes", client_order_id=f"{mode}{i}", status="settled",
                        requested=1, contracts=1, limit_price=0.5, signal_price=0.5, entry_price=0.5, pnl=p,
                        confidence=0.7, entry_seconds_left=600, settled_at=time.time())


def test_real_money_is_locked_without_evidence(tmp_path):
    db = DB(":memory:")
    good = tmp_path / "r.json"
    good.write_text(json.dumps({"verdict": {"improved": True}}))
    bad = tmp_path / "b.json"
    bad.write_text(json.dumps({"verdict": {"improved": False}}))
    assert len(gate.live_blockers(db, tmp_path / "missing.json")) == 2
    assert len(gate.live_blockers(db, good)) == 1
    add_trades(db, "paper_v2", [1.0, 0.8] * 60)
    add_trades(db, "paper", [0.1] * 10)
    assert gate.live_blockers(db, good) == []
    assert gate.live_blockers(db, bad)
    engine = Engine(settings(live_trading_enabled=True, dashboard_password="x"), DB(":memory:"),
                    client=FakeKalshi().client())
    with pytest.raises(ValueError, match="locked"):
        engine.set_mode("live", "ENABLE LIVE TRADING")
    perf = stats.performance(db, "paper_v2")
    assert perf["by_entry_time"][0]["bucket"] == "minute 05" and perf["avg_win"] == pytest.approx(0.9)


def test_old_database_is_upgraded(tmp_path):
    path = tmp_path / "old.db"
    DB(path).conn.execute("ALTER TABLE trades DROP COLUMN entry_seconds_left")
    assert "entry_seconds_left" in {r["name"] for r in DB(path).rows("PRAGMA table_info(trades)")}


def fake_market(open_ts, result="yes"):
    return {"ticker": f"M{open_ts}", "open_ts": open_ts, "close_ts": open_ts + 900, "result": result,
            "strike": 100.0, "expiration_value": 100.0, "quotes": {k: (0.50, 0.52) for k in range(1, 16)}}


def test_features_cannot_see_the_future():
    data = candles(400)
    market = fake_market(200 * 60)
    before = [r for r in research.build_rows([market], data) if r["minute"] == 5]
    for t in list(data):
        if t >= market["open_ts"] + 5 * 60:
            data[t] = Candle(t, 1e6, 1e6, 1e6, 1e6, 1e9)
    for k in range(6, 16):
        market["quotes"][k] = (0.98, 0.99)
    market["result"] = "no"
    after = [r for r in research.build_rows([market], data) if r["minute"] == 5]
    for key in ("bid", "ask", "p1", "f"):
        assert before[0][key] == after[0][key]


def test_walk_forward_trains_only_on_the_past():
    rows = [{"open_ts": d * 86400} for d in range(40)]
    splits = research.folds(rows, 25, 7)
    assert splits[0][0] == 25 * 86400 and splits[-1][1] == 39 * 86400 + 1
    assert all(a < b and b == c for (a, b), (c, _) in zip(splits, splits[1:]))


def test_fit_leaves_useless_features_near_zero_and_finds_real_ones():
    rng = np.random.default_rng(0)
    rows = []
    for _ in range(20000):
        market, hidden, noise = rng.normal(0, 1), rng.uniform(-1, 1), rng.uniform(-1, 1)
        up = int(rng.random() < signals.sigmoid(market + 0.8 * hidden))
        rows.append({"up": up, "f": {"market": market, "a": hidden, "b": noise}})
    w = research.fit(rows, ["a", "b"])
    assert w["a"] == pytest.approx(0.8, abs=0.1) and abs(w["b"]) < 0.08
    assert model.probability({"market": 0.4}, {}) == signals.sigmoid(0.4)


def test_simulation_applies_delay_slippage_fees_and_exits():
    s = settings()
    market = fake_market(0, result="no")
    market["quotes"][6] = (0.60, 0.62)
    market["quotes"][9] = (0.20, 0.22)
    market["quotes"][10] = (0.15, 0.17)
    rows = {5: {"bid": 0.50, "ask": 0.52}}
    choose = lambda r: ("yes", 0.7, 0.1)  # noqa: E731
    now = research.simulate(s, market, rows, choose, (5, 5))
    late = research.simulate(s, market, rows, choose, (5, 5), delay=1)
    assert now["price"] == pytest.approx(0.53) and late["price"] == pytest.approx(0.63)
    assert now["pnl"] == pytest.approx(-now["contracts"] * 0.53 - now["fee"])
    stopped = research.simulate(s, market, rows, choose, (5, 5), exit_rule="stop50")
    assert stopped["exit"] == "stop50" and stopped["pnl"] > now["pnl"] and stopped["fee"] > now["fee"]


def test_v1_replay_matches_the_live_signal_gates():
    s = settings()
    row = {"ticker": "T", "minute": 5, "bid": 0.60, "ask": 0.62, "p1": 0.75}
    assert research.choose_v1(s, row)[0] == "yes"
    assert research.choose_v1(s, row | {"p1": 0.63}) is None  # edge too small
    assert research.choose_v1(s, row | {"bid": 0.50}) is None  # spread too wide


def test_backtest_engine_history_replay_unchanged():
    assert backtest.quote({"yes_bid": {"close_dollars": "0.1"}, "yes_ask": {"close_dollars": "0.2"}}) == (0.1, 0.2)


def test_engine_runs_v2_in_its_own_paper_book_at_minute_boundaries():
    open_ts = int(time.time()) - 302  # just after a minute boundary
    market = {"ticker": "KXBTC15M-TEST", "open_time": open_ts, "close_time": open_ts + 900,
              "floor_strike": 100.0, "volume_fp": "5000.00", "status": "active"}
    fake = FakeKalshi()
    base = fake.handler

    def handler(req):
        path = req.url.path.removeprefix("/trade-api/v2")
        if path == "/markets":
            return httpx.Response(200, json={"markets": [market]})
        if path == "/markets/trades":
            return httpx.Response(200, json={"trades": []})
        if path.startswith("/series/"):
            return httpx.Response(200, json={"series": {"fee_multiplier": 1}})
        return base(req)

    fake.handler = handler

    class Btc:
        ws_up = {"coinbase": False, "binance": False}
        candles = {}
        problems = staticmethod(lambda d: [])
        def price(self, source="coinbase", max_age=5): return 100.0
        def reference_at(self, ts): return 100.0
        def series(self):
            return list(candles(120, int(time.time() // 60 * 60) - 119 * 60).values())

    engine = Engine(settings(min_confidence=0.99), DB(":memory:"), client=fake.client(signer=False), btc=Btc())
    engine.strategy_v2 = {"weights": {"intercept": 1.0}, "config": {
        "features": "price", "min_edge": 0.01, "window": [2, 9], "band": [0.1, 0.9], "exit": "hold"}}

    async def go():
        await engine.step()
        await engine.step()

    asyncio.run(go())
    assert [t["mode"] for t in engine.db.rows("SELECT mode FROM trades")] == ["paper_v2"]
    assert engine.db.rows("SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 1
    assert engine.snapshot()["live_locked"]
