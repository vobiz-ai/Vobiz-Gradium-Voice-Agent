"""Vobiz + Gemini Live + Gradium voice agent: HTTP and WebSocket entry points.

Routes
    GET|POST  /answer            the number's answer URL: returns the <Stream> document
    WS        /media/{secret}    bidirectional audio, one socket per call
    POST      /hangup            call-ended webhook (logged)
    GET       /health            resolved configuration (no secrets)
"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, WebSocket

import config as config_module
from bridge import Call
from config import Config
from gradium_tts import WarmTTS

log = logging.getLogger("app")


def create_app(cfg: Config, tts: WarmTTS | None = None, live_factory=None) -> FastAPI:
    tts = tts or WarmTTS(cfg.gradium_url, cfg.gradium_api_key, cfg.tts_model, cfg.voice_id)
    active: set[Call] = set()
    secret_path = cfg.stream_secret or "stream"

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        tts.prime()  # the first caller's greeting should not wait for a socket either
        yield
        await tts.close()

    app = FastAPI(title="Vobiz + Gemini Live + Gradium voice agent", lifespan=lifespan)

    @app.api_route("/answer", methods=["GET", "POST"])
    async def answer() -> Response:
        host = escape(cfg.public_hostname)
        # keepCallAlive holds the call open for the stream; bidirectional needs audioTrack=inbound.
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n'
            '  <Stream bidirectional="true" audioTrack="inbound" keepCallAlive="true"'
            ' contentType="audio/x-mulaw;rate=8000">\n'
            f"    wss://{host}/media/{secret_path}\n"
            "  </Stream>\n</Response>\n"
        )
        return Response(content=xml, media_type="text/xml")

    @app.websocket("/media/{secret}")
    async def media(websocket: WebSocket, secret: str) -> None:
        # Checked before accept(): an accepted socket opens billed Gemini and Gradium sessions.
        if not hmac.compare_digest(secret.encode(), secret_path.encode()):
            await websocket.close(code=1008)
            return
        if len(active) >= cfg.max_calls:
            log.warning("call refused: MAX_CALLS=%d reached", cfg.max_calls)
            await websocket.close(code=1013)
            return
        await websocket.accept()
        call = Call(websocket, cfg, tts, live_factory(cfg) if live_factory else None)
        active.add(call)
        try:
            await call.run()
        finally:
            active.discard(call)

    @app.post("/hangup")
    async def hangup(request: Request) -> Response:
        form = dict(parse_qsl((await request.body()).decode()))
        log.info("hangup: call=%s duration=%s cause=%s", form.get("CallUUID"),
                 form.get("Duration"), form.get("HangupCause"))
        return Response(status_code=204)

    @app.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "active_calls": len(active),
            "live_model": cfg.live_model,
            "tts_model": cfg.tts_model,
            "voice_id": cfg.voice_id,
            "gradium_url": cfg.gradium_url,
            "silence_ms": cfg.silence_ms,
            "stream_secret": "set" if cfg.stream_secret else "UNSET",
        }

    return app


def _build() -> FastAPI:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config_module.load()
    if not cfg.stream_secret:
        log.warning("STREAM_SECRET is unset: anyone who knows the hostname can open billed sessions")
    return create_app(cfg)


def __getattr__(name: str):  # `uvicorn app:app` builds lazily so tests can import this module
    if name == "app":
        globals()["app"] = _build()
        return globals()["app"]
    raise AttributeError(name)


if __name__ == "__main__":
    import uvicorn

    load_dotenv()
    c = config_module.load()
    uvicorn.run(_build(), host=c.bind_host, port=c.http_port, log_level="warning")
