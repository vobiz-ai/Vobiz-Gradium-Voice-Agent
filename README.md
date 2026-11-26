# Vobiz × Gradium voice agent (Gemini Live)

A phone agent on a Vobiz number. **Gemini Live** listens to the caller, decides when they have
finished and writes the reply; **Gradium** speaks it. The caller can interrupt at any time.

```
caller ──PSTN── Vobiz ──mu-law 8 kHz──► bridge ──PCM 16 kHz──► Gemini Live (gemini-3.8-live)
                      ◄──playAudio────  bridge ◄──mu-law 8 kHz── Gradium TTS ◄── reply text
```

## Why this shape

The usual cascade is speech-to-text, then end-of-turn detection, then a text model, then
text-to-speech: four hops, each waiting for the last. Here one Gemini Live connection does the
first three. Live models answer only in audio, so the bridge asks for a **transcript** of that
audio, sends the transcript to Gradium word by word, and discards Gemini's audio.

Measured on real calls from India (Vobiz Mumbai, bridge in Bengaluru behind a tunnel), from the
caller's last loud frame to the first agent audio sent back to Vobiz:

| | Speech-to-text + text model + TTS | This repo |
|---|---|---|
| Caller stops → reply text starts | ~1.4 s (STT flush 0.6 s + Gemini Flash Lite 0.8 s) | **0.65–0.86 s** |
| Reply text → first audio | ~0.8 s (new TTS socket 0.6 s + synthesis 0.2 s) | **0.47–0.65 s** |
| **Caller stops → agent speaks** | **~2.5–3 s** | **1.3–1.46 s (median 1.35 s)** |

Where the remaining time goes:

- **~300-500 ms** is the pause Gemini waits for before it decides the caller is done
  (`SILENCE_MS`, default 500: at 300, callers who paused mid-sentence in Hindi were cut off and
  the rest of the sentence was mis-transcribed as a separate turn).
- **~350–550 ms** is Gemini starting its reply after that.
- **~470–650 ms** is Gradium: it needs a few words of lookahead before it starts speaking. Its
  nearest cluster to India is Paris (`api.gradium.ai` resolves there; `us.api.gradium.ai` is in
  Virginia and is slower from India), so each exchange also carries a ~140 ms round trip.
  Gradium's `<flush>` tag would start audio ~400 ms sooner, but on every test it put a 1.5–2 s
  pause into the sentence, so the bridge does not use it.

What the bridge does to keep latency down:

- **The TTS socket is opened before the turn.** Opening one (TCP, TLS, setup, ready) costs about
  600 ms from India. A ready spare is kept open and refreshed every ~15 s.
- **Reply words are streamed to Gradium as they arrive**, whole words only (Gradium joins
  messages with a space, so a word split across two chunks would be spoken as two).
- **No resampling on the way out.** Gradium returns 8 kHz mu-law, which is exactly what the Vobiz
  stream plays; inbound mu-law is decoded and upsampled to 16 kHz for Gemini.
- **20 ms playAudio frames**, so `clearAudio` stops the agent quickly on barge-in.

## Quick start

Python 3.10+.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # set GRADIUM_API_KEY, GEMINI_API_KEY, STREAM_SECRET
cloudflared tunnel --url http://127.0.0.1:5050   # put its host in PUBLIC_HOSTNAME
python app.py
```

**Inbound:** in the [Vobiz console](https://console.vobiz.ai), create a Voice Application with
Answer URL `https://PUBLIC_HOSTNAME/answer` (POST) and Hangup URL `https://PUBLIC_HOSTNAME/hangup`,
and attach a number to it.

**Outbound:** set `VOBIZ_AUTH_ID`, `VOBIZ_AUTH_TOKEN`, `FROM_NUMBER` in `.env`, then
`python call.py --to +91XXXXXXXXXX`. Calls are billed and ring a real phone.

Each turn logs its latency:

```
caller: What are you doing by the way? What's your name?
turn 2: caller stopped -> first reply text 820 ms
turn 2: caller stopped -> first audio sent 1308 ms (Gradium 487 ms after first text)
```

## Test without a phone

```bash
python -m pytest            # whole call loop with fake Gemini and Gradium, no keys needed
python mock_vobiz.py        # plays the Vobiz side against a running app.py, real Gemini + Gradium
```

`mock_vobiz.py` speaks a question as real-time 20 ms frames, reports the time to the first reply
audio, and saves each agent turn to `out/turn-N.wav`.

## Configuration

| Variable | Default | |
|---|---|---|
| `GRADIUM_API_KEY` | required | Gradium text-to-speech |
| `GEMINI_API_KEY` | required | Gemini Live |
| `PUBLIC_HOSTNAME` | required | Host Vobiz reaches; bare hostname |
| `STREAM_SECRET` | unset | Secret path segment of the media socket, checked before it is accepted |
| `LIVE_MODEL` | `gemini-3.8-live` | `gemini-3.1-flash-live-preview` also works, ~100 ms slower to start |
| `SILENCE_MS` | `500` | Pause that ends the caller's turn. 300 answers ~200 ms sooner but cuts in on mid-sentence pauses |
| `SYSTEM_PROMPT`, `GREETING` | short phone defaults | |
| `GRADIUM_MODEL` | `gradium-tts-beta-202611` | `default` is the stable model; the beta is ~20 ms faster to first audio |
| `GRADIUM_VOICE_ID` | `YTpq7expH9539ERJ` | |
| `GRADIUM_URL` | `wss://api.gradium.ai/api/speech/tts` | Routed to the nearest cluster |
| `HTTP_PORT` / `PORT`, `BIND_HOST`, `MAX_CALLS` | `5050`, `127.0.0.1`, `20` | |

## Behaviour notes

- **Barge-in is decided by the bridge, from the caller's audio.** The agent stops after
  ~300 ms (`BARGE_IN_MS`) of caller audio well above the line's noise floor (4x the 20th
  percentile of the last 5 s). A cough or a tap is shorter and does not stop it. Gemini's own
  `interrupted` flag is not used for this: on real calls it fired on line noise, and with a low
  start sensitivity it stopped firing at all. A reply Gemini starts in answer to noise while the
  agent is still talking is dropped. The end-of-call log prints the noise floor, threshold and
  peak level, to tune `BARGE_IN_MS` from real calls.
- **Gradium is told the text is complete on `generation_complete`.** Gemini sends `turn_complete`
  only after its own audio would have finished playing; with a short reply Gradium waits for that
  signal before speaking, which cost 3-4 s per turn before this change.
- **Playback gaps are logged.** If Gradium audio arrives later than the playback position, the
  caller hears silence mid-sentence; each turn logs those gaps and how the reply text arrived.
- **Gemini audio is generated and billed but not played.** The transcript is what Gradium speaks.
- **Hindi and other languages:** Gemini hears and answers in the caller's language. Gradium's own
  speech-to-text (not used here) writes Hindi in Urdu script; Gemini does not have that problem.
- The Vobiz `<Stream>` needs `keepCallAlive="true"` and, with `bidirectional="true"`,
  `audioTrack="inbound"`. Vobiz sends no inbound `stop`: the socket closing is the hang-up.
- Webhooks only log; add `X-Vobiz-Signature-V3` verification before acting on them.

## Licence

[MIT](./LICENSE) © Vobiz
