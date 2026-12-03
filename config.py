"""Everything read from the environment lives here, so tests can build a Config directly."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_SYSTEM_PROMPT = (
    "You are a friendly phone assistant on a live call. Answer in one or two short spoken "
    "sentences. Never use markdown, lists, emojis or stage directions."
)


def normalise_host(raw: str) -> str:
    """Accept `https://host/` but reject a path: it would be doubled into every URL we build."""
    host = raw.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not host or "/" in host or " " in host:
        raise ValueError(f"PUBLIC_HOSTNAME must be a bare hostname, got {raw!r}")
    return host


@dataclass(frozen=True)
class Config:
    gradium_api_key: str
    gemini_api_key: str
    public_hostname: str = "localhost"
    # Gemini Live hears the caller and writes the reply.
    live_model: str = "gemini-3.8-live"
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    greeting: str = "Hello, you're through to the Gradium voice agent on Vobiz. How can I help?"
    language: str = "English"  # spoken until the caller clearly speaks another language
    silence_ms: int = 500  # caller pause that ends the turn; 300 cut callers off mid-sentence
    barge_in_ms: int = 300  # caller speech that stops the agent mid-reply; a cough is shorter
    # Gradium speaks the reply.
    gradium_url: str = "wss://api.gradium.ai/api/speech/tts"
    tts_model: str = "default"  # Gradium's current model (Dec 2026 release)
    voice_id: str = "YTpq7expH9539ERJ"
    # Transport
    stream_secret: str = ""
    clear_ack_timeout_s: float = 0.5
    max_calls: int = 20
    bind_host: str = "127.0.0.1"
    http_port: int = 5050


def load() -> Config:
    def get(name: str, default: str = "") -> str:
        return (os.getenv(name) or default).strip()

    missing = [n for n in ("GRADIUM_API_KEY", "GEMINI_API_KEY", "PUBLIC_HOSTNAME") if not get(n)]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} in .env (see .env.example).")
    try:
        host = normalise_host(get("PUBLIC_HOSTNAME"))
    except ValueError as e:
        raise SystemExit(str(e))
    secret = get("STREAM_SECRET")
    if secret and not (secret.isascii() and secret.isalnum()):
        raise SystemExit("STREAM_SECRET must be ASCII letters and digits (it is a URL path segment).")
    d = Config("", "")
    return Config(
        gradium_api_key=get("GRADIUM_API_KEY"),
        gemini_api_key=get("GEMINI_API_KEY"),
        public_hostname=host,
        live_model=get("LIVE_MODEL", d.live_model),
        system_prompt=get("SYSTEM_PROMPT", d.system_prompt),
        greeting=get("GREETING", d.greeting),
        language=get("LANGUAGE", d.language),
        silence_ms=int(get("SILENCE_MS", str(d.silence_ms))),
        barge_in_ms=int(get("BARGE_IN_MS", str(d.barge_in_ms))),
        gradium_url=get("GRADIUM_URL", d.gradium_url),
        tts_model=get("GRADIUM_MODEL", d.tts_model),
        voice_id=get("GRADIUM_VOICE_ID", d.voice_id),
        stream_secret=secret,
        clear_ack_timeout_s=float(get("CLEAR_ACK_TIMEOUT_S", str(d.clear_ack_timeout_s))),
        max_calls=int(get("MAX_CALLS", str(d.max_calls))),
        bind_host=get("BIND_HOST", d.bind_host),
        http_port=int(get("PORT") or get("HTTP_PORT", str(d.http_port))),
    )
