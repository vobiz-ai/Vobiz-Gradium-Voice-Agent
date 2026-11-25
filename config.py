"""Settings and audio profiles.

Everything the bridge reads from the environment lives here, so the rest of the code takes a
`Config` and tests can build one without touching `os.environ`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class AudioProfile:
    """How audio is carried in each direction. Both profiles are pure passthrough: the bridge
    never resamples or transcodes, it only re-slices into 20 ms frames (and byte-swaps L16)."""

    name: str
    stream_content_type: str  # <Stream contentType>: Vobiz -> bridge
    asr_input_format: str  # Gradium STT input_format for those bytes
    swap_inbound: bool  # inbound L16 is big-endian on the wire; Gradium wants little-endian
    tts_output_format: str  # Gradium TTS output_format: bridge -> Vobiz
    play_content_type: str  # playAudio contentType
    play_rate: int  # playAudio sampleRate
    frame_bytes: int  # exactly 20 ms of the outbound audio
    silence: bytes  # one sample of silence, used to pad the last frame


PROFILES = {
    "mulaw": AudioProfile(
        name="mulaw",
        stream_content_type="audio/x-mulaw;rate=8000",
        asr_input_format="ulaw_8000",
        swap_inbound=False,
        tts_output_format="ulaw_8000",
        play_content_type="audio/x-mulaw",
        play_rate=8000,
        frame_bytes=160,
        silence=b"\xff",
    ),
    "l16": AudioProfile(
        name="l16",
        stream_content_type="audio/x-l16;rate=16000",
        asr_input_format="pcm_16000",
        swap_inbound=True,
        tts_output_format="pcm_24000",
        play_content_type="audio/x-l16",
        play_rate=24000,
        frame_bytes=960,
        silence=b"\x00\x00",
    ),
}

DEFAULT_SYSTEM_PROMPT = (
    "You are a friendly phone assistant on a live call. Answer in the caller's language, in one "
    "or two short spoken sentences. Never use markdown, lists, emojis or stage directions."
)


def normalise_host(raw: str) -> str:
    """Accept `https://host/` but reject anything with a path: a path would be doubled into
    every URL we build, and the call would then die on a 404."""
    host = raw.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not host or "/" in host or " " in host:
        raise ValueError(f"PUBLIC_HOSTNAME must be a bare hostname, got {raw!r}")
    return host


@dataclass(frozen=True)
class Config:
    gradium_api_key: str
    public_hostname: str = "localhost"
    # Gradium
    gradium_base_url: str = "wss://api.gradium.ai/api/speech"
    tts_model: str = "gradium-tts-beta-202611"
    voice_id: str = "YTpq7expH9539ERJ"
    stt_language: str = "any"  # en, fr, es, pt, de or any
    # LLM (Gradium is speech only; the reply text comes from Gemini)
    gemini_api_key: str = ""
    llm_model: str = "gemini-3.1-flash-lite"
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    greeting: str = "Hello, you're through to the Gradium voice agent on Vobiz. How can I help?"
    # Turn-taking: end the caller's turn after `vad_steps` consecutive 80 ms VAD steps whose
    # inactivity probability at horizon `vad_horizon` exceeds `vad_threshold`.
    vad_horizon: int = 1  # index into [0.5 s, 1 s, 2 s, 3 s]
    vad_threshold: float = 0.5
    vad_steps: int = 3
    # Words the caller must say over the agent before it is interrupted, so a cough or
    # "uh-huh" does not cut it off.
    barge_in_min_words: int = 2
    # Transport
    audio_mode: str = "mulaw"
    clear_ack_timeout_s: float = 1.0
    stream_secret: str = ""
    max_calls: int = 20
    max_reconnects: int = 5
    bind_host: str = "127.0.0.1"
    http_port: int = 5050

    @property
    def audio(self) -> AudioProfile:
        return PROFILES[self.audio_mode]


def load() -> Config:
    """Build a Config from the environment, failing with a sentence instead of a KeyError."""

    def get(name: str, default: str = "") -> str:
        return (os.getenv(name) or default).strip()

    key = get("GRADIUM_API_KEY")
    if not key:
        raise SystemExit("GRADIUM_API_KEY is required -- set it in .env (see .env.example).")
    host = get("PUBLIC_HOSTNAME")
    if not host or host.startswith("your-"):
        raise SystemExit("PUBLIC_HOSTNAME is required -- the public host Vobiz can reach.")
    try:
        host = normalise_host(host)
    except ValueError as e:
        raise SystemExit(str(e))
    mode = get("AUDIO_MODE", "mulaw")
    if mode not in PROFILES:
        raise SystemExit(f"AUDIO_MODE must be one of {sorted(PROFILES)}, got {mode!r}")
    secret = get("STREAM_SECRET")
    if secret and not (secret.isascii() and secret.isalnum()):
        raise SystemExit("STREAM_SECRET must be ASCII alphanumeric (it becomes a URL path segment).")
    d = Config(gradium_api_key="")
    return Config(
        gradium_api_key=key,
        public_hostname=host,
        gradium_base_url=get("GRADIUM_BASE_URL", d.gradium_base_url).rstrip("/"),
        tts_model=get("GRADIUM_MODEL", d.tts_model),
        voice_id=get("GRADIUM_VOICE_ID", d.voice_id),
        stt_language=get("STT_LANGUAGE", d.stt_language),
        gemini_api_key=get("GEMINI_API_KEY"),
        llm_model=get("LLM_MODEL", d.llm_model),
        system_prompt=get("SYSTEM_PROMPT", d.system_prompt),
        greeting=get("GREETING", d.greeting),
        vad_horizon=int(get("VAD_HORIZON", str(d.vad_horizon))),
        vad_threshold=float(get("VAD_THRESHOLD", str(d.vad_threshold))),
        vad_steps=int(get("VAD_STEPS", str(d.vad_steps))),
        barge_in_min_words=int(get("BARGE_IN_MIN_WORDS", str(d.barge_in_min_words))),
        audio_mode=mode,
        clear_ack_timeout_s=float(get("CLEAR_ACK_TIMEOUT_S", str(d.clear_ack_timeout_s))),
        stream_secret=secret,
        max_calls=int(get("MAX_CALLS", str(d.max_calls))),
        max_reconnects=int(get("MAX_RECONNECTS", str(d.max_reconnects))),
        bind_host=get("BIND_HOST", d.bind_host),
        http_port=int(get("PORT") or get("HTTP_PORT", str(d.http_port))),
    )
