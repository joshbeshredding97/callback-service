import lz4.frame
import pytest

from whale import ranking
from whale.db import DB
from whale.hl import Budget, Hyperliquid
from .conftest import fill

DAY = 86_400_000
NOW = 1_800_000_000_000
SETTINGS = {k: v[0] for k, v in __import__("whale.config").config.SETTINGS.items()}


def stats(wallet, pnls, **kw):
    fs = [fill(side="A", start=1, pnl=p, t=NOW - (len(pnls) - i) * DAY) for i, p in enumerate(pnls)]
    s = ranking.wallet_stats(wallet, fs, 10_000, 10_000, kw.get("unreal", 0), NOW - 30 * DAY, NOW, False)
    s["hl_month_pnl"] = 1.0
    s.update({k: v for k, v in kw.items() if k != "unreal"})
    return s


def test_stats():
    s = stats("a", [100, -50, 200])
    assert s["realized_pnl"] == 250 and s["closed_trades"] == 3
    assert s["win_rate"] == pytest.approx(2 / 3)
    assert s["max_drawdown"] == 50 and s["roi"] == pytest.approx(0.025)
    assert s["long_pnl"] == 250 and s["short_trades"] == 0


def test_volume_alone_does_not_win():
    skilled = stats("skilled", [100] * 12)
    churner = stats("churner", [50, -49] * 6, volume=10**9)
    assert [s["wallet"] for s in ranking.rank([churner, skilled])] == ["skilled", "churner"]


def test_open_losses_are_penalised():
    clean = stats("clean", [100] * 12)
    bagholder = stats("bag", [100] * 12, unreal=-5000)
    best = ranking.rank([bagholder, clean])
    assert best[0]["wallet"] == "clean" and best[1]["open_loss_warning"]


def test_eligibility_and_top10():
    assert not ranking.eligible(stats("x", [-100] * 12), SETTINGS)
    assert not ranking.eligible(stats("x", [100] * 3), SETTINGS)
    assert len(ranking.rank([stats(str(i), [i + 1] * 12) for i in range(15)])) == 10


def test_candidates_from_builder_file(tmp_path):
    head = "time,user,coin,side,px,sz,crossed,special_trade_type,tif,is_trigger,counterparty,closed_pnl,twap_id,builder_fee"
    rows = [f"2026-01-0{d}T00:00:0{d}Z,0xWIN,BTC,Ask,100,1,true,Na,Gtc,false,0x1,10,0,0.1" for d in range(1, 4)]
    rows += [r.replace("0xWIN", "0xLOSE").replace(",10,0,", ",-10,0,") for r in rows]
    path = tmp_path / "d.lz4"
    path.write_bytes(lz4.frame.compress("\n".join([head] + rows).encode()))
    assert ranking.pick_candidates(ranking.scan_files([("20260101", path)]), SETTINGS) == ["0xwin"]


async def _paging():
    hl = Hyperliquid()
    pages = [[{"tid": i, "time": i} for i in range(2000)], [{"tid": i, "time": i} for i in range(1999, 2100)]]

    async def info(body, low=False):
        return pages.pop(0)

    hl.info = info
    fills, truncated = await hl.fills_since("0xa", 0)
    await hl.close()
    return fills, truncated


def test_paging_dedupes_boundary():
    import asyncio
    fills, truncated = asyncio.run(_paging())
    assert len(fills) == 2100 and not truncated


def test_budget_reserves_for_live_monitoring():
    import asyncio

    async def run():
        b = Budget(per_minute=1000, reserve=300)
        await asyncio.wait_for(b.take(200, low=True), 0.1)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(b.take(20, low=True), 0.1)
        await asyncio.wait_for(b.take(20), 0.1)

    asyncio.run(run())


def test_paging_stops_early_for_bots():
    import asyncio

    async def run():
        hl = Hyperliquid()
        calls = []

        async def info(body, low=False):
            calls.append(1)
            return [{"tid": i, "time": i} for i in range(2000)]  # 2000 fills in two seconds

        hl.info = info
        result = await hl.fills_since("0xa", 0, max_per_day=1500)
        await hl.close()
        return result, len(calls)

    assert asyncio.run(run()) == ((None, True), 1)


def test_volume_has_no_weight():
    assert "volume" not in ranking.WEIGHTS and sum(ranking.WEIGHTS.values()) == pytest.approx(1)
    small = stats("small", [100] * 12, volume=1)
    huge = stats("huge", [100] * 12, volume=10**12)
    assert len({s["score"] for s in ranking.rank([small, huge])}) == 1


def test_profit_must_be_confirmed_by_hyperliquid():
    assert ranking.eligible(stats("x", [100] * 12), SETTINGS)
    for bad in (None, -5.0):
        assert not ranking.eligible(stats("x", [100] * 12, hl_month_pnl=bad), SETTINGS)


def test_side_boards():
    a, b = stats("a", [10] * 6), stats("b", [50] * 6)
    boards = ranking.side_boards([a, b], {"a"})
    assert [r["wallet"] for r in boards["long"]] == ["b", "a"] and boards["short"] == []
    assert [r["monitored"] for r in boards["long"]] == [False, True]
