"""HTTP-layer tests against httpx.MockTransport returning payloads shaped like the documented Polymarket responses.
These verify URL/param construction and parsing. They do NOT prove the live endpoints behave identically - see README 'Verification status'."""
import json
import time
import httpx
from sniper.config import Env, Config
from sniper.db import DB
from sniper.engine import Engine
from sniper.polymarket import Gamma, DataAPI, fetch_book, fetch_price_history
from sniper.util import window_start

NOW_W = window_start(time.time())
SEEN = []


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
                                          "question": "Up or Down", "volumeNum": 1000, "liquidityNum": 4000, "orderPriceMinTickSize": 0.01, "orderMinSize": 5}])
    if p == "/book":
        return httpx.Response(200, json={"market": "0x", "asset_id": q["token_id"], "bids": [{"price": "0.47", "size": "100"}], "asks": [{"price": "0.53", "size": "100"}],
                                         "min_order_size": "5", "tick_size": "0.01", "neg_risk": False})
    if p == "/prices-history":
        return httpx.Response(200, json={"history": [{"t": int(q["startTs"]) + 60 * i, "p": 0.5 + i / 100} for i in range(5)]})
    if p == "/trades":
        return httpx.Response(200, json=[{"proxyWallet": "0xAAA", "side": "BUY", "asset": "tok", "conditionId": q["market"], "size": 400, "price": 0.5, "timestamp": int(time.time()),
                                          "slug": f"btc-updown-15m-{NOW_W}", "outcome": "Up", "outcomeIndex": 0, "transactionHash": "0xh1", "name": "alice"}])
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
    assert all(path == "/markets" for path, _ in SEEN[:6])


async def test_book_and_price_history_fetch():
    env, http = mk()
    b = await fetch_book(env, http, "tokX")
    assert b.best_ask == 0.53 and b.best_bid == 0.47 and b.min_size == 5
    h = await fetch_price_history(env, http, "tokX", 1000, 2000, 1)
    assert len(h) == 5 and h[0] == (1000, 0.5)


async def test_trades_flow_into_whale_alerts_with_quality_wallet():
    env, http = mk()
    eng = Engine(env, Config(), DB(":memory:"))
    eng.data = DataAPI(env, http)
    # make wallet 0xaaa a verified, positive-edge wallet
    eng.whales.stats["0xaaa"] = {"verified": True, "roi": 0.2, "wilson_lb": 0.6, "score": 70.0, "n": 50}
    eng.whales.universe = ["0xaaa"]
    rows = await eng.data.market_trades("0xcond", 200)
    alerts = eng.whales.ingest(rows)
    assert len(alerts) == 1 and alerts[0]["dir"] == "UP" and alerts[0]["large"] and alerts[0]["usd"] == 200.0
    assert eng.whales.ingest(rows) == []                                      # same trade is not processed twice
    c = eng.whales.consensus("0xcond")
    assert c["signal"] > 0 and c["up_wallets"] == 1
