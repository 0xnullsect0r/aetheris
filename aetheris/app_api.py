"""HTTP API for the Aetheris app (Android + web). Single-user per instance: the owner pairs devices; there are no
other accounts. Mounted under /app on the main API server (api.make_app) with its own auth:

  GET  /app/info                       public: instance name, version, features (what the setup screen shows)
  POST /app/pair                       {code, device_name, kind} -> {token}: a one-time pairing code becomes a
                                       device token. The owner gets a code by asking Aetheris (memory
                                       action=app_pair) or on the server: `python -m aetheris.app_api pair`
  GET  /app/me                         the calling device; DELETE /app/devices/{id} unpairs one
  GET  /app/devices                    paired devices
  GET  /app/threads                    "main" (the conversation with Aetheris) + every project thread with its
                                       live state (working / idle / suspended / paused / waiting / done) and activity
  GET  /app/threads/{scope}/events     history of a scope, newest page (?before=<id>&limit=)
  POST /app/threads/{scope}/messages   {text}: main -> a brain turn; a project -> its agent (a paused project is
                                       resumed, a project without a live agent gets its worker resumed/started)
  GET  /app/events                     Server-Sent Events: live activity from every scope (?since=<id> or
                                       Last-Event-ID resumes after a disconnect); summaries only
  GET  /app/events/{id}                one event with its full payload (tool input/output, thinking) "on tap"
  POST /app/passkey/register/options   (paired device) WebAuthn registration for the web app
  POST /app/passkey/register/verify
  POST /app/passkey/login/options      public: WebAuthn sign-in for the web app (owner's passkeys only)
  POST /app/passkey/login/verify       -> {token}

Auth: "Authorization: Bearer <device token>". Tokens and pairing codes are stored hashed. app.enabled gates it.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time

from aiohttp import web

from . import config, db, events, threads

log = logging.getLogger("aetheris.app_api")

SCHEMA = """CREATE TABLE IF NOT EXISTS app_devices (
  id TEXT PRIMARY KEY, name TEXT, kind TEXT, token_hash TEXT NOT NULL, created REAL, last_seen REAL
);
CREATE TABLE IF NOT EXISTS app_pairing (code_hash TEXT PRIMARY KEY, expires REAL, used REAL);
CREATE TABLE IF NOT EXISTS app_passkeys (
  credential_id TEXT PRIMARY KEY, public_key TEXT, sign_count INTEGER, name TEXT, created REAL
);"""
PUBLIC = {"/app/info", "/app/pair", "/app/passkey/login/options", "/app/passkey/login/verify"}
_ready = False
_challenges: dict[str, tuple[bytes, float]] = {}   # purpose -> (challenge, expires)
DEVICE = web.RequestKey("device", dict)


def _ensure():
    global _ready
    if not _ready:
        db.conn().executescript(SCHEMA)
        _ready = True


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ------------------------------------------------------------------------------------------------ pairing
def new_pairing_code() -> str:
    """A one-time code the owner types into the app (valid app.pair_code_minutes). Stored hashed."""
    _ensure()
    code = "".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(8))
    mins = float(config.get("app.pair_code_minutes") or 10)
    db.ex("INSERT INTO app_pairing(code_hash,expires) VALUES(?,?)", _h(code), time.time() + mins * 60)
    db.audit("aetheris", "app_pair_code", f"pairing code issued, valid {mins:.0f} min")
    return code


def redeem(code: str, name: str, kind: str = "android") -> str | None:
    """Pairing code -> new device token (None if wrong, used or expired)."""
    _ensure()
    code = (code or "").strip().upper().replace("-", "").replace(" ", "")
    r = db.one("SELECT * FROM app_pairing WHERE code_hash=?", _h(code))
    if not r or r["used"] or r["expires"] < time.time():
        return None
    db.ex("UPDATE app_pairing SET used=? WHERE code_hash=?", time.time(), _h(code))
    return _new_device(name, kind)


def _new_device(name: str, kind: str) -> str:
    token = secrets.token_urlsafe(32)
    did = "d" + secrets.token_hex(4)
    db.ex("INSERT INTO app_devices(id,name,kind,token_hash,created,last_seen) VALUES(?,?,?,?,?,?)",
          did, (name or kind)[:80], kind[:20], _h(token), time.time(), time.time())
    db.audit("aetheris", "app_device_paired", f"{did} {name} ({kind})")
    return token


def device_for(token: str) -> dict | None:
    _ensure()
    if not token:
        return None
    th = _h(token)
    for r in db.q("SELECT * FROM app_devices"):
        if hmac.compare_digest(r["token_hash"], th):
            db.ex("UPDATE app_devices SET last_seen=? WHERE id=?", time.time(), r["id"])
            return dict(r)
    return None


# ------------------------------------------------------------------------------------------------ views
def thread_list() -> list[dict]:
    """'main' plus every project thread with its live state, by thread name (what the owner knows)."""
    from .workers import manager
    out = [{"scope": "main", "name": config.NAME, "state": "conversation", "activity": "", "thread_id": None}]
    ps = db.kv_get("project_state", {}) or {}
    pt = db.kv_get("project_threads", {}) or {}
    seen = set()
    rows = db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created DESC")
    for r in rows:
        key = threads.canonical(r["project"])
        if key in seen:
            continue
        seen.add(key)
        w = manager.get_or_load(r["id"])
        live = w.live_state(None) if w else r["status"]
        state = {"running": "working", "orphaned": "working"}.get(live, live)
        if state == "unknown":
            state = "suspended"
        out.append({"scope": key, "name": threads.title(key), "state": (ps.get(key) or {}).get("state") == "paused"
                    and "paused" or state, "activity": w.activity() if w and w.busy else (r["last_step"] or ""),
                    "turns": r["turns"], "steps": r["steps"] if "steps" in r.keys() else 0,
                    "thread_id": pt.get(key) or r["thread_id"]})
    for key, st in ps.items():
        if key not in seen and (st or {}).get("state") in ("paused", "waiting") and pt.get(key):
            out.append({"scope": key, "name": threads.title(key), "state": st["state"], "activity": "",
                        "thread_id": pt.get(key)})
    return out


async def send_to_scope(bot, scope: str, text: str) -> str:
    """The owner writing in a scope from the app: 'main' runs a brain turn (in the background; its activity and
    reply arrive as events); a project goes to its agent, resuming or starting it if needed."""
    from .brain import brain
    from .workers import manager
    if scope == "main":
        async def run():
            try:
                await brain.handle("main", text, f"{config.NAME} app")
            except Exception:
                log.exception("app turn failed")
        asyncio.create_task(run())
        return "accepted"
    st = ((db.kv_get("project_state", {}) or {}).get(scope) or {}).get("state")
    events.publish("message", scope, text, author="owner", text=text, where=f"{config.NAME} app")
    if st == "paused" and hasattr(bot, "resume_project"):
        return await bot.resume_project(scope, text)
    rows = [r for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created DESC")
            if threads.canonical(db.one("SELECT project FROM workers WHERE id=?", r["id"])["project"]) == scope]
    w = manager.get_or_load(rows[0]["id"]) if rows else None
    if w is None:
        info = (db.kv_get("paused_projects", {}) or {}).get(scope)
        if info and hasattr(bot, "resume_project"):
            return await bot.resume_project(scope, text)
        return "ERROR: no agent for this thread; ask Aetheris in the main conversation to start one"
    await w.send(text)
    return "sent"


# ------------------------------------------------------------------------------------------------ passkeys
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _rp():
    rp_id = config.get("app.passkey_rp_id") or ""
    origin = config.get("app.passkey_origin") or ""
    if not rp_id or not origin:
        raise web.HTTPNotImplemented(text=json.dumps({"error": "passkeys need app.passkey_rp_id and "
                                                               "app.passkey_origin (the web app's domain/URL)"}),
                                     content_type="application/json")
    try:
        import webauthn  # noqa: F401
    except ImportError:
        raise web.HTTPNotImplemented(text=json.dumps({"error": "the webauthn package is not installed"}),
                                     content_type="application/json")
    return rp_id, origin


def _challenge(purpose: str) -> bytes:
    c = secrets.token_bytes(32)
    _challenges[purpose] = (c, time.time() + 300)
    return c


def _take_challenge(purpose: str) -> bytes:
    c, exp = _challenges.pop(purpose, (b"", 0))
    if not c or exp < time.time():
        raise web.HTTPBadRequest(text=json.dumps({"error": "challenge expired"}), content_type="application/json")
    return c


# ------------------------------------------------------------------------------------------------ routes
def add_routes(app: web.Application, bot) -> None:
    @web.middleware
    async def app_auth(req: web.Request, handler):
        if not req.path.startswith("/app/"):
            return await handler(req)
        if not config.get("app.enabled"):
            return web.json_response({"error": "the app API is disabled (app.enabled)"}, status=404)
        if req.path in PUBLIC:
            return await handler(req)
        auth = req.headers.get("Authorization", "")
        dev = device_for(auth[7:] if auth.lower().startswith("bearer ") else req.query.get("token", ""))
        if not dev:
            return web.json_response({"error": "unauthorized"}, status=401)
        req[DEVICE] = dev
        return await handler(req)
    app.middlewares.append(app_auth)

    async def info(_req):
        return web.json_response({"name": config.NAME, "app": "aetheris", "version": _version(),
                                  "single_user": True, "passkeys": bool(config.get("app.passkey_rp_id")),
                                  "voice": bool(config.get("app.voice")), "license": "AGPL-3.0-or-later"})

    async def pair(req):
        d = await req.json()
        token = redeem(d.get("code", ""), d.get("device_name", ""), d.get("kind", "android"))
        if not token:
            return web.json_response({"error": "invalid or expired pairing code"}, status=403)
        return web.json_response({"token": token, "name": config.NAME})

    async def me(req):
        d = dict(req[DEVICE])
        d.pop("token_hash", None)
        return web.json_response(d)

    async def devices(_req):
        _ensure()
        return web.json_response([{k: r[k] for k in ("id", "name", "kind", "created", "last_seen")}
                                  for r in db.q("SELECT * FROM app_devices ORDER BY created")])

    async def unpair(req):
        db.ex("DELETE FROM app_devices WHERE id=?", req.match_info["id"])
        db.audit("aetheris", "app_device_unpaired", req.match_info["id"])
        return web.json_response({"ok": True})

    async def thread_list_route(_req):
        return web.json_response(thread_list())

    async def scope_events(req):
        before = int(req.query["before"]) if req.query.get("before") else None
        return web.json_response(events.page(req.match_info["scope"], before, int(req.query.get("limit", 100))))

    async def post_message(req):
        d = await req.json()
        text = (d.get("text") or "").strip()
        if not text:
            return web.json_response({"error": "empty message"}, status=400)
        out = await send_to_scope(bot, req.match_info["scope"], text)
        return web.json_response({"result": out}, status=400 if out.startswith("ERROR") else 200)

    async def event_detail(req):
        e = events.get(int(req.match_info["id"]))
        return web.json_response(e) if e else web.json_response({"error": "no such event"}, status=404)

    async def stream(req):
        last = int(req.headers.get("Last-Event-ID") or req.query.get("since") or 0)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(req)
        q = events.subscribe()
        try:
            backlog = events.since(last, limit=1000) if last else []
            for e in backlog:
                await resp.write(_sse(e))
                last = e["id"]
            while True:
                try:
                    e = await asyncio.wait_for(q.get(), 25)
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
                    continue
                if e["id"] and e["id"] <= last:
                    continue
                if q.qsize() >= q.maxsize - 1:        # fell behind: re-sync from the store
                    for b in events.since(last, limit=1000):
                        await resp.write(_sse(b))
                        last = b["id"]
                    continue
                await resp.write(_sse(e))
                last = e["id"] or last
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            events.unsubscribe(q)
        return resp

    # passkeys (web app sign-in)
    async def pk_reg_options(req):
        rp_id, _origin = _rp()
        import webauthn
        from webauthn.helpers import options_to_json
        opts = webauthn.generate_registration_options(
            rp_id=rp_id, rp_name=config.NAME, user_name=config.OWNER, user_id=b"owner",
            challenge=_challenge("reg"))
        return web.Response(text=options_to_json(opts), content_type="application/json")

    async def pk_reg_verify(req):
        rp_id, origin = _rp()
        import webauthn
        body = await req.text()
        v = webauthn.verify_registration_response(credential=body, expected_challenge=_take_challenge("reg"),
                                                  expected_rp_id=rp_id, expected_origin=origin)
        _ensure()
        db.ex("INSERT OR REPLACE INTO app_passkeys(credential_id,public_key,sign_count,name,created) "
              "VALUES(?,?,?,?,?)", _b64(v.credential_id), _b64(v.credential_public_key), v.sign_count,
              req[DEVICE]["name"], time.time())
        db.audit("aetheris", "app_passkey_added", f"for {req[DEVICE]['id']}")
        return web.json_response({"ok": True})

    async def pk_login_options(_req):
        rp_id, _origin = _rp()
        import webauthn
        from webauthn.helpers import options_to_json
        from webauthn.helpers.structs import PublicKeyCredentialDescriptor
        _ensure()
        creds = [PublicKeyCredentialDescriptor(id=_unb64(r["credential_id"])) for r in db.q("SELECT * FROM app_passkeys")]
        opts = webauthn.generate_authentication_options(rp_id=rp_id, allow_credentials=creds,
                                                        challenge=_challenge("login"))
        return web.Response(text=options_to_json(opts), content_type="application/json")

    async def pk_login_verify(req):
        rp_id, origin = _rp()
        import webauthn
        body = await req.text()
        cid = json.loads(body).get("id", "")
        r = db.one("SELECT * FROM app_passkeys WHERE credential_id=?", cid)
        if not r:
            return web.json_response({"error": "unknown passkey"}, status=403)
        v = webauthn.verify_authentication_response(
            credential=body, expected_challenge=_take_challenge("login"), expected_rp_id=rp_id,
            expected_origin=origin, credential_public_key=_unb64(r["public_key"]),
            credential_current_sign_count=r["sign_count"] or 0)
        db.ex("UPDATE app_passkeys SET sign_count=? WHERE credential_id=?", v.new_sign_count, cid)
        return web.json_response({"token": _new_device(f"web ({r['name']})", "web"), "name": config.NAME})

    app.add_routes([
        web.get("/app/info", info), web.post("/app/pair", pair), web.get("/app/me", me),
        web.get("/app/devices", devices), web.delete("/app/devices/{id}", unpair),
        web.get("/app/threads", thread_list_route), web.get("/app/threads/{scope}/events", scope_events),
        web.post("/app/threads/{scope}/messages", post_message),
        web.get("/app/events", stream), web.get("/app/events/{id}", event_detail),
        web.post("/app/passkey/register/options", pk_reg_options), web.post("/app/passkey/register/verify", pk_reg_verify),
        web.post("/app/passkey/login/options", pk_login_options), web.post("/app/passkey/login/verify", pk_login_verify),
    ])


def _sse(e: dict) -> bytes:
    return f"id: {e['id']}\nevent: {e['kind']}\ndata: {json.dumps(e)}\n\n".encode()


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("aetheris")
    except Exception:
        return "dev"


if __name__ == "__main__":   # python -m aetheris.app_api pair  -> prints a one-time pairing code
    import sys
    if sys.argv[1:] == ["pair"]:
        print(new_pairing_code())
    else:
        print("usage: python -m aetheris.app_api pair")
