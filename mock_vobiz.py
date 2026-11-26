"""Stand in for Vobiz: test the agent end to end without placing a call.

Opens the media socket of a running app.py, waits for the greeting, speaks a question (made with
Gradium TTS) as real-time 20 ms mu-law frames, then sends silence, and reports how long after the
question ended the first reply audio arrived. Saves each agent turn as out/turn-N.wav.

    python app.py                                   # terminal 1
    python mock_vobiz.py                            # terminal 2
    python mock_vobiz.py --say "Do you deliver on Sundays?" --turns 2
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import struct
import time
from pathlib import Path

import requests
import websockets
from dotenv import load_dotenv

import config as config_module
from gradium_tts import TTSStream

load_dotenv()


def wav(path: Path, ulaw: bytes) -> None:
    fmt = struct.pack("<HHIIHHH", 7, 1, 8000, 8000, 1, 8, 0)
    body = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(ulaw)) + ulaw
    path.write_bytes(b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--say", default="Hi, what time does your store open tomorrow morning?")
    ap.add_argument("--turns", type=int, default=3, help="how many times to ask")
    ap.add_argument("--url", default="", help="ws URL of /media/<secret>; read from /answer if unset")
    args = ap.parse_args()
    cfg = config_module.load()

    url = args.url
    if not url:
        xml = requests.post(f"http://127.0.0.1:{cfg.http_port}/answer", timeout=5).text
        path = re.search(r"wss://[^/]+(/media/\w+)", xml).group(1)
        url = f"ws://127.0.0.1:{cfg.http_port}{path}"

    tts = TTSStream(cfg.gradium_url, cfg.gradium_api_key, "default", cfg.voice_id)
    await tts.connect()
    await tts.feed(args.say + " ")
    await tts.finish()
    question = b"".join([c async for c in tts.audio()])
    await tts.close()

    out = Path("out")
    out.mkdir(exist_ok=True)
    async with websockets.connect(url, max_size=None) as ws:
        await ws.send(json.dumps({"event": "start", "start": {
            "streamId": "mock-stream", "callId": "mock-call",
            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}}))
        audio, turn, t_end, first, results = bytearray(), 0, None, None, []
        silence = base64.b64encode(b"\xff" * 160).decode()
        speak_queue: list[bytes] = []
        done = asyncio.Event()

        async def sender():
            while not done.is_set():
                frame = speak_queue.pop(0) if speak_queue else None
                payload = base64.b64encode(frame).decode() if frame else silence
                await ws.send(json.dumps({"event": "media", "media": {"payload": payload}}))
                await asyncio.sleep(0.02)

        def ask():
            nonlocal t_end, first
            speak_queue.extend(question[i:i + 160] for i in range(0, len(question), 160))
            t_end = time.monotonic() + len(question) / 8000
            first = None

        snd = asyncio.create_task(sender())
        async for raw in ws:
            m = json.loads(raw)
            if m["event"] == "playAudio":
                if first is None and t_end and time.monotonic() > t_end:
                    first = time.monotonic()
                    results.append(round((first - t_end) * 1000))
                    print(f"  question {len(results)}: first reply audio {results[-1]} ms after it ended")
                audio += base64.b64decode(m["media"]["payload"])
            elif m["event"] == "checkpoint":
                turn += 1
                wav(out / f"turn-{turn}.wav", bytes(audio))
                print(f"turn {turn}: {len(audio) / 8000:.1f} s of agent audio -> out/turn-{turn}.wav")
                await asyncio.sleep(len(audio) / 8000)  # let it "play", then acknowledge
                await ws.send(json.dumps({"event": "playedStream", "name": m["name"]}))
                audio = bytearray()
                if len(results) >= args.turns:
                    break
                ask()
        done.set()
        snd.cancel()
    if results:
        print(f"first-audio latency ms: {results}  (median {sorted(results)[len(results) // 2]})")


if __name__ == "__main__":
    asyncio.run(main())
