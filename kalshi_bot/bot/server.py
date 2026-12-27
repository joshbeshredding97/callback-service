"""FastAPI app: read-only dashboard and JSON API."""
from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import indicators
from .config import ROOT, Settings
from .engine import Engine

log = logging.getLogger(__name__)
DASHBOARD = ROOT / "dashboard"
COOKIE = "dashboard_token"


def create_app(settings: Settings, engine: Engine | None = None, start: bool = True) -> FastAPI:
    engine = engine or Engine(settings)

    @asynccontextmanager
    async def lifespan(_app):
        if start:
            await engine.start()
        yield
        if start:
            await engine.stop()

    app = FastAPI(title="Kalshi Perps Whale Bot", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.engine = engine

    def authorised(value: str | None) -> bool:
        if not settings.dashboard_token:
            return True
        return bool(value) and hmac.compare_digest(value.encode(),
                                                   settings.dashboard_token.encode())

    @app.middleware("http")
    async def guard(request: Request, call_next):
        token = request.query_params.get("token")
        if token and authorised(token) and request.url.path == "/":
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                                max_age=30 * 86400)
            return response
        if not authorised(request.cookies.get(COOKIE)):
            return JSONResponse({"error": "open the dashboard with ?token=YOUR_DASHBOARD_TOKEN"}, 401)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    async def index():
        return FileResponse(DASHBOARD / "index.html")

    @app.get("/api/state")
    async def state():
        return engine.snapshot()

    @app.get("/api/health")
    async def health():
        return engine.health()

    @app.get("/api/candles/{asset}")
    async def candles(asset: str, tf: int = 1, limit: int = 120):
        market = engine.feed.states.get(asset.upper())
        if market is None or tf not in (1, 5, 15):
            raise HTTPException(404, "unknown market or timeframe")
        bars = market.closed_candles(tf)
        closes = [b.close for b in bars]
        limit = max(20, min(limit, 300))

        def aligned(period):
            series = indicators.ema_series(closes, period)
            return ([None] * (len(bars) - len(series)) + series)[-limit:]

        vwap = []
        span = 86400 // (tf * 60)
        for i in range(max(0, len(bars) - limit), len(bars)):
            vwap.append(indicators.vwap(bars[max(0, i - span + 1):i + 1]))
        return {"asset": market.asset, "tf": tf,
                "bars": [[b.ts, b.open, b.high, b.low, b.close, b.volume] for b in bars[-limit:]],
                "ema9": aligned(9), "ema21": aligned(21), "ema50": aligned(50), "vwap": vwap}

    @app.websocket("/ws")
    async def stream(socket: WebSocket):
        origin = socket.headers.get("origin")
        if origin and origin.split("://")[-1] != socket.headers.get("host"):
            await socket.close(code=1008)
            return
        if not authorised(socket.cookies.get(COOKIE)):
            await socket.close(code=1008)
            return
        await socket.accept()
        try:
            while True:
                await socket.send_json(engine.snapshot())
                await asyncio.sleep(2)
        except (WebSocketDisconnect, RuntimeError):
            pass

    app.mount("/static", StaticFiles(directory=DASHBOARD), name="static")
    return app
