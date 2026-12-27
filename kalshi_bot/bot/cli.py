"""usage: python run.py [serve|verify|test-telegram]"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .config import Settings, load_settings
from .server import create_app
from .telegram import Telegram
from .verify import run_verify


def setup_logging(settings: Settings) -> None:
    Path(settings.log_path).parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(),
                RotatingFileHandler(settings.log_path, maxBytes=5_000_000, backupCount=5)]
    logging.basicConfig(level=settings.log_level.upper(), handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs at INFO, which would include the Telegram bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)


async def main(argv: list[str]) -> int:
    command = argv[0] if argv else "serve"
    try:
        settings = load_settings()
    except ValueError as exc:
        print(f"Configuration error: {exc}")
        return 2
    setup_logging(settings)
    if command == "verify":
        return await run_verify(settings)
    if command == "test-telegram":
        telegram = Telegram(settings.telegram_bot_token, settings.telegram_chat_id)
        if not telegram.enabled:
            print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
            return 2
        ok = await telegram.send("Kalshi whale bot: test message. Alerts are working.")
        await telegram.close()
        print("Sent." if ok else f"Failed: {telegram.last_error}")
        return 0 if ok else 1
    if command == "serve":
        app = create_app(settings)
        print(f"Dashboard: http://{settings.host}:{settings.port}/  (paper trading only)")
        server = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port,
                                               log_config=None, access_log=False))
        await server.serve()
        return 0 if server.started else 1
    print(__doc__)
    return 2
