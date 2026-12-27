"""Offline tests. The Kalshi exchange here is a fake built from the SDK's field names."""
import asyncio
import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from sniper import backtest, signals, stats
from sniper.api import create_app
from sniper.config import Settings
from sniper.db import DB
from sniper.engine import Engine, pick_market
from sniper.execution import Executor
from sniper.indicators import Candle, analyse, ema, rsi
from sniper.kalshi import KalshiClient, MarketStream, OrderBook, Signer
from sniper.risk import RiskManager
from sniper.whale import WhaleTracker

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption())


class FakeKalshi:
    def __init__(self):
        self.book = {"yes_dollars": [["0.5000", "300.00"]], "no_dollars": [["0.4800", "300.00"]]}
        self.orders, self.posts = [], 0
        self.post_behaviour = "fill"
        self.result = ""

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/trade-api/v2")
        if path.endswith("/orderbook"):
            return httpx.Response(200, json={"orderbook_fp": self.book})
        if path == "/portfolio/balance":
            return httpx.Response(200, json={"balance_dollars": "100.0000"})
        if path == "/portfolio/positions":
            return httpx.Response(200, json={"market_positions": []})
        if path == "/portfolio/events/orders" and req.method == "POST":
            self.posts += 1
            body = json.loads(req.content)
            if self.post_behaviour == "reject":
                return httpx.Response(400, json={"error": "nope"})
            self.orders.append({"order_id": "o1", "client_order_id": body["client_order_id"],
                                "fill_count_fp": body["count"], "body": body, "status": "executed"})
            if self.post_behaviour == "timeout":
                raise httpx.ReadTimeout("lost response", request=req)
            return httpx.Response(201, json={"order_id": "o1", "fill_count": body["count"],
                                             "remaining_count": "0.00", "ts_ms": 1})
        if path == "/portfolio/orders":
            return httpx.Response(200, json={"orders": self.orders})
        if path == "/portfolio/fills":
            o = self.orders[0]
            yes = float(o["body"]["price"])
            return httpx.Response(200, json={"fills": [{
                "count_fp": o["fill_count_fp"], "yes_price_dollars": f"{yes:.4f}",
                "no_price_dollars": f"{1 - yes:.4f}", "fee_cost": "0.1600"}]})
        if path.startswith("/markets/"):
            return httpx.Response(200, json={"market": {
                "result": self.result, "status": "finalized" if self.result else "active"}})
        return httpx.Response(404, json={})

    def client(self, signer=True):
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return KalshiClient("https://x.test/trade-api/v2", Signer("kid", PEM) if signer else None, http)


def settings(**kw):
    return Settings(paper_latency_ms=0, db_path=":memory:", **kw)


def make(mode_live=False):
    s = settings(live_trading_enabled=mode_live)
    db, fake = DB(":memory:"), FakeKalshi()
    return s, db, fake, Executor(s, db, RiskManager(s, db), fake.client())


def sig(ticker="T1", side="yes", ask=0.52):
    return signals.Signal(ticker, "UP" if side == "yes" else "DOWN", side, 0.7, 0.7, ask, 0.1,
                          signals.size_order(5, ask, 0.07), True)


def add_settled(db, i, pnl, mode="paper", at=None):
    db.insert_trade(mode=mode, ticker=f"S{i}", side="yes", client_order_id=f"c{i}{mode}", status="settled",
                    requested=9, limit_price=0.5, signal_price=0.5, contracts=9, entry_price=0.5,
                    pnl=pnl, settled_at=at or time.time() + i * 0.001)


def test_signature_covers_timestamp_method_and_path_without_query():
    h = Signer("kid", PEM).headers("get", "https://h/trade-api/v2/markets?limit=1")
    KEY.public_key().verify(
        base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]),
        (h["KALSHI-ACCESS-TIMESTAMP"] + "GET/trade-api/v2/markets").encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())


def test_orderbook_asks_come_from_opposite_bids():
    b = OrderBook()
    b.load([["0.40", "10"], ["0.45", "5"]], [["0.50", "7"]])
    assert b.best_bid("yes") == 0.45 and b.best_ask("yes") == 0.50
    assert b.best_ask("no") == 0.55
    b.apply_delta("no", "0.50", "-7")
    assert b.best_ask("yes") is None


def test_websocket_snapshot_delta_and_gap():
    got = []
    st = MarketStream("wss://x/trade-api/ws/v2", Signer("k", PEM), got.append)
    st.watch("T")
    st.handle({"type": "orderbook_snapshot", "sid": 1, "seq": 1,
               "msg": {"market_ticker": "T", "yes_dollars_fp": [["0.4000", "10.00"]]}})
    st.handle({"type": "orderbook_delta", "sid": 1, "seq": 2,
               "msg": {"market_ticker": "T", "side": "no", "price_dollars": "0.4500", "delta_fp": "3.00"}})
    # NO levels arrive on the YES scale: 0.45 is an offer to sell YES at 0.45
    assert st.book.best_ask("yes") == 0.45 and st.book.best_bid("no") == 0.55
    st.handle({"type": "trade", "sid": 2, "seq": 1, "msg": {"market_ticker": "T", "trade_id": "a"}})
    assert got[0]["ticker"] == "T"
    with pytest.raises(ConnectionError):
        st.handle({"type": "orderbook_delta", "sid": 1, "seq": 4, "msg": {"market_ticker": "T"}})


def test_indicators():
    assert ema([1, 1, 1, 1], 3) == 1
    assert rsi(list(range(30))) == 100
    assert rsi([5] * 30) == 50
    assert analyse([], 1.0) is None


def test_fair_probability_behaves():
    at = signals.fair_probability(100, 100, 0.001, 600)
    assert at == pytest.approx(0.5)
    above = signals.fair_probability(100.2, 100, 0.001, 600)
    assert 0.5 < above < signals.fair_probability(100.2, 100, 0.001, 120) < 1


def test_fees_and_sizing_never_exceed_stake():
    assert signals.taker_fee(10, 0.5, 0.07) == 0.175
    assert signals.taker_fee(3, 0.37, 0.07) == 0.049
    for cents in range(10, 91):
        p = cents / 100
        n = signals.size_order(5, p, 0.07)
        assert n * p + signals.taker_fee(n, p, 0.07) <= 5 + 1e-9


def test_evaluate_blocks_illiquid_and_late():
    s = settings()
    book = OrderBook()
    book.load([["0.50", "300"]], [["0.48", "300"]])
    f = dict.fromkeys(signals.WEIGHTS, 0.0) | {"base": signals.logit(0.68)}
    good = signals.evaluate(s, ticker="T", f=f, book=book, seconds_left=400, volume=1000)
    assert good.tradable and good.direction == "UP", good.blockers
    assert "outside entry time window" in signals.evaluate(
        s, ticker="T", f=f, book=book, seconds_left=30, volume=1000).blockers
    book.load([["0.30", "3"]], [["0.48", "3"]])
    bad = signals.evaluate(s, ticker="T", f=f, book=book, seconds_left=400, volume=1000)
    assert {"spread too wide", "not enough depth"} <= set(bad.blockers)


def test_three_losses_pause_until_resume():
    s, db = settings(), DB(":memory:")
    risk = RiskManager(s, db)
    for i in range(3):
        add_settled(db, i, -1.0)
    assert any("consecutive" in r for r in risk.check("paper", 5))
    assert risk.check("live", 5) == []
    time.sleep(0.01)
    risk.resume("paper")
    assert risk.check("paper", 5) == []


def test_daily_loss_limit_includes_the_next_order():
    s, db = settings(max_consecutive_losses=99), DB(":memory:")
    risk = RiskManager(s, db)
    add_settled(db, 1, -5.0)
    add_settled(db, 2, -5.0)
    assert risk.check("paper", 5.0) == []
    add_settled(db, 3, -0.5)
    assert any("daily loss" in r for r in risk.check("paper", 5.0))


def test_emergency_stop_persists():
    s, db = settings(), DB(":memory:")
    RiskManager(s, db).set_stop(True)
    assert RiskManager(s, db).check("paper", 1)


def test_stake_ceiling_is_enforced():
    with pytest.raises(ValueError):
        settings(stake_usd=100).validate()


def test_paper_fill_records_slippage_fees_and_blocks_duplicates():
    s, db, fake, ex = make()
    fake.book["no_dollars"] = [["0.4700", "300.00"]]  # ask moved 0.52 -> 0.53
    close = time.time() - 1
    assert asyncio.run(ex.execute("paper", sig(), close))["ok"]
    t = db.rows("SELECT * FROM trades")[0]
    assert t["status"] == "open" and t["entry_price"] == pytest.approx(0.53)
    assert t["slippage"] == pytest.approx(0.01) and t["fees"] > 0
    assert t["contracts"] * t["entry_price"] + t["fees"] <= 5
    assert asyncio.run(ex.execute("paper", sig(), close))["reason"] == "already entered this market"
    fake.result = "no"
    asyncio.run(ex.settle())
    t = db.rows("SELECT * FROM trades")[0]
    assert t["pnl"] == pytest.approx(-(t["contracts"] * 0.53 + t["fees"]))


def test_paper_order_does_not_fill_past_limit():
    s, db, fake, ex = make()
    fake.book["no_dollars"] = [["0.4000", "300.00"]]
    asyncio.run(ex.execute("paper", sig(), time.time() + 60))
    assert db.rows("SELECT status FROM trades")[0]["status"] == "unfilled"


@pytest.mark.parametrize("side,wire_side,wire_price,entry", [("yes", "bid", "0.5300", 0.53), ("no", "ask", "0.4700", 0.53)])
def test_live_order_wire_format_and_verified_fill(side, wire_side, wire_price, entry):
    s, db, fake, ex = make(True)
    assert asyncio.run(ex.execute("live", sig(side=side), time.time() + 60))["ok"]
    body = fake.orders[0]["body"]
    assert (body["side"], body["price"], body["time_in_force"]) == (wire_side, wire_price, "immediate_or_cancel")
    t = db.rows("SELECT * FROM trades")[0]
    assert t["status"] == "open" and t["entry_price"] == pytest.approx(entry) and t["fees"] == 0.16


def test_lost_response_is_reconciled_without_resubmitting():
    s, db, fake, ex = make(True)
    fake.post_behaviour = "timeout"
    asyncio.run(ex.execute("live", sig(), time.time() + 60))
    assert db.rows("SELECT status FROM trades")[0]["status"] == "unknown"
    blocked = asyncio.run(ex.execute("live", sig("T2"), time.time() + 60))
    assert "unverified" in blocked["reason"]
    asyncio.run(ex.reconcile())
    assert db.rows("SELECT status FROM trades")[0]["status"] == "open"
    assert fake.posts == 1


def test_rejected_order_and_live_disabled():
    s, db, fake, ex = make(True)
    fake.post_behaviour = "reject"
    asyncio.run(ex.execute("live", sig(), time.time() + 60))
    assert db.rows("SELECT status FROM trades")[0]["status"] == "rejected"
    s2, db2, fake2, ex2 = make(False)
    assert "LIVE_TRADING_ENABLED" in asyncio.run(ex2.execute("live", sig(), time.time() + 60))["reason"]
    assert fake2.posts == 0


def test_stop_pressed_during_live_account_checks_blocks_the_order():
    s, db, fake, ex = make(True)
    base = fake.handler

    def handler(req):
        if req.url.path.endswith("/portfolio/balance"):
            ex.risk.set_stop(True)
        return base(req)

    fake.handler = handler
    ex.client = fake.client()
    assert "emergency stop" in asyncio.run(ex.execute("live", sig(), time.time() + 60))["reason"]
    assert fake.posts == 0


def test_balance_is_read_from_the_markets_shard_and_reads_use_the_read_host():
    hosts = []

    def handler(req):
        hosts.append((req.method, req.url.host))
        return httpx.Response(200, json={"balance_dollars": "100.00", "balance_breakdown": [
            {"exchange_index": 0, "balance": "98.00"}, {"exchange_index": 2, "balance": "2.00"}]})

    client = KalshiClient("https://read.test", Signer("k", PEM),
                          httpx.AsyncClient(transport=httpx.MockTransport(handler)), trade_url="https://trade.test")
    assert asyncio.run(client.balance(2)) == 2 and asyncio.run(client.balance()) == 100
    asyncio.run(client.cancel_order("o", "T"))
    assert hosts == [("GET", "read.test"), ("GET", "read.test"), ("DELETE", "trade.test")]


def test_whale_flow_and_follow_through():
    db = DB(":memory:")
    w = WhaleTracker(db, 500)
    w.reset("T")
    for i in range(3):
        big = w.add({"trade_id": str(i), "ticker": "T", "taker_outcome_side": "yes", "count_fp": "2000.00",
                     "yes_price_dollars": "0.6000", "no_price_dollars": "0.4000", "ts": time.time()})
        assert big["notional"] == 1200
    assert w.add({"trade_id": "0", "ticker": "T", "taker_side": "yes"}) is None
    summary = w.summary()
    assert summary["repeated_buying"] == "UP" and summary["flow"] > 0
    w.close_market("T", 1)
    db.execute("UPDATE market_outcomes SET result='yes'")
    assert w.follow_through() == {"markets": 1, "matched": 1, "rate": 1.0}


def test_drawdown():
    r = stats.summarize([2, -3, -1, 5])
    assert (r["max_drawdown"], r["net_pnl"], r["win_rate"]) == (4, 3, 0.5)


def test_pick_market_takes_current_window():
    def m(a, b):
        return {"open_time": a, "close_time": b}
    assert pick_market([m(0, 50), m(90, 200), m(200, 300)], 100)["close_time"] == 200


def candles(n, start=0, price=100.0):
    return {start + i * 60: Candle(start + i * 60, price, price * 1.0005, price * 0.9995,
                                   price * (1 + 0.0003 * (i % 2)), 1) for i in range(n)}


def test_backtest_has_no_lookahead():
    data = candles(300)
    a = backtest.snapshot_at(data, 200 * 60)
    data[200 * 60] = Candle(200 * 60, 1e6, 1e6, 1e6, 1e6, 1e6)
    assert backtest.snapshot_at(data, 200 * 60) == a


def test_backtest_pnl_uses_quoted_ask_plus_slippage_and_fee():
    data = candles(300)
    open_ts = 180 * 60
    data.update(candles(120, open_ts, price=100.1))  # BTC rises after the open
    market = {"open_time": open_ts, "close_time": open_ts + 900, "result": "yes",
              "floor_strike": data[open_ts - 60].typical}
    quotes = [{"end_period_ts": open_ts + 300, "yes_bid": {"close_dollars": "0.70"},
               "yes_ask": {"close_dollars": "0.72"}}]
    t = backtest.simulate_market(settings(), market, quotes, data, 5, 1.0)
    assert t["side"] == "yes" and t["price"] == pytest.approx(0.73)
    assert t["pnl"] == pytest.approx(t["contracts"] * 0.27 - t["fee"])


def test_dashboard_auth_controls_and_live_gate():
    s = settings(dashboard_password="pw")
    engine = Engine(s, DB(":memory:"), client=FakeKalshi().client(signer=False))
    head = {"X-Requested-With": "sniper"}
    with TestClient(create_app(engine, run_engine=False)) as c:
        assert c.get("/api/state").status_code == 401
        c.auth = ("u", "pw")
        assert c.get("/api/state").json()["mode"] == "paper"
        assert c.post("/api/stop").status_code == 403
        r = c.post("/api/mode", json={"mode": "live", "confirm": "ENABLE LIVE TRADING"}, headers=head)
        assert r.status_code == 400 and engine.mode == "paper"
        assert c.post("/api/stop", headers=head).json()["stopped"]
        assert engine.risk.stopped
        token = c.get("/api/ws-token").json()["token"]
        with c.websocket_connect(f"/ws?token={token}") as ws:
            assert ws.receive_json()["emergency_stop"] is True


def test_no_password_rejects_foreign_host_names():
    engine = Engine(settings(), DB(":memory:"), client=FakeKalshi().client(signer=False))
    with TestClient(create_app(engine, run_engine=False), base_url="http://evil.example") as c:
        assert c.get("/api/state").status_code == 403


def test_engine_full_step_places_one_paper_trade():
    """Scan -> book -> tape -> indicators -> signal -> risk -> simulated fill."""
    now = time.time()
    open_ts = int(now) - 300
    fake = FakeKalshi()
    market = {"ticker": "KXBTC15M-TEST", "open_time": open_ts, "close_time": open_ts + 900,
              "floor_strike": 100.0, "volume_fp": "5000.00"}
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
    s = settings(min_confidence=0.55, max_market_disagreement=0.6)

    class Btc:
        ws_up = {"coinbase": False, "binance": False}
        def price(self, source="coinbase", max_age=5): return 100.3
        def divergence(self): return 0.0
        def problems(self, max_divergence): return []
        candles = {}
        def reference_at(self, ts): return 100.0
        def series(self):
            return list(candles(120, int(now // 60 * 60) - 119 * 60).values())

    engine = Engine(s, DB(":memory:"), client=fake.client(signer=False), btc=Btc())

    engine.strategy_v2 = None  # isolate the existing strategy from whatever model file is present

    async def go():
        await engine.step()
        await engine.step()

    asyncio.run(go())
    trades = engine.db.rows("SELECT * FROM trades")
    assert len(trades) == 1 and trades[0]["status"] == "open", (engine.status, engine.signal)
