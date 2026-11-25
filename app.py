"""Vobiz + Gradium voice agent: HTTP and WebSocket entry points.

Vobiz owns the phone call. Gradium owns speech (STT and TTS). Gemini writes the replies. This
service is the seam: it answers the call with a bidirectional <Stream>, then runs a `Call`
(bridge.py) for the life of the media socket.

Facts about Vobiz's <Stream> that are easy to get wrong and expensive to find on a live call:

  1. keepCallAlive="true" is mandatory. Without it the document ends the moment the element is
     parsed and the call drops with "End Of XML Instructions".
  2. audioTrack must be "inbound" when bidirectional="true"; "both" is rejected.
  3. extraHeaders never reach the media socket, so a stream credential has to ride in the
     WebSocket URL path (STREAM_SECRET), checked before the socket is accepted.
  4. There is no inbound `stop` on caller hangup: the socket just closes.

Routes
    GET|POST  /answer            the number's answer URL: returns the <Stream> document
    WS        /media/{secret}    bidirectional audio, one socket per call
    POST      /stream-status     <Stream statusCallbackUrl> lifecycle events
    POST      /hangup            call-ended webhook
    GET       /health            resolved configuration (no secrets)
"""

from __future__ import annotations

import hmac
import logging
from html import escape
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, WebSocket

import config as config_module
from bridge import Call
from config import Config
from llm import Llm

log = logging.getLogger("app")


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="Vobiz + Gradium voice agent")
    llm = Llm(cfg.gemini_api_key, cfg.llm_model, cfg.system_prompt)
    active: set[Call] = set()
    secret_path = cfg.stream_secret or "stream"

    @app.api_route("/answer", methods=["GET", "POST"])
    async def answer() -> Response:
        base = f"{cfg.public_hostname}"
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n'
            '  <Stream bidirectional="true" audioTrack="inbound" keepCallAlive="true"\n'
            f'          contentType="{cfg.audio.stream_content_type}" maxRetries="3"\n'
            f'          statusCallbackUrl="https://{escape(base)}/stream-status"'
            ' statusCallbackMethod="POST">\n'
            f"    wss://{escape(base)}/media/{secret_path}\n"
            "  </Stream>\n</Response>\n"
        )
        return Response(content=xml, media_type="text/xml")

    @app.websocket("/media/{secret}")
    async def media(websocket: WebSocket, secret: str) -> None:
        # Checked before accept(): an accepted socket opens billed Gradium sessions.
        if not hmac.compare_digest(secret.encode(), secret_path.encode()):
            await websocket.close(code=1008)
            return
        if len(active) >= cfg.max_calls:
            log.warning("call rejected: MAX_CALLS=%d reached", cfg.max_calls)
            await websocket.close(code=1013)
            return
        await websocket.accept()
        call = Call(websocket, cfg, llm)
        active.add(call)
        try:
            await call.run()
        finally:
            active.discard(call)

    @app.post("/stream-status")
    async def stream_status(request: Request) -> Response:
        form = dict(parse_qsl((await request.body()).decode()))
        log.info("stream-status: %s call=%s", form.get("Event"), form.get("CallUUID"))
        return Response(status_code=204)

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
            "audio_mode": cfg.audio_mode,
            "stream_content_type": cfg.audio.stream_content_type,
            "tts_model": cfg.tts_model,
            "voice_id": cfg.voice_id,
            "stt_language": cfg.stt_language,
            "llm": cfg.llm_model if cfg.gemini_api_key else "demo (no GEMINI_API_KEY)",
            "stream_secret": "set" if cfg.stream_secret else "UNSET (anyone with the URL can "
                                                              "open billed sessions)",
        }

    return app


def _build() -> FastAPI:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config_module.load()
    if not cfg.stream_secret:
        log.warning("STREAM_SECRET is unset: set it before sharing your tunnel URL")
    return create_app(cfg)


def __getattr__(name: str):  # `uvicorn app:app` builds the app lazily so tests can import freely
    if name == "app":
        globals()["app"] = _build()
        return globals()["app"]
    raise AttributeError(name)


if __name__ == "__main__":
    import uvicorn

    load_dotenv()
    c = config_module.load()
    uvicorn.run(_build(), host=c.bind_host, port=c.http_port, log_level="info")
