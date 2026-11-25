"""The language model: turns the conversation so far into spoken sentences.

Gradium has no LLM, so the reply text comes from Gemini. Replies are streamed and cut into
sentences so Gradium can start speaking the first sentence while Gemini writes the next.
Without a GEMINI_API_KEY the bridge runs in demo mode with a fixed reply, which is enough
to prove the audio path end to end.
"""

from __future__ import annotations

import logging
import re
from typing import AsyncIterator

log = logging.getLogger("llm")

# A sentence ends at . ! ? or … (optionally followed by a closing quote or bracket) and then
# whitespace. Anything shorter than MIN_CHARS is held back so "Dr." or "No." isn't sent alone.
_BOUNDARY = re.compile(r"[.!?…]+[\"')\]]?\s+")
MIN_CHARS = 12
DEMO_REPLY = "Thanks, I heard you. Add a Gemini API key and I will answer properly."


class SentenceChunker:
    def __init__(self) -> None:
        self.buf = ""

    def feed(self, text: str) -> list[str]:
        self.buf += text
        out: list[str] = []
        start = 0
        for m in _BOUNDARY.finditer(self.buf):
            if m.end() - start >= MIN_CHARS:
                out.append(self.buf[start:m.end()].strip())
                start = m.end()
        self.buf = self.buf[start:]
        return out

    def flush(self) -> str | None:
        rest, self.buf = self.buf.strip(), ""
        return rest or None


class Llm:
    def __init__(self, api_key: str, model: str, system: str) -> None:
        self.model, self.system = model, system
        self.client = None
        if api_key:
            from google import genai

            self.client = genai.Client(api_key=api_key)
        else:
            log.warning("GEMINI_API_KEY not set: demo mode, replies are a fixed sentence")

    async def reply(self, history: list[dict]) -> AsyncIterator[str]:
        if self.client is None:
            yield DEMO_REPLY
            return
        chunker = SentenceChunker()
        from google.genai import types

        contents = [
            types.Content(role="model" if m["role"] == "assistant" else "user",
                          parts=[types.Part(text=m["content"])])
            for m in history
        ]
        config = types.GenerateContentConfig(
            system_instruction=self.system, max_output_tokens=300)
        stream = await self.client.aio.models.generate_content_stream(
            model=self.model, contents=contents, config=config)
        async for chunk in stream:
            for sentence in chunker.feed(chunk.text or ""):
                yield sentence
        tail = chunker.flush()
        if tail:
            yield tail
