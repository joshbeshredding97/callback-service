#!/usr/bin/env python3
"""Start the bot and dashboard: python run.py"""
import logging
import sys

import uvicorn

from bot.api import create_app
from bot.config import load_settings
from bot.lock import acquire


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Request-level logs from HTTP libraries are noisy and can include identifiers.
    for name in ("httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        settings = load_settings()
    except ValueError as exc:
        sys.exit(f"Configuration error: {exc}")
    lock = acquire(settings.data_dir)
    if settings.is_live:
        logging.getLogger("bot").warning("*** LIVE TRADING MODE: real money is at risk ***")
    print(f"Dashboard: http://{settings.dashboard_host}:{settings.dashboard_port}  mode={settings.trading_mode}")
    uvicorn.run(create_app(settings), host=settings.dashboard_host, port=settings.dashboard_port,
                log_level="warning")
    lock.close()


if __name__ == "__main__":
    main()
