import time
import numpy as np
import pytest
from sniper.whales import compute_wallet_stats, compute_consensus, wilson_lb
from sniper.signals import Ctx, evaluate
from sniper.model import Composite, IsotonicCalibrator
from sniper.config import Config
from sniper.risk import Risk
from sniper.db import DB


# ------------------------------------------------------------- whale ranking
def rows(n, win_frac, price=0.5, size=100, asset_slug="btc-updown-15m-", legs=1, t0=1_760_000_000):
    out = []
    for i in range(n):
        w = i < int(n * win_frac)
        cost = price * size
        for leg in range(legs):
            out.append({"slug": f"{asset_slug}{i}", "conditionId": f"c{i}", "avgPrice": price, "totalBought": size,
                        "realizedPnl": (size - cost) if w else -cost, "timestamp": t0 + i * 900, "outcomeIndex": leg})
    return out


def test_wilson_penalises_small_samples():
    assert wilson_lb(5, 5) < wilson_lb(80, 100) < 0.9
    assert wilson_lb(0, 0) == 0


def test_ranking_uses_performance_not_size():
    skilled = compute_wallet_stats(rows(60, 0.65, size=20))            # tiny size, real edge
    whale_big = compute_wallet_stats(rows(60, 0.50, size=50_000))      # huge size, coin-flip
    lucky = compute_wallet_stats(rows(4, 1.0, size=100))               # 4/4 but unverified
    assert skilled["score"] > whale_big["score"]
    assert lucky["verified"] is False and lucky["score"] <= 10
    assert skilled["verified"] and skilled["wilson_lb"] > 0.5


def test_favourite_buyer_without_edge_ranks_low():
    # buys 90c favourites, wins 90% => ~zero ROI after cost: should not be treated as skilled
    st = compute_wallet_stats(rows(100, 0.90, price=0.90))
    edge = compute_wallet_stats(rows(100, 0.70, price=0.50))
    assert edge["score"] > st["score"]


def test_hedged_legs_count_as_one_market():
    r = rows(30, 0.5, legs=2)
    st = compute_wallet_stats(r)
    assert st["n"] == 30 and st["hedge_rate"] == 1.0


def test_non_updown_rows_ignored():
    st = compute_wallet_stats([{"slug": "will-x", "title": "Will X?", "conditionId": "z", "avgPrice": .5, "totalBought": 1, "realizedPnl": 1, "timestamp": 1}])
    assert st["n"] == 0


def T(wallet, idx, usd=300, side="BUY", ts=None, px=0.5):
    return {"wallet": wallet, "ts": ts or time.time(), "outcome_idx": idx, "side": side, "size": usd / px, "usd": usd, "price": px}


def test_consensus_direction_hedgers_and_unknown_wallets():
    q = {"a": 0.8, "b": 0.7, "h": 0.9}.get
    qf = lambda w: q(w) or 0.0
    c = compute_consensus([T("a", 0), T("b", 0, ts=time.time() + 30), T("zzz", 1, usd=99999)], qf)
    assert c["signal"] > 0 and c["up_wallets"] == 2 and c["down_wallets"] == 0        # unknown wallet has no influence
    assert c["independence"] == "independent"
    c2 = compute_consensus([T("h", 0), T("h", 1)], qf)
    assert c2["hedgers"] == 1 and c2["signal"] == 0                                    # hedger carries no direction
    t = time.time()
    c3 = compute_consensus([T("a", 0, ts=t), T("b", 0, ts=t + 0.5)], qf)
    assert c3["independence"] == "possibly-coordinated"
    c4 = compute_consensus([T("a", 1)], qf)
    assert c4["signal"] < 0


def test_consensus_decays_when_price_ran_away():
    qf = lambda w: 0.8
    near = compute_consensus([T("a", 0, px=0.50)], qf, ask_up=0.52)
    far = compute_consensus([T("a", 0, px=0.50)], qf, ask_up=0.70)
    assert far["signal"] < near["signal"]


# ------------------------------------------------------------- strategy
def candles(n=120, drift=0.0, price=100.0, t0=1_000_000 - 120 * 60):
    rng = np.random.default_rng(5)
    c, p = [], price
    for i in range(n):
        o = p; p = p * (1 + drift + rng.normal(0, 0.0004)); c.append([t0 + 60 * i, o, max(o, p) * 1.0002, min(o, p) * .9998, p, 100.0])
    return c


def mkctx(price=100.3, open_=100.0, rem=600, up=(0.48, 0.50), dn=(0.49, 0.51), whale_sig=0.0, **kw):
    end = 2_000_000
    cs = candles()
    base = dict(asset="BTC", slug="s", now=end - rem, start_ts=end - 900, end_ts=end, open_price=open_, price=price, candles=cs,
                up_bid=up[0], up_ask=up[1], dn_bid=dn[0], dn_ask=dn[1], up_depth_usd=500, dn_depth_usd=500, liquidity=5000,
                whale={"signal": whale_sig}, price_moves={60: .0005, 180: .001, 300: .0015}, short_sigma=5e-5)
    base.update(kw)
    return Ctx(**base)


def run(ctx, cfg=None):
    return evaluate(ctx, cfg or Config(), Composite(), IsotonicCalibrator())


def test_trades_only_with_positive_ev_after_fees():
    # price clearly above open, market still pricing 50/50 -> mispriced UP
    d = run(mkctx(price=100.35, rem=300))
    assert d.side == "UP" and d.ev > 0 and d.tradeable, d.reasons
    # market already priced it in (ask 0.95) -> no positive EV, must not trade
    d2 = run(mkctx(price=100.35, rem=300, up=(0.93, 0.95), dn=(0.04, 0.06)))
    assert not d2.tradeable and any("EV" in r or "ask" in r for r in d2.reasons)


def test_min_score_threshold_blocks():
    cfg = Config(min_score=99.0)
    d = run(mkctx(price=100.35, rem=300), cfg)
    assert not d.tradeable and any("score" in r for r in d.reasons)


def test_gates_spread_depth_stale_and_time():
    assert not run(mkctx(up=(0.30, 0.50))).tradeable                      # 20c spread
    assert any("depth" in r for r in run(mkctx(price=100.35, up_depth_usd=5, dn_depth_usd=5)).reasons)
    assert any("stale" in r for r in run(mkctx(price=100.35, book_age=30)).reasons)
    assert any("left" in r for r in run(mkctx(price=100.35, rem=10)).reasons)
    assert any("not accepting" in r for r in run(mkctx(accepting=False)).reasons)
    assert any("no price" in r for r in run(mkctx(open_=None)).reasons)


def test_last_minute_requires_distance_and_agreement():
    cfg = Config()
    # 90s left, price barely above open: too close to call -> blocked
    d = run(mkctx(price=100.01, rem=90, up=(0.48, 0.50), dn=(0.49, 0.51)), cfg)
    assert d.lastminute and not d.tradeable
    # 10s left: cutoff
    d = run(mkctx(price=100.5, rem=10), cfg)
    assert any("cutoff" in r or "left" in r for r in d.reasons) and not d.tradeable


def test_basis_gate():
    d = run(mkctx(price=100.35, rem=300, basis_bps=60))
    assert any("basis" in r for r in d.reasons) and not d.tradeable


def test_weights_change_component_contribution():
    c1 = Config(); c2 = Config(weights={"whale": 1.0, "momentum": 0, "inefficiency": 0, "technical": 0, "volume": 0})
    a = run(mkctx(whale_sig=0.9), c1); b = run(mkctx(whale_sig=0.9), c2)
    assert b.p_raw > a.p_raw


def test_probabilities_are_valid_and_symmetric_sides():
    d = run(mkctx(price=99.7, rem=300))
    assert 0 < d.p_up < 1 and d.side in ("DOWN", None) or d.p_up < 0.5


# ------------------------------------------------------------- risk
def mkrisk(**c):
    cfg = Config(**c); db = DB(":memory:")
    return Risk(db, cfg), db, cfg


def dec(ask=0.5, p=0.62, asset="BTC"):
    from sniper.signals import Decision
    return Decision(asset=asset, slug="s", side="UP", ask=ask, max_price=ask + .02, p_side=p, fee=0.0078)


def add_pos(db, i, asset="BTC", status="open", pnl=None, cost=10.0, mode="paper", settled=None):
    db.execute("INSERT INTO positions(key,mode,slug,asset,side,token,entry_price,shares,cost,fee,status,opened_ts,settled_ts,pnl) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (f"{mode}:{i}", mode, f"s{i}", asset, "UP", "t", .5, cost / .5, cost, 0.1, status, time.time(), settled, pnl))


def test_size_never_exceeds_caps_and_never_whole_balance():
    r, db, cfg = mkrisk(trade_amount=500.0)                                   # absurd configured amount
    usd, why = r.size(dec(), 1000.0, False, 10_000, 5)
    assert 0 < usd <= 1000 * cfg.max_balance_risk_pct / 100 + 1e-6, (usd, why)


def test_max_open_trades_and_exposure_and_daily_count():
    r, db, cfg = mkrisk(max_open_positions=2)
    add_pos(db, 1); add_pos(db, 2)
    assert r.size(dec(), 1000, False, 1e4, 5)[0] == 0
    r, db, cfg = mkrisk(max_exposure_per_asset=15.0)
    add_pos(db, 1, cost=10.0)
    usd, why = r.size(dec(), 1000, False, 1e4, 5)
    assert usd <= 5.5 and "exposure" in why or usd == 0
    r, db, cfg = mkrisk(max_trades_per_day=1)
    add_pos(db, 1, status="settled", pnl=1.0, settled=time.time())
    assert r.size(dec(), 1000, False, 1e4, 5)[0] == 0


def test_daily_loss_halts_and_blocks_sizing():
    r, db, cfg = mkrisk(max_daily_loss=20.0)
    add_pos(db, 1, status="settled", pnl=-12.0, settled=time.time())
    assert r.check_halt(False) is None
    add_pos(db, 2, status="settled", pnl=-9.0, settled=time.time())
    assert "daily loss" in r.check_halt(False)
    assert r.size(dec(), 1000, False, 1e4, 5)[0] == 0
    assert db.kv_get("halted")                                                # persisted across restarts


def test_kill_switch_blocks():
    r, db, cfg = mkrisk()
    r.set_kill(True)
    assert r.size(dec(), 1000, False, 1e4, 5)[0] == 0 and r.kill


def test_paper_balance_accounts_open_and_settled():
    r, db, cfg = mkrisk(start_balance=100.0)
    add_pos(db, 1, status="settled", pnl=5.0, settled=time.time())
    add_pos(db, 2, status="open", cost=10.0)
    assert r.paper_balance() == pytest.approx(100 + 5 - 10.1)
