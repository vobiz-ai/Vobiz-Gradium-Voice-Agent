# Vobiz × Gradium Voice Agent

A real-time phone agent on a [Vobiz](https://vobiz.ai) number. **Gemini Live** listens to the
caller, decides when they have finished and writes the reply; **[Gradium](https://gradium.ai)**
speaks it. Callers can interrupt at any time, and background noise does not cut the agent off.

| | |
|---|---|
| Telephony | Vobiz bidirectional `<Stream>`, 8 kHz mu-law |
| Hearing + reply | Gemini Live, `gemini-3.8-live` |
| Voice | Gradium TTS, `default` (Gradium's new model, Dec 2026) |
| Languages | Whatever the caller speaks; tested in English and Hindi |
| Stack | Python 3.10+, FastAPI, WebSockets |

---

## Contents

- [How it works](#how-it-works)
- [Features](#features)
- [Quick start](#quick-start)
- [Making calls](#making-calls)
- [Configuration](#configuration)
- [Models and voices](#models-and-voices)
- [Testing](#testing)
- [Project structure](#project-structure)
- [How interruptions and noise are handled](#how-interruptions-and-noise-are-handled)
- [Troubleshooting](#troubleshooting)
- [Costs and limits](#costs-and-limits)

---

## How it works

```mermaid
flowchart LR
    caller(["📞 Caller"])
    vobiz["Vobiz<br/>phone call + media stream"]
    bridge["Bridge<br/>(this app)"]
    gemini["Gemini Live<br/>hears · ends turn · writes reply"]
    gradium["Gradium TTS<br/>speaks the reply"]

    caller <-->|PSTN| vobiz
    vobiz -->|"caller audio<br/>mu-law 8 kHz"| bridge
    bridge -->|"PCM 16 kHz"| gemini
    gemini -->|"reply transcript,<br/>word by word"| bridge
    bridge -->|"words"| gradium
    gradium -->|"mu-law 8 kHz"| bridge
    bridge -->|"playAudio<br/>20 ms frames"| vobiz

    classDef ext fill:#f6f8fa,stroke:#57606a,color:#24292f
    classDef app fill:#ddf4ff,stroke:#0969da,color:#0a3069
    classDef ai fill:#f1e8ff,stroke:#8250df,color:#3b1d78
    class caller,vobiz ext
    class bridge app
    class gemini,gradium ai
```

One Gemini Live connection does the work of three services: speech-to-text, end-of-turn detection
and the language model. Live models answer only in audio, so the bridge asks Gemini for a
**transcript** of its reply, streams that transcript to Gradium word by word, and discards
Gemini's own audio.

**One turn, step by step:**

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller
    participant V as Vobiz
    participant B as Bridge
    participant G as Gemini Live
    participant T as Gradium TTS

    Note over B,T: A Gradium socket is already open and ready
    C->>V: speaks
    V->>B: media frames (mu-law 8 kHz)
    B->>G: PCM 16 kHz, continuously
    Note over G: caller pauses 500 ms → turn ends
    G-->>B: reply transcript (streams ~3.5× faster than speech)
    B->>T: whole words, as they arrive
    T-->>B: audio (mu-law 8 kHz)
    B->>V: playAudio, 20 ms frames
    V->>C: agent speaks
    G-->>B: generation_complete
    B->>T: end_of_stream
    B->>V: checkpoint
```

---

## Features

- **Natural interruptions**: the caller can talk over the agent; it stops within ~0.5 s.
- **Noise-tolerant**: coughs, taps and stray background words do not interrupt or derail it.
- **No half answers**: waits for callers who pause mid-sentence, and never speaks a half-written
  reply.
- **Multilingual**: answers in the caller's language (default set by `LANGUAGE`); Hindi tested.
- **Instant greeting** from a pre-opened Gradium socket.
- **Per-turn latency, playback-gap and line-level logs** for tuning.
- **Vobiz simulator** to test with real models and no phone.
- **Secured media socket**: a secret in the WebSocket path, checked before the socket is accepted.

---

## Quick start

**You need:** Python 3.10+, a [Gradium](https://gradium.ai) API key, a
[Gemini](https://aistudio.google.com/apikey) API key, and a Vobiz account with a phone number.

```bash
git clone https://github.com/vobiz-ai/Vobiz-Gradium-Voice-Agent.git
cd Vobiz-Gradium-Voice-Agent
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

```bash
GRADIUM_API_KEY=your_gradium_key
GEMINI_API_KEY=your_gemini_key
STREAM_SECRET=$(openssl rand -hex 16)   # paste the generated value
PUBLIC_HOSTNAME=                        # set in the next step
```

Vobiz must reach the app over the internet. For local development, start a tunnel and put its
hostname (no `https://`) in `PUBLIC_HOSTNAME`:

```bash
cloudflared tunnel --url http://127.0.0.1:5050
```

Run the agent:

```bash
python app.py
```

`GET /health` shows the models and settings in use.

---

## Making calls

### Inbound

1. In the [Vobiz console](https://console.vobiz.ai), create a **Voice Application**:
   - Answer URL: `https://PUBLIC_HOSTNAME/answer` (POST)
   - Hangup URL: `https://PUBLIC_HOSTNAME/hangup` (POST)
2. Attach your Vobiz number to the application.
3. Call the number.

### Outbound

Add `VOBIZ_AUTH_ID`, `VOBIZ_AUTH_TOKEN` and `FROM_NUMBER` (a number your account owns) to `.env`:

```bash
python call.py --to +91XXXXXXXXXX
python call.py --dry-run          # print the request without dialling
```

Outbound calls are billed and ring a real phone; call only numbers you may call.

---

## Configuration

| Variable | Default | Description |
|---|---|---|
| `GRADIUM_API_KEY` | required | Gradium text-to-speech |
| `GEMINI_API_KEY` | required | Gemini Live |
| `PUBLIC_HOSTNAME` | required | Public host Vobiz reaches, bare hostname |
| `STREAM_SECRET` | unset | Secret in the media socket path; **set it before sharing the hostname** |
| `LIVE_MODEL` | `gemini-3.8-live` | Gemini Live model |
| `LANGUAGE` | `English` | Language spoken until the caller clearly switches |
| `SYSTEM_PROMPT` | short phone prompt | Agent instructions |
| `GREETING` | English greeting | First thing the caller hears |
| `SILENCE_MS` | `500` | Caller pause that ends the turn |
| `BARGE_IN_MS` | `300` | Caller speech that interrupts the agent |
| `GRADIUM_MODEL` | `default` | Gradium TTS model; `default` is Gradium's current model |
| `GRADIUM_VOICE_ID` | `YTpq7expH9539ERJ` | Gradium voice |
| `GRADIUM_URL` | `wss://api.gradium.ai/api/speech/tts` | Gradium endpoint (routes to the nearest cluster) |
| `HTTP_PORT` / `PORT` | `5050` | Server port (`PORT` wins, for hosting platforms) |
| `BIND_HOST` | `127.0.0.1` | Bind address |
| `MAX_CALLS` | `20` | Concurrent calls; extra calls are refused |
| `CLEAR_ACK_TIMEOUT_S` | `0.5` | Wait for Vobiz to confirm a flush before playing again |

**Tuning:** if callers are cut off mid-sentence, raise `SILENCE_MS`. If noise still interrupts
the agent, raise `BARGE_IN_MS`. If callers cannot interrupt, lower it. Check the end-of-call log
line (noise floor, threshold, peak) first.

---

## Models and voices

Every model and voice is an environment variable, so you can try a different combination by
editing `.env` and restarting `app.py`. No code changes are needed.

### Gemini Live model (`LIVE_MODEL`)

| Model | Notes |
|---|---|
| `gemini-3.8-live` | Default. The quickest to start replying on real phone calls in our tests |
| `gemini-3.1-flash-live-preview` | Fast first word, but streams the reply transcript more slowly, so Gradium starts later |
| `gemini-2.5-flash-native-audio-latest` | Older; noticeably slower to reply |

Which Live models your key can use (the ones that support `bidiGenerateContent`):

```bash
curl -s "https://generativelanguage.googleapis.com/v1beta/models?pageSize=300&key=$GEMINI_API_KEY" \
  | jq -r '.models[] | select(.supportedGenerationMethods | index("bidiGenerateContent")) | .name'
```

### Gradium model (`GRADIUM_MODEL`)

| Model | Notes |
|---|---|
| `default` | Default. Gradium's new Text-to-Speech model, out of beta since December 2026: more expressive voices and the same low latency (speech starts in about 50 ms). Gradium lists English, French, German, Spanish and Portuguese |
| `gradium-tts-beta-202611` | The beta name. It still works and now points to `default`, so existing `.env` files keep working |

See Gradium's [launch post](https://gradium.ai/blog/new-tts-model-dec-2026) for benchmarks and samples.

The bridge selects the model with `model_name` in the WebSocket setup message. `model_id` is not
read there: a setup that only sends `model_id` gets the default model.

### Voice (`GRADIUM_VOICE_ID`)

List Gradium's voice catalog (about 1,400 voices) with name, language and tags:

```bash
curl -s -H "x-api-key: $GRADIUM_API_KEY" \
  "https://eu.api.gradium.ai/api/voices/?include_catalog=true&limit=10000" \
  | jq -r '.[] | [.uid, .name, .language, ([.tags[]? | "\(.category)=\(.value)"] | join(" "))] | @tsv'
```

Add `| grep region=in` for Indian voices (54 of them), or `grep use-case=Customer` for voices
made for service calls. Indian voices tagged for customer service:

| Female | Voice ID | Male | Voice ID |
|---|---|---|---|
| Brittany | `3bIdO9CHnAh_pRAf` | Arjun | `-_aUUFZaJ0CT1gks` |
| Michelle | `lt88kyLfD8Mqemla` | Dhruv | `s66aKcU4KSKyjwdI` |
| Devika | `raw0BkAlxk00Rqla` | Ishaan | `iKLP8IPCvPWXUNrU` |
| Ishani | `61mM4BoJ1m33Vtg3` | Kabir | `woE3hpn61UcXwqR1` |
| Meher | `boaVCXa3DasoyqVd` | Nikhil | `8TgDMl7FpO67k0zK` |
| Rhea | `Do4GrN6D8JutWljh` | Rohan | `6bZQs2PCMk88RnYO` |
| Tanvi | `YdKP5tDxV067LAfO` | | |

### Example: a Hindi agent

```bash
LANGUAGE=Hindi
GRADIUM_VOICE_ID=3bIdO9CHnAh_pRAf
SILENCE_MS=500
GREETING=नमस्ते! बताइए, आज मैं आपकी क्या मदद कर सकती हूँ?
SYSTEM_PROMPT=You are a friendly phone assistant. Speak natural, conversational Hindi in Devanagari script. Answer in one or two short spoken sentences.
```

Match the grammar of the greeting and prompt to the voice: a female voice says "सकती हूँ", a male
voice "सकता हूँ". Keep `SILENCE_MS` at 500 for Hindi; shorter pauses cut callers off mid-sentence.

---

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest                 # 10 tests, no network or keys
```

The tests run whole calls against a fake Vobiz, a fake Gemini and a fake Gradium: greeting, a
full turn, noise not interrupting, speech interrupting, and a dropped reply to noise.

**Simulated call, with real models and no phone:**

```bash
python app.py                    # terminal 1
python mock_vobiz.py             # terminal 2
python mock_vobiz.py --say "Do you deliver on Sundays?" --turns 2
```

`mock_vobiz.py` plays the Vobiz side: it speaks a question as real-time audio, prints how long
the first reply audio took, and saves each agent turn to `out/turn-N.wav`.

---

## Project structure

```
app.py            HTTP + WebSocket routes: /answer, /media/{secret}, /hangup, /health
bridge.py         One call: caller audio, barge-in, playback, per-turn logs
gemini_live.py    The Gemini Live session (audio in, reply transcript out)
gradium_tts.py    Gradium TTS client and the pre-opened socket pool
audio.py          mu-law decoding, 8→16 kHz upsampling, 20 ms framing, speech detector
config.py         Settings from the environment
call.py           Place an outbound test call
mock_vobiz.py     Vobiz simulator for tests without a phone
tests/            Unit and whole-call tests with fakes
```

**Routes**

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/answer` | Returns the `<Stream>` XML for the call |
| WS | `/media/{secret}` | Bidirectional call audio |
| POST | `/hangup` | Call-ended webhook (logged) |
| GET | `/health` | Models and settings in use, active calls |

---

## How interruptions and noise are handled

Phone lines are noisy, and each shortcut below failed on real calls before this design:

| Situation | What the bridge does |
|---|---|
| Caller talks over the agent | It measures the caller's audio against the line's adaptive noise floor. After ~300 ms of real speech it stops playback, sends `clearAudio`, and waits for Vobiz to confirm the flush before playing anything new |
| Cough, tap, "hmm" | Too short to count as speech; the agent keeps talking |
| Gemini answers background noise while the agent is talking | That reply is dropped |
| Gemini flags an interruption on its own | Not trusted alone; it fired on line noise during testing |
| Caller pauses mid-sentence | The 500 ms end-of-turn pause waits; if Gemini answers early and the caller keeps talking, the half-written reply is discarded, not spoken |
| A noise is transcribed as a foreign word | The prompt keeps the default language and ignores stray words |

At the end of each call the log prints the number of interruptions and the line's noise floor,
threshold and peak level, for tuning `BARGE_IN_MS`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Call hangs up immediately | The answer XML needs `keepCallAlive="true"` and `audioTrack="inbound"` (already set in `/answer`) |
| Inbound call is not answered | Attach the number to the Voice Application, and check the Answer URL points to this app |
| WebSocket refused with 1008 | `STREAM_SECRET` changed after Vobiz fetched `/answer`; restart and call again |
| Startup exits naming a variable | Set it in `.env` |
| Agent cuts the caller off | Raise `SILENCE_MS` |
| Noise interrupts the agent | Raise `BARGE_IN_MS` |
| Caller cannot interrupt | Lower `BARGE_IN_MS`; check the end-of-call level log |
| Silence in the middle of a sentence | Check the `playback gaps` log line and the network to Gradium |
| Outbound call returns 401 / 402 | 401: Vobiz credentials. 402: balance. "from number not owned": use a number on this account |

---

## Costs and limits

- Calls are billed by Vobiz; speech by Gradium; Gemini Live by Google.
- **Gemini's own audio is generated and billed but not played**: only its transcript goes to
  Gradium. That is the price of using a Live model for hearing and replying.
- Gradium's nearest cluster to India is in Paris. Hosting the app near Vobiz (Mumbai) removes the
  tunnel hop.
- The webhooks only log. Add Vobiz signature verification (`X-Vobiz-Signature-V3`) before acting
  on them.

---

## License

[MIT](./LICENSE) © Vobiz
