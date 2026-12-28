"""Read-only Polymarket HTTP client. No API key, no wallet, no trading."""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DATA = "https://data-api.polymarket.com/v2"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

_lock = threading.Lock()
_next_slot = 0.0
MIN_INTERVAL = 0.07  # ~14 req/s overall, well under the published limits


def get(base, path, **params):
    global _next_slot
    url = base + path
    query = {k: v for k, v in params.items() if v is not None}
    if query:
        url += "?" + urllib.parse.urlencode(query)
    for attempt in range(4):
        with _lock:
            wait = _next_slot - time.monotonic()
            _next_slot = max(time.monotonic(), _next_slot) + MIN_INTERVAL
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "smart-money-signals/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500 or attempt == 3:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)


def pages(path, max_pages, **params):
    """Follow v2 cursors. Returns (rows, truncated)."""
    rows, cursor = [], None
    for _ in range(max_pages):
        body = get(DATA, path, cursor=cursor, **params)
        rows += body.get("data") or []
        page = body.get("pagination") or {}
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            return rows, False
    return rows, True


def user_stats(wallet):
    return get(DATA, "/user-stats", user=wallet).get("data")


def positions(wallet, status, max_pages, **extra):
    return pages("/positions", max_pages, user=wallet, status=status, limit=500,
                 sort_by="TIMESTAMP", **extra)


def trades(**params):
    return get(DATA, "/trades", **params).get("data") or []


def tokens(condition_id):
    return get(DATA, "/tokens", condition=condition_id).get("data") or []


def market(condition_id):
    rows = get(GAMMA, "/markets", condition_ids=condition_id)
    return rows[0] if rows else None


def book(token_id):
    """(best_bid, best_ask); either may be None."""
    body = get(CLOB, "/book", token_id=token_id)
    bids = [float(x["price"]) for x in body.get("bids") or []]
    asks = [float(x["price"]) for x in body.get("asks") or []]
    return (max(bids) if bids else None), (min(asks) if asks else None)
