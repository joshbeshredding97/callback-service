"""FastAPI dashboard and controls."""
import asyncio
import base64
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from .config import ROOT


class ModeBody(BaseModel):
    mode: str
    confirm: str = ""


class CloseBody(BaseModel):
    trade_id: int


class ToggleBody(BaseModel):
    on: bool


def create_app(engine, run_engine: bool = True) -> FastAPI:
    s = engine.s
    ws_token = secrets.token_urlsafe(24)

    @asynccontextmanager
    async def lifespan(_):
        if run_engine:
            await engine.start()
        yield
        await engine.stop()

    app = FastAPI(title="Whale Sniper AI", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def authorized(header: str) -> bool:
        try:
            scheme, value = header.split(" ", 1)
            password = base64.b64decode(value).decode().split(":", 1)[1]
        except (ValueError, IndexError, UnicodeDecodeError):
            return False
        return scheme.lower() == "basic" and secrets.compare_digest(password.encode(), s.dashboard_password.encode())

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if s.dashboard_password:
            if not authorized(request.headers.get("authorization", "")):
                return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Whale Sniper"'})
        elif request.url.hostname not in ("127.0.0.1", "localhost", "::1"):
            return Response("Set DASHBOARD_PASSWORD to use this host name", status_code=403)  # DNS rebinding
        # a custom header cannot be sent cross-site without a CORS preflight, which we never allow
        if request.method == "POST" and request.headers.get("x-requested-with") != "sniper":
            return JSONResponse({"error": "missing X-Requested-With"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/")
    async def index():
        return FileResponse(ROOT / "static" / "index.html")

    @app.get("/api/state")
    async def state():
        return engine.snapshot()

    @app.get("/api/ws-token")
    async def token():
        return {"token": ws_token}

    @app.websocket("/ws")
    async def ws(socket: WebSocket, token: str = ""):
        if not secrets.compare_digest(token.encode(), ws_token.encode()):
            await socket.close(code=1008)
            return
        await socket.accept()
        try:
            while True:
                await socket.send_json(engine.snapshot())
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.post("/api/mode")
    async def mode(body: ModeBody):
        try:
            engine.set_mode(body.mode, body.confirm)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return {"mode": engine.mode}

    @app.post("/api/auto")
    async def auto(body: ToggleBody):
        engine.set_auto(body.on)
        return {"auto_trade": body.on}

    @app.post("/api/stop")
    async def stop():
        try:
            await engine.emergency_stop()
        except Exception as e:
            return {"stopped": True, "warning": f"stopped, but could not check resting orders: {e}"}
        return {"stopped": True}

    @app.post("/api/close")
    async def close(body: CloseBody):
        result = await engine.executor.exit(body.trade_id, "manual")
        return result if result["ok"] else {**result, "warning": f"not sold: {result['reason']}"}

    @app.post("/api/close-all")
    async def close_all():
        results = await engine.executor.close_all()
        failed = [f"#{r['trade_id']}: {r['reason']}" for r in results if not r["ok"]]
        return {"results": results, **({"warning": "not sold: " + "; ".join(failed)} if failed else {})}

    @app.post("/api/clear-stop")
    async def clear_stop():
        engine.risk.set_stop(False)
        return {"stopped": False}

    @app.post("/api/resume")
    async def resume():
        engine.risk.resume(engine.mode)
        return {"ok": True}

    return app
