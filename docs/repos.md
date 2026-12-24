# The Aetheris repositories

Aetheris is split over a few public repositories. Only the first is required; the others add surfaces.

| Repository | What it is | Needed for |
|---|---|---|
| [0xnullsect0r/aetheris](https://github.com/0xnullsect0r/aetheris) (this one) | The orchestrator: the brain, memory, proactive loop, Claude Code workers, integrations, voice engine, the HTTP API (`/app/v1`, the device channel) and the deploy tooling. Python, AGPL-3.0. | **Every install.** On its own it is usable through Discord. |
| [0xnullsect0r/aetheris-app](https://github.com/0xnullsect0r/aetheris-app) | The web app (Next.js) and the Android app: chat, agent threads with live Claude Code-style activity, questions, push notifications (UnifiedPush), images, voice, the phone voice assistant and wake word, device pairing. Also the **all-in-one `docker compose`** (web + orchestrator + updater) and the app protocol, [`docs/protocol.md`](https://github.com/0xnullsect0r/aetheris-app/blob/main/docs/protocol.md). AGPL-3.0. | Using Aetheris without Discord, from a browser or phone (the recommended setup). |
| [eDEX-OS/eDEX-DE](https://github.com/eDEX-OS/eDEX-DE) | A sci-fi desktop environment with an Aetheris sidebar: chat, notifications and questions, worker status in the bar, the launcher's `?` "ask Aetheris", dictation, and approval-gated desktop actions (the brain's `device` tool: exec, open, screenshot, ui). | Driving a Linux desktop from Aetheris, the desktop sidebar surface. |
| [eDEX-OS/edex-launcher](https://github.com/eDEX-OS/edex-launcher) | A search-first Android launcher with the eDEX look; "Ask Aetheris" from its search bar (the `launcher-search` / `launcher-chat` surfaces) and deep links into the app's threads. | Asking Aetheris from the Android home screen. |

## Which pieces for which install

- **Minimal:** this repo + Discord (a bot token) + Claude Code on the worker machine.
- **Recommended:** the `docker compose` from aetheris-app (it pulls this repo's orchestrator image), the Android app,
  optionally Discord off. See [setup.md](setup.md).
- **Desktop control:** add eDEX-DE on the desktop and pair it (Settings → Aetheris); the `device` tool then lists it.
- **Phone assistant:** the Android app's voice assistant (Settings → Voice) uses this repo's voice profile
  (`voice.assistant.*`, see [voice.md](voice.md)).

## How they talk

```
 Android app / browser ──▶ aetheris-app web server ──app token──▶ aetheris /app/v1 (threads, stream, messages,
 eDEX-DE / launcher    ──▶      (pairing, scopes,                    tts, stt, device channel, usage, search)
                               device tokens)
                                                                   aetheris ──▶ Claude Code workers (ssh or local)
```

Clients never hold the orchestrator's token: the web server authenticates them (passkey session or a revocable
device token with scopes) and forwards the app protocol. The device channel (`/app/v1/device/channel`) carries
requests the brain makes of a paired device; every action needs the owner's consent on that device.
