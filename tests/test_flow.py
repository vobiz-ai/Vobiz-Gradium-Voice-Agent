"""End-to-end tests of the bridge with a fake Vobiz (Starlette's test client) and fake Gradium
sockets, so the whole call loop runs without the network or any API key."""

import asyncio
import base64
import json
import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import gradium_client as gc
from app import create_app
from config import Config

SECRET = "s3cret"


class FakeASR:
    """Hears 'Hello there' on frame 2, then three silent VAD steps, then answers flush."""

    instances: list["FakeASR"] = []

    def __init__(self, *a, **k):
        self.q, self.frames, self.formats = asyncio.Queue(), 0, a

    async def connect(self):
        FakeASR.instances.append(self)

    async def send_audio(self, payload):
        self.frames += 1
        if self.frames == 2:
            self.q.put_nowait({"type": "text", "text": "Hello there"})
        if self.frames in (4, 5, 6):
            self.q.put_nowait({"type": "step", "vad": [{"inactivity_prob": 0.9}] * 4})

    async def flush(self, flush_id):
        self.q.put_nowait({"type": "flushed", "flush_id": flush_id})

    async def events(self):
        while True:
            msg = await self.q.get()
            if msg is None:
                return
            yield msg

    async def close(self):
        self.q.put_nowait(None)


class FakeTTS:
    """Returns 1400 bytes of audio (8 full 160-byte frames plus a 120-byte tail) per request,
    unless `hold` is set, in which case audio never arrives (a turn that is still speaking)."""

    texts: list[list[str]] = []
    hold = False

    def __init__(self, *a, **k):
        self.sent, self.done = [], asyncio.Event()
        FakeTTS.texts.append(self.sent)

    async def connect(self):
        pass

    async def send_text(self, text):
        self.sent.append(text)

    async def finish(self):
        self.done.set()

    async def audio(self):
        await self.done.wait()
        if FakeTTS.hold:
            await asyncio.Event().wait()
        yield b"\x7f" * 700
        yield b"\x7f" * 700

    async def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    FakeASR.instances.clear()
    FakeTTS.texts.clear()
    FakeTTS.hold = False
    monkeypatch.setattr(gc, "ASRStream", FakeASR)
    monkeypatch.setattr(gc, "TTSStream", FakeTTS)
    cfg = Config(gradium_api_key="k", public_hostname="agent.example.com",
                 stream_secret=SECRET, greeting="Bonjour !", clear_ack_timeout_s=0.5)
    return TestClient(create_app(cfg))


def start(ws):
    ws.send_text(json.dumps({"event": "start", "start": {
        "streamId": "st1", "callId": "c1",
        "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}}))
    # Frames that arrive before the STT session is up are dropped by design, so wait for it.
    for _ in range(200):
        if FakeASR.instances:
            time.sleep(0.05)
            return
        time.sleep(0.01)
    raise AssertionError("STT session never started")


def media(ws, n=1):
    for _ in range(n):
        ws.send_text(json.dumps({"event": "media", "media": {
            "payload": base64.b64encode(b"\xff" * 160).decode()}}))


def read_turn(ws):
    """Collect playAudio frames up to the next checkpoint."""
    frames = []
    while True:
        msg = json.loads(ws.receive_text())
        if msg["event"] == "playAudio":
            frames.append(base64.b64decode(msg["media"]["payload"]))
            assert msg["media"]["contentType"] == "audio/x-mulaw"
            assert msg["media"]["sampleRate"] == 8000
        elif msg["event"] == "checkpoint":
            assert msg["streamId"] == "st1"
            # Like Vobiz: acknowledge the checkpoint once the audio before it has played.
            ws.send_text(json.dumps({"event": "playedStream", "name": msg["name"]}))
            return frames
        else:
            raise AssertionError(f"unexpected event {msg['event']}")


def test_answer_returns_a_bidirectional_stream_document(client):
    r = client.post("/answer")
    assert r.status_code == 200 and "xml" in r.headers["content-type"]
    for needle in ('bidirectional="true"', 'audioTrack="inbound"', 'keepCallAlive="true"',
                   'contentType="audio/x-mulaw;rate=8000"',
                   f"wss://agent.example.com/media/{SECRET}",
                   "https://agent.example.com/stream-status"):
        assert needle in r.text
    assert client.get("/answer").status_code == 200  # Vobiz may use either method


def test_media_socket_rejects_a_wrong_secret(client):
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/media/wrong"):
            pass
    assert e.value.code == 1008


def test_health_reports_config_without_secrets(client):
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["audio_mode"] == "mulaw"
    assert SECRET not in json.dumps(body) and "k" != body.get("gradium_api_key")


def test_full_turn_greeting_then_reply(client):
    with client.websocket_connect(f"/media/{SECRET}") as ws:
        start(ws)
        greeting = read_turn(ws)
        assert [len(f) for f in greeting] == [160] * 9  # 8 full frames + padded tail
        assert greeting[-1].endswith(b"\xff")  # tail padded with mu-law silence
        assert FakeTTS.texts[0] == ["Bonjour !"]

        media(ws, 8)  # caller speaks, VAD sees silence, bridge flushes, reply is generated
        reply = read_turn(ws)
        assert [len(f) for f in reply] == [160] * 9
    assert FakeASR.instances[0].formats[2] == "ulaw_8000"  # no resampling: format matches the stream
    assert len(FakeTTS.texts) == 2 and len(FakeTTS.texts[1]) == 1  # demo-mode reply, one sentence


def test_barge_in_clears_audio_and_waits_for_the_ack(client):
    FakeTTS.hold = True  # greeting audio never finishes: the agent is "still speaking"
    with client.websocket_connect(f"/media/{SECRET}") as ws:
        start(ws)
        media(ws, 2)  # caller speaks over the agent
        msg = json.loads(ws.receive_text())
        assert msg == {"event": "clearAudio", "streamId": "st1"}
        ws.send_text(json.dumps({"event": "clearedAudio"}))


def test_stt_reconnects_after_the_session_drops(client):
    with client.websocket_connect(f"/media/{SECRET}") as ws:
        start(ws)
        read_turn(ws)
        FakeASR.instances[0].q.put_nowait(None)  # Gradium closes the STT socket
        for _ in range(100):  # wait for the reconnect (0.5 s backoff)
            if len(FakeASR.instances) > 1:
                break
            time.sleep(0.1)
        assert len(FakeASR.instances) > 1
