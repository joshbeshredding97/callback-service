"""Turns raw fills into position actions. `startPosition` (signed size before the fill) is
authoritative, so an add to an existing position can never be reported as an open."""
import hashlib

EPS = 1e-9


def is_perp(coin):
    return not (coin.startswith("@") or coin.startswith("#") or coin.startswith("+") or "/" in coin)


def action_for(start, end):
    if abs(start) < EPS and abs(end) < EPS:
        return None
    if abs(start) < EPS:
        return "OPEN LONG" if end > 0 else "OPEN SHORT"
    side = "LONG" if start > 0 else "SHORT"
    if abs(end) < EPS:
        return f"CLOSE {side}"
    if (start > 0) != (end > 0):
        return "REVERSE TO LONG" if end > 0 else "REVERSE TO SHORT"
    return f"{'INCREASE' if abs(end) > abs(start) else 'REDUCE'} {side}"


def group_orders(fills):
    """Merge the partial fills of each order (one order has one side)."""
    groups = {}
    for f in fills:
        if is_perp(f["coin"]):
            groups.setdefault((f["coin"], f["oid"], f["side"]), []).append(f)
    out = []
    for (coin, oid, side), fs in groups.items():
        sz = sum(float(f["sz"]) for f in fs)
        starts = [float(f["startPosition"]) for f in fs]
        start = min(starts) if side == "B" else max(starts)
        end = start + (sz if side == "B" else -sz)
        if abs(end) < max(EPS, sz * 1e-9):
            end = 0.0
        notional = sum(float(f["px"]) * float(f["sz"]) for f in fs)
        out.append({
            "coin": coin, "oid": oid, "side": side, "sz": sz, "start": start, "end": end,
            "px": notional / sz, "notional": notional,
            "closed_pnl": sum(float(f.get("closedPnl") or 0) for f in fs),
            "fee": sum(float(f.get("fee") or 0) for f in fs),
            "time": max(f["time"] for f in fs),
            "tids": sorted(f["tid"] for f in fs),
            "liquidation": any("liquidation" in f for f in fs),
        })
    return sorted(out, key=lambda o: o["time"])


def events_from_fills(wallet, fills):
    events = []
    for o in group_orders(fills):
        action = action_for(o["start"], o["end"])
        if not action:
            continue
        key = f"{wallet}:{o['coin']}:{o['oid']}:{o['tids'][0]}"
        events.append({
            "id": hashlib.sha1(key.encode()).hexdigest()[:20],
            "wallet": wallet, "coin": o["coin"], "action": action, "time": o["time"], "price": o["px"],
            "size": o["sz"], "notional": o["notional"], "position_before": o["start"], "position_after": o["end"],
            "closed_pnl": o["closed_pnl"], "fee": o["fee"], "liquidation": o["liquidation"],
            "entry_price": None, "leverage": None,
        })
    # a same-millisecond close + open must be processed close first, or the direction change is missed
    events.sort(key=lambda e: (e["time"], not e["action"].startswith("CLOSE")))
    return events
