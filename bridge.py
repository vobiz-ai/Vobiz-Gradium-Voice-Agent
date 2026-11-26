"""One phone call: Vobiz media stream -> Gemini Live (hears, decides, writes) -> Gradium (speaks).

    caller --PSTN-- Vobiz --mu-law--> Call --PCM 16k--> Gemini Live
                          <--playAudio-- Call <--mu-law-- Gradium TTS <--reply text--

Turn model
  * Gemini Live detects the end of the caller's turn and streams a transcript of its reply. Each
    word goes to Gradium as it arrives, on a TTS socket that was opened before the turn began.
    The Gradium request is closed on Gemini's `generation_complete`, not `turn_complete`: Gemini
    holds `turn_complete` until its own (discarded) audio would have finished playing.
  * Barge-in is decided here, from the caller's audio: ~300 ms of speech above the line's noise
    floor while the agent is playing. Gemini's `interrupted` flag is not used to stop playback:
    on real calls it fired on line noise, and at a low sensitivity it never fired at all.
    On barge-in the bridge drops the reply (and any text Gemini is still writing for it), sends
    `clearAudio`, and holds the next reply until `clearedAudio` arrives.
  * A reply Gemini starts while the agent is still playing and the caller has not really spoken
    (noise transcribed as "a") is dropped.
  * Per turn the log shows latency, how the reply text arrived, and any playback gap.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect

from audio import Reslicer, SpeechDetector, Upsampler, loudness
from config import Config
from gemini_live import LiveSession
from gradium_tts import TTSStream, WarmTTS

log = logging.getLogger("call")


def word_count(chunks: list[str]) -> int:
    return len("".join(chunks).split())


class Call:
    def __init__(self, ws: WebSocket, cfg: Config, tts: WarmTTS, live: LiveSession | None = None):
        self.ws, self.cfg, self.tts = ws, cfg, tts
        self.live = live or LiveSession(cfg)
        self.stream_id: str | None = None
        self.call_id: str | None = None
        self.up = Upsampler()
        self.vad = SpeechDetector(needed=max(1, cfg.barge_in_ms // 20))
        self.live_ready = False
        self.closed = False
        self.tasks: set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()
        # playback state
        self.reply: TTSStream | None = None  # the TTS request still receiving text
        self.pumps: set[asyncio.Task] = set()  # TTS requests still producing audio
        self.speaking = False  # audio sent to Vobiz and not yet played or cleared
        self.gemini_idle = True  # Gemini finished its last turn
        self.dropping = False  # ignore Gemini text until its current turn ends
        self.gate = asyncio.Event()  # cleared while a clearAudio is outstanding
        self.gate.set()
        # bookkeeping for the log
        self.turn = 0
        self.last_voice = 0.0
        self.t_text = 0.0
        self.caller_words: list[str] = []
        self.reply_words: list[str] = []
        self.text_times: list[float] = []
        self.barge_ins = 0

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    def _playing(self) -> bool:
        return self.speaking or bool(self.pumps)

    # ---- Vobiz side ----------------------------------------------------------------------

    async def run(self) -> None:
        try:
            while True:
                data = json.loads(await self.ws.receive_text())
                event = data.get("event")
                if event == "start":
                    self._on_start(data["start"])  # IDs are nested under `start`
                elif event == "media":
                    await self._on_media(data["media"]["payload"])
                elif event == "playedStream":
                    if data.get("name") == f"turn-{self.turn}":
                        self.speaking = False
                elif event == "clearedAudio":
                    self.speaking = False
                    self.gate.set()
        except WebSocketDisconnect:
            pass  # Vobiz ends a call by closing the socket; there is no inbound `stop`
        finally:
            await self.close()

    def _on_start(self, start: dict) -> None:
        self.stream_id, self.call_id = start["streamId"], start.get("callId")
        log.info("[%s] stream started, mediaFormat=%s", self.call_id, start.get("mediaFormat"))
        self._spawn(self._greet())
        self._spawn(self._live_loop())

    async def _on_media(self, payload: str) -> None:
        ulaw = base64.b64decode(payload)
        level = loudness(ulaw)
        if self.vad.feed(level):
            self.last_voice = time.monotonic()
        if self._playing() and self.vad.talking:
            self.vad.reset()
            await self._barge_in(f"caller talking (level {level}, floor {self.vad.floor})")
        if self.live_ready:
            with suppress(Exception):
                await self.live.send_audio(self.up.feed(ulaw))

    async def _send(self, obj: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(obj))

    # ---- Gemini side ---------------------------------------------------------------------

    async def _live_loop(self) -> None:
        t0 = time.monotonic()
        try:
            await self.live.connect()
            self.live_ready = True
            log.info("[%s] Gemini Live connected in %d ms", self.call_id, (time.monotonic() - t0) * 1000)
            async for ev in self.live.events():
                if ev.kind == "caller":
                    self.caller_words.append(ev.text)
                elif ev.kind == "reply":
                    await self._on_reply_text(ev.text)
                elif ev.kind == "generation_complete":
                    await self._finish_reply()
                elif ev.kind == "interrupted":
                    # The old turn is over; whatever Gemini writes next is a new reply. If the
                    # caller is audibly still talking, Gemini cut in too early (the caller only
                    # paused): drop the half-written reply rather than speak a fragment of it.
                    # On a quiet line it was noise, so finish and play what was written.
                    self.gemini_idle, self.dropping = True, False
                    if self.reply is not None and time.monotonic() - self.last_voice < 0.4:
                        await self._barge_in("caller kept talking after Gemini answered")
                        self.dropping = False
                    else:
                        await self._finish_reply()
                elif ev.kind == "turn_complete":
                    self.gemini_idle, self.dropping = True, False
                    await self._finish_reply()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("[%s] Gemini Live session ended: %s", self.call_id, e)

    async def _on_reply_text(self, text: str) -> None:
        if self.dropping:
            return
        if self.reply is None:
            heard = "".join(self.caller_words).strip()
            if self._playing():
                # Gemini started a new turn over the agent. Real speech has already stopped the
                # agent through the detector, so this is Gemini answering noise: ignore the turn.
                log.info("[%s] dropped a reply to %r: the agent was still talking", self.call_id, heard)
                self.caller_words, self.dropping = [], True
                return
            self.gemini_idle = False
            self.turn += 1
            self.t_text = time.monotonic()
            self.caller_words = []
            log.info("[%s] caller: %s", self.call_id, heard)
            if self.last_voice:
                log.info("[%s] turn %d: caller stopped -> first reply text %d ms", self.call_id,
                         self.turn, (self.t_text - self.last_voice) * 1000)
            self.reply = await self.tts.take()
            self.reply_words, self.text_times = [], []
            self._start_pump(self.reply, self.turn)
        self.reply_words.append(text)
        self.text_times.append(time.monotonic())
        await self.reply.feed(text)

    async def _finish_reply(self) -> None:
        reply, self.reply = self.reply, None
        if reply is None:
            return
        spread = (self.text_times[-1] - self.t_text) * 1000 if self.text_times else 0
        log.info("[%s] agent: %s", self.call_id, "".join(self.reply_words).strip())
        log.info("[%s] turn %d: reply text arrived in %d chunks over %d ms", self.call_id,
                 self.turn, len(self.text_times), spread)
        with suppress(Exception):
            await reply.finish()

    # ---- speaking ------------------------------------------------------------------------

    async def _greet(self) -> None:
        self.turn += 1
        stream = await self.tts.take()
        self._start_pump(stream, self.turn)
        await stream.feed(self.cfg.greeting + " ")
        await stream.finish()

    def _start_pump(self, stream: TTSStream, turn: int) -> None:
        task = self._spawn(self._pump(stream, turn))
        self.pumps.add(task)
        task.add_done_callback(self.pumps.discard)

    async def _pump(self, stream: TTSStream, turn: int) -> None:
        """Relay Gradium audio to Vobiz as 20 ms playAudio frames, then mark the end of the turn.
        Vobiz plays frames back to back, so if audio arrives later than the playback position
        the caller hears silence: that gap is logged."""
        slicer = Reslicer()
        t_first, sent_s, gaps = 0.0, 0.0, []

        async def play(frame: bytes) -> None:
            nonlocal t_first, sent_s
            now = time.monotonic()
            if not t_first:
                await self.gate.wait()  # never play over a flush that is still in flight
                now = t_first = time.monotonic()
                if turn > 1 and self.last_voice:
                    log.info("[%s] turn %d: caller stopped -> first audio sent %d ms "
                             "(Gradium %d ms after first text)", self.call_id, turn,
                             (now - self.last_voice) * 1000, (now - self.t_text) * 1000)
            else:
                behind = now - (t_first + sent_s)
                if behind > 0.06:
                    gaps.append(f"{behind * 1000:.0f} ms at {sent_s:.1f} s")
                    t_first += behind  # playback restarts from here
            self.speaking = True
            sent_s += len(frame) / 8000
            await self._send({"event": "playAudio", "media": {
                "contentType": "audio/x-mulaw", "sampleRate": 8000,
                "payload": base64.b64encode(frame).decode()}})

        try:
            async for chunk in stream.audio():
                for frame in slicer.feed(chunk):
                    await play(frame)
            last = slicer.flush()
            if last:
                await play(last)
            await self._send({"event": "checkpoint", "streamId": self.stream_id, "name": f"turn-{turn}"})
            if gaps:
                log.warning("[%s] turn %d: playback gaps (audio arrived late): %s", self.call_id,
                            turn, ", ".join(gaps))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("[%s] turn %d playback failed: %s", self.call_id, turn, e)
        finally:
            await stream.close()

    async def _barge_in(self, why: str) -> None:
        reply, self.reply = self.reply, None
        for task in list(self.pumps):
            task.cancel()
        self.pumps.clear()  # cancelled pumps finish on the next loop pass; they are not playing
        if reply is not None:
            await reply.close()
        if not self.gemini_idle:
            self.dropping = True  # the rest of this Gemini turn is the reply being cut off
        self.barge_ins += 1
        log.info("[%s] barge-in: %s", self.call_id, why)
        self.speaking = False
        self.gate.clear()
        await self._send({"event": "clearAudio", "streamId": self.stream_id})
        self._spawn(self._release_gate())

    async def _release_gate(self) -> None:
        try:
            await asyncio.wait_for(self.gate.wait(), self.cfg.clear_ack_timeout_s)
        except asyncio.TimeoutError:
            log.warning("[%s] no clearedAudio within %.1fs, resuming anyway", self.call_id,
                        self.cfg.clear_ack_timeout_s)
            self.gate.set()

    # ---- teardown ------------------------------------------------------------------------

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            with suppress(asyncio.CancelledError, Exception):
                await task
        if self.reply is not None:
            await self.reply.close()
        with suppress(Exception):
            await self.live.close()
        log.info("[%s] call ended: %d barge-ins; line noise floor %d, speech threshold %d, peak %d",
                 self.call_id, self.barge_ins, self.vad.floor, self.vad.threshold, self.vad.peak)
