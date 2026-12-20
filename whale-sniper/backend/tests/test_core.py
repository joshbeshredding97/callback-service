import math
import numpy as np
import pytest
from sniper import indicators as ind
from sniper.model import baseline_p_up, IsotonicCalibrator, fit_logistic, Composite, fit_composite
from sniper.util import taker_fee_per_share, window_start
from sniper.polymarket import OrderBook, parse_gamma_market, parse_trade, ClobStream
from sniper.config import Config


# ---------------- indicators
def test_rsi_extremes():
    assert ind.rsi(np.arange(1, 60, dtype=float)) == 100.0
    assert ind.rsi(np.arange(60, 1, -1, dtype=float)) < 1.0
    assert ind.rsi(np.ones(5)) == 50.0


def test_ema_no_lookahead():
    x = np.cumsum(np.random.default_rng(1).normal(size=100)) + 100
    a = ind.ema(x[:60], 9)
    b = ind.ema(x, 9)[:60]
    assert np.allclose(a, b)          # values at i never depend on data after i


def test_macd_bollinger_vwap_sane():
    c = np.linspace(100, 110, 60)
    line, sig, hist = ind.macd(c)
    assert line > 0
    mid, up, lo, pb = ind.bollinger(c)
    assert lo < mid < up and pb > 0.5
    assert abs(ind.vwap(c, c, c, np.ones(60)) - c.mean()) < 1e-9


def test_aggregate_alignment():
    cs = [[60 * i, 1, 2 + i, 0.5, 1 + i, 10] for i in range(10)]
    a = ind.aggregate(cs, 5)
    assert len(a) == 2 and a[0][0] == 0 and a[0][5] == 50 and a[0][2] == 6 and a[0][4] == 5


# ---------------- model
def test_baseline_twap_semantics():
    s = 1e-4
    assert baseline_p_up(100, 100, s, 300) == pytest.approx(0.5)
    assert baseline_p_up(100.2, 100, s, 300) > baseline_p_up(100.05, 100, s, 300) > 0.5
    assert baseline_p_up(100.1, 100, s, 600) < baseline_p_up(100.1, 100, s, 100)        # less time left -> more certain
    # continuity across the 60s boundary where the final TWAP window starts to lock in
    assert abs(baseline_p_up(100.05, 100, s, 60.5) - baseline_p_up(100.05, 100, s, 59.5)) < 0.01
    # inside the last minute the locked-in part matters: if the first 40s of the average were far below the reference, a late spike barely helps
    locked_low = baseline_p_up(100.3, 100.0, s, 20, known=99.0 * 40 / 60)
    flat = baseline_p_up(100.3, 100.0, s, 20)
    assert locked_low < flat
    assert baseline_p_up(99.9, 100, s, 5) < 0.01


def test_fee_formula_matches_official_table():
    f = lambda p, r: 100 * taker_fee_per_share(p, r, 1.0)                                # fee for 100 shares
    assert f(0.50, 0.05) == pytest.approx(1.25) and f(0.30, 0.05) == pytest.approx(1.05) and f(0.10, 0.05) == pytest.approx(0.45)
    assert f(0.50, 0.01) == pytest.approx(0.25) and f(0.70, 0.05) == pytest.approx(f(0.30, 0.05))   # symmetric around 50%
    assert f(0.99, 0.05) == pytest.approx(0.0495)


def test_isotonic_calibration_recovers_frequencies():
    rng = np.random.default_rng(0)
    p = rng.uniform(0.05, 0.95, 4000)
    true = 0.5 + 0.5 * (p - 0.5)                 # model is over-confident: real freq is shrunk toward 0.5
    y = (rng.uniform(size=p.size) < true).astype(int)
    cal = IsotonicCalibrator(); cal.fit(list(p), list(y), n_markets=500)
    assert cal.ready
    assert abs(cal.predict(0.9) - (0.5 + 0.5 * 0.4)) < 0.07
    assert abs(cal.predict(0.1) - (0.5 - 0.5 * 0.4)) < 0.07
    xs = [cal.predict(v) for v in np.linspace(0.05, 0.95, 50)]
    assert all(b >= a - 1e-9 for a, b in zip(xs, xs[1:]))                       # monotone


def test_calibrator_not_ready_is_passthrough():
    cal = IsotonicCalibrator(); cal.fit([0.2, 0.8], [0, 1], n_markets=2)
    assert not cal.ready and cal.predict(0.73) == 0.73


def test_fit_logistic_recovers_coefficients():
    rng = np.random.default_rng(3)
    X = np.c_[rng.normal(size=5000), rng.normal(size=5000), np.ones(5000)]
    w_true = np.array([1.5, -0.7, 0.2])
    y = (rng.uniform(size=5000) < 1 / (1 + np.exp(-X @ w_true))).astype(float)
    w = fit_logistic(X, y, l2=0.1)
    assert np.allclose(w, w_true, atol=0.15)


def test_fit_composite_needs_data():
    assert fit_composite([{"p_base": .5, "C": 0, "y": 1}] * 10) is None


# ---------------- polymarket parsing
GAMMA = {"feeSchedule": {"exponent": 1, "rate": 0.05, "takerOnly": True, "rebateRate": 0.2}, "positionIds": "['111', '222']", "slug": "btc-updown-15m-1765000800", "conditionId": "0xabc", "clobTokenIds": '["111","222"]', "outcomes": '["Up","Down"]',
         "outcomePrices": '["0.0","1.0"]', "closed": True, "question": "Bitcoin Up or Down", "volumeNum": 1234.5, "liquidityNum": 900,
         "orderPriceMinTickSize": 0.01, "orderMinSize": 5}


def test_parse_gamma_market_resolved_down():
    m = parse_gamma_market("BTC", GAMMA)
    assert m.up_token == "111" and m.down_token == "222" and m.resolved == "DOWN"
    assert m.start_ts == 1765000800 and m.end_ts == m.start_ts + 900
    assert (m.fee_rate, m.fee_exp) == (0.05, 1.0) and (m.up_asset, m.down_asset) == ("111", "222")


def test_parse_gamma_swapped_outcomes_and_junk():
    g = dict(GAMMA, outcomes='["Down","Up"]', outcomePrices='["0","1"]')
    m = parse_gamma_market("BTC", g)
    assert m.up_token == "222" and m.down_token == "111" and m.resolved == "UP"
    assert parse_gamma_market("BTC", dict(GAMMA, outcomes='["Yes","No"]')) is None
    assert parse_gamma_market("BTC", dict(GAMMA, clobTokenIds="[]")) is None


def test_parse_trade_filters_to_btc_sol_15m():
    row = {"proxyWallet": "0xAB", "side": "BUY", "asset": "111", "conditionId": "0xabc", "size": 100, "price": 0.55, "timestamp": 1765000900,
           "slug": "sol-updown-15m-1765000800", "outcome": "Up", "outcomeIndex": 0, "transactionHash": "0x1", "name": "w"}
    p = parse_trade(row)
    assert p["asset"] == "SOL" and p["wallet"] == "0xab" and p["usd"] == pytest.approx(55.0) and p["outcome_idx"] == 0
    assert parse_trade(dict(row, slug="will-trump-win", title="Will Trump win?")) is None
    assert parse_trade(dict(row, slug="", title="Bitcoin Up or Down - December 20, 4:15PM-4:30PM ET"))["asset"] == "BTC"
    # 5-minute (and other-length) markets share the title format and must NOT be treated as 15-minute markets (seen live)
    assert parse_trade(dict(row, slug="btc-updown-5m-1797801300")) is None
    assert parse_trade(dict(row, slug="", title="Bitcoin Up or Down - December 20, 4:15PM-4:20PM ET")) is None
    assert parse_trade(dict(row, slug="", title="Bitcoin Up or Down - December 20, 11:45PM-12:00AM ET"))["asset"] == "BTC"


def test_orderbook_rest_and_walk():
    b = OrderBook.from_rest("t", {"bids": [{"price": "0.40", "size": "50"}, {"price": "0.45", "size": "10"}],
                                  "asks": [{"price": "0.60", "size": "20"}, {"price": "0.55", "size": "10"}], "tick_size": "0.01", "min_order_size": "5"})
    assert b.best_bid == 0.45 and b.best_ask == 0.55 and b.mid == 0.5 and b.spread == pytest.approx(0.10)
    filled, cost, worst = b.buy_walk(15)
    assert filled == 15 and cost == pytest.approx(10 * .55 + 5 * .60) and worst == 0.60
    assert b.buy_walk(100)[0] == 30                                              # can't fill more than exists
    assert -1 <= b.imbalance() <= 1


def test_clob_stream_book_and_price_change():
    cs = ClobStream.__new__(ClobStream)
    from sniper.config import Env
    ClobStream.__init__(cs, Env())
    cs.set_tokens({"111"})
    cs.handle({"event_type": "book", "asset_id": "111", "bids": [{"price": "0.4", "size": "10"}], "asks": [{"price": "0.6", "size": "10"}]})
    cs.handle({"event_type": "price_change", "price_changes": [{"asset_id": "111", "price": "0.58", "size": "7", "side": "SELL"},
                                                                 {"asset_id": "111", "price": "0.6", "size": "0", "side": "SELL"}]})
    b = cs.books["111"]
    assert b.best_ask == 0.58 and 0.6 not in b.asks
    cs.handle([{"event_type": "last_trade_price", "asset_id": "111", "price": "0.58", "size": "3"}])
    assert len(cs.ticks["111"]) == 1


def test_config_update_validation():
    c = Config()
    assert c.update({"min_score": "70", "mode": "bogus", "trade_amount": -5, "weights": {"whale": 1}, "nonexistent": 1}) == ["min_score"]
    assert c.min_score == 70.0 and c.mode == "paper" and c.trade_amount == 10.0
    assert "mode" in c.update({"mode": "semi"})


def test_parse_trade_v2_live_shape_and_norm_position():
    from sniper.polymarket import norm_position
    live = {"proxy_wallet": "0x891270ab71cfa3b7820641dd3cae08ab2a45e003", "side": "BUY", "token_id": "4693", "condition_id": "0x0109", "size": 33.333334, "price": 0.299999994,
            "timestamp": 1797801695, "title": "Bitcoin Up or Down - December 20, 4:15PM-4:30PM ET", "slug": "btc-updown-15m-1797801300", "outcome": "Up", "outcome_index": 0,
            "name": "toto1974", "pseudonym": "Welcome-Minor", "transaction_hash": "0x2d2d"}
    p = parse_trade(live)
    assert p["wallet"].startswith("0x8912") and p["token"] == "4693" and p["condition_id"] == "0x0109" and p["usd"] == pytest.approx(10.0, rel=1e-3)
    pos = norm_position({"slug": "btc-updown-15m-1797800400", "condition_id": "0x01ac", "avg_price": 0.5257, "total_cost_usdc": 0.18615, "total_size": 15.0, "realized_pnl": 7.1138, "last_event_at": 1797801347})
    assert pos["cost"] == pytest.approx(0.5257 * 15) and pos["pnl"] == 7.1138 and pos["asset"] == "BTC"


def test_late_harvester_wallets_are_not_ranked_or_trusted():
    from sniper.whales import compute_wallet_stats
    rows = [{"slug": f"btc-updown-15m-{1797800400 + 900 * i}", "condition_id": f"0x{i}", "avg_price": 0.99, "total_size": 100.0, "total_pnl": 1.0,
             "last_event_at": 1797801347 + i * 900, "outcome_index": 0} for i in range(40)]
    st = compute_wallet_stats(rows, 20)
    assert st["win_rate"] == 1.0 and st["harvester"] and st["score"] <= 10.0
