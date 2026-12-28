import asyncio

from fastapi.testclient import TestClient

from whale.api import create_app
from whale.consensus import consensus
from whale.db import now_ms
from whale.service import Service
from whale.signals import build_signal
from .conftest import fill

A, B, C = ("0x" + c * 40 for c in "abc")


def make(db, hl):
    db.save_top([{"wallet": w, "rank": i, "score": 1, "coin_pnl": {}, "daily_pnl": []} for i, w in enumerate((A, B, C), 1)])
    return Service(db, hl)


def ws_msg(wallet, fills, snapshot=False):
    return {"channel": "userFills", "data": {"user": wallet, "fills": fills, "isSnapshot": snapshot}}


async def feed(s, wallet, fills):
    s.on_message(ws_msg(wallet, fills))
    for t in list(s.flush_tasks.values()):
        t.cancel()
    s.flush_tasks.clear()
    await s.process(wallet, s.buffer.pop(wallet, []))


def test_alerts_once_and_not_for_history(db, hl):
    s = make(db, hl)

    async def run():
        f = fill(sz=10, px=1000)
        await feed(s, A, [f])
        await feed(s, A, [f])  # reconnect replays the same fill
        await feed(s, B, [fill(coin="ETH", sz=10, px=1000, t=now_ms() - 3_600_000)])

    asyncio.run(run())
    assert [a["kind"] for a in db.alerts()] == ["new_position"]
    assert len(db.events()) == 2  # history is recorded, not alerted


def test_direction_change_cluster_and_surge(db, hl):
    s = make(db, hl)

    async def run():
        await feed(s, A, [fill(side="A", sz=10, start=10, px=1000, pnl=5)])
        await feed(s, A, [fill(side="A", sz=10, start=0, px=1000)])
        await feed(s, B, [fill(side="A", sz=10, start=0, px=1000)])
        await feed(s, C, [fill(side="A", sz=10, start=0, px=1000)])

    asyncio.run(run())
    kinds = [a["kind"] for a in db.alerts()]
    assert {"close", "reversal", "cluster", "surge"} <= set(kinds)
    assert kinds.count("surge") == 1


def test_leverage_and_large_trade(db, hl):
    hl.positions[(A, "")] = [{"coin": "BTC", "szi": "100", "entryPx": "1000", "positionValue": "100000",
                              "unrealizedPnl": "1", "leverage": {"type": "cross", "value": 20}, "liquidationPx": None}]
    s = make(db, hl)
    asyncio.run(feed(s, A, [fill(sz=100, px=1000)]))
    [a] = db.alerts()
    assert a["kind"] == "large_trade" and "20x" in a["message"]
    assert db.events()[0]["entry_price"] == 1000


def test_late_partial_fills_add_to_trade(db, hl):
    s = make(db, hl)

    async def run():
        first = fill(side="A", sz=1, start=2, pnl=5, oid=42)
        await feed(s, A, [first])
        await feed(s, A, [fill(side="A", sz=1, start=1, pnl=7, oid=42), first])

    asyncio.run(run())
    [t] = db.closing_trades(A)
    assert t["closed_pnl"] == 12 and t["sz"] == 2 and t["direction"] == "LONG"


def position(size, entry=100):
    return {"size": size, "entry": entry, "value": abs(size) * entry}


def test_consensus_separates_new_from_existing():
    pos = {A: {"BTC": position(1, 100)}, B: {"BTC": position(3, 200)}, C: {"BTC": position(-1)}}
    events = [{"time": 10, "wallet": A, "coin": "BTC", "action": "OPEN LONG", "position_before": 0, "position_after": 1, "price": 100}]
    [r] = consensus(pos, events, 0, 3)
    assert (r["long_whales"], r["short_whales"], r["long_new"], r["long_existing"]) == (2, 1, 1, 1)
    assert r["long_avg_entry"] == 175 and r["agreement"] == 2 / 3 and r["net_change_usd"] == 100


def candles(step):
    return [{"c": str(100 + i * step), "h": str(101 + i * step), "l": str(99 + i * step), "v": "10"} for i in range(48)]


ROW = {"coin": "BTC", "long_whales": 4, "short_whales": 0, "long_new": 2, "short_new": 0, "long_exposure": 1e6,
       "short_exposure": 0, "net_change_usd": 5e5, "long_avg_entry": 123.0, "short_avg_entry": None}
BOOK = {"levels": [[{"px": "1", "sz": "900"}], [{"px": "1", "sz": "100"}]]}


def signal(row, up=True, **kw):
    c = candles(0.5 if up else -0.5)
    return build_signal(row, 123.5, c, c, BOOK, {"funding": "0"}, 0.02, 2, 35, **kw)


def test_long_signal_has_levels():
    s = signal(ROW)
    assert s["direction"] == "LONG" and s["stop"] < s["entry"] < s["target"]
    assert 35 <= s["confidence"] <= 100 and s["unavailable"]


def test_wait_when_one_whale_or_split_or_no_data():
    one = {**ROW, "long_whales": 1, "long_new": 0}
    assert signal(one)["direction"] == "WAIT"
    split = {**ROW, "long_whales": 2, "short_whales": 2}
    assert signal(split)["direction"] == "WAIT"
    bare = build_signal(ROW, 123.5, [], [], None, None, None, 2, 10)
    assert bare["direction"] == "WAIT" and bare["confidence"] < signal(ROW)["confidence"]


def test_signal_outcome_tracking(db, hl):
    s = make(db, hl)
    sig = {"time": now_ms(), "coin": "BTC", "direction": "LONG", "entry": 100, "stop": 90, "target": 120,
           "confidence": 50, "price": 101}
    s.record_signal(sig)
    for price in (99, 121):
        s.markets["BTC"] = {"markPx": str(price)}
        s.score_signals()
        s.record_signal(sig) if price == 99 else None  # still active: no duplicate
    assert [r["outcome"] for r in db.q("SELECT outcome FROM signals")] == ["win"]


def test_api(db, hl):
    s = make(db, hl)
    with TestClient(create_app(s, start_workers=False)) as client:
        assert len(client.get("/api/state").json()["whales"]) == 3
        assert client.post("/api/settings", json={"large_trade_usd": 75000}).json()["large_trade_usd"] == 75000
        assert client.post("/api/settings", json={"large_trade_usd": 1}).status_code == 400
        assert client.post("/api/settings", json={"nope": 1}).status_code == 400
        assert client.post("/api/alias", json={"wallet": A, "username": "frank"}).status_code == 200
        assert client.get("/api/state").json()["whales"][0]["username"] == "frank"
        assert client.post("/api/rerank", headers={"origin": "http://evil.example"}).status_code == 403
        with client.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "state"


def test_telegram_is_optional_and_queues_when_set(db, hl, monkeypatch):
    s = make(db, hl)
    s.alerter.emit("k1", "x", "t", "m", now_ms())
    assert s.alerter.queue.empty()
    monkeypatch.setattr("whale.config.TELEGRAM_TOKEN", "tok")
    monkeypatch.setattr("whale.config.TELEGRAM_CHAT", "1")
    s.alerter.emit("k2", "x", "t", "m", now_ms())
    s.alerter.emit("k2", "x", "t", "m", now_ms())
    assert s.alerter.queue.qsize() == 1


def test_backfill_recovers_gap_without_stale_alerts(db, hl):
    s = make(db, hl)
    old = fill(sz=10, px=1000, t=now_ms() - 3_600_000)
    recent = fill(coin="xyz:NVDA", sz=10, px=1000)

    async def fills_since(wallet, start, **kw):
        return ([old, recent] if wallet == A else []), False

    hl.fills_since = fills_since

    async def run():
        await s.backfill([A])
        await feed(s, A, [old, recent])  # the websocket snapshot repeats them

    asyncio.run(run())
    assert len(db.events()) == 2
    assert [a["coin"] for a in db.alerts()] == ["xyz:NVDA"]


def test_wait_when_money_disagrees_with_headcount():
    row = {**ROW, "long_whales": 3, "short_whales": 1, "long_exposure": 1e5, "short_exposure": 2e6}
    assert signal(row)["direction"] == "WAIT"


def test_small_opens_and_closes_alert_with_clear_titles(db, hl):
    s = make(db, hl)

    async def run():
        await feed(s, A, [fill(sz=1, px=10)])
        await feed(s, B, [fill(coin="ETH", side="A", sz=1, px=10)])
        await feed(s, A, [fill(side="A", sz=1, start=1, px=10, pnl=1)])

    asyncio.run(run())
    titles = sorted(a["title"].split(":")[0] for a in db.alerts())
    assert titles == ["LONG OPENED", "POSITION CLOSED", "SHORT OPENED"]


def test_close_and_reopen_in_one_batch_is_a_direction_change(db, hl):
    s = make(db, hl)
    t = now_ms()
    asyncio.run(feed(s, A, [fill(side="A", sz=5, start=0, t=t), fill(side="A", sz=5, start=5, pnl=1, t=t)]))
    assert sorted(a["kind"] for a in db.alerts()) == ["close", "reversal"]


def test_slow_position_refresh_does_not_hold_alert(db, hl):
    s = make(db, hl)

    async def slow(wallet):
        await asyncio.sleep(30)

    s.refresh_wallet = slow

    async def run():
        await asyncio.wait_for(feed(s, A, [fill(sz=10, px=1000)]), 4)

    asyncio.run(run())
    assert db.alerts()[0]["kind"] == "new_position"


def test_consensus_alert_and_exposure(db, hl):
    s = make(db, hl)
    s.positions = {A: {"BTC": position(1)}}
    s.alert_consensus()                      # baseline
    s.positions[B] = {"BTC": position(3)}
    s.alert_consensus()
    s.alert_consensus()
    [a] = db.alerts()
    assert a["title"] == "WHALE CONSENSUS: BTC LONG"
    [row] = s.consensus()
    assert (row["gross_exposure"], row["net_exposure"], row["detected"]) == (400, 400, "LONG")
    s.positions[C] = {"BTC": position(-100)}
    [row] = s.consensus()
    assert row["detected"] is None and row["contested"]


def test_existing_consensus_at_startup_is_not_alerted(db, hl):
    s = make(db, hl)
    s.positions = {A: {"BTC": position(1)}, B: {"BTC": position(1)}}
    s.alert_consensus()
    assert db.alerts() == []


def test_state_is_labelled(db, hl):
    assert "not verified FOMO" in make(db, hl).state()["data_source"]
