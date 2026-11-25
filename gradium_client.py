"""Thin async clients for Gradium's two WebSocket endpoints.

    STT  wss://api.gradium.ai/api/speech/asr   audio in  -> text + VAD steps out
    TTS  wss://api.gradium.ai/api/speech/tts   text in   -> audio out

Both follow the same lifecycle: connect with an `x-api-key` header, send `setup`, wait for
`ready`, stream input, then `end_of_stream`. An `error` frame is terminal: the socket closes and
the caller opens a new connection. Gradium is a speech layer only; it has no telephony or SIP
surface, so the bridge talks to it over these sockets and feeds it the call's raw audio.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import AsyncIterator

from websockets.asyncio.client import connect

log = logging.getLogger("gradium")


class GradiumError(RuntimeError):
    """An `error` frame from Gradium, or a protocol violation. Terminal for that socket."""


async def _open(url: str, api_key: str, setup: dict):
    ws = await connect(url, additional_headers={"x-api-key": api_key}, open_timeout=10,
                       ping_interval=20, max_size=None)
    try:
        await ws.send(json.dumps(setup))
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if msg.get("type") == "error":
            raise GradiumError(f"setup rejected: {msg}")
        if msg.get("type") != "ready":
            raise GradiumError(f"expected ready, got {msg}")
    except BaseException:
        await ws.close()
        raise
    return ws


class TTSStream:
    """One synthesis request: send text sentence by sentence, read audio as it is produced."""

    def __init__(self, base_url: str, api_key: str, model: str, voice_id: str, output_format: str):
        self.url, self.api_key = f"{base_url}/tts", api_key
        self.setup = {"type": "setup", "model_name": model, "voice_id": voice_id,
                      "output_format": output_format, "retry_for_s": 3}
        self.ws = None

    async def connect(self) -> None:
        self.ws = await _open(self.url, self.api_key, self.setup)

    async def send_text(self, text: str) -> None:
        # Send "foo." as one message: the server joins messages with a space, so a lone "."
        # would be spoken as "foo .".
        await self.ws.send(json.dumps({"type": "text", "text": text}))

    async def finish(self) -> None:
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
                raise GradiumError(f"TTS error: {msg}")

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()


class ASRStream:
    """One speech-to-text session, kept open for the life of a call."""

    def __init__(self, base_url: str, api_key: str, input_format: str, language: str):
        self.url, self.api_key = f"{base_url}/asr", api_key
        self.setup = {"type": "setup", "model_name": "default", "input_format": input_format,
                      "json_config": {"language": language, "delay_in_frames": 16},
                      "retry_for_s": 3}
        self.ws = None

    async def connect(self) -> None:
        self.ws = await _open(self.url, self.api_key, self.setup)

    async def send_audio(self, payload_b64: str) -> None:
        await self.ws.send(json.dumps({"type": "audio", "audio": payload_b64}))

    async def flush(self, flush_id: int) -> None:
        await self.ws.send(json.dumps({"type": "flush", "flush_id": flush_id}))

    async def events(self) -> AsyncIterator[dict]:
        """Yield `text`, `step`/`vad` and `flushed` frames. Raise on `error`; return when the
        server closes the socket (session limit, restart) so the caller can reconnect."""
        async for raw in self.ws:
            msg = json.loads(raw)
            if msg.get("type") == "error":
                raise GradiumError(f"ASR error: {msg}")
            yield msg

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
