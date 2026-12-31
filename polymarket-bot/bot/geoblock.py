"""Polymarket blocks order placement from some locations. Live mode refuses to
start unless Polymarket's own endpoint says this server is allowed."""
from __future__ import annotations

import httpx

URL = "https://polymarket.com/api/geoblock"


async def check_geoblock(client: httpx.AsyncClient | None = None) -> dict:
    """Returns {"blocked": bool | None, ...}; None means the check failed."""
    try:
        async with client or httpx.AsyncClient(timeout=10) as c:
            response = await c.get(URL)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data.get("blocked"), bool):
            raise ValueError("unexpected response")
        return {"blocked": data["blocked"], "country": data.get("country"), "region": data.get("region")}
    except Exception as exc:
        return {"blocked": None, "error": type(exc).__name__}
