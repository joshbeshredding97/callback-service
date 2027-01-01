"""Polymarket US adapter and live broker, against fake clients (no network)."""
import os
from datetime import datetime, timezone

import httpx
import pytest
from polymarket_us import BadRequestError, NotFoundError

from bot.config import load_settings
from bot.execution.live_us import USLiveBroker
from bot.execution.paper import PaperBroker
from bot.feeds import polymarket_us as pm
from bot.models import Book, OrderRequest

from conftest import START, Clock, Rig, run


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def raw_market(strike="49000.00", horizon="5m"):
    terms = {"asset": {"symbol": "btc"}, "marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN", "horizon": horizon,
             "windowStart": iso(START), "windowEnd": iso(START + 300)}
    if strike:
        terms["priceToBeat"] = {"value": strike, "currency": "USD"}
    return {"slug": pm.us_slug(START), "active": True, "closed": False, "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01, "endDate": iso(START + 2100), "assetPriceTerms": terms}


def amount(value):
    return {"value": str(value), "currency": "USD"}


def quoted(bid, ask, status="MARKET_STATUS_OPEN"):
    return {"status": status, "ep3Status": "OPEN", "bestBidQuote": amount(bid), "bestAskQuote": amount(ask)}


def status_error(cls, code):
    return cls("rejected", response=httpx.Response(code, request=httpx.Request("POST", "https://x.invalid")))


class Orders:
    def __init__(self):
        self.created, self.remote, self.cancelled, self.error = [], {}, [], None

    async def create(self, params):
        self.created.append(params)
        if self.error:
            raise self.error
        oid = f"o{len(self.created)}"
        self.remote[oid] = {"id": oid, "state": "ORDER_STATE_NEW", "cumQuantity": 0,
                            "quantity": params["quantity"], "price": params["price"], "intent": params["intent"]}
        return {"id": oid}

    async def retrieve(self, oid):
        if oid not in self.remote:
            raise status_error(NotFoundError, 404)
        return {"order": self.remote[oid]}

    async def cancel(self, oid, params):
        self.cancelled.append((oid, params))
        self.remote[oid]["state"] = "ORDER_STATE_CANCELED"

    async def list(self, params=None):
        return {"orders": list(self.remote.values())}

    async def cancel_all(self, params=None):
        return {"canceledOrderIds": []}


class Client:
    def __init__(self):
        self.orders = Orders()
        self.held = 0.0
        self.account = self.portfolio = self

    async def balances(self):
        return {"balances": [{"currency": "USD", "buyingPower": 100.0}]}

    async def positions(self, params):
        return {"positions": {params["market"]: {"netPositionDecimal": str(self.held)}}}


def market():
    return pm.parse_market(raw_market())


def order(outcome="UP", side="BUY", price=0.40, size=10.0, post_only=False, intent="entry"):
    return OrderRequest(market(), outcome, side, price, size, intent, post_only)


def test_market_parsing():
    m = market()
    assert (m.slug, m.condition_id) == (f"btc-updown-5m-{START}", pm.us_slug(START))
    assert (m.start_ts, m.end_ts, m.price_to_beat, m.fee_rate) == (START, START + 300, 49000.0, 0.0695)
    assert pm.us_slug(1798783800) == "cpc-btc-updown-5m-2027-01-01-0610z"
    assert pm.parse_market(raw_market(strike=None)).price_to_beat is None
    assert pm.parse_market(raw_market(horizon="15m")) is None


def test_down_book_mirrors_the_single_instrument():
    books, seen, m = {}, [], market()
    feed = pm.BookFeed(None, books, on_book=seen.append, clock=Clock(START + 5))
    feed.set_market(m)
    feed.apply(m, quoted(0.57, 0.59))
    assert (books[m.up_id].best_bid, books[m.up_id].best_ask) == (0.57, 0.59)
    assert (books[m.down_id].best_bid, books[m.down_id].best_ask) == (0.41, 0.43)
    assert books[m.down_id].asks == {0.43: pm.ASSUMED_SIZE}
    assert seen == [m.up_id, m.down_id]
    feed.clock = Clock(START + 100)
    feed.apply(m, quoted(0.1, 0.2, status="MARKET_STATUS_HALTED"))
    assert books[m.up_id].updated == START + 5  # a halted market goes stale, never fresh


def test_index_and_settlement():
    index = pm.IndexFeed()
    index.add([{"timestamp": 10, "close": "1.5", "tickCount": 60}, {"timestamp": 11, "close": "1.5", "tickCount": 0}])
    index.add([{"timestamp": 10, "close": "9", "tickCount": 60}, {"timestamp": 12, "close": "2.5", "tickCount": 1}])
    assert list(index.series) == [(10, 1.5), (12, 2.5)]
    resolved = raw_market()
    resolved["status"] = "MARKET_STATUS_RESOLVED"
    for closing, winner in [("49000.00", "UP"), ("48999.99", "DOWN"), (None, None)]:
        resolved["assetPriceTerms"]["settlementPrice"] = {"value": closing} if closing else None
        assert pm.winner_of(resolved) == winner
    assert pm.winner_of(raw_market()) is None


@pytest.mark.parametrize("outcome,side,price,intent,sent", [
    ("UP", "BUY", 0.40, "ORDER_INTENT_BUY_LONG", "0.40"),
    ("DOWN", "BUY", 0.40, "ORDER_INTENT_BUY_SHORT", "0.60"),
    ("UP", "SELL", 0.70, "ORDER_INTENT_SELL_LONG", "0.70"),
    ("DOWN", "SELL", 0.70, "ORDER_INTENT_SELL_SHORT", "0.30")])
def test_orders_are_limit_orders_priced_on_the_long_side(ledger_factory, outcome, side, price, intent, sent):
    ledger, client = ledger_factory(), Client()
    broker = USLiveBroker(ledger, client, Clock(START + 100))
    placed = run(broker._submit(order(outcome, side, price)))
    params = client.orders.created[0]
    assert params["type"] == "ORDER_TYPE_LIMIT" and params["intent"] == intent
    assert params["price"]["value"] == sent and params["goodTillTime"] == iso(START + 115)
    assert placed["status"] == "LIVE" and placed["filled"] == 0  # accepted is not filled


def test_fills_come_from_the_exchange_and_down_prices_convert_back(ledger_factory):
    ledger, client = ledger_factory(), Client()
    broker = USLiveBroker(ledger, client, Clock(START + 100))
    placed = run(broker._submit(order("DOWN", "BUY", 0.40)))
    client.orders.remote["o1"].update(state="ORDER_STATE_PARTIALLY_FILLED", cumQuantity=4, avgPx=amount(0.61),
                                      commissionNotionalTotalCollected=amount(0.07))
    run(broker._refresh(placed))
    pos = ledger.open_positions()[0]
    assert pos["shares"] == 4 and pos["cost"] == pytest.approx(4 * 0.39 + 0.07)
    run(broker._refresh(ledger.order(placed["id"])))
    assert ledger.open_positions()[0]["shares"] == 4  # the same fill is never counted twice
    cancelled = run(broker._cancel(placed["id"]))
    assert cancelled["status"] == "CANCELED" and client.orders.cancelled == [("o1", {"marketSlug": pm.us_slug(START)})]
    client.held = -4.0
    assert run(broker.sellable_shares(pos)) == 4


def test_rejection_and_unknown_outcome(ledger_factory):
    ledger, client, clock = ledger_factory(), Client(), Clock(START + 100)
    broker = USLiveBroker(ledger, client, clock)
    client.orders.error = status_error(BadRequestError, 400)
    assert run(broker._submit(order()))["status"] == "REJECTED"
    client.orders.error = TimeoutError()
    unknown = run(broker._submit(order()))
    assert unknown["status"] == "UNKNOWN"
    assert len(client.orders.created) == 2  # never resent
    client.orders.remote["x"] = {"id": "x", "state": "ORDER_STATE_NEW", "cumQuantity": 0, "quantity": 10,
                                 "price": amount("0.40"), "intent": "ORDER_INTENT_BUY_LONG"}
    clock.now += 6
    assert run(broker._resolve_unknown(ledger.order(unknown["id"])))["exchange_id"] == "x"


def test_paper_resting_order_needs_the_book_to_cross_it(ledger_factory):
    ledger, clock, books = ledger_factory(), Clock(START + 100), {}
    broker = PaperBroker(ledger, books, 100.0, clock)
    m = market()
    books[m.up_id] = Book()
    books[m.up_id].snapshot([(0.39, 50)], [(0.43, 50)], clock.now)
    placed = run(broker.submit(order(price=0.40, post_only=True)))
    clock.now += 2
    broker.on_book(m.up_id)
    assert ledger.order(placed["id"])["filled"] == 0
    books[m.up_id].snapshot([(0.38, 50)], [(0.40, 3)], clock.now)
    broker.on_book(m.up_id)
    assert ledger.order(placed["id"])["filled"] == 3


def test_venue_settings(monkeypatch, tmp_path):
    for name in ("VENUE", "TRADING_MODE", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings(dict(os.environ))
    assert (s.venue, s.trading_mode, s.db_path.name) == ("us", "paper", "bot_paper_us.db")
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_CONFIRM", "I_UNDERSTAND_REAL_MONEY")
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x1")  # the other site's key does not unlock the US
    with pytest.raises(ValueError, match="POLYMARKET_US_KEY_ID"):
        load_settings(dict(os.environ))


def test_engine_uses_the_published_price_to_beat(tmp_path):
    rig = Rig(tmp_path)
    engine, index = rig.engine, pm.IndexFeed()
    engine.index, engine.market = index, market()
    assert engine._strike(50000.0) is None  # no index yet
    index.add([{"timestamp": START + 99, "close": "49050", "tickCount": 60}])
    assert engine._strike(49070.0) == 49020.0  # 49000 shifted by the 20 gap between the two feeds
