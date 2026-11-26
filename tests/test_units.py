import asyncio
import json

import pytest

from audio import ULAW_TO_PCM, Reslicer, SpeechDetector, Upsampler, loudness
from config import normalise_host
from gradium_tts import TTSStream


def test_ulaw_table_matches_g711_reference_points():
    assert ULAW_TO_PCM[0xFF] == 0 and ULAW_TO_PCM[0x7F] == 0  # both mu-law zeros
    assert ULAW_TO_PCM[0x00] == -32124 and ULAW_TO_PCM[0x80] == 32124  # the extremes


def test_upsampler_doubles_the_rate_and_interpolates_across_frames():
    up = Upsampler()
    a = up.feed(bytes([0x80]))  # one loud sample
    b = up.feed(bytes([0xFF]))  # then silence
    assert len(a) == 4 and len(b) == 4  # 1 sample in -> 2 PCM16 samples out
    import array
    s = array.array("h", a + b)
    assert s.tolist() == [16062, 32124, 16062, 0]


def test_loudness_separates_silence_from_speech():
    assert loudness(b"\xff" * 160) == 0
    assert loudness(b"\x80" * 160) > 30000


def test_reslicer_emits_exact_20ms_frames_and_pads_the_tail():
    r = Reslicer()
    assert [len(f) for f in r.feed(b"\x01" * 330)] == [160, 160]
    tail = r.flush()
    assert len(tail) == 160 and tail.endswith(b"\xff")
    assert r.flush() is None


def test_normalise_host():
    assert normalise_host("https://abc.ngrok-free.app/") == "abc.ngrok-free.app"
    with pytest.raises(ValueError):
        normalise_host("https://abc.example.com/docs")


class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, m):
        self.sent.append(json.loads(m))


async def test_tts_feed_sends_whole_words_only():
    s = TTSStream("wss://x", "k", "m", "v")
    s.ws = _WS()
    for piece in [" Hel", "lo the", "re, I am your assis", "tant."]:
        await s.feed(piece)
    await s.finish()
    texts = [m["text"] for m in s.ws.sent if m["type"] == "text"]
    assert texts == ["Hello", "there, I am your", "assistant."]
    assert s.ws.sent[-1] == {"type": "end_of_stream"}


def test_speech_detector_needs_sustained_speech_above_the_noise_floor():
    d = SpeechDetector(needed=15, window=20)
    for _ in range(100):
        d.feed(120)  # a noisy line
    assert d.floor == 120 and d.threshold == 480
    for _ in range(6):
        d.feed(3000)  # a cough
    assert not d.talking
    for _ in range(14):
        d.feed(120)
    for _ in range(15):
        d.feed(2500)  # 300 ms of speech
    assert d.talking
