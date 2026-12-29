"""Public data the copier needs: order books, fees, resolution, leader trades, geoblock."""
import json
import urllib.request

from .. import api

GEOBLOCK_URL = "https://polymarket.com/api/geoblock"


def book(token):
    body = api.get(api.CLOB, "/book", token_id=token)

    def levels(side, reverse):
        return sorted(((float(x["price"]), float(x["size"])) for x in body.get(side) or []),
                      reverse=reverse)

    return {"bids": levels("bids", True), "asks": levels("asks", False),
            "tick": float(body.get("tick_size") or 0.01),
            "min_size": float(body.get("min_order_size") or 5)}


def market_info(condition):
    """None if the market is closed or not accepting orders."""
    m = api.market(condition)
    if not m or m.get("closed") or m.get("acceptingOrders") is False:
        return None
    fee = (m.get("feeSchedule") or {}) if m.get("feesEnabled") else {}
    return {"title": m.get("question") or "", "version": m.get("version") or "v1",
            "fee_rate": float(fee.get("rate") or 0), "fee_exp": float(fee.get("exponent") or 1),
            "tokens": json.loads(m.get("clobTokenIds") or "[]")
            + list(m.get("positionIds") or [])}


def fee_for(shares, price, meta):
    return shares * meta.get("fee_rate", 0) * (price * (1 - price)) ** meta.get("fee_exp", 1)


def final_price(condition, token):
    """Settlement value of one share once the market has resolved, else None."""
    for t in api.tokens(condition):
        if t["token_id"] == token and t.get("resolved") and t.get("final_price") is not None:
            return float(t["final_price"])
    return None


def leader_trades(wallet, since):
    """Every fill by `wallet` (maker and taker) at or after `since`, oldest first."""
    rows, cursor = [], None
    for _ in range(10):
        body = api.get(api.DATA, "/trades", user=wallet, limit=500, taker_only="false",
                       start=int(since), cursor=cursor)
        rows += body.get("data") or []
        page = body.get("pagination") or {}
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    else:
        raise RuntimeError("leader trade history did not fit in 10 pages")
    return sorted((t for t in rows if t["timestamp"] >= since), key=lambda t: t["timestamp"])


def leader_holding(wallet, condition, token):
    """Shares of `token` the leader still holds."""
    rows, _ = api.positions(wallet, "OPEN", 1, condition=condition)
    return sum(r.get("current_size") or 0 for r in rows if r["token_id"] == token)


def geoblock():
    """Polymarket's own eligibility check for this machine's IP address. Raises on failure."""
    req = urllib.request.Request(GEOBLOCK_URL, headers={"User-Agent": "smart-money-signals/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.load(resp)
    if not isinstance(body.get("blocked"), bool):
        raise ValueError("unexpected geoblock response")
    return body
