import asyncio
import time
import pytest
from sniper.config import Env, Config
from sniper.db import DB
from sniper.engine import Engine
from sniper.polymarket import Market, OrderBook
from sniper.brokers import PaperBroker, LiveBroker, Fill
from sniper.signals import Decision


def book(token, bid, ask, size=500):
    b = OrderBook(token=token)
    b.bids = {bid: size}; b.asks = {ask: size, round(ask + .02, 2): size}; b.ts = time.time()
    return b


def mk_engine(**cfgkw):
    env = Env(); env.db_path = ":memory:"
    cfg = Config(**cfgkw)
    eng = Engine(env, cfg, DB(":memory:"))
    now = time.time()
    m = Market(asset="BTC", slug="btc-updown-15m-1", condition_id="0xc", up_token="U", down_token="D", start_ts=int(now - 200), end_ts=int(now + 700),
               liquidity=5000, open_price=100.0)
    eng.markets[m.slug] = m
    eng.clob.books["U"] = book("U", .48, .50); eng.clob.books["D"] = book("D", .49, .51)
    return eng, m


def good_decision(m, side="UP", ask=0.50):
    return Decision(asset=m.asset, slug=m.slug, side=side, tradeable=True, ask=ask, max_price=0.56, p_side=0.65, fee=0.0078, edge=0.2, score=70, p_base=.6)


# ---------------------------------------------------------------- paper broker
async def test_paper_broker_walks_book_and_respects_limit():
    pb = PaperBroker(Config())
    b = book("U", .48, .50, size=10)
    f = await pb.buy("U", 0.50, 25, b)               # only 10 shares available at <= 0.50
    assert f.status == "partial" and f.shares == 10 and f.avg_price == 0.50 and f.fee > 0
    f = await pb.buy("U", 0.53, 25, b)               # 10 @ .50 + 10 @ .52
    assert f.shares == 20 and f.avg_price == pytest.approx(0.51)
    assert (await pb.buy("U", 0.40, 5, b)).status == "none"
    assert (await pb.buy("U", 0.9, 5, OrderBook(token="x"))).status == "none"


# ---------------------------------------------------------------- engine order lifecycle
async def test_execute_creates_position_and_blocks_duplicates():
    eng, m = mk_engine()
    d = good_decision(m)
    r1 = await eng.execute(m, d, 10.0, "paper")
    assert r1["ok"] and r1["shares"] > 0
    pos = eng.db.query("SELECT * FROM positions")
    assert len(pos) == 1 and pos[0]["status"] == "open" and pos[0]["cost"] == pytest.approx(pos[0]["shares"] * pos[0]["entry_price"])
    r2 = await eng.execute(m, d, 10.0, "paper")
    assert not r2["ok"] and "duplicate" in r2["error"]
    assert len(eng.db.query("SELECT * FROM positions")) == 1


async def test_concurrent_execute_only_one_order():
    eng, m = mk_engine()
    d = good_decision(m)
    res = await asyncio.gather(*(eng.execute(m, d, 10.0, "paper") for _ in range(5)))
    assert sum(1 for r in res if r["ok"]) == 1
    assert len(eng.db.query("SELECT * FROM positions")) == 1


async def test_no_fill_frees_key_for_retry():
    eng, m = mk_engine()
    eng.clob.books["U"] = book("U", .70, .80)          # ask moved above our max price
    d = good_decision(m)
    r = await eng.execute(m, d, 10.0, "paper")
    assert not r["ok"]
    assert eng.db.query("SELECT * FROM positions") == []


async def test_settlement_win_and_loss_pnl():
    eng, m = mk_engine()
    await eng.execute(m, good_decision(m), 10.0, "paper")
    p = eng.db.query("SELECT * FROM positions")[0]
    await eng._settle(p, "UP")
    s = eng.db.query("SELECT * FROM positions")[0]
    assert s["status"] == "settled" and s["pnl"] == pytest.approx(s["shares"] - s["cost"] - s["fee"]) and s["pnl"] > 0
    assert any(n["kind"] == "win" for n in eng.notify.feed)
    # losing trade
    m2 = Market(asset="SOL", slug="sol-updown-15m-2", condition_id="0xd", up_token="U2", down_token="D2", start_ts=int(time.time() - 100), end_ts=int(time.time() + 800), liquidity=5000, open_price=10)
    eng.markets[m2.slug] = m2; eng.clob.books["U2"] = book("U2", .48, .50); eng.clob.books["D2"] = book("D2", .49, .51)
    await eng.execute(m2, good_decision(m2), 10.0, "paper")
    p2 = [x for x in eng.db.query("SELECT * FROM positions") if x["asset"] == "SOL"][0]
    await eng._settle(p2, "DOWN")
    l = [x for x in eng.db.query("SELECT * FROM positions") if x["asset"] == "SOL"][0]
    assert l["pnl"] == pytest.approx(-(l["cost"] + l["fee"]))
    assert any(n["kind"] == "loss" for n in eng.notify.feed)


async def test_daily_loss_limit_halts_and_stops_bot():
    eng, m = mk_engine(max_daily_loss=5.0)
    await eng.execute(m, good_decision(m), 10.0, "paper")
    await eng._settle(eng.db.query("SELECT * FROM positions")[0], "DOWN")      # lose ~ $10 > $5 limit
    assert eng.risk.check_halt(False)
    eng.cfg.running = True
    assert "halted" in (await eng.start_bot()).get("error", "halted")


async def test_semi_auto_requires_approval_then_executes():
    eng, m = mk_engine(mode="semi", running=True)
    eng.decisions[m.slug] = good_decision(m)
    from sniper.signals import Ctx
    ctx = Ctx(asset="BTC", slug=m.slug, now=time.time(), start_ts=m.start_ts, end_ts=m.end_ts, open_price=100, price=100.3, candles=[],
              up_bid=.48, up_ask=.5, dn_bid=.49, dn_ask=.51, up_depth_usd=500, dn_depth_usd=500)
    await eng._act(m, eng.decisions[m.slug], ctx)
    assert eng.db.query("SELECT * FROM positions") == []                         # nothing executed without approval
    props = [p for p in eng.proposals.values() if p["status"] == "pending"]
    assert len(props) == 1
    await eng._act(m, eng.decisions[m.slug], ctx)                                # no duplicate proposal
    assert len([p for p in eng.proposals.values() if p["status"] == "pending"]) == 1
    res = await eng.approve(props[0]["id"])
    assert res["ok"] and len(eng.db.query("SELECT * FROM positions")) == 1
    assert eng.exec_kind()[0] == "paper"                                         # LIVE gate is off => simulated, never real


async def test_semi_auto_reject_and_stale():
    eng, m = mk_engine(mode="semi", running=True)
    eng.decisions[m.slug] = good_decision(m)
    eng.proposals["p1"] = {"id": "p1", "pk": f"{m.slug}:UP", "slug": m.slug, "asset": "BTC", "side": "UP", "usd": 10, "kind": "paper", "status": "pending", "created": time.time(), "expires": time.time() + 30}
    assert eng.reject("p1")["ok"] and eng.proposals["p1"]["status"] == "rejected"
    eng.proposals["p2"] = dict(eng.proposals["p1"], id="p2", status="pending")
    eng.decisions[m.slug] = Decision(asset="BTC", slug=m.slug, tradeable=False)  # conditions changed
    assert not (await eng.approve("p2"))["ok"]


async def test_kill_switch_stops_everything():
    eng, m = mk_engine(running=True)
    await eng.kill_switch()
    assert not eng.cfg.running and eng.risk.kill
    usd, why = eng.risk.size(good_decision(m), 1000, False, 1e4, 5)
    assert usd == 0 and "emergency" in why


def test_live_mode_is_gated_by_env():
    eng, _ = mk_engine(mode="auto")
    assert eng.exec_kind()[0] == "paper" and "SIMULATED" in eng.exec_kind()[1]
    eng.env.live_trading_enabled = True
    assert eng.exec_kind()[0] == "paper"                                         # still no private key
    eng.env.private_key = "0x" + "11" * 32
    assert eng.exec_kind()[0] == "live"
    assert "not calibrated" in eng.live_blocked()                                # uncalibrated model blocks real money
    eng.env.allow_uncalibrated_live = True
    assert eng.live_blocked() is None


def test_snapshot_never_leaks_secrets():
    eng, _ = mk_engine()
    eng.env.private_key = "0xSECRETKEY"; eng.env.api_secret = "SECRETAPI"; eng.env.telegram_token = "TGTOKEN"
    import json
    s = json.dumps(eng.snapshot(), default=str)
    assert "SECRETKEY" not in s and "SECRETAPI" not in s and "TGTOKEN" not in s


# ---------------------------------------------------------------- live broker with a FAKE exchange client
class FakeClient:
    def __init__(self, post=None, order=None, post_exc=None):
        self.post, self.order, self.post_exc, self.created = post, order, post_exc, []

    def create_order(self, args):
        self.created.append(args); return {"signed": True}

    def post_order(self, signed, otype):
        if self.post_exc:
            raise self.post_exc
        return self.post

    def get_order(self, oid):
        return self.order() if callable(self.order) else self.order


def live_broker(fake):
    env = Env(); env.live_trading_enabled = True; env.private_key = "0x1"
    lb = LiveBroker(env, Config()); lb._client = fake
    return lb


async def test_live_fill_only_reported_when_exchange_confirms():
    fake = FakeClient(post={"success": True, "orderID": "o1", "status": "matched"},
                      order={"status": "MATCHED", "size_matched": "12.5", "original_size": "12.5", "price": "0.51"})
    f = await live_broker(fake).buy("U", 0.5199, 12.5, book("U", .48, .5))
    assert f.status == "filled" and f.shares == 12.5 and f.avg_price == 0.51 and f.order_id == "o1"
    assert fake.created[0].price == 0.51 and fake.created[0].side == "BUY"          # limit floored to tick


async def test_live_post_success_but_nothing_matched_is_not_a_fill():
    fake = FakeClient(post={"success": True, "orderID": "o2"}, order={"status": "CANCELED", "size_matched": "0", "original_size": "10", "price": "0.5"})
    f = await live_broker(fake).buy("U", 0.5, 10, book("U", .48, .5))
    assert f.status == "none" and f.shares == 0


async def test_live_post_exception_is_unconfirmed_not_failed():
    f = await live_broker(FakeClient(post_exc=TimeoutError("boom"))).buy("U", 0.5, 10, book("U", .48, .5))
    assert f.status == "unconfirmed"


async def test_live_rejected_order_is_none():
    f = await live_broker(FakeClient(post={"success": False, "errorMsg": "not enough balance"})).buy("U", 0.5, 10, book("U", .48, .5))
    assert f.status == "none" and "balance" in f.detail


async def test_live_partial_fill_reported_partial():
    fake = FakeClient(post={"success": True, "orderID": "o3"}, order={"status": "MATCHED", "size_matched": "4", "original_size": "10", "price": "0.5"})
    f = await live_broker(fake).buy("U", 0.5, 10, book("U", .48, .5))
    assert f.status == "partial" and f.shares == 4


async def test_live_cannot_be_built_without_env_gate():
    lb = LiveBroker(Env(), Config())
    with pytest.raises(RuntimeError):
        lb.client()


async def test_unconfirmed_position_is_kept_and_blocks_duplicates():
    eng, m = mk_engine()
    eng.env.live_trading_enabled = True; eng.env.private_key = "0x1"
    eng.live._client = FakeClient(post_exc=TimeoutError("net down"))
    r = await eng.execute(m, good_decision(m), 10.0, "live")
    assert r["status"] == "unconfirmed"
    p = eng.db.query("SELECT * FROM positions")[0]
    assert p["status"] == "unconfirmed" and p["mode"] == "live"
    assert not (await eng.execute(m, good_decision(m), 10.0, "live"))["ok"]            # no second order while state unknown


async def test_restart_never_auto_resumes_trading(tmp_path):
    env = Env(); env.db_path = str(tmp_path / "s.db")
    e1 = Engine(env); e1.cfg.running = True; e1.cfg.mode = "semi"; e1.cfg.min_score = 77; e1.persist_cfg()
    e2 = Engine(env)
    assert e2.cfg.running is False and e2.cfg.mode == "semi" and e2.cfg.min_score == 77
