"""Gemini Live as the ears and the brain: caller audio in, reply text out.

Live models answer in audio only, so the session asks for audio plus a transcript of it, uses the
transcript as the reply text for Gradium, and throws the audio away. This one connection replaces
a separate speech-to-text service, end-of-turn detection and a text model, and it starts writing
the reply about 300-500 ms after the caller stops talking.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator

from google import genai
from google.genai import types

from config import Config


@dataclass
class Event:
    kind: str  # "caller" | "reply" | "interrupted" | "generation_complete" | "turn_complete"
    text: str = ""


def live_config(cfg: Config) -> types.LiveConnectConfig:
    system = (
        f"{cfg.system_prompt}\n\n"
        f"Speak {cfg.language}. Switch language only when the caller speaks a full sentence in "
        "another language, and then answer in that language.\n"
        "This is a phone line with background noise. Ignore stray sounds and isolated words that "
        "do not fit the conversation; never change language because of them. If you cannot make "
        "out what the caller said, ask them to repeat it.\n"
        f"The call has started and you have already greeted the caller with: \"{cfg.greeting}\". "
        "Do not greet them again.")
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system,
        output_audio_transcription=types.AudioTranscriptionConfig(),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                silence_duration_ms=cfg.silence_ms,
                prefix_padding_ms=40,
            )),
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()),
    )


class LiveSession:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.client = genai.Client(api_key=cfg.gemini_api_key, http_options={"api_version": "v1beta"})
        self._cm = None
        self.session = None

    async def connect(self) -> None:
        self._cm = self.client.aio.live.connect(model=self.cfg.live_model, config=live_config(self.cfg))
        self.session = await self._cm.__aenter__()

    async def send_audio(self, pcm16k: bytes) -> None:
        await self.session.send_realtime_input(
            audio=types.Blob(data=pcm16k, mime_type="audio/pcm;rate=16000"))

    async def events(self) -> AsyncIterator[Event]:
        # receive() stops at the end of each model turn, so loop over turns for the whole call.
        while True:
            async for msg in self.session.receive():
                sc = msg.server_content
                if sc is None:
                    continue
                if sc.input_transcription and sc.input_transcription.text:
                    yield Event("caller", sc.input_transcription.text)
                if sc.output_transcription and sc.output_transcription.text:
                    yield Event("reply", sc.output_transcription.text)
                if sc.interrupted:
                    yield Event("interrupted")
                # The reply text is complete here. turn_complete comes later: Gemini holds it
                # until its own (discarded) audio would have finished playing.
                if sc.generation_complete:
                    yield Event("generation_complete")
                if sc.turn_complete:
                    yield Event("turn_complete")

    async def close(self) -> None:
        if self._cm is not None:
            cm, self._cm = self._cm, None
            await cm.__aexit__(None, None, None)
