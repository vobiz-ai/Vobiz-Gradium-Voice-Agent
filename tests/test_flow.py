"""The whole call loop against a fake Vobiz (Starlette test client), a fake Gemini Live session
and fake Gradium sockets, so it runs without the network or any key."""

import asyncio
import base64
import json

from starlette.testclient import TestClient

from app import create_app
from config import Config
from gemini_live import Event

SECRET = "s3cret"
LOUD = base64.b64encode(b"\x80" * 160).decode()
QUIET = base64.b64encode(b"\xff" * 160).decode()


class FakeLive:
    """Each caller frame releases the next scripted Gemini event."""

    SCRIPT = [Event("caller", "what are"), Event("caller", " your hours"),     # frames 1-2
              Event("reply", " We open"), Event("reply", " at nine."),          # 3-4
              Event("generation_complete"),                                    # 5
              # while that reply is still playing:
              Event("caller", " a"), Event("reply", " Sure."),  # 6-7: Gemini answers noise: drop
              Event("turn_complete")]                           # 8

    def __init__(self, cfg):
        self.q, self.frames = asyncio.Queue(), 0

    async def connect(self):
        pass

    async def send_audio(self, pcm):
        assert len(pcm) == 640  # 20 ms of 16 kHz PCM16
        if self.frames < len(self.SCRIPT):
            self.q.put_nowait(self.SCRIPT[self.frames])
        self.frames += 1

    async def events(self):
        while True:
            yield await self.q.get()

    async def close(self):
        pass


class FakeStream:
    texts: list[list[str]] = []

    def __init__(self):
        self.sent, self.done = [], asyncio.Event()
        FakeStream.texts.append(self.sent)

    async def feed(self, text):
        self.sent.append(text)

    async def finish(self):
        self.done.set()

    async def audio(self):
        await self.done.wait()
        yield b"\x7f" * 400  # 2 full frames + an 80-byte tail

    async def close(self):
        self.done.set()


class FakeWarm:
    def prime(self):
        pass

    async def take(self):
        return FakeStream()

    async def close(self):
        pass


def media(ws, payload):
    ws.send_text(json.dumps({"event": "media", "media": {"payload": payload}}))


def recv_until(ws, pred, limit=50):
    got = []
    for _ in range(limit):
        m = json.loads(ws.receive_text())
        got.append(m)
        if pred(m):
            return got
    raise AssertionError(f"never matched; got {got}")


def test_greeting_reply_and_barge_in():
    FakeStream.texts = []
    cfg = Config("g", "k", public_hostname="h.example", stream_secret=SECRET, greeting="Hi there.")
    app = create_app(cfg, tts=FakeWarm(), live_factory=FakeLive)
    with TestClient(app) as client:
        with client.websocket_connect(f"/media/{SECRET}") as ws:
            ws.send_text(json.dumps({"event": "start", "start": {
                "streamId": "S1", "callId": "C1",
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}}))
            greet = recv_until(ws, lambda m: m.get("event") == "checkpoint")
            frames = [m for m in greet if m["event"] == "playAudio"]
            assert len(frames) == 3 and all("streamId" not in m for m in frames)
            assert greet[-1]["name"] == "turn-1"

            ws.send_text(json.dumps({"event": "playedStream", "name": "turn-1"}))

            for _ in range(5):  # caller words, the reply text, generation_complete
                media(ws, QUIET)
            reply = recv_until(ws, lambda m: m.get("event") == "checkpoint")
            assert reply[-1]["name"] == "turn-2"
            assert len([m for m in reply if m["event"] == "playAudio"]) == 3

            # No playedStream for turn-2, so the agent is still "talking". Noise, a reply to the
            # noise and a short loud burst (a cough) must not stop it...
            for _ in range(40):
                media(ws, QUIET)
            for _ in range(5):
                media(ws, LOUD)
            for _ in range(10):
                media(ws, QUIET)
            # ...but 300 ms of speech does.
            for _ in range(16):
                media(ws, LOUD)
            clear = recv_until(ws, lambda m: m.get("event") == "clearAudio")
            assert clear == [{"event": "clearAudio", "streamId": "S1"}]  # nothing played before it
            ws.send_text(json.dumps({"event": "clearedAudio", "streamId": "S1"}))

    assert FakeStream.texts[0] == ["Hi there. "]
    assert FakeStream.texts[1] == [" We open", " at nine."]
    assert len(FakeStream.texts) == 2  # the reply to the noise never reached Gradium


def test_wrong_secret_is_refused_before_accept():
    cfg = Config("g", "k", public_hostname="h.example", stream_secret=SECRET)
    app = create_app(cfg, tts=FakeWarm(), live_factory=FakeLive)
    with TestClient(app) as client:
        try:
            with client.websocket_connect("/media/wrong"):
                raise AssertionError("socket was accepted")
        except Exception as e:
            assert "1008" in repr(e) or "WebSocketDisconnect" in type(e).__name__


def test_answer_xml():
    cfg = Config("g", "k", public_hostname="h.example", stream_secret=SECRET)
    with TestClient(create_app(cfg, tts=FakeWarm(), live_factory=FakeLive)) as client:
        body = client.post("/answer").text
    assert 'keepCallAlive="true"' in body and 'audioTrack="inbound"' in body
    assert f"wss://h.example/media/{SECRET}" in body
