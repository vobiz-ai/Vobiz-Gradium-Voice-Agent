"""One phone call: Vobiz media stream <-> Gradium STT/TTS <-> Gemini.

    caller --PSTN-- Vobiz --media--> Call --audio--> Gradium STT --text--> Gemini
                          <--playAudio-- Call <--audio-- Gradium TTS <--sentences--

Session model
  * One Vobiz <Stream> WebSocket per call, one Gradium STT session per call (reconnected with
    backoff if it drops), and one short-lived Gradium TTS socket per spoken turn.
  * A turn is a task. Barge-in cancels it, sends `clearAudio` and waits for `clearedAudio`
    before anything new is played, so a fresh reply never races the flush.
  * The caller's turn ends when Gradium's VAD reports sustained silence; the bridge then flushes
    STT so the last words arrive before the reply is generated.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from array import array
from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect

import gradium_client as gc
from config import AudioProfile, Config
from llm import Llm

log = logging.getLogger("call")


def byteswap16(data: bytes) -> bytes:
    """Swap 16-bit sample endianness. Vobiz sends inbound L16 big-endian; Gradium wants little."""
    a = array("h")
    a.frombytes(data[: len(data) - len(data) % 2])
    a.byteswap()
    return a.tobytes()


FILLERS = {"uh", "um", "mm", "hm", "hmm", "mhm", "uhhuh", "ah", "oh", "euh", "ben", "hum"}


def spoken_words(parts: list[str]) -> int:
    """Count real words in a transcript, ignoring backchannel fillers like "uh-huh" or "mm"."""
    words = re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", " ".join(parts).lower())
    return sum(1 for w in words if w.replace("-", "") not in FILLERS)


class Reslicer:
    """Gradium chunks audio for throughput (80 ms). Vobiz wants 20 ms frames so that a
    `clearAudio` flush is responsive, so re-slice every chunk into exact frames."""

    def __init__(self, profile: AudioProfile) -> None:
        self.profile, self.buf = profile, bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buf += chunk
        n = self.profile.frame_bytes
        frames = [bytes(self.buf[i:i + n]) for i in range(0, len(self.buf) - n + 1, n)]
        del self.buf[: len(frames) * n]
        return frames

    def flush(self) -> bytes | None:
        if not self.buf:
            return None
        pad = self.profile.frame_bytes - len(self.buf)
        frame = bytes(self.buf) + self.profile.silence * (pad // len(self.profile.silence))
        self.buf.clear()
        return frame


class Call:
    def __init__(self, ws: WebSocket, cfg: Config, llm: Llm) -> None:
        self.ws, self.cfg, self.llm = ws, cfg, llm
        self.stream_id: str | None = None
        self.call_id: str | None = None
        self.history: list[dict] = []
        self.closed = False
        # speech-to-text state
        self.asr: gc.ASRStream | None = None
        self.partial: list[str] = []
        self.silent_steps = 0
        self.flush_id = 0
        self.flush_pending = False
        # playback state
        self.turn_task: asyncio.Task | None = None
        self.asr_task: asyncio.Task | None = None
        self.speaking = False
        self.cleared = asyncio.Event()
        self._send_lock = asyncio.Lock()

    # ---- Vobiz side ----------------------------------------------------------------------

    async def run(self) -> None:
        try:
            while True:
                data = json.loads(await self.ws.receive_text())
                event = data.get("event")
                if event == "start":
                    await self._on_start(data["start"])  # IDs are nested under `start`
                elif event == "media":
                    await self._feed(data["media"]["payload"])
                elif event == "playedStream":
                    self.speaking = False
                    log.info("[%s] played: %s", self.call_id, data.get("name"))
                elif event == "clearedAudio":
                    self.speaking = False
                    self.cleared.set()
                elif event == "stop":
                    break
        except WebSocketDisconnect:
            pass  # the socket closing is how Vobiz ends a call: there is no inbound `stop`
        finally:
            await self.close()

    async def _on_start(self, start: dict) -> None:
        self.stream_id, self.call_id = start["streamId"], start.get("callId")
        fmt = start.get("mediaFormat") or {}
        log.info("[%s] stream started, mediaFormat=%s", self.call_id, fmt)
        expected = self.cfg.audio.stream_content_type.split(";")[0]
        if fmt.get("encoding") and fmt["encoding"] != expected:
            log.warning("[%s] Vobiz reports %s but AUDIO_MODE=%s expects %s: audio will be "
                        "garbled; check <Stream contentType>", self.call_id, fmt["encoding"],
                        self.cfg.audio_mode, expected)
        self.asr_task = asyncio.create_task(self._asr_session())
        self.turn_task = asyncio.create_task(self._turn(None))

    async def _send(self, obj: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(obj))

    async def _feed(self, payload_b64: str) -> None:
        """Forward one caller frame to STT. Frames that arrive while STT is reconnecting are
        dropped: replaying stale audio into a new session would only delay the next turn."""
        asr = self.asr
        if asr is None:
            return
        if self.cfg.audio.swap_inbound:
            import base64

            payload_b64 = base64.b64encode(byteswap16(base64.b64decode(payload_b64))).decode()
        with suppress(Exception):
            await asr.send_audio(payload_b64)

    # ---- Gradium STT ---------------------------------------------------------------------

    async def _asr_session(self) -> None:
        failures = 0
        while not self.closed:
            began = time.monotonic()
            asr = gc.ASRStream(self.cfg.gradium_base_url, self.cfg.gradium_api_key,
                               self.cfg.audio.asr_input_format, self.cfg.stt_language)
            try:
                await asr.connect()
                self.asr = asr
                self.silent_steps, self.flush_pending = 0, False
                await self._asr_events(asr)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("[%s] STT session ended: %s", self.call_id, e)
            finally:
                self.asr = None
                with suppress(Exception):
                    await asr.close()
            if self.closed:
                return
            # A session that lived a while was healthy (e.g. it hit the session limit), so a
            # reconnect after it is routine. A session that dies at once counts as a failure.
            failures = 0 if time.monotonic() - began > 10 else failures + 1
            if failures > self.cfg.max_reconnects:
                log.error("[%s] STT unavailable after %d attempts, giving up", self.call_id,
                          failures)
                return
            await asyncio.sleep(min(0.25 * 2 ** failures, 5))

    async def _asr_events(self, asr: gc.ASRStream) -> None:
        async for msg in asr.events():
            kind = msg.get("type")
            if kind == "text":
                text = (msg.get("text") or "").strip()
                if text:
                    self.partial.append(text)
                    self.silent_steps = 0
                    if spoken_words(self.partial) >= self.cfg.barge_in_min_words:
                        await self._interrupt()  # the caller is really talking: stop the agent
            elif kind in ("step", "vad"):
                await self._on_step(asr, msg)
            elif kind == "flushed" and msg.get("flush_id") == self.flush_id:
                await self._end_of_user_turn()

    async def _on_step(self, asr: gc.ASRStream, msg: dict) -> None:
        if not self.partial or self.flush_pending:
            return
        vad = msg.get("vad") or []
        if len(vad) <= self.cfg.vad_horizon:
            return
        if vad[self.cfg.vad_horizon]["inactivity_prob"] > self.cfg.vad_threshold:
            self.silent_steps += 1
        else:
            self.silent_steps = 0
        if self.silent_steps >= self.cfg.vad_steps:
            self.flush_pending = True
            self.flush_id += 1
            await asr.flush(self.flush_id)  # `flushed` arrives once pending audio is decoded

    async def _end_of_user_turn(self) -> None:
        text, self.partial = " ".join(self.partial), []
        self.flush_pending, self.silent_steps = False, 0
        if not text:
            return
        log.info("[%s] caller: %s", self.call_id, text)
        await self._interrupt()  # a short reply ("oui") may not have interrupted yet
        self.turn_task = asyncio.create_task(self._turn(text))

    # ---- speaking ------------------------------------------------------------------------

    async def _interrupt(self) -> None:
        """Barge-in. Cancel the turn in flight and flush whatever Vobiz has buffered."""
        task = self.turn_task
        active = task is not None and not task.done()
        if not (active or self.speaking):
            return
        if active:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.cleared.clear()
        await self._send({"event": "clearAudio", "streamId": self.stream_id})
        try:
            await asyncio.wait_for(self.cleared.wait(), self.cfg.clear_ack_timeout_s)
        except asyncio.TimeoutError:
            log.warning("[%s] no clearedAudio within %.1fs, resuming anyway", self.call_id,
                        self.cfg.clear_ack_timeout_s)
        self.speaking = False

    async def _turn(self, user_text: str | None) -> None:
        """Speak one turn: the greeting (user_text=None) or a Gemini reply to `user_text`."""
        said: list[str] = []
        tts = gc.TTSStream(self.cfg.gradium_base_url, self.cfg.gradium_api_key,
                           self.cfg.tts_model, self.cfg.voice_id, self.cfg.audio.tts_output_format)
        pump = None
        try:
            await self._connect_tts(tts)
            pump = asyncio.create_task(self._pump(tts))
            if user_text is None:
                said.append(self.cfg.greeting)
                await tts.send_text(self.cfg.greeting)
            else:
                self.history.append({"role": "user", "content": user_text})
                async for sentence in self.llm.reply(self.history):
                    said.append(sentence)
                    await tts.send_text(sentence)
            await tts.finish()
            await pump
            await self._send({"event": "checkpoint", "streamId": self.stream_id, "name": "turn"})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("[%s] turn failed: %s", self.call_id, e)
        finally:
            if pump and not pump.done():
                pump.cancel()
            if user_text is not None and said:
                self.history.append({"role": "assistant", "content": " ".join(said)})
                log.info("[%s] agent: %s", self.call_id, " ".join(said))
            await tts.close()

    async def _connect_tts(self, tts: gc.TTSStream) -> None:
        """One retry: a TTS socket is cheap and the failure is usually a transient worker
        allocation problem on Gradium's side."""
        try:
            await tts.connect()
        except Exception as e:
            log.warning("[%s] TTS connect failed (%s), retrying once", self.call_id, e)
            await asyncio.sleep(0.3)
            await tts.connect()

    async def _pump(self, tts: gc.TTSStream) -> None:
        """Relay Gradium audio to Vobiz as exact 20 ms playAudio frames."""
        p = self.cfg.audio
        slicer = Reslicer(p)

        async def play(frame: bytes) -> None:
            import base64

            self.speaking = True
            await self._send({"event": "playAudio", "media": {
                "contentType": p.play_content_type, "sampleRate": p.play_rate,
                "payload": base64.b64encode(frame).decode()}})

        async for chunk in tts.audio():
            for frame in slicer.feed(chunk):
                await play(frame)
        last = slicer.flush()
        if last:
            await play(last)

    # ---- teardown ------------------------------------------------------------------------

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for task in (self.turn_task, self.asr_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        log.info("[%s] call ended", self.call_id)
