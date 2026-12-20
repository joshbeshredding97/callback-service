"""Entry point:  python -m sniper.main"""
import logging
import sys
import uvicorn
from .config import Env
from .api import create_app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    env = Env()
    if env.host not in ("127.0.0.1", "localhost", "::1") and not env.dashboard_token:
        sys.exit("Refusing to bind to a non-loopback address without DASHBOARD_TOKEN set (the dashboard can place trades).")
    if env.live_trading_enabled:
        logging.warning("LIVE_TRADING_ENABLED=true : SEMI/AUTO modes can place REAL orders.")
    uvicorn.run(create_app(env), host=env.host, port=env.port, log_level="info")


if __name__ == "__main__":
    main()
