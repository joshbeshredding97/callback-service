"""HTTP-layer tests against httpx.MockTransport returning payloads shaped like the documented Polymarket responses.
These verify URL/param construction and parsing. They do NOT prove the live endpoints behave identically - see README 'Verification status'."""
import json
import time
import httpx
import pytest
from sniper.config import Env, Config
from sniper.db import DB
from sniper.engine import Engine
from sniper.polymarket import Gamma, DataAPI, fetch_book, fetch_price_history
from sniper.util import window_start

NOW_W = window_start(time.time())
SEEN = []


def LOSS(i):       # unredeemed loser as returned live: realized ~0, total_pnl = -cost, current_price 0
    return {"slug": f"btc-updown-15m-{1797800400 + 900 * i}", "condition_id": f"0xc{i}", "avg_price": 0.33, "total_size": 30.0, "current_size": 30.0, "current_price": 0.0,
            "realized_pnl": -0.3194, "unrealized_pnl": -9.9, "total_pnl": -10.2194, "last_event_at": 1797801347 + i, "outcome_index": 0, "status": "REDEEMABLE"}


def POS(i, win):   # closed position row shaped like the live v2 response (note: total_cost_usdc is NOT the cost basis)
    avg, size = 0.5257, 15.0
    return {"slug": f"btc-updown-15m-{1797800400 + 900 * i}", "condition_id": f"0xc{i}", "avg_price": avg, "entry_cost_usdc": 0.0, "total_cost_usdc": 0.18615, "total_size": size,
            "realized_pnl": size * (1 - avg) if win else -size * avg, "last_event_at": 1797801347 + i, "outcome": "Up", "outcome_index": 0, "status": "CLOSED",
            "title": "Bitcoin Up or Down - December 20, 4:00PM-4:15PM ET"}


def handler(req: httpx.Request) -> httpx.Response:
    SEEN.append((req.url.path, dict(req.url.params)))
    p, q = req.url.path, dict(req.url.params)
    if p == "/markets":
        slug = q["slug"]
        if not slug.startswith(("btc-updown-15m-", "sol-updown-15m-")):
            return httpx.Response(200, json=[])
        ts = int(slug.rsplit("-", 1)[1])
        return httpx.Response(200, json=[{"slug": slug, "conditionId": "0xcond" + slug[-4:], "clobTokenIds": json.dumps([f"up{ts}", f"dn{ts}"]),
                                          "outcomes": '["Up","Down"]', "outcomePrices": '["0.5","0.5"]', "closed": False, "acceptingOrders": True,
                                          "question": "Up or Down", "volumeNum": 1000, "liquidityNum": 4000, "orderPriceMinTickSize": 0.01, "orderMinSize": 5,
                                          "feeSchedule": {"exponent": 1, "rate": 0.05 if slug.startswith("btc") else 0.01, "takerOnly": True}, "positionIds": str([f"up{ts}", f"dn{ts}"])}])
    if p == "/book":
        return httpx.Response(200, json={"market": "0x", "asset_id": q["token_id"], "bids": [{"price": "0.47", "size": "100"}], "asks": [{"price": "0.53", "size": "100"}],
                                         "min_order_size": "5", "tick_size": "0.01", "neg_risk": False})
    if p == "/v2/prices-history":    # shape captured live
        return httpx.Response(200, json={"data": [{"timestamp": int(q["start"]) + 60 * i, "price": 0.5 + i / 100, "resolution_seconds": 60} for i in range(5)]})
    if p == "/prices-history":
        return httpx.Response(410, json={"error": "CLOB price history has been retired"})
    if p == "/v2/trades":      # shape captured from the live v2 API
        return httpx.Response(200, json={"data": [{"proxy_wallet": "0xAAA", "side": "BUY", "token_id": "tok", "condition_id": q["condition"], "size": 400, "price": 0.5,
                                                   "timestamp": int(time.time()), "title": "Bitcoin Up or Down - December 20, 4:15PM-4:30PM ET", "slug": f"btc-updown-15m-{NOW_W}",
                                                   "event_slug": f"btc-updown-15m-{NOW_W}", "outcome": "Up", "outcome_index": 0, "name": "alice", "pseudonym": "Welcome-Minor",
                                                   "transaction_hash": "0xh1"}], "pagination": {"limit": 1000, "offset": 0, "has_more": False, "next_cursor": None}})
    if p == "/v2/positions":
        if "user" not in q:                                   # live API rejects a bare cursor
            return httpx.Response(400, json={"error": "required query param 'user' or 'condition' not provided"})
        if q["status"] == "REDEEMABLE":                       # unredeemed LOSING tokens: invisible under CLOSED (survivorship trap)
            return httpx.Response(200, json={"data": [LOSS(10), LOSS(11), LOSS(12), LOSS(13)], "pagination": {"has_more": False, "next_cursor": None}})
        assert q["status"] == "CLOSED"
        if "cursor" in q:     # second page
            return httpx.Response(200, json={"data": [POS(3, True)], "pagination": {"has_more": False, "next_cursor": None}})
        return httpx.Response(200, json={"data": [POS(1, True), POS(2, True), {"slug": "will-x-happen", "condition_id": "0xz", "avg_price": .5, "total_size": 1, "realized_pnl": 1, "last_event_at": 1},
                                                  {"slug": "btc-updown-5m-1797800400", "condition_id": "0x5m", "avg_price": .5, "total_size": 10, "total_pnl": 5, "last_event_at": 2, "outcome_index": 0}],
                                         "pagination": {"has_more": True, "next_cursor": "abc"}})
    if p == "/v2/leaderboard":
        assert q["category"] == "crypto" and q["time_period"] == "week"
        return httpx.Response(200, json={"data": [{"rank": 1, "user_id": "0xABC", "pnl": 1000.0, "volume": 5000.0, "user_name": "bob"}], "pagination": {}})
    if p in ("/trades", "/positions", "/leaderboard", "/v1/leaderboard"):
        return httpx.Response(410, json={"error": "Data API v1 has been retired"})
    return httpx.Response(404)


def mk():
    env = Env(); env.db_path = ":memory:"
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return env, http


async def test_gamma_discovery_builds_current_and_next_windows():
    env, http = mk()
    ms = await Gamma(env, http).discover(["BTC", "SOL"], ahead=1, behind=1)
    assert len(ms) == 6                                                       # 2 assets x (prev, current, next)
    starts = {m.start_ts for m in ms}
    assert starts == {NOW_W - 900, NOW_W, NOW_W + 900}
    m = [m for m in ms if m.asset == "SOL" and m.start_ts == NOW_W][0]
    assert m.slug == f"sol-updown-15m-{NOW_W}" and m.up_token == f"up{NOW_W}" and m.min_size == 5
    assert m.fee_rate == 0.01 and m.up_asset == f"up{NOW_W}"
    assert [x for x in ms if x.asset == "BTC"][0].fee_rate == 0.05
    assert all(path == "/markets" for path, _ in SEEN[:6])


async def test_book_and_price_history_fetch():
    env, http = mk()
    b = await fetch_book(env, http, "tokX")
    assert b.best_ask == 0.53 and b.best_bid == 0.47 and b.min_size == 5
    h = await fetch_price_history(env, http, "tokX", 1000, 2000, 60)
    assert len(h) == 5 and h[0] == (1000, 0.5)


async def test_trades_flow_into_whale_alerts_with_quality_wallet():
    env, http = mk()
    eng = Engine(env, Config(), DB(":memory:"))
    eng.data = DataAPI(env, http)
    # make wallet 0xaaa a verified, positive-edge wallet
    eng.whales.stats["0xaaa"] = {"verified": True, "roi": 0.2, "wilson_lb": 0.6, "tstat": 3.0, "score": 70.0, "n": 50}
    eng.whales.universe = ["0xaaa"]
    rows = await eng.data.market_trades("0xcond", 200)
    alerts = eng.whales.ingest(rows)
    assert len(alerts) == 1 and alerts[0]["dir"] == "UP" and alerts[0]["large"] and alerts[0]["usd"] == 200.0
    assert eng.whales.ingest(rows) == []                                      # same trade is not processed twice
    c = eng.whales.consensus("0xcond")
    assert c["signal"] > 0 and c["up_wallets"] == 1


async def test_resolved_positions_include_unredeemed_losers_and_paginate_with_user():
    from sniper.whales import compute_wallet_stats
    env, http = mk()
    rows, complete = await DataAPI(env, http).resolved_positions("0xaaa", 100)
    assert complete
    st = compute_wallet_stats(rows, min_resolved=2)
    assert st["n"] == 7 and st["wins"] == 3                                   # 3 CLOSED winners (2 pages) + 4 unredeemed losers; 5m/other markets ignored
    assert st["win_rate"] == pytest.approx(3 / 7)                             # CLOSED alone would have claimed 100%
    assert abs(st["volume"] - (3 * 0.5257 * 15 + 4 * 0.33 * 30)) < 1e-6       # cost = avg_price*size, NOT total_cost_usdc
    assert abs(st["pnl"] - (3 * 15 * (1 - .5257) - 4 * 10.2194)) < 1e-6       # losers use total_pnl


async def test_leaderboard_v2_and_v1_is_gone():
    env, http = mk()
    lb = await DataAPI(env, http).leaderboard("week", 5)
    assert lb[0]["user_id"] == "0xABC"
    r = await http.get(env.data_url + "/trades", params={"limit": 1})
    assert r.status_code == 410                                               # documents why the v1 client was removed


async def test_resolved_positions_fail_closed_when_redeemable_times_out(monkeypatch):
    """Regression: a 503 on REDEEMABLE used to be swallowed and the wallet scored on CLOSED winners only (survivorship bias)."""
    import asyncio
    from sniper.whales import WhaleTracker
    inner = handler

    def flaky(req):
        if req.url.path == "/v2/positions" and req.url.params.get("status") == "REDEEMABLE":
            return httpx.Response(503, json={"error": "request_timeout"}, headers={"Retry-After": "0"})
        return inner(req)
    async def nosleep(*_a, **_k): return None
    monkeypatch.setattr(asyncio, "sleep", nosleep)
    env = Env(); env.db_path = ":memory:"
    http = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    rows, complete = await DataAPI(env, http).resolved_positions("0xaaa", 100)
    assert complete is False
    wt = WhaleTracker(DB(":memory:"), DataAPI(env, http), Gamma(env, http), Config())
    await wt.refresh_universe()                                   # real scoring path, REDEEMABLE still 503
    assert wt.stats, "wallets should have been scored"
    assert all(st.get("incomplete") and not st["verified"] and st["score"] == 0 for st in wt.stats.values())
    assert all(wt.quality(w) == 0.0 for w in wt.stats)
