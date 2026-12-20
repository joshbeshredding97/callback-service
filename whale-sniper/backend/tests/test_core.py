import math
import numpy as np
import pytest
from sniper import indicators as ind
from sniper.model import baseline_p_up, IsotonicCalibrator, fit_logistic, Composite, fit_composite
from sniper.util import taker_fee_per_share, window_start
from sniper.polymarket import OrderBook, parse_gamma_market, parse_trade, ClobStream, RTDS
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
def test_baseline_monotone_and_saturating():
    s = 1e-4
    assert baseline_p_up(100, 100, s, 300) == pytest.approx(0.5)
    assert baseline_p_up(100.2, 100, s, 300) > baseline_p_up(100.05, 100, s, 300) > 0.5
    assert baseline_p_up(100.2, 100, s, 5) > baseline_p_up(100.2, 100, s, 600)    # less time -> more certain
    assert baseline_p_up(99.9, 100, s, 5) < 0.01


def test_fee_curve_peaks_mid():
    f = lambda p: taker_fee_per_share(p, 0.25, 2)
    assert f(0.5) / 0.5 == pytest.approx(0.015625)        # ~1.56% of notional at p=0.5
    assert f(0.5) > f(0.9) and f(0.5) > f(0.1)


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
GAMMA = {"slug": "btc-updown-15m-1765000800", "conditionId": "0xabc", "clobTokenIds": '["111","222"]', "outcomes": '["Up","Down"]',
         "outcomePrices": '["0.0","1.0"]', "closed": True, "question": "Bitcoin Up or Down", "volumeNum": 1234.5, "liquidityNum": 900,
         "orderPriceMinTickSize": 0.01, "orderMinSize": 5}


def test_parse_gamma_market_resolved_down():
    m = parse_gamma_market("BTC", GAMMA)
    assert m.up_token == "111" and m.down_token == "222" and m.resolved == "DOWN"
    assert m.start_ts == 1765000800 and m.end_ts == m.start_ts + 900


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
    assert parse_trade(dict(row, slug="", title="Bitcoin Up or Down - Dec 20")) ["asset"] == "BTC"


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


def test_rtds_chainlink_parse():
    from sniper.feeds import PriceFeed
    f = PriceFeed(); r = RTDS(__import__("sniper.config", fromlist=["Env"]).Env(), f)
    r.handle({"topic": "crypto_prices_chainlink", "type": "update", "payload": {"symbol": "btc/usd", "timestamp": 1765000000000, "value": 90123.4}})
    assert f.px["BTC"]["chainlink"][0] == 90123.4


def test_config_update_validation():
    c = Config()
    assert c.update({"min_score": "70", "mode": "bogus", "trade_amount": -5, "weights": {"whale": 1}, "nonexistent": 1}) == ["min_score"]
    assert c.min_score == 70.0 and c.mode == "paper" and c.trade_amount == 10.0
    assert "mode" in c.update({"mode": "semi"})
