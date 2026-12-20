import numpy as np
import pytest
from fastapi.testclient import TestClient
from sniper import backtest as bt
from sniper.config import Config, Env
from sniper.db import DB
from sniper.api import create_app
from sniper.engine import Engine
from sniper.model import Composite, IsotonicCalibrator

T0 = 1_760_000_100 // 900 * 900


def synth_db(n_markets=40, seed=1, planted_whale=True):
    """TEST FIXTURE ONLY: synthetic random-walk candles + contract prices + a wallet that is right in every market.
    Used to verify the engine's mechanics; its numbers are NOT performance claims."""
    rng = np.random.default_rng(seed)
    db = DB(":memory:")
    total_min = (n_markets + 4) * 15
    p, rows = 100.0, []
    for i in range(total_min):
        o = p; p = p * (1 + rng.normal(0, 0.0006)); rows.append(("BTC", 60, T0 - 3600 + 60 * i, o, max(o, p), min(o, p), p, 50.0))
    db.executemany("INSERT INTO candles VALUES(?,?,?,?,?,?,?,?)", rows)
    cd = {r[2]: r for r in rows}
    for k in range(n_markets):
        st = T0 + k * 900
        end = st + 900
        o, c = cd[st][3], cd[end - 60][6]
        outcome = "UP" if c >= o else "DOWN"
        db.execute("INSERT INTO markets(slug,asset,condition_id,up_token,down_token,start_ts,end_ts,outcome) VALUES(?,?,?,?,?,?,?,?)",
                   (f"btc-updown-15m-{st}", "BTC", f"c{k}", f"u{k}", f"d{k}", st, end, outcome))
        for s in range(st, end, 60):                                    # contract prior: weakly tracks price vs open
            px = cd[s][6]
            mid = float(np.clip(0.5 + (px / o - 1) * 40, 0.05, 0.95))
            db.execute("INSERT OR REPLACE INTO price_hist VALUES(?,?,?)", (f"u{k}", s, mid))
        if planted_whale:
            idx = 0 if outcome == "UP" else 1
            db.execute("INSERT INTO whale_trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (f"t{k}", "0xwhale", st + 30, f"c{k}", f"btc-updown-15m-{st}", "BTC", "x", "BUY", idx, 0.5, 200.0, 100.0))
    return db


def test_no_data_reports_honestly():
    r = bt.full_report(DB(":memory:"), Config())
    assert r["ok"] is False and "No historical data" in r["message"] and r["assumptions"]


def test_dataset_point_in_time_candles_and_skips():
    db = synth_db(10)
    ds = bt.build_dataset(db, Config())
    assert ds.items and ds.n_markets == 10
    for it in ds.items:
        c = it["ctx"]
        assert all(x[0] + 60 <= it["ts"] for x in c.candles)               # only fully closed candles
        assert c.price == c.candles[-1][4]
        assert it["ts"] == c.end_ts - it["remaining"]


def test_wallet_quality_is_walk_forward():
    db = synth_db(40)
    cfg = Config()
    ds = bt.build_dataset(db, cfg, min_resolved=10)
    early = [i for i in ds.items if i["slug"].endswith(str(T0))]            # first market: wallet has no prior record
    assert early and all(i["ctx"].whale["up_wallets"] + i["ctx"].whale["down_wallets"] == 0 for i in early)
    late = [i for i in ds.items if i["slug"].endswith(str(T0 + 39 * 900)) and i["remaining"] <= 840]
    assert late and any(i["ctx"].whale["up_wallets"] + i["ctx"].whale["down_wallets"] == 1 for i in late)
    # the current market's OWN outcome must not leak: whale 'trade' at st+30 is only visible after that ts
    first_cp = [i for i in ds.items if i["slug"].endswith(str(T0 + 39 * 900)) and i["remaining"] == 840][0]
    assert first_cp["ctx"].now == T0 + 39 * 900 + 60


def test_summarize_metrics_math():
    mk = lambda pnl, win, ts, asset="BTC", score=60, rem=300: {"ts": ts, "asset": asset, "side": "UP", "win": win, "pnl": pnl, "stake": 10.0, "score": score, "remaining": rem, "ask": .5, "p_side": .6, "whale_wallets": 0}
    trades = [mk(8, True, 1), mk(-10, False, 2), mk(-10, False, 3), mk(8, True, 4, "SOL", 80, 120)]
    ds = bt.Dataset(); ds.n_markets = 4
    r = bt.summarize("x", trades, ds)
    assert r["trades"] == 4 and r["win_rate"] == 0.5 and r["total_pnl"] == -4.0 and r["roi"] == pytest.approx(-0.1)
    assert r["avg_profit_per_trade"] == 8 and r["avg_loss_per_trade"] == -10
    assert r["max_drawdown"] == 20.0                                        # equity 8,-2,-12,-4: peak 8 -> trough -12
    assert r["by_asset"]["SOL"]["trades"] == 1 and "60-70" in r["by_confidence"] and "120" in r["by_time_remaining"]


def test_full_report_runs_all_strategies_and_benchmark():
    db = synth_db(60)
    r = bt.full_report(db, Config(min_score=30, min_edge=0.0))
    assert r["ok"] and set(r["strategies"]) >= {"combined", "whale_only", "technical_only", "flash_only", "market_favorite_benchmark"}
    for s in r["strategies"].values():
        if s["trades"]:
            assert 0 <= s["win_rate"] <= 1 and s["max_drawdown"] >= 0
    assert r["strategies"]["whale_only"]["trades"] > 0                     # planted wallet should produce whale-driven trades
    assert r["assumptions"]


def test_one_trade_per_market_and_deterministic():
    db = synth_db(30)
    ds = bt.build_dataset(db, Config())
    cfg = Config(min_score=20, min_edge=-1.0)
    a = bt.run_strategy(ds, cfg, Composite(), IsotonicCalibrator()); b = bt.run_strategy(ds, cfg, Composite(), IsotonicCalibrator())
    assert a["trades"] <= ds.n_markets and a == b


def test_optimizer_reports_out_of_sample():
    db = synth_db(80)
    r = bt.optimize_weights(db, Config(min_score=30, min_edge=0.0), iters=15)
    assert r["ok"] and "test" in r["optimized"] and r["train_markets"] > r["test_markets"] > 0 and "warning" in r


# ---------------------------------------------------------------- API
def client(token=""):
    env = Env(); env.db_path = ":memory:"; env.dashboard_token = token; env.host = "127.0.0.1"
    eng = Engine(env, Config(), DB(":memory:"))
    return TestClient(create_app(env, eng, run_engine=False)), eng


def test_api_open_on_loopback_without_token_and_controls_work():
    c, eng = client()
    assert c.get("/api/health").json()["ok"]
    s = c.get("/api/state").json()
    assert s["mode"] == "paper" and s["exec_kind"] == "paper" and s["running"] is False
    assert c.post("/api/control/start").json()["ok"] and eng.cfg.running
    assert c.post("/api/control/stop").json()["ok"] and not eng.cfg.running
    assert c.post("/api/control/mode", json={"mode": "semi"}).json()["exec_kind"] == "paper"
    assert c.post("/api/control/mode", json={"mode": "nope"}).status_code == 400
    assert c.put("/api/config", json={"min_score": 72, "running": True}).json()["changed"] == ["min_score"]     # 'running' not settable here
    assert not eng.cfg.running
    r = c.post("/api/control/kill").json()
    assert r["ok"] and eng.risk.kill


def test_api_requires_token_when_configured():
    c, _ = client("s3cret")
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/control/start").status_code == 401
    assert c.get("/api/state", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/api/state", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    with pytest.raises(Exception):
        with c.websocket_connect("/ws?token=bad"):
            pass
    with c.websocket_connect("/ws?token=s3cret") as ws:
        assert "markets" in ws.receive_json()


def test_live_mode_switch_needs_explicit_confirmation():
    c, eng = client()
    eng.env.live_trading_enabled = True; eng.env.private_key = "0x1"
    assert c.post("/api/control/mode", json={"mode": "auto"}).status_code == 409
    assert eng.cfg.mode == "paper"
    assert c.post("/api/control/mode", json={"mode": "auto", "confirm": "LIVE"}).json()["exec_kind"] == "live"


def test_api_backtest_empty():
    c, _ = client()
    assert c.post("/api/backtest/run").json()["ok"] is False
