"""Only the MAIN conversation may write to the owner DM. These tests fail if any other path (worker text, tool lines,
notes, questions, reminders, job results, a thread conversation's notify, system receipts) reaches the DM, if the
HTTP guard lets a non-main DM write through, or if a new code path calls a DM primitive outside the allowlist.
Every outgoing message is audited with its source."""
import ast
import asyncio
import os
import sys
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import discord  # noqa: E402
from discord.http import Route  # noqa: E402

from aetheris import bot as bot_mod, db, enforce, guard, outgoing, threads  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from test_questions import Thread, add_question, drive, setup_bot, worker  # noqa: E402
from test_typing import patched  # noqa: E402

PKG = Path(__file__).resolve().parent.parent / "aetheris"


class SourceOwner:
    """The owner DM: records the sender's source (outgoing.current()) for every message."""

    def __init__(self):
        self.dm_channel = None
        self.sent: list[tuple[str, str]] = []

    async def send(self, text=None, view=None, **kw):
        self.sent.append((outgoing.current(), text or ""))
        return types.SimpleNamespace(id=70_000 + len(self.sent), content=text, view=view)


# ---------------- runtime: every non-main path ----------------
def test_non_main_paths_never_write_to_the_owner_dm():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), SourceOwner(), Thread(900)
    w.kind, w.turns = "builder", 1
    add_question("qg1", "Which region should the server go in?", ["eu", "us"])
    add_question("qg2", "Old question still waiting", [], created=1, pings=1, last_ping=1)
    b, p = setup_bot(w, {900: th}, owner, reply="Which region should the server go in, eu or us? ({q})")
    b._wacks = {}
    b.audit_post = lambda t: asyncio.sleep(0)

    async def every_path():
        await b.worker_text(w, "Plain worker text: I refactored the module.")
        await b.worker_tools(w, ["Bash: ls", "Read: x.py"])
        await b.worker_result(w, "done", 0.1)
        await b.worker_exit(w, 1, "boom")
        await b.worker_note(w.id, "[demo] Done: shipped it", "normal")
        await b.post_question("qg1")
        await b.remind_questions()
        await b.job_finished({"id": "j1", "kind": "ssh", "label": "x", "status": "done", "output": "ok",
                              "conv_key": "main", "created": 0, "finished": 1})
        await b.report_to_main("the proactive audit raised: host down", "urgent")

    db.kv_set(enforce.BUNDLE_KV, [])
    with patched(*p, (bot_mod.jobs, "summary", lambda r: "job j1 done")):
        drive(b, every_path())
        # enforce: background paths never write directly; their output waits in the ONE bundled channel
        assert owner.sent == [], owner.sent
        drive(b, enforce.flush(b, force=True))
    assert owner.sent, "the main conversation's reply should have reached the DM (bundled)"
    bad = [(s, t) for s, t in owner.sent if not outgoing.is_main(s)]
    assert not bad, f"non-main source wrote to the owner DM: {bad}"
    assert all(s == "main:deliver" for s, _ in owner.sent)
    assert th.sent == []  # the owner never opened the thread: no worker text anywhere they read


def test_thread_conversation_notify_goes_through_main():
    owner = SourceOwner()
    b, p = setup_bot(None, {}, owner)
    reported = []

    async def rep(event, urgency="normal", **kw):
        reported.append(event)
        return "dm"
    b.report_to_main = rep
    brain.bot = b
    with patched(*p):
        out = asyncio.run(brain._tool("notify", {"text": "deploy done", "urgency": "normal"}, "thread:42"))
        assert owner.sent == [] and "main conversation" in out and "deploy done" in reported[0]
        async def owner_turn():
            with enforce.turn("main", True):   # notify from the owner's own turn: direct
                await brain._tool("notify", {"text": "from main, the deploy is live", "urgency": "normal"}, "main")
        asyncio.run(owner_turn())
    assert [s for s, _ in owner.sent] == ["main:deliver"]


def test_dm_send_refuses_non_main_source():
    owner = SourceOwner()
    b, p = setup_bot(None, {}, owner)
    with patched(*p):
        assert asyncio.run(b.dm_send(["hi"], source="worker:w1")) == []
        assert asyncio.run(b.dm_send(["hi"], source="auto:bot.worker_note")) == []
    assert owner.sent == []
    row = db.one("SELECT detail FROM audit WHERE action='dm_blocked' ORDER BY id DESC LIMIT 1")
    assert row and "auto:bot.worker_note" in row["detail"]


def test_opened_thread_shows_worker_text():
    w, owner, th = worker(thread_id=903), SourceOwner(), Thread(903)
    w.kind = "builder"
    b, p = setup_bot(w, {903: th}, owner)
    b._wacks = {}
    threads.open_thread(903)
    try:
        with patched(*p):
            asyncio.run(b.worker_text(w, "visible now"))
        assert th.sent == ["visible now"] and owner.sent == []
    finally:
        threads.open_thread(903, False)


# ---------------- HTTP guard: blocks + audits with the source ----------------
def _client():
    c = discord.Client(intents=discord.Intents.none())

    async def fake_request(route, **kw):
        if route.method == "GET" and route.path == "/channels/{channel_id}":
            return {"id": route.channel_id, "guild_id": None if int(route.channel_id) == 33 else "1"}
        return {"ok": True}
    c.http.request = fake_request
    guard.install_guard(c)
    return c


def test_http_guard_blocks_non_main_dm_and_audits_every_message():
    import aetheris.config as cfg
    c = _client()
    post = lambda cid: Route("POST", "/channels/{channel_id}/messages", channel_id=cid)  # noqa: E731
    orig = cfg.DISCORD_GUILD_ID
    cfg.DISCORD_GUILD_ID = 1

    async def worker_path():  # simulates any non-main code posting straight to the DM
        return await c.http.request(post(33), json={"content": "raw worker text"})

    async def go():
        try:
            await worker_path()
            raise AssertionError("non-main DM write went through")
        except guard.SendBlocked:
            pass
        with outgoing.source("main:deliver"):
            try:   # enforce backstop: main:deliver outside an owner turn / the bundle flush is refused too
                await c.http.request(post(33), json={"content": "background deliver"})
                raise AssertionError("background deliver reached the DM")
            except guard.SendBlocked:
                pass
            with enforce.turn("main", True):
                assert await c.http.request(post(33), json={"content": "from main"}) == {"ok": True}
        assert await c.http.request(post(11), json={"content": "thread text"}) == {"ok": True}
    try:
        asyncio.run(go())
    finally:
        cfg.DISCORD_GUILD_ID = orig
    blocked = db.one("SELECT detail FROM audit WHERE action='dm_blocked' AND detail LIKE '%worker_path%' "
                     "ORDER BY id DESC LIMIT 1")
    assert "worker_path" in blocked["detail"] and "raw worker text" in blocked["detail"]
    outs = [r["detail"] for r in db.q("SELECT detail FROM audit WHERE action='discord_out' ORDER BY id DESC LIMIT 2")]
    assert any(d.startswith("src=main:deliver dest=dm") and "from main" in d for d in outs)
    assert any("dest=channel:11" in d and "src=auto:" in d for d in outs)


# ---------------- static: DM primitives only in the allowlisted main paths ----------------
# function -> why it may touch the owner DM
DM_ALLOWED = {
    "dm_send": "the one DM primitive; refuses non-main sources",
    "deliver": "sends main-conversation text only (callers below)",
    "voice_note": "main conversation's voice tool (brain checks key == main)",
    "_heard": "live voice turn of the main conversation",
    "owner_dm": "helper",
    "recover_unanswered": "reads DM history only",
}
DELIVER_CALLERS = {"_main_reports", "_tick", "tick", "_tool",  # main-conversation output only, plus:
                   "flush",  # enforce.flush: the ONE bundled channel for every background message
                   "retry_undelivered",
                   # chat hygiene's gate in front of deliver(): deliver() itself sends every non-owner turn into
                   # enforce's ONE bundle, so these add a filter, not a channel
                   "deliver_background", "flush_held_summaries"}  # the owner asked: agents' notes the brain could not report (safe mode)
#                                          are relayed without it, clearly labelled as such, never in its voice


def _calls(tree):
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    yield fn.name, node


def test_dm_primitives_only_in_allowlisted_functions():
    bad = []
    for path in PKG.glob("*.py"):
        if path.name == "selftest.py":
            continue  # its DM probes run against a fake owner in a sandbox (checked below)
        tree = ast.parse(path.read_text())
        for fn, call in _calls(tree):
            attr = call.func.attr
            src = ast.unparse(call.func)
            if attr in ("dm_send", "owner_dm", "create_dm") or "owner()" in src and attr == "send":
                if fn not in DM_ALLOWED:
                    bad.append(f"{path.name}:{call.lineno} {fn} -> {src}")
            if attr == "dm_send":
                kw = {k.arg: k.value for k in call.keywords}
                if not (isinstance(kw.get("source"), ast.Constant) and outgoing.is_main(kw["source"].value)):
                    bad.append(f"{path.name}:{call.lineno} dm_send without a literal main source")
            if attr == "deliver" and src.endswith("bot.deliver") or src == "self.deliver":
                if fn not in DELIVER_CALLERS and fn != "deliver":
                    bad.append(f"{path.name}:{call.lineno} {fn} -> {src}")
    assert not bad, "owner-DM writes outside the main conversation:\n" + "\n".join(bad)


def test_selftest_dm_probes_only_reach_a_fake_owner():
    """The self-test may call dm_send only on bots built by make_bot, whose owner() is a FakeOwner."""
    import inspect
    from aetheris import selftest
    b = selftest.make_bot()
    assert isinstance(asyncio.run(b.owner()), selftest.FakeOwner)
    src = (PKG / "selftest.py").read_text()
    assert "AetherisBot(" not in src            # never a real, connected bot
    assert "make_bot(" in inspect.getsource(selftest.SelfTest)
