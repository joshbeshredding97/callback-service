"""python -m signal_engine            run engine + tracker + copy trader + dashboard
python -m signal_engine wallet 0x...   show why a wallet does or does not qualify
"""
import json
import logging
import sys
import threading

from . import config, tracker, wallets
from .copytrader import connect
from .copytrader.copier import Copier
from .copytrader.ledger import Ledger
from .engine import Engine
from .store import Store
from .web import make_server


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if sys.argv[1:2] == ["wallet"] and len(sys.argv) == 3:
        p = wallets.build_profile(sys.argv[2].lower())
        p.pop("families", None)
        print(json.dumps(p, indent=2))
        return
    if len(sys.argv) > 1:
        sys.exit(__doc__)
    store = Store(config.DB_PATH)
    engine = Engine(store)
    ledger = Ledger(config.COPY_DB_PATH)
    copier = Copier(ledger, lambda: connect.live_broker(ledger))
    server = make_server(store, engine, copier)  # fails here if another copy is running
    stop = threading.Event()
    logging.info("Copy trader in %s mode: http://%s:%s/copy", copier.mode.upper(), config.HOST,
                 config.PORT)
    for target, args in ((engine.run, (stop,)), (tracker.run, (store, stop)),
                         (copier.run, (stop,))):
        threading.Thread(target=target, args=args, daemon=True).start()
    if config.HOST != "127.0.0.1" and not config.DASHBOARD_PASSWORD:
        logging.warning("Dashboard is reachable from the network with no DASHBOARD_PASSWORD")
    logging.info("Dashboard on http://%s:%s", config.HOST, config.PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
