import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import Settings  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.engine import Engine  # noqa: E402
from bot.execution.paper import PaperBroker  # noqa: E402
from bot.feeds.btc import BtcState  # noqa: E402
from bot.ledger import Ledger  # noqa: E402
from bot.models import Book, Market, OrderRequest, Signal  # noqa: E402

START = 1_800_000_000 // 300 * 300


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def make_market(start=START, **kw):
    n = start // 300
    return Market(slug=f"btc-updown-5m-{start}", condition_id=f"0xc{n}", up_id=f"up{n}", down_id=f"down{n}",
                  start_ts=start, end_ts=start + 300, **kw)


def run(coroutine):
    return asyncio.run(coroutine)


def set_book(books, token, bid, ask, now, bid_size=100, ask_size=100):
    books.setdefault(token, Book()).snapshot([(bid, bid_size)], [(ask, ask_size)], now)


class FakeDiscovery:
    def __init__(self):
        self.markets = {}
        self.winners = {}

    async def current(self, now):
        start = int(now) // 300 * 300
        return self.markets.setdefault(start, make_market(start))

    async def winner(self, slug):
        return self.winners.get(slug)


# Resting orders and tight exits: exercises the order-management mechanics.
MECHANICS = dict(entry_style="maker", entry_order_ttl_seconds=30, decision_interval_seconds=0,
                 no_entry_first_seconds=30, take_profit=0.10, stop_loss=0.12, stop_style="passive",
                 exit_on_reversal=True, force_exit_seconds=45)


class Rig:
    """A paper engine with a fake clock, market and price feed."""

    def __init__(self, tmp_path, **settings):
        self.clock = Clock(START + 100)
        self.settings = Settings(data_dir=tmp_path, **{**MECHANICS, **settings})
        self.db = Database(":memory:")
        self.ledger = Ledger(self.db, self.clock)
        self.books = {}
        self.broker = PaperBroker(self.ledger, self.books, self.settings.starting_balance, self.clock)
        self.btc = BtcState(self.clock)
        self.discovery = FakeDiscovery()
        self.signal = Signal("UP", 75, 25, fair_up=0.65)
        self.engine = Engine(self.settings, self.db, self.ledger, self.broker, self.discovery, self.btc,
                             self.books, clock=self.clock)
        self.engine._analyze = self._analyze
        self.market = make_market()

    def _analyze(self, now):
        self.engine.strike = ("coinbase", 50000.0)
        return self.signal

    def tick(self, seconds=0.0, bid=0.50, ask=0.52, refresh=True):
        self.clock.now += seconds
        if refresh:
            now = self.clock.now
            self.btc.add_trade("coinbase", 50000, 0.01, True, now)
            market = make_market(int(now) // 300 * 300)
            set_book(self.books, market.up_id, bid, ask, now)
            set_book(self.books, market.down_id, round(1 - ask, 2), round(1 - bid, 2), now)
        run(self.engine.step())

    def trade(self, price, size=1000, side="SELL", token=None):
        self.broker.on_trade(token or self.market.up_id, price, size, side)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


@pytest.fixture
def paper():
    clock = Clock(START + 100)
    ledger = Ledger(Database(":memory:"), clock)
    books = {}
    broker = PaperBroker(ledger, books, 100.0, clock)
    market = make_market()
    set_book(books, market.up_id, 0.50, 0.52, clock.now, bid_size=20)
    return clock, ledger, books, broker, market


def buy(market, price=0.50, size=10.0, **kw):
    return OrderRequest(market, "UP", "BUY", price, size, "entry", **kw)


@pytest.fixture
def ledger_factory():
    return lambda: Ledger(Database(":memory:"), Clock(START + 100))
