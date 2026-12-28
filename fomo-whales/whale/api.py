import asyncio
import contextlib
import json
import logging
import re
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config
from .service import Service

ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class Alias(BaseModel):
    wallet: str
    username: str


def same_origin(origin, host):
    return not origin or urlsplit(origin).netloc == host


def create_app(service=None, start_workers=True):
    @contextlib.asynccontextmanager
    async def lifespan(app):
        app.state.service = service or Service()
        if start_workers:
            await app.state.service.start()
        yield
        if start_workers:
            await app.state.service.stop()

    app = FastAPI(title="Perps Whale Tracker, Hyperliquid public data (read-only)", lifespan=lifespan)

    @app.middleware("http")
    async def block_cross_site_writes(request: Request, call_next):
        if request.method not in ("GET", "HEAD") and not same_origin(request.headers.get("origin"), request.headers.get("host")):
            return JSONResponse({"detail": "cross-origin request refused"}, 403)
        return await call_next(request)

    def svc() -> Service:
        return app.state.service

    @app.get("/api/state")
    async def state():
        return svc().state()

    @app.get("/api/health")
    async def health():
        return svc().state()["health"]

    @app.get("/api/whales/{wallet}/trades")
    async def trades(wallet: str):
        return svc().db.closing_trades(wallet.lower())

    @app.post("/api/settings")
    async def settings(values: dict[str, int]):
        try:
            svc().db.set_settings(values)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return svc().db.settings()

    @app.post("/api/alias")
    async def alias(a: Alias):
        if not ADDRESS.match(a.wallet):
            raise HTTPException(400, "not a wallet address")
        name = a.username.strip()[:40]
        if name:
            svc().db.x("INSERT OR REPLACE INTO aliases VALUES(?,?)", a.wallet.lower(), name)
        else:
            svc().db.x("DELETE FROM aliases WHERE wallet=?", a.wallet.lower())
        return {"ok": True}

    @app.post("/api/rerank")
    async def rerank():
        svc().rerank.set()
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        if not same_origin(sock.headers.get("origin"), sock.headers.get("host")):
            await sock.close(1008)
            return
        await sock.accept()
        queue = asyncio.Queue(maxsize=200)
        svc().clients.add(queue)
        try:
            await sock.send_text(json.dumps({"type": "state", "state": svc().state()}))
            loop = asyncio.get_running_loop()
            next_state = loop.time() + 3
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), max(0.05, next_state - loop.time()))
                    await sock.send_text(json.dumps(msg))
                except asyncio.TimeoutError:
                    await sock.send_text(json.dumps({"type": "state", "state": svc().state()}))
                    next_state = loop.time() + 3
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            svc().clients.discard(queue)

    dist = config.ROOT / "frontend" / "dist"
    if dist.exists():
        app.mount("/", StaticFiles(directory=dist, html=True), name="ui")
    else:
        @app.get("/")
        async def missing():
            return HTMLResponse("Dashboard not built. Run: cd frontend && npm install && npm run build", 503)
    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
