"""Telegram Bot API delivery (https://core.telegram.org/bots/api#sendmessage)."""
from __future__ import annotations

import asyncio
import logging

import httpx

log = logging.getLogger(__name__)


class Telegram:
    def __init__(self, token: str, chat_id: str, transport: httpx.AsyncBaseTransport | None = None,
                 min_interval: float = 1.1):
        self.token, self.chat_id = token, chat_id
        self.min_interval = min_interval  # Telegram allows about 1 message/second per chat
        self.client = httpx.AsyncClient(timeout=10.0, transport=transport)
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.sent = 0
        self.failed = 0
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def enqueue(self, text: str) -> bool:
        if not self.enabled:
            return False
        try:
            self.queue.put_nowait(text)
        except asyncio.QueueFull:
            self.failed += 1
            self.last_error = "queue full, alert dropped"
            return False
        return True

    async def send(self, text: str, attempts: int = 3) -> bool:
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        for attempt in range(attempts):
            wait = 2.0 ** attempt
            try:
                response = await self.client.post(url, json={"chat_id": self.chat_id,
                                                             "text": text[:4096]})
                if response.status_code == 200 and response.json().get("ok"):
                    self.sent += 1
                    return True
                body = response.json()
                self.last_error = f"HTTP {response.status_code}: {body.get('description')}"
                if response.status_code == 429:
                    wait = body.get("parameters", {}).get("retry_after", wait)
                elif response.status_code < 500:
                    break  # bad token or chat id: retrying cannot help
            except (httpx.HTTPError, ValueError) as exc:
                # Never include the exception text: it can contain the URL with the bot token.
                self.last_error = type(exc).__name__
            if attempt < attempts - 1:
                await asyncio.sleep(wait)
        self.failed += 1
        log.warning("telegram delivery failed: %s", self.last_error)
        return False

    async def run(self) -> None:
        while True:
            await self.send(await self.queue.get())
            await asyncio.sleep(self.min_interval)

    async def close(self) -> None:
        await self.client.aclose()
