"""All data here is synthetic and used only by tests. The application never loads it."""
import itertools

import pytest

from whale.db import DB, now_ms

ids = itertools.count(1)


def fill(coin="BTC", side="B", sz=1.0, start=0.0, px=100.0, oid=None, t=None, pnl=0.0, fee=0.0):
    i = next(ids)
    return {"coin": coin, "side": side, "sz": str(sz), "startPosition": str(start), "px": str(px),
            "oid": oid or i, "tid": i, "time": t or now_ms(), "closedPnl": str(pnl), "fee": str(fee)}


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


class FakeHL:
    last_ok = None

    def __init__(self):
        self.positions = {}

    async def info(self, body, low=False):
        if body["type"] == "clearinghouseState":
            items = self.positions.get((body["user"], body["dex"]), [])
            return {"marginSummary": {"accountValue": "5000"}, "assetPositions": [{"position": p} for p in items]}
        raise AssertionError(body)

    async def close(self):
        pass


@pytest.fixture
def hl():
    return FakeHL()
