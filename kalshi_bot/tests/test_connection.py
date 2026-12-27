import asyncio
import base64
import json
import re
from pathlib import Path

import httpx
import pytest
import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from bot.auth import KalshiSigner
from bot.rest import KalshiError, KalshiRest
from bot.ws import KalshiFeedSocket

from conftest import make_state


def write_key(tmp_path, key):
    path = tmp_path / "key.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return str(path)


def verify(public_key, headers, method, path):
    message = (headers["KALSHI-ACCESS-TIMESTAMP"] + method + path).encode()
    signature = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"])
    if isinstance(public_key, ed25519.Ed25519PublicKey):
        public_key.verify(signature, message)
    else:
        public_key.verify(signature, message, padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256())


@pytest.mark.parametrize("key", [rsa.generate_private_key(65537, 2048),
                                 ed25519.Ed25519PrivateKey.generate()])
def test_signature_covers_timestamp_method_and_path(tmp_path, key):
    signer = KalshiSigner("kid", write_key(tmp_path, key))
    headers = signer.headers("GET", "/trade-api/v2/margin/fee_tiers?x=1")
    verify(key.public_key(), headers, "GET", "/trade-api/v2/margin/fee_tiers")


def test_no_code_can_send_an_order():
    """Real-money trading must be impossible: Kalshi access is GET-only."""
    source = "".join(p.read_text() for p in (Path(__file__).parent.parent / "bot").glob("*.py"))
    kalshi = (Path(__file__).parent.parent / "bot" / "rest.py").read_text()
    assert not re.search(r"\.(post|put|delete|patch|request)\(", kalshi)
    assert "/margin/orders" not in source and "/portfolio/" not in source


def rest_with(handler, **kwargs):
    return KalshiRest("https://example.test/trade-api/v2", transport=httpx.MockTransport(handler),
                      per_second=1000, **kwargs)


def test_rate_limit_is_retried(monkeypatch):
    calls = []

    async def no_sleep(_):
        pass

    def handler(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={})
        return httpx.Response(200, json={"markets": []})

    monkeypatch.setattr("bot.rest.asyncio.sleep", no_sleep)
    rest = rest_with(handler)
    assert asyncio.run(rest.markets()) == []
    assert calls == ["GET", "GET"] and rest.throttled == 1


def test_client_errors_are_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, json={"error": "no"})

    with pytest.raises(KalshiError) as error:
        asyncio.run(rest_with(handler).markets())
    assert error.value.status == 401 and len(calls) == 1


def test_websocket_auth_book_trades_and_reconnect_on_gap(tmp_path, monkeypatch):
    """A local server that behaves as perps_asyncapi.yaml describes."""
    key = ed25519.Ed25519PrivateKey.generate()
    signer = KalshiSigner("kid", write_key(tmp_path, key))
    connections, subscriptions = [], []

    async def server(socket):
        verify(key.public_key(), socket.request.headers, "GET", "/trade-api/ws/v2/margin")
        connections.append(1)
        for _ in range(2):
            subscriptions.append(json.loads(await socket.recv()))
        t = "KXBTCPERP"
        send = lambda m: socket.send(json.dumps(m))
        await send({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "msg": {
            "market_ticker": t, "bid": [["4.0000", "10"]], "ask": [["4.0002", "10"]]}})
        await send({"type": "orderbook_delta", "sid": 1, "seq": 2, "msg": {
            "market_ticker": t, "price": "4.0001", "delta": "5.00", "side": "bid"}})
        await send({"type": "trade", "sid": 2, "seq": 1, "msg": {
            "market_ticker": t, "trade_id": "a", "price": "4.0002", "count": "3",
            "taker_side": "bid", "is_block_trade": False, "ts_ms": 1_800_000_000_000}})
        if len(connections) == 1:
            await asyncio.sleep(0.2)
            await send({"type": "orderbook_delta", "sid": 1, "seq": 9, "msg": {
                "market_ticker": t, "price": "4.0001", "delta": "1", "side": "bid"}})
        await asyncio.sleep(10)

    real_sleep = asyncio.sleep

    async def scenario():
        state = make_state()
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            feed = KalshiFeedSocket(f"ws://127.0.0.1:{port}/trade-api/ws/v2/margin", signer,
                                    {state.ticker: state})
            task = asyncio.create_task(feed.run())
            for _ in range(100):
                await real_sleep(0.1)
                if len(connections) == 2 and feed.healthy:
                    break
            healthy = feed.healthy
            task.cancel()
        return feed, state, healthy

    feed, state, healthy = asyncio.run(scenario())
    assert healthy and len(connections) == 2 and feed.reconnects == 1
    assert "SequenceGap" in feed.last_error
    assert state.book.best_bid == 4.0001 and state.book.best_ask == 4.0002
    assert len(state.trades) == 1 and state.trades[0].side == "buy"  # de-duplicated
    assert subscriptions[0]["params"]["channels"] == ["orderbook_delta", "trade"]
