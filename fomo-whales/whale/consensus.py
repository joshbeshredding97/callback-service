from collections import defaultdict


def consensus(positions, events, window_start, whale_count):
    """positions: {wallet: {coin: pos}}; events: recent events. Separates new entries from older positions."""
    coins = defaultdict(lambda: {"long": [], "short": []})
    for wallet, by_coin in positions.items():
        for coin, p in by_coin.items():
            coins[coin]["long" if p["size"] > 0 else "short"].append((wallet, p))
    entries, changes = set(), defaultdict(float)
    for e in events:
        if e["time"] < window_start:
            continue
        if e["action"].startswith(("OPEN", "REVERSE")):
            entries.add((e["wallet"], e["coin"]))
        changes[e["coin"]] += (e["position_after"] - e["position_before"]) * e["price"]
    out = []
    for coin, sides in coins.items():
        row = {"coin": coin, "net_change_usd": changes.get(coin, 0.0)}
        for side in ("long", "short"):
            held = sides[side]
            size = sum(abs(p["size"]) for _, p in held)
            row[f"{side}_whales"] = len(held)
            row[f"{side}_exposure"] = sum(p["value"] for _, p in held)
            row[f"{side}_avg_entry"] = sum(abs(p["size"]) * p["entry"] for _, p in held) / size if size else None
            new = sum((w, coin) in entries for w, _ in held)
            row[f"{side}_new"] = new
            row[f"{side}_existing"] = len(held) - new
        row["gross_exposure"] = row["long_exposure"] + row["short_exposure"]
        row["net_exposure"] = row["long_exposure"] - row["short_exposure"]
        total = row["long_whales"] + row["short_whales"]
        row["direction"] = ("LONG" if row["long_whales"] > row["short_whales"]
                            else "SHORT" if row["short_whales"] > row["long_whales"] else "SPLIT")
        row["agreement"] = max(row["long_whales"], row["short_whales"]) / total
        row["participation"] = total / whale_count if whale_count else 0
        out.append(row)
    return sorted(out, key=lambda r: (max(r["long_whales"], r["short_whales"]), r["long_exposure"] + r["short_exposure"]),
                  reverse=True)


def detect(row, min_whales):
    """(side, contested). A side is detected when enough whales agree and the money is not mostly opposite."""
    side = row["direction"]
    if side == "SPLIT" or row[f"{side.lower()}_whales"] < min_whales or row["agreement"] < 0.6:
        return None, False
    if row[f"{side.lower()}_exposure"] < 0.4 * row["gross_exposure"]:
        return None, True
    return side, False
