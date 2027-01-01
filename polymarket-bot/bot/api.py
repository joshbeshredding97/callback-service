"""Dashboard API (FastAPI)."""
from __future__ import annotations

import contextlib
import secrets
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .app import BotApp
from .config import Settings

DIST = Path(__file__).resolve().parent.parent / "dashboard" / "dist"


async def snapshot(bot: BotApp) -> dict:
    engine = bot.engine
    ledger, s, btc, now = engine.ledger, engine.s, engine.btc, time.time()
    try:
        available = await engine.broker.available_cash()
        reserved = ledger.reserved_buy_cash()
        balance = available + reserved
    except Exception:
        available = balance = None
    positions, unrealized = [], 0.0
    for p in ledger.open_positions():
        value = engine.mark(p)
        pnl = None if value is None else value - p["cost"]
        unrealized += pnl or 0
        positions.append({**p, "avg_price": p["cost"] / p["shares"] if p["shares"] else None, "unrealized": pnl})
    market = None
    if engine.market:
        m = engine.market
        book = lambda token: (lambda b: {"bid": b.best_bid, "ask": b.best_ask} if b else {})(engine.books.get(token))
        us = s.venue == "us"
        url = "https://polymarket.us" if us else f"https://polymarket.com/event/{m.slug}"
        strike = m.price_to_beat if us else (engine.strike[1] if engine.strike else None)
        market = {"slug": m.slug, "title": m.title, "url": url, "start": m.start_ts, "end": m.end_ts,
                  "time_left": max(m.end_ts - now, 0), "up": book(m.up_id), "down": book(m.down_id),
                  "strike": strike,
                  "index": engine.index.latest()[1] if engine.index and engine.index.latest() else None,
                  "price_source": "BRTI" if us else engine.strike[0] if engine.strike else btc.source()}
    signal = engine.signal
    agreement = engine.db.one(
        "SELECT COUNT(*) n, COALESCE(SUM(winner=proxy_winner),0) same FROM resolutions WHERE proxy_winner IS NOT NULL")
    return {
        "venue": s.venue, "mode": s.trading_mode, "enabled": engine.enabled, "halted": engine.halted, "status": engine.status,
        "time": now, "geoblock": bot.geoblock,
        "balance": balance, "available": available,
        "equity": None if balance is None else balance + sum(p["cost"] + (p["unrealized"] or 0) for p in positions),
        "btc": {"price": btc.price(), "source": btc.source(),
                "coinbase": btc.price("coinbase"), "binance": btc.price("binance"),
                "volume_60s": sum(btc.volume(60)), "book_imbalance": btc.book_imbalance()},
        "feeds": {**btc.status, "polymarket": engine.book_feed.status if engine.book_feed else None},
        "market": market,
        "signal": {"direction": signal.direction, "up": signal.confidence_up, "down": signal.confidence_down,
                   "fair_up": signal.fair_up, "groups": signal.groups, "components": signal.components,
                   "reasons": signal.reasons},
        "orders": ledger.open_orders(),
        "filled_orders": engine.db.all("SELECT * FROM orders WHERE filled>0 ORDER BY id DESC LIMIT 30"),
        "positions": positions, "unrealized": unrealized,
        "stats": ledger.stats(),
        "history": engine.db.all("SELECT * FROM positions WHERE status='CLOSED' ORDER BY closed DESC LIMIT 50"),
        "whales": engine.whales.snapshot() if engine.whales else None,
        "settings": s.risk_dict(),
        "events": engine.db.all("SELECT ts,level,message FROM events ORDER BY id DESC LIMIT 40"),
        "proxy_agreement": agreement,
    }


def create_app(settings: Settings, bot: BotApp | None = None) -> FastAPI:
    bot = bot or BotApp(settings)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        await bot.start()
        try:
            yield
        finally:
            await bot.stop()

    app = FastAPI(title="Polymarket BTC 5m bot", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    # Blocks DNS-rebinding attacks against a localhost dashboard.
    hosts = ["127.0.0.1", "localhost", "[::1]", settings.dashboard_host, *settings.dashboard_allowed_hosts]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[h for h in hosts if h not in ("0.0.0.0", "::")])

    def auth(authorization: str = Header(default="")):
        if settings.dashboard_token and not secrets.compare_digest(
                authorization.encode(), f"Bearer {settings.dashboard_token}".encode()):
            raise HTTPException(401, "Dashboard token required")

    def write(x_bot_request: str = Header(default=""), _=Depends(auth)):
        # A custom header cannot be sent cross-site without CORS approval, which is never given.
        if x_bot_request != "1":
            raise HTTPException(403, "Missing X-Bot-Request header")

    @app.get("/api/state", dependencies=[Depends(auth)])
    async def state():
        return await snapshot(bot)

    @app.post("/api/control/{action}", dependencies=[Depends(write)])
    async def control(action: str):
        engine = bot.engine
        if action == "on":
            await engine.set_enabled(True)
        elif action == "off":
            await engine.set_enabled(False)
        elif action == "stop":
            try:
                await engine.stop_all()
            except Exception as exc:
                raise HTTPException(502, f"Trading is stopped, but cancelling failed ({type(exc).__name__}). "
                                         "Check polymarket.com.") from None
        elif action == "resume":
            engine.resume()
        elif action == "cancel-all":
            try:
                await engine.cancel_all()
            except Exception as exc:
                raise HTTPException(502, f"Cancel failed ({type(exc).__name__}). Check polymarket.com.") from None
        else:
            raise HTTPException(404, "Unknown action")
        return {"ok": True, "enabled": engine.enabled, "halted": engine.halted}

    @app.post("/api/settings", dependencies=[Depends(write)])
    async def update_settings(changes: dict):
        unknown = set(changes) - set(settings.risk_dict())
        if unknown:
            raise HTTPException(422, f"Unknown settings: {', '.join(sorted(unknown))}")
        try:
            return bot.engine.update_risk(changes)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/paper/reset", dependencies=[Depends(write)])
    async def reset_paper():
        engine = bot.engine
        if settings.is_live:
            raise HTTPException(409, "Only available in paper mode")
        await engine.broker.cancel_all()
        for table in ("orders", "fills", "positions", "pnl_events"):
            engine.db.execute(f"DELETE FROM {table}")
        engine.db.set("paper_cash", settings.starting_balance)
        engine.note(f"Paper account reset to ${settings.starting_balance:.2f}")
        return {"ok": True}

    if DIST.is_dir():
        app.mount("/", StaticFiles(directory=DIST, html=True), name="dashboard")
    else:
        @app.get("/", response_class=HTMLResponse)
        async def missing():
            return "<p>Dashboard not built. Run: <code>cd dashboard && npm ci && npm run build</code></p>"
    return app
