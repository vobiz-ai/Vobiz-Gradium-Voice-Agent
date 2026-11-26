"""Gradium text-to-speech over WebSocket, with a socket opened ahead of time.

Opening a TTS socket from India to Gradium's nearest cluster costs about 600 ms (TCP, TLS, then
setup/ready). Paying that inside a turn is the single largest avoidable delay, so the agent keeps
one socket open and ready, and opens the next one in the background as soon as it takes it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import AsyncIterator

from websockets.asyncio.client import connect
from websockets.protocol import State

log = logging.getLogger("tts")

MAX_IDLE_S = 20  # a spare older than this is replaced rather than trusted


class TTSError(RuntimeError):
    pass


class TTSStream:
    """One synthesis request on one socket: text in, mu-law 8 kHz audio out."""

    def __init__(self, url: str, api_key: str, model: str, voice_id: str) -> None:
        self.url, self.api_key = url, api_key
        self.setup = {"type": "setup", "model_name": model, "voice_id": voice_id,
                      "output_format": "ulaw_8000", "retry_for_s": 3}
        self.ws = None
        self.opened_at = 0.0
        self._pending = ""

    async def connect(self) -> "TTSStream":
        self.ws = await connect(self.url, additional_headers={"x-api-key": self.api_key},
                                open_timeout=10, max_size=None)
        try:
            await self.ws.send(json.dumps(self.setup))
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
            if msg.get("type") != "ready":
                raise TTSError(f"expected ready, got {msg}")
        except BaseException:
            await self.ws.close()
            raise
        self.opened_at = time.monotonic()
        return self

    @property
    def usable(self) -> bool:
        return (self.ws is not None and self.ws.state is State.OPEN
                and time.monotonic() - self.opened_at < MAX_IDLE_S)

    async def feed(self, text: str) -> None:
        """Send streamed text in whole words. Gradium joins messages with a space, so a word split
        across two model chunks ("assis" + "tant") would be spoken as two words."""
        self._pending += text
        cut = max(self._pending.rfind(" "), self._pending.rfind("\n"))
        if cut <= 0:
            return
        words, self._pending = self._pending[:cut].strip(), self._pending[cut:]
        if words:
            await self.ws.send(json.dumps({"type": "text", "text": words}))

    async def finish(self) -> None:
        rest, self._pending = self._pending.strip(), ""
        if rest:
            await self.ws.send(json.dumps({"type": "text", "text": rest}))
        await self.ws.send(json.dumps({"type": "end_of_stream"}))

    async def audio(self) -> AsyncIterator[bytes]:
        async for raw in self.ws:
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "audio":
                yield base64.b64decode(msg["audio"])
            elif kind == "end_of_stream":
                return
            elif kind == "error":
                raise TTSError(f"Gradium TTS error: {msg}")

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()


class WarmTTS:
    """Hands out ready TTS sockets and always keeps the next one opening in the background.
    A spare that has idled for a while is swapped for a fresh one before anyone needs it, so a
    turn never waits on a socket that the server may have dropped."""

    def __init__(self, url: str, api_key: str, model: str, voice_id: str) -> None:
        self.args = (url, api_key, model, voice_id)
        self._next: asyncio.Task | None = None
        self._refresher: asyncio.Task | None = None

    def prime(self) -> None:
        if self._next is None or self._next.done() and self._next.exception() is not None:
            self._next = asyncio.create_task(TTSStream(*self.args).connect())
        if self._refresher is None:
            self._refresher = asyncio.create_task(self._refresh())

    async def _refresh(self) -> None:
        while True:
            await asyncio.sleep(5)
            task = self._next
            if task is None or not task.done() or task.exception() is not None:
                continue
            stream = task.result()
            if time.monotonic() - stream.opened_at > MAX_IDLE_S - 6 or not stream.usable:
                self._next = asyncio.create_task(TTSStream(*self.args).connect())
                await stream.close()

    async def take(self) -> TTSStream:
        self.prime()
        task, self._next = self._next, None
        try:
            stream = await task
        except Exception as e:
            log.warning("spare TTS socket failed (%s), opening a fresh one", e)
            stream = await TTSStream(*self.args).connect()
        if not stream.usable:
            await stream.close()
            stream = await TTSStream(*self.args).connect()
        self.prime()
        return stream

    async def close(self) -> None:
        if self._refresher is not None:
            self._refresher.cancel()
            self._refresher = None
        task, self._next = self._next, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            stream = await task
        except BaseException:
            return
        await stream.close()
