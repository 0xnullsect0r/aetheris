"""Offline: the standing rule "every active agent has its own Discord thread, and every live thread has an agent",
with the server's thread list as the source of truth. Missing threads are created silently, every live thread
is classified, duplicates flagged; nothing is deleted or archived; reports use thread NAMES only."""
import asyncio
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import discord  # noqa: E402

from aetheris import bot as bot_mod, config, db, proactive, prompts, threads  # noqa: E402
from aetheris.workers import Manager  # noqa: E402


class T:
    def __init__(self, tid, name, parent=1):
        self.id, self.name, self.parent_id, self.archived = tid, name, parent, False
        self.last_message_id, self.sent, self.deleted = None, [], False
        self.created_at = types.SimpleNamespace(timestamp=lambda: time.time() - 99999)

    async def send(self, text=None, **kw):
        self.sent.append((text, kw))

    async def delete(self):
        self.deleted = True

    async def edit(self, name=None, archived=None):
        if name is not None:
            self.name = name
        if archived is not None:
            self.archived = archived


class Guild:
    def __init__(self, ts):
        self.ts = ts

    async def active_threads(self):
        return [t for t in self.ts if not t.archived]


def setup_bot(existing):
    g = Guild(existing)
    created = []

    async def create_thread(name, **kw):
        t = T(9000 + len(created), name)
        created.append(t)
        g.ts.append(t)
        return t
    pc = types.SimpleNamespace(id=1, guild=g, create_thread=create_thread)
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.chan = lambda n: pc if n == "projects" else None
    b.get_guild = lambda gid: g

    async def get_thread(tid):
        return next((t for t in g.ts if t.id == tid), None)
    b.get_thread = get_thread

    async def fetch_thread(tid):
        t = next((t for t in g.ts if t.id == tid), None)
        return t, t is None
    b.fetch_thread = fetch_thread

    async def owner_in(t):
        return False
    b.ensure_owner_in_thread = owner_in
    return b, created, g


def worker(project, tid, status="suspended"):
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,1)", wid, project, f"/tmp/{project}", "builder", str(uuid.uuid4()), tid, status,
          time.time(), "t")
    return wid


def run(b, m):
    orig = bot_mod.manager
    bot_mod.manager = m
    try:
        return asyncio.run(b.ensure_agent_threads(set()))
    finally:
        bot_mod.manager = orig


def test_thread_list_is_the_source_of_truth():
    db.ex("DELETE FROM workers")
    db.kv_set("project_threads", {})
    db.kv_set("project_state", {"paused-game": {"state": "waiting"}, "old-site": {"state": "done"}})
    alive = T(11, "alpha-app")
    waiting = T(12, "paused-game")
    done = T(13, "old-site")
    orphan = T(14, "forgotten-thing")
    dup_a, dup_b = T(15, "beta-svc"), T(16, "beta-svc")
    threads.set_thread("alpha-app", 11)
    threads.set_thread("beta-svc", 15)
    worker("alpha-app", 11)
    worker("beta-svc", 15)
    lost = worker("gamma-tool", 99)              # its thread was deleted: must be recreated
    b, created, g = setup_bot([alive, waiting, done, orphan, dup_a, dup_b])
    out = run(b, Manager())
    assert [t.name for t in created] == ["gamma-tool"] and out["created"] == ["gamma-tool"]
    assert db.one("SELECT thread_id FROM workers WHERE id=?", lost)["thread_id"] == created[0].id
    text, kw = created[0].sent[0]
    assert kw.get("silent") is True and kw["allowed_mentions"].users is False and "<@" not in text
    assert sorted(out["with_agent"]) == ["alpha-app", "beta-svc", "gamma-tool"]
    assert out["waiting"] == ["paused-game"] and out["should_archive"] == ["old-site"]
    assert sorted(out["no_agent"]) == ["beta-svc", "forgotten-thing"]
    assert out["duplicates"] == ["2 threads for one project: 'beta-svc', 'beta-svc'"]
    assert not any(t.deleted or t.archived for t in g.ts)                 # flag only
    import re
    assert not any(re.search(r"\bw[0-9a-f]{4}\b|tmux", x) for x in sum(out.values(), []))   # thread names only


def test_second_worker_joins_the_project_thread_instead_of_a_new_one():
    db.ex("DELETE FROM workers")
    db.kv_set("project_threads", {})
    t = T(21, "delta")
    threads.set_thread("delta", 21)
    w2 = worker("delta", None)
    b, created, _ = setup_bot([t])
    run(b, Manager())
    assert created == [] and db.one("SELECT thread_id FROM workers WHERE id=?", w2)["thread_id"] == 21


def test_external_tmux_agent_gets_a_thread_while_its_session_lives():
    db.ex("DELETE FROM workers")
    db.kv_set("project_threads", {})
    orig_cfg, orig_sh = config.get, bot_mod.host.sh
    alive = {"game": True}

    def get(k, d=None):
        return [{"name": "game agent", "project": "my-game", "tmux": "game"}] if k == "proactive.external_agents" \
            else orig_cfg(k, d)

    async def sh(cmd, timeout=60):
        return (0 if alive["game"] else 1), ""
    config.get, bot_mod.host.sh = get, sh
    try:
        b, created, _ = setup_bot([])
        out = run(b, Manager())
        assert [t.name for t in created] == ["my-game"] and out["with_agent"] == ["my-game"]
        alive["game"] = False
        out = run(b, Manager())
        assert len(created) == 1 and out["no_agent"] == ["my-game"]       # session gone: flagged, not deleted
    finally:
        config.get, bot_mod.host.sh = orig_cfg, orig_sh


def test_audit_reports_by_thread_name_once():
    db.kv_set("thread_flags", [])
    th = {"created": ["gamma-tool"], "with_agent": ["a"], "no_agent": ["forgotten-thing"], "waiting": ["paused"],
          "should_archive": ["old-site"], "duplicates": []}
    a1 = proactive.Audit()
    proactive.thread_report(a1, th)
    assert "created thread 'gamma-tool': an active agent had no thread" in a1.actions
    assert "thread 'forgotten-thing' has no active agent behind it" in a1.alerts
    assert "thread 'old-site' is done and should be archived" in a1.alerts
    assert any("waiting on the owner (paused)" in x for x in a1.info)
    a2 = proactive.Audit()
    proactive.thread_report(a2, th)
    assert a2.alerts == []                                              # the same finding is not repeated
    src = __import__("inspect").getsource(proactive.tick)
    assert "thread_report(a, await bot.ensure_agent_threads" in src


def test_rule_is_in_the_built_in_prompt():
    p = prompts.system_prompt()
    assert "every agent" in p.lower() and "THREAD NAME" in p and "never deleted automatically" in p.replace("\n  ", " ")


def test_thread_with_an_open_worker_is_never_auto_archived_even_if_project_done():
    """Live loop: 'aetheris' and 'loose-ends-audit' were marked done but had open workers; auto_archive closed
    their threads every 30 min and the agent-thread check reopened them each tick (threads kept re-appearing)."""
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {"done-proj": {"state": "done"}, "gone-proj": {"state": "done"}})
    live_t, gone_t = T(41, "done-proj"), T(42, "gone-proj")
    worker("done-proj", 41, status="idle")
    worker("gone-proj", 42, status="stopped")
    b, _, g = setup_bot([live_t, gone_t])
    archived = []

    async def arch(t, note="", delete=True):
        archived.append(t.id)
    b.archive_project_thread = arch

    async def pts():
        return [live_t, gone_t]
    b.project_threads = pts
    b._thread_live = lambda tid: (["idle"] if tid == 41 else ["stopped"], False, False)
    orig = threads.due
    threads.due = lambda *a: True
    try:
        asyncio.run(b.auto_archive())
    finally:
        threads.due = orig
    assert archived == [42]          # only the thread with no agent left is closed


def test_transient_discord_failure_never_creates_a_duplicate_thread():
    db.ex("DELETE FROM workers")
    db.kv_set("project_threads", {"proj-q": 61})
    db.kv_set("project_state", {})
    worker("proj-q", 61)
    b, created, g = setup_bot([])

    async def flaky(tid):
        return None, False          # Discord timed out: not a 404
    b.fetch_thread = flaky
    out = run(b, Manager())
    assert created == [] and out["created"] == []


def test_archived_canonical_thread_is_unarchived_not_replaced():
    db.ex("DELETE FROM workers")
    db.kv_set("project_threads", {"proj-r": 71})
    db.kv_set("project_state", {})
    t = T(71, "proj-r")
    t.archived = True
    worker("proj-r", 71)
    b, created, g = setup_bot([t])

    async def fetch(tid):
        if tid == 71:
            t.archived = False
            return t, False
        return None, True
    b.fetch_thread = fetch
    run(b, Manager())
    assert created == [] and t.archived is False


class Arch:
    def __init__(self, ts):
        self.ts = ts

    def __call__(self, limit=100):
        async def gen():
            for t in self.ts:
                yield t
        return gen()


def test_verify_threads_reads_the_live_state_and_flags_duplicates_and_stale_labels():
    import datetime as dt
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {"pz": {"state": "paused"}})
    db.kv_set("project_threads", {"alpha": 81, "pz": 84})
    a1, a2, stale, paused = T(81, "alpha"), T(82, "alpha"), T(83, "beta (paused)"), T(84, "pz (paused)")
    old = T(85, "old-thing")
    old.archived = True
    old.archive_timestamp = dt.datetime.now(dt.timezone.utc)
    worker("alpha", 81)
    b, _, g = setup_bot([a1, a2, stale, paused])
    pc = b.chan("projects")
    pc.archived_threads = Arch([old])
    v = asyncio.run(b.verify_threads(screenshot=False))
    names = [(r["name"], r["archived"]) for r in v["threads"]]
    assert ("old-thing", True) in names and ("alpha", False) in names
    assert v["duplicates"] == ["alpha: 'alpha' 81, 'alpha' 82"]
    assert any("beta (paused)" in x and "STALE" in x for x in v["paused_labels"])
    assert any("pz (paused)" in x and "STALE" not in x for x in v["paused_labels"])
    assert "LIVE Discord threads (API" in v["text"]


def test_rename_follows_the_project_name():
    db.ex("DELETE FROM workers")
    db.kv_set("project_threads", {"route-x": 91})
    db.kv_set("project_state", {})
    db.kv_set("project_titles", {})
    t = T(91, "route-x")
    worker("route-x", 91)
    b, _, g = setup_bot([t])
    out = asyncio.run(b.rename_project("route-x", "Blindspot"))
    assert "renamed to Blindspot" in out and t.name == "Blindspot" and threads.canonical("blindspot") == "route-x"
    t.name = "route-x"                     # renamed back by hand: the tick syncs it to the project name again
    run(b, Manager())
    assert t.name == "Blindspot"
