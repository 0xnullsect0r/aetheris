# Voice, the phone assistant and where you talk from

## The voice engine (this repo)

`voice.*` in `config.yaml`. Speech is local and free by default; cloud engines are one setting away.

| | Local (default) | Cloud options |
|---|---|---|
| Speech to text | faster-whisper (`stt_model`, e.g. `small.en`) | ElevenLabs Scribe, Deepgram, OpenAI (`stt_provider`; key in the env file) |
| Text to speech | Kokoro (`tts_voice`) | ElevenLabs (`tts_provider: elevenlabs`, `voice.elevenlabs.*`) |

- `fallback_local: true`: if a cloud engine fails, the local one answers. A provider that **refuses** (401/402/403/429,
  quota) is skipped for 10 minutes, so turns don't wait on it.
- `stt_cleanup`: Wispr Flow-style tidying of each transcript (filler words, self-corrections) with the small model.
- Runtime changes without a restart: ask the brain ("switch to ElevenLabs"), which calls `memory action=voice
  text="tts_provider=elevenlabs"`; `"tts_provider="` resets it. `memory action=voice` with no text shows the status.
- Every STT and TTS call is logged (profile, audio length, peak level, engine, time, characters; empty results marked);
  transcripts themselves are never logged.

### Where it is used

- **App:** `POST /app/v1/tts` (text → OGG/Opus) and `POST /app/v1/stt` (any audio → text) behind the web app's "voice
  replies" and dictation. Both take `profile=assistant` for the phone assistant's voice and report which engine
  answered and whether it fell back (`X-Aetheris-Voice-Provider`, `X-Aetheris-Voice-Fallback`; `provider`, `fallback`).
- **Discord (optional):** voice notes in the DM are transcribed and answered; in the voice channel Aetheris listens and
  talks back (it never calls you; it is live only when you join).

### The assistant voice profile

The phone's voice assistant has its own voice so the general one is left alone: by default ElevenLabs "George" (Flash
model), Kokoro `bm_george` as the fallback so a fallback doesn't sound like a different person, Scribe for speech to
text with faster-whisper `base.en` as its local fallback (loaded at startup). Every part is settable at runtime
(`assistant.tts_provider`, `assistant.voice_id`, `assistant.model`, `assistant.kokoro_voice`, `assistant.stt_provider`,
`assistant.local_stt_model`, `assistant.speed`, `assistant.pronounce`, `assistant.kokoro_pronounce`) or in
`voice.assistant.*`; see the commented block in [config.example.yaml](../config.example.yaml). `pronounce` pairs
("Word=spoken form") fix names the engines say wrong. An empty cloud transcript of a clip loud enough to hold speech is
retried with the local recogniser.

## Surfaces: where you are writing from

Every app message carries a `surface`, stored with it and shown to the brain in `<context>` `where:`, which also sets
the reply style:

| Surface | Client | Replies |
|---|---|---|
| `desktop-web`, `mobile-web` | the web app in a browser | normal |
| `mobile-app` | the Android app | normal |
| `desktop-app` | a full desktop app | normal |
| `desktop-sidebar` | the eDEX-DE sidebar | compact |
| `launcher-search` | "Ask Aetheris" in the eDEX Launcher search bar | 1-3 plain sentences, no markdown (a search result) |
| `launcher-chat` | the launcher's chat sheet | normal |
| `voice-assistant` | the Android voice assistant | spoken: short, plain words, at most one question; long or visual answers open the app |

Old clients that send none get one inferred from the device kind or User-Agent (marked as inferred). From the voice
assistant the `where:` line also says which device it is and whether the phone is **locked**; while locked, the brain
doesn't read private content aloud and asks you to unlock (`device` action `voice` → `ask_unlock`).

## The phone assistant and wake word (aetheris-app)

The Android app in [aetheris-app](https://github.com/0xnullsect0r/aetheris-app) can be the phone's assistant (the
assistant gesture, a launcher shortcut) and can listen for a hands-free wake word ("Aetheris") with an on-device model
in a microphone foreground service. Spoken turns:

1. the app records and sends audio to `/app/v1/stt?profile=assistant`,
2. sends the text as a `voice-assistant` message (with `locked` and its device identity),
3. the brain answers **at once in a side session of the main conversation**, so a long turn, tool call or compaction in
   main never makes you wait (the exchange is mirrored into main's history and main hears about it at its next turn),
4. the reply is spoken with `/app/v1/tts?profile=assistant`; phone actions (timers, calls, texts, media, navigation)
   come back through the `device` tool's `phone` action and are confirmed on the phone.

The wake-word model, the voice screen and the Android side are documented in the app repo
(`docs/PLAN-ASSISTANT.md`, `docs/protocol.md`). The eDEX Launcher ([eDEX-OS/edex-launcher](https://github.com/eDEX-OS/edex-launcher))
asks from its search bar (`launcher-search`) and hands longer conversations to the app via `aetheris://thread/<id>`.

## Desktop (eDEX-DE)

[eDEX-DE](https://github.com/eDEX-OS/eDEX-DE)'s sidebar chats with Aetheris (`desktop-sidebar`), shows questions as
notifications, offers dictation (`SUPER+SHIFT+D`) and `?` "ask Aetheris" in its launcher, and accepts approval-gated
actions from the brain's `device` tool ([integrations.md](integrations.md#devices-desktops-and-phones)).
