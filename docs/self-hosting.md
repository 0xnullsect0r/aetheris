# Self-hosting Aetheris

Aetheris is open source (AGPL-3.0-or-later). Every instance is single-user: it belongs to one owner, who pairs
their own phone and browser with it. No website or account service is needed; the Android and web apps just
point at your instance's URL.

## Run it

```bash
git clone https://github.com/0xnullsect0r/aetheris && cd aetheris
mkdir -p config ssh
cp config.example.yaml config/config.yaml      # edit: owner, persona, machines; app.enabled: true
cat > config/aetheris.env <<'ENV'
ANTHROPIC_API_KEY=...
AETHERIS_API_TOKEN=<long random string>
# DISCORD_TOKEN=...  DISCORD_GUILD_ID=...  DISCORD_OWNER_ID=...   (optional: the Discord bot)
ENV
docker compose up -d
docker compose logs -f
```

Workers are Claude Code sessions. They run on the worker host you configure (`workers.host`, reached over ssh
with the key in `./ssh`), which needs the `claude` CLI logged in.

## Reach it from the app

The container publishes the API on `127.0.0.1:8787`. Put it behind your HTTPS reverse proxy, e.g. at
`https://aetheris.example.com`, and point the app at that URL.

## Pair a device

1. Get a one-time pairing code: ask Aetheris ("give me an app pairing code", which uses `memory action=app_pair`),
   or on the server run `docker compose exec aetheris /app/.venv/bin/python -m aetheris.app_api pair`.
2. In the app, enter the instance URL and the code. The device gets its own token. List and unpair devices from
   the app (`/app/devices`).

The web app can also sign in with a passkey: set `app.passkey_rp_id` (your domain) and `app.passkey_origin`
(`https://` + domain), pair the browser once with a code, then register a passkey from it.

## App API

Everything lives under `/app` with its own auth (`Authorization: Bearer <device token>`); see the module docstring
of `aetheris/app_api.py` for the endpoint list. Live activity is a Server-Sent Events stream (`GET /app/events`,
resumable with `Last-Event-ID`): the owner's messages, each turn's text and thinking, every tool call with its
input and result (full payload on tap via `GET /app/events/{id}`), the turn summary ("Thought for 12 s, ran 2 tool
calls and 1 bash script"), and the same for every worker session.
