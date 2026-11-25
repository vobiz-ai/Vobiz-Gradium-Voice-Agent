# Vobiz Gradium Voice Agent

A real-time phone agent built on the [Vobiz](https://vobiz.ai) XML API and
[Gradium](https://gradium.ai)'s speech models. A caller dials a Vobiz number, speaks naturally, and
can interrupt the agent mid-sentence.

Vobiz streams the call audio over a bidirectional WebSocket. This server is a thin bridge: it sends
the caller's audio to Gradium speech-to-text, the transcript to Gemini, and streams Gradium
text-to-speech back to the caller. Gradium is a speech layer with no LLM or telephony interface, so
the bridge owns the turn-taking and the reply text.

It uses Gradium's public beta TTS model (`gradium-tts-beta-202611`) by default and passes 8 kHz
µ-law straight through with no resampling.

## Architecture

```mermaid
flowchart LR
    caller(["Caller"]) -->|PSTN| vobiz["Vobiz<br/>media stream"]
    vobiz -->|media| bridge["Bridge<br/>app.py + bridge.py"]
    bridge -->|"audio (ulaw_8000)"| stt["Gradium STT"]
    stt -->|"text · VAD steps"| bridge
    bridge -->|history| llm["Gemini"]
    llm -->|sentences| bridge
    bridge -->|sentences| tts["Gradium TTS"]
    tts -->|"audio (ulaw_8000)"| bridge
    bridge -->|playAudio| vobiz
    vobiz --> caller
    stt -.->|"caller speaks"| bridge
    bridge -.->|"clearAudio (barge-in)"| vobiz
```

A turn: Vobiz fetches `/answer` and gets a `<Stream>` document, then opens `/media/<secret>`. The
bridge opens one Gradium STT session for the call and speaks a greeting. When Gradium's voice
activity detection (VAD) reports sustained silence, the bridge flushes STT, sends the transcript to
Gemini, and streams each reply sentence to Gradium TTS while Gemini is still writing the next one.

## Quick start

Requires **Python 3.10 or later**.

```bash
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Set these in `.env`:

```bash
GRADIUM_API_KEY=your_key
GEMINI_API_KEY=your_key     # optional: without it the agent gives a fixed demo reply
STREAM_SECRET=              # openssl rand -hex 16
PUBLIC_HOSTNAME=            # filled in below
```

Start a tunnel (the server binds loopback), put its bare hostname in `PUBLIC_HOSTNAME`, and run:

```bash
cloudflared tunnel --url http://127.0.0.1:5050    # or: ngrok http 5050
python app.py
```

`GET /health` shows the resolved model, voice, language and audio profile.

> **Set `STREAM_SECRET` before you share the tunnel URL.** An accepted `/media` socket opens billed
> Gradium sessions on your key, so while it is unset anyone who learns the hostname can start one.

**Docker:** `docker build -t vobiz-gradium .`, then run it with `-p 5050:8080` and the same
variables as `-e` flags. The container listens on `8080` and binds `0.0.0.0`.

## Calls

**Inbound.** In the [Vobiz console](https://console.vobiz.ai), create a Voice Application with
Answer URL `https://PUBLIC_HOSTNAME/answer` (`POST`) and Hangup URL `https://PUBLIC_HOSTNAME/hangup`,
then attach a number to it and call it.

**Outbound.** Set `VOBIZ_AUTH_ID`, `VOBIZ_AUTH_TOKEN` and `FROM_NUMBER` (a DID you own) in `.env`:

```bash
python call.py --to +33XXXXXXXXX
python call.py --dry-run              # print the payload without dialling
```

Outbound calls are billed and ring a real phone, so only call numbers you own or may call.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET/POST | `/answer` | Returns the `<Stream>` XML |
| WS | `/media/<secret>` | Bidirectional media stream, one socket per call |
| POST | `/stream-status` | `<Stream statusCallbackUrl>` lifecycle events (logged) |
| POST | `/hangup` | Call-ended webhook (logged) |
| GET | `/health` | Resolved configuration, no secrets |

## Configuration

See [`.env.example`](./.env.example) for every setting with comments. The main ones:

| Variable | Default | Description |
|----------|---------|-------------|
| `GRADIUM_API_KEY` | required | Gradium key for STT and TTS |
| `PUBLIC_HOSTNAME` | required | Public host Vobiz reaches: bare hostname, no path |
| `STREAM_SECRET` | unset | Alphanumeric secret in the media socket's URL path, checked before the socket is accepted |
| `GEMINI_API_KEY` | unset | Unset runs demo mode with a fixed reply |
| `LLM_MODEL` | `gemini-3.1-flash-lite` | Use a fast model: reply latency is audible on a call |
| `GRADIUM_MODEL` | `gradium-tts-beta-202611` | `default` is the stable model; the beta can still change |
| `GRADIUM_VOICE_ID` | `YTpq7expH9539ERJ` | Voice from the Gradium library |
| `STT_LANGUAGE` | `any` | `en`, `fr`, `es`, `pt`, `de` or `any` |
| `SYSTEM_PROMPT`, `GREETING` | short defaults | The agent's instructions and first words |
| `VAD_THRESHOLD`, `VAD_STEPS` | `0.5`, `3` | Turn end: this many consecutive 80 ms silent steps. Raise them if callers get cut off |
| `BARGE_IN_MIN_WORDS` | `2` | Words the caller must say before the agent is interrupted, so a cough or "uh-huh" is ignored |

## Audio

Both profiles are pure passthrough: nothing is resampled or transcoded.

|---|---|---|---|
| `mulaw` | `audio/x-mulaw;rate=8000` | `ulaw_8000` / `ulaw_8000` | mu-law 8000 |
| `l16` | `audio/x-l16;rate=16000` | `pcm_16000` / `pcm_24000` | L16 24000 |

Inbound L16 is big-endian on the Vobiz wire, so the bridge byte-swaps it for Gradium. Gradium
returns 80 ms chunks; the bridge re-slices them into exact 20 ms frames so `clearAudio` stays
responsive.

## Sessions and errors

- One Gradium STT session per call. It reconnects with backoff if it drops, while the Vobiz socket
  stays open; caller audio during the gap is dropped, not replayed.
- One short-lived TTS socket per spoken turn, with one connect retry.
- Gradium `error` frames end that socket and are logged; the call stays up.
- **Barge-in:** when the caller says at least `BARGE_IN_MIN_WORDS` words over the agent, the bridge
  cancels the turn, sends `clearAudio`, and waits for `clearedAudio` before playing anything new.
- Vobiz sends no inbound `stop` on hangup: the socket closing ends the call.

## Testing

```bash
pip install -r requirements-dev.txt && python -m pytest     # no network, no keys
```

The suite runs the whole call loop against a fake Vobiz and fake Gradium sockets.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Call hangs up immediately | Check `keepCallAlive="true"` and `audioTrack="inbound"` |
| Silence or garbled audio | `<Stream contentType>` must match `AUDIO_MODE`, and `bidirectional="true"` must be set |
| The same reply every time | `GEMINI_API_KEY` is unset (demo mode) |
| Agent cuts the caller off | Raise `VAD_THRESHOLD` or `VAD_STEPS` |

## Resources

[Vobiz `<Stream>`](https://www.vobiz.ai/docs/xml/stream) ·
[Gradium WebSocket lifecycle](https://docs.gradium.ai/guides/websocket-lifecycle) ·
[Gradium telephony audio](https://docs.gradium.ai/guides/recipes/telephony-audio.md)

## Built by Team Vobiz

[Vobiz](https://vobiz.ai) is a programmable voice and SIP-trunking platform. This reference
implementation is maintained by the Vobiz team.

## License

[MIT](./LICENSE) © Vobiz
