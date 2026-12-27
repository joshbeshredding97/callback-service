"""Stage 1 check: confirm which crypto perpetual markets Kalshi actually lists."""
from __future__ import annotations

from .auth import KalshiSigner
from .config import Settings
from .rest import KalshiError, KalshiRest
from .state import parse_market


async def run_verify(settings: Settings) -> int:
    signer = None
    if settings.has_kalshi_credentials:
        signer = KalshiSigner(settings.kalshi_api_key_id, settings.kalshi_private_key_path)
    rest = KalshiRest(settings.rest_url, signer, settings.kalshi_requests_per_second)
    try:
        status = await rest.exchange_status()
        print(f"Environment : {settings.kalshi_env}  ({settings.rest_url})")
        print(f"Exchange    : active={status.get('exchange_active')} "
              f"trading={status.get('trading_active')}")
        listed = {m.get("ticker"): m for m in await rest.markets()}
        missing = 0
        for asset, ticker in settings.markets.items():
            meta = parse_market(listed.get(ticker))
            if meta is None:
                print(f"  {asset:4} {ticker:12} NOT LISTED - will not be subscribed")
                missing += 1
                continue
            print(f"  {asset:4} {ticker:12} {meta.status:8} {meta.title:14} "
                  f"price={meta.price} per contract  (~${meta.price / meta.units:,.4f} per {asset})")
        if signer is None:
            print("Credentials : none. Public REST polling will be used (no WebSocket).")
        else:
            try:
                tiers = await rest.fee_tiers()
                rates = tiers.get("taker_fee_rates", {})
                print("Credentials : accepted. Your taker fee rates:",
                      {t: rates.get(t) for t in settings.markets.values()})
            except KalshiError as exc:
                print(f"Credentials : REJECTED ({exc})")
                return 1
        return 1 if missing == len(settings.markets) else 0
    except KalshiError as exc:
        print(f"Kalshi is unreachable: {exc}")
        return 1
    finally:
        await rest.close()
