from __future__ import annotations
import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Depends, HTTPException, WebSocket, WebSocketDisconnect, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import Env
from .engine import Engine
from . import backtest as bt
from .collect import collect

log = logging.getLogger("api")
DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


class ModeBody(BaseModel):
    mode: str
    confirm: str = ""


def create_app(env: Env | None = None, engine: Engine | None = None, run_engine: bool = True) -> FastAPI:
    env = env or Env()
    eng = engine or Engine(env)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_engine:
            await eng.start()
        yield
        if run_engine:
            await eng.stop()

    app = FastAPI(title="WHALE AI SNIPER PRO", lifespan=lifespan)
    app.state.engine = eng
    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in env.cors_origins.split(",") if o.strip()],
                       allow_methods=["*"], allow_headers=["*"])

    def authed(token: str | None) -> bool:
        if not env.dashboard_token:
            return env.host in ("127.0.0.1", "localhost", "::1")       # tokenless is only OK on loopback
        return bool(token) and hmac.compare_digest(token, env.dashboard_token)

    async def auth(request: Request):
        h = request.headers.get("authorization", "")
        tok = h[7:] if h.lower().startswith("bearer ") else request.query_params.get("token")
        if not authed(tok):
            raise HTTPException(401, "invalid or missing dashboard token")

    @app.get("/api/health")
    async def health():
        return {"ok": True, "running": eng.cfg.running, "auth_required": bool(env.dashboard_token)}

    @app.get("/api/state", dependencies=[Depends(auth)])
    async def state():
        return eng.snapshot()

    @app.get("/api/whales", dependencies=[Depends(auth)])
    async def whales(n: int = 100):
        return {"tracked": len(eng.whales.universe), "scored": len(eng.whales.stats), "status": eng.whales.status, "top": eng.whales.top(min(n, 100))}

    @app.get("/api/config", dependencies=[Depends(auth)])
    async def get_config():
        return eng.cfg.to_dict()

    @app.put("/api/config", dependencies=[Depends(auth)])
    async def put_config(patch: dict):
        patch = {k: v for k, v in patch.items() if k not in ("running", "mode")}      # these have dedicated, guarded endpoints
        changed = eng.cfg.update(patch)
        eng.persist_cfg()
        return {"changed": changed, "config": eng.cfg.to_dict()}

    @app.post("/api/control/start", dependencies=[Depends(auth)])
    async def start():
        return await eng.start_bot()

    @app.post("/api/control/stop", dependencies=[Depends(auth)])
    async def stop():
        return await eng.stop_bot()

    @app.post("/api/control/kill", dependencies=[Depends(auth)])
    async def kill():
        return {"ok": True, "detail": await eng.kill_switch()}

    @app.post("/api/control/mode", dependencies=[Depends(auth)])
    async def mode(b: ModeBody):
        if b.mode not in ("paper", "semi", "auto"):
            raise HTTPException(400, "mode must be paper|semi|auto")
        old = eng.cfg.mode
        eng.cfg.mode = b.mode
        kind, note = eng.exec_kind()
        if kind == "live" and b.confirm != "LIVE":
            eng.cfg.mode = old
            raise HTTPException(409, "switching to a REAL-MONEY mode requires confirm='LIVE'")
        eng.persist_cfg()
        await eng.notify.send("info", f"Mode set to {b.mode.upper()} - {note}", "warn" if kind == "live" else "info")
        return {"ok": True, "mode": b.mode, "exec_kind": kind, "note": note}

    @app.post("/api/proposals/{pid}/approve", dependencies=[Depends(auth)])
    async def approve(pid: str):
        return await eng.approve(pid)

    @app.post("/api/proposals/{pid}/reject", dependencies=[Depends(auth)])
    async def reject(pid: str):
        return eng.reject(pid)

    @app.post("/api/backtest/run", dependencies=[Depends(auth)])
    async def run_bt(half_spread: float = 0.01):
        return await asyncio.to_thread(bt.full_report, eng.db, eng.cfg, eng.composite, eng.calib, half_spread)

    @app.post("/api/backtest/optimize", dependencies=[Depends(auth)])
    async def run_opt(iters: int = 150):
        return await asyncio.to_thread(bt.optimize_weights, eng.db, eng.cfg, eng.composite, min(iters, 1000))

    @app.post("/api/collect", dependencies=[Depends(auth)])
    async def run_collect(windows: int = 100):
        return await collect(env, eng.db, min(windows, 1000))

    @app.post("/api/recalibrate", dependencies=[Depends(auth)])
    async def recal():
        return await asyncio.to_thread(eng.refit)

    @app.post("/api/test-notification", dependencies=[Depends(auth)])
    async def test_notify():
        await eng.notify.send("info", "Test notification from WHALE AI SNIPER PRO")
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(sock: WebSocket, token: str | None = Query(None)):
        if not authed(token):
            await sock.close(code=4401)
            return
        await sock.accept()
        try:
            while True:
                await sock.send_text(json.dumps(eng.snapshot(), default=str))
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError):
            pass

    if DIST.exists():
        app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

        @app.get("/{path:path}")
        async def spa(path: str):
            f = DIST / path
            return FileResponse(f if path and f.is_file() else DIST / "index.html")
    return app
