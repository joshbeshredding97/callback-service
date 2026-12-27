import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import Settings  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.state import Candle, MarketMeta, MarketState  # noqa: E402

# A fixed, minute-aligned clock. All market data in these tests is synthetic test
# fixtures; the application itself never generates data.
NOW = 1_800_000_000


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture
def db():
    database = Database(":memory:")
    yield database
    database.close()


def make_state(price=5.0, step=0.0, bars=1500, now=NOW) -> MarketState:
    state = MarketState("BTC", MarketMeta("KXBTCPERP", "0.0001 BTC", "active", 0.0001, 1.0, price))
    for i in range(bars):
        close = price - step * (bars - 1 - i)
        ts = now - 60 * (bars - 1 - i)
        state.candles[ts] = Candle(ts, close - step, close + 0.001, close - step - 0.001, close, 100.0)
    set_book(state, price, now)
    state.ticker_updated = state.trades_updated = now
    state.reference_price = price
    return state


def set_book(state, mid, now=NOW, size=1000.0):
    state.book.replace([[f"{mid - 0.0001 - i * 0.0001:.4f}", str(size)] for i in range(20)],
                       [[f"{mid + 0.0001 + i * 0.0001:.4f}", str(size)] for i in range(20)], now)
    state.book.updated = now


def raw_trade(i, price=5.0, count=10.0, side="bid", ts=NOW, **extra):
    return {"trade_id": f"t{i}", "price": str(price), "count": str(count), "taker_side": side,
            "ts_ms": int(ts * 1000), "is_block_trade": False, **extra}
