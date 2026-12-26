"""Offline tests: DM never stalls. Byte-verified transcripts, background compaction that never blocks a reply
(with the 'Compacting my memory' notice when a reply must wait), restart recovery of unanswered messages,
the /busy deploy gate and worker launch-failure handling. Run: .venv/bin/python tests/test_reliability.py"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import bot as bot_mod, brain as brain_mod, db, llm, transcripts, workers  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

B = brain_mod.brain


def big_history(n=200):
    msgs = []
    for i in range(n // 2):
        msgs.append({"role": "user", "content": [{"type": "text", "text": f"q{i} " + "x" * 3000}]})
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": f"a{i}"}]})
    return msgs


class FakeResp:
    def __init__(self, text):
        blk = types.SimpleNamespace(type="text", text=text, model_dump=lambda **k: {"type": "text", "text": text})
        self.content, self.stop_reason = [blk], "end_turn"


def fake_create(answer="reply"):
    async def create(**kw):
        return FakeResp(answer)
    return create


# ---------- transcripts ----------
def test_write_is_byte_exact_with_cr_crlf_and_surrogates():
    msgs = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                          "content": "a\r\nb\rc\n d \ud83d lone"}]}]
    p = transcripts.save("bytes", msgs)
    raw = p.with_suffix(".jsonl").read_bytes()
    assert json.loads(raw.decode()) == msgs[0]  # lone surrogate round-trips through the \\ud83d escape
    assert b"a\r\nb\rc\n" in p.read_bytes()
    assert not list(p.parent.glob("*.tmp"))


def test_verify_detects_corruption():
    orig = os.replace

    def bad_replace(a, b):
        orig(a, b)
        with open(b, "ab") as f:
            f.write(b"!")
    transcripts.os.replace = bad_replace
    try:
        try:
            transcripts._write(transcripts.TRANSCRIPTS / "corrupt.md", "hello\r\n")
            raise AssertionError("corruption not detected")
        except OSError as e:
            assert "verify failed" in str(e) and "first diff at 7" in str(e)
    finally:
        transcripts.os.replace = orig


# ---------- compaction ----------
def test_threshold_is_60_percent():
    assert not B.needs_compact(big_history(4))
    assert not B.needs_compact([{"role": "user", "content": "x"}] * 30)   # used to compact here, constantly
    assert B.needs_compact([{"role": "user", "content": "x"}] * int(brain_mod.COMPACT_MSGS * 0.6))
    assert B.needs_compact([{"role": "user", "content": "x" * int(brain_mod.COMPACT_CHARS * 0.6 + 10)}])


def test_reply_never_waits_for_compaction():
    """A slow summary must not delay the reply; the next DM is answered from the existing history while the
    compaction runs, and the compaction then keeps that newer exchange after its summary."""
    key = "dm-fast"
    B._save(key, big_history())
    gate = asyncio.Event()

    async def slow_quick(prompt, **kw):
        await gate.wait()
        return "SUMMARY"
    oq, oc = llm.quick, llm.create
    llm.quick, llm.create = slow_quick, fake_create("fast answer")

    async def go():
        t0 = time.time()
        r1 = await B.handle(key, "first", "Discord DM")  # schedules a background compaction afterwards
        assert r1 == "fast answer" and B.compacting(key)
        await asyncio.sleep(0.3)  # compaction has snapshotted, saved the transcript, and is in the slow summary
        r2 = await asyncio.wait_for(B.handle(key, "second", "Discord DM"), 2)  # answered while compacting
        assert r2 == "fast answer" and time.time() - t0 < 2
        gate.set()
        await B._compacting[key]
        h = B._load(key)
        head = h[0]["content"][0]["text"]
        assert "SUMMARY" in head and transcripts.MARK in head
        assert any("second" in json.dumps(m) for m in h[1:])  # the newer turn survived the splice
        assert len(h) <= brain_mod.COMPACT_KEEP + 6, [str(m)[:80] for m in h]   # summary + verbatim tail
    try:
        asyncio.run(go())
    finally:
        llm.quick, llm.create = oq, oc


def test_compaction_time_capped_and_falls_back():
    key = "dm-slow"
    B._save(key, big_history())

    async def hung_quick(prompt, **kw):
        await asyncio.sleep(30)
    oq, ot = llm.quick, brain_mod.COMPACT_SUMMARY_TIMEOUT
    llm.quick, brain_mod.COMPACT_SUMMARY_TIMEOUT = hung_quick, 0.2
    try:
        t0 = time.time()
        assert asyncio.run(B._compact_bg(key)) is True
        assert time.time() - t0 < 5
        assert "automatic summary unavailable" in B._load(key)[0]["content"][0]["text"]
    finally:
        llm.quick, brain_mod.COMPACT_SUMMARY_TIMEOUT = oq, ot


def test_failed_compaction_backs_off_and_keeps_history():
    key = "dm-fail"
    msgs = big_history()
    B._save(key, msgs)
    osave = transcripts.save
    transcripts.save = lambda *a: (_ for _ in ()).throw(OSError("verify failed"))
    try:
        assert asyncio.run(B._compact_bg(key)) is False
        assert B._load(key) == msgs
        assert B._compact_backoff[key] > time.time()

        async def sched():
            return B.schedule_compact(key)
        assert asyncio.run(sched()) is None  # backing off: no retry storm on every message
    finally:
        transcripts.save = osave


def test_compacting_notice_when_reply_must_wait():
    key = "dm-notice"
    B._save(key, [])
    notices = []

    async def notice(t):
        notices.append(t)
    oc = llm.create
    llm.create = fake_create("The reply came after the compaction.")

    async def go():
        lock = B.locks.setdefault(key, asyncio.Lock())
        await lock.acquire()
        B._splicing.add(key)  # compaction is writing its result and holds the lock

        async def release():
            await asyncio.sleep(0.1)
            B._splicing.discard(key)
            lock.release()
        asyncio.create_task(release())
        r = await B.handle(key, "hi", "Discord DM", on_notice=notice)
        assert r == "The reply came after the compaction."
        assert notices == [brain_mod.COMPACT_NOTICE, brain_mod.COMPACT_DONE], notices
        notices.clear()
        await B.handle(key, "again", "Discord DM", on_notice=notice)  # nothing compacting: no notices
        assert notices == []
    try:
        asyncio.run(go())
    finally:
        llm.create = oc


# ---------- restart recovery + deploy gate ----------
class Author:
    def __init__(self, uid):
        self.id, self.bot = uid, uid != 9


class M:
    def __init__(self, mid, author=9, age=10):
        self.id, self.author, self.content = mid, Author(author), "hello"
        self.created_at = types.SimpleNamespace(timestamp=lambda: time.time() - age)


class HistChan:
    def __init__(self, cid, msgs):
        self.id, self._msgs = cid, msgs

    def history(self, limit=1):
        async def gen():
            for m in self._msgs[:limit]:
                yield m
        return gen()

    async def fetch_message(self, mid):
        for m in self._msgs:
            if m.id == mid:
                return m
        raise LookupError(mid)


def make_bot(dm, extra=None):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b._seen_msgs, b._inflight, b._recovered, b._recover_extra = {}, {}, set(), {}
    b.ch = {}
    chans = {dm.id: dm, **(extra or {})}
    b.get_channel = lambda cid: chans.get(cid)
    b.chan = lambda name: chans.get(b.ch.get(name))

    async def owner():
        return types.SimpleNamespace(dm_channel=dm)
    b.owner = owner
    handled = []

    async def on_message(msg):
        handled.append(msg.id)
    b.on_message = on_message
    return b, handled


def test_recovers_unanswered_and_cut_off_messages():
    dm = HistChan(100, [M(1)])                    # the owner wrote last in the DM: unanswered
    stale = HistChan(200, [M(2)])                 # a guild channel (e.g. a legacy #inbox): never scanned
    thread = HistChan(300, [M(3)])
    db.kv_set("inflight_msgs", {"3": {"ch": 300, "ts": time.time() - 60},           # cut off by restart
                                "4": {"ch": 300, "ts": time.time() - 99999}})       # too old
    b, handled = make_bot(dm, {200: stale, 300: thread})
    b.ch = {"inbox": 200}

    async def go():
        await b.recover_unanswered()
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert sorted(handled) == [1, 3] and b._recovered == {1, 3}
    assert db.kv_get("inflight_msgs") == {}


def test_old_dm_not_recovered():
    dm = HistChan(100, [M(1, age=99999)])
    db.kv_set("inflight_msgs", {})
    b, handled = make_bot(dm)
    asyncio.run(b.recover_unanswered())
    assert handled == []


def _reset_recovery():
    db.kv_set("answered_msgs", [])
    db.kv_set("recover_tries", {})


def test_restart_loop_never_answers_a_message_twice():
    """Root cause of '4+ answers to one DM': every restart re-ran the newest owner DM again (the dedupe set lived
    in memory). Now a re-run is counted persistently and a handled message is remembered across restarts."""
    _reset_recovery()
    for _ in range(4):                                    # four restarts in a row, message never answered
        dm = HistChan(100, [M(1)])
        db.kv_set("inflight_msgs", {"1": {"ch": 100, "ts": time.time() - 30}})
        b, handled = make_bot(dm)
        asyncio.run(b.recover_unanswered())
        if _ == 0:
            assert handled == [1]
        else:
            assert handled == [], handled


def test_answered_message_is_not_rerun_after_restart():
    _reset_recovery()
    bot_mod.AetherisBot._mark_answered(7)
    b, handled = make_bot(HistChan(100, [M(7)]))          # owner wrote last, but it was answered (e.g. in a thread)
    asyncio.run(b.recover_unanswered())
    assert handled == []


def test_cut_off_burst_is_coalesced_into_one_rerun():
    _reset_recovery()
    dm = HistChan(100, [M(13), M(11), M(12)])
    db.kv_set("inflight_msgs", {str(i): {"ch": 100, "ts": time.time() - 30} for i in (11, 12)})
    b, handled = make_bot(dm)
    asyncio.run(b.recover_unanswered())
    assert handled == [13], handled                       # one answer for the newest
    assert b._recover_extra[13] == ["hello", "hello"]     # the earlier two folded into it
    assert {11, 12} <= set(db.kv_get("answered_msgs"))


def test_restart_waits_for_idle_and_never_cuts_a_turn():
    calls = []
    orig_cmd, orig_idle = bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS
    bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS = (lambda reason: calls.append(time.time())), 0.3
    b, _ = make_bot(HistChan(1, []))
    msg = types.SimpleNamespace(id=56, channel=types.SimpleNamespace(id=1))
    try:
        async def go():
            b._track(msg)                                 # a message is being handled
            r = b.request_restart("test", max_wait=10)
            assert r["scheduled"] and b.request_restart("again")["already"]
            await asyncio.sleep(1.5)
            assert calls == [] and b.busy()["restart_pending"]     # busy: no restart
            b._untrack(msg)
            t0 = time.time()
            await asyncio.wait_for(b._restart_task, 5)
            assert calls and calls[0] - t0 >= 0.3           # restarted only after being idle long enough
        asyncio.run(go())
    finally:
        bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS = orig_cmd, orig_idle


def test_restart_request_expires_instead_of_forcing():
    calls = []
    orig = bot_mod.RESTART_CMD
    bot_mod.RESTART_CMD = lambda reason: calls.append(1)
    b, _ = make_bot(HistChan(1, []))
    b._track(types.SimpleNamespace(id=57, channel=types.SimpleNamespace(id=1)))
    try:
        async def go():
            b.request_restart("test", max_wait=1.5)
            await asyncio.wait_for(b._restart_task, 5)
        asyncio.run(go())
        assert calls == []
    finally:
        bot_mod.RESTART_CMD = orig


def test_track_and_busy():
    b, _ = make_bot(HistChan(1, []))
    msg = types.SimpleNamespace(id=55, channel=types.SimpleNamespace(id=1))
    b._track(msg)
    assert db.kv_get("inflight_msgs")["55"]["ch"] == 1 and b.busy()["messages"] == 1
    b._untrack(msg)
    assert "55" not in db.kv_get("inflight_msgs") and b.busy()["messages"] == 0


# ---------- workers ----------
def _row(**kw):
    r = dict(id="wt01", project="p", cwd="/tmp", kind="builder", session_id="0123abcd-0000-0000-0000-000000000000",
             thread_id=1, task="t", turns=0, status="new")
    r.update(kw)
    return r


def test_restarted_worker_with_zero_turns_resumes():
    """Root cause of w8f48/w24b1/w6690 (rc=1 at 22:52): a worker launched before a Aetheris restart but with no
    finished turn was relaunched with --session-id (session already exists) instead of --resume. The Agent SDK
    session spec the start sends carries the same choice: resume (not session_id)."""
    from aetheris import worker_sdk

    def spec(w):
        return worker_sdk.spec_for(w, "m", "", w.mcp_cfg_path(), None, w.started_once, False)
    new = workers.Worker(_row())
    assert not new.started_once and "resume" not in spec(new)       # brand new: session_id
    w = workers.Worker(_row(status="running"))                       # launched before restart, 0 turns
    assert w.started_once and spec(w)["resume"] == w.session_id and "session_id" not in spec(w)
    assert workers.Worker(_row(turns=3, status="idle")).started_once


def test_quick_exit_restart_policy():
    class W(workers.Worker):
        status = "running"  # no DB row needed
    w = W(_row(status="running"))
    w.started_at = time.time() - 3
    assert w.should_quick_restart(1)
    assert not w.should_quick_restart(0) and not w.should_quick_restart(-15)
    w._quick_retries = 2
    assert not w.should_quick_restart(1)  # at most twice
    w._quick_retries, w.started_at = 0, time.time() - 60
    assert not w.should_quick_restart(1)  # died after 30s: a real crash, report it


def test_tool_count_unchanged():
    assert sum(1 for t in brain_mod.TOOLS if t.get("strict")) <= 20


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)


def test_restart_waits_for_worker_turns_up_to_the_cap():
    """A deploy restart cut off workers mid-turn (their output during the restart was lost): the self-restart now
    also waits for worker turns, up to deploy.wait_for_workers_minutes, then only for the brain's own turns."""
    calls = []
    orig_cmd, orig_idle, orig_get = bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS, bot_mod.config.get
    bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS = (lambda reason: calls.append(time.time())), 0.2
    cap = {"v": 0.05}                                  # minutes
    bot_mod.config.get = lambda k, d=None: cap["v"] if k == "deploy.wait_for_workers_minutes" else orig_get(k, d)
    b, _ = make_bot(HistChan(1, []))
    busy_worker = types.SimpleNamespace(id="wbusy", busy=True)
    orig_workers = dict(bot_mod.manager.workers)
    bot_mod.manager.workers["wbusy"] = busy_worker
    try:
        assert b.busy()["workers"] == ["wbusy"] and b.is_idle() and not b.is_idle(workers_too=True)

        async def go():
            t0 = time.time()
            b.request_restart("test", max_wait=20)
            await asyncio.wait_for(b._restart_task, 15)
            return time.time() - t0
        took = asyncio.run(go())
        assert calls and took >= cap["v"] * 60, took   # waited for the worker until the cap, then restarted
    finally:
        bot_mod.manager.workers.clear()
        bot_mod.manager.workers.update(orig_workers)
        bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS, bot_mod.config.get = orig_cmd, orig_idle, orig_get


def test_worker_wait_never_uses_the_whole_restart_window():
    """Live 00:33: a restart requested with max_wait 1800 s gave up ('never idle for 3s in 1800s') because the
    worker cap was also 1800 s and workers were busy the whole time."""
    calls = []
    orig_cmd, orig_idle, orig_get = bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS, bot_mod.config.get
    bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS = (lambda reason: calls.append(1)), 0.1
    bot_mod.config.get = lambda k, d=None: 60 if k == "deploy.wait_for_workers_minutes" else orig_get(k, d)
    b, _ = make_bot(HistChan(1, []))
    orig_workers = dict(bot_mod.manager.workers)
    bot_mod.manager.workers["wbusy"] = types.SimpleNamespace(id="wbusy", busy=True)   # busy forever
    try:
        async def go():
            b.request_restart("test", max_wait=3.0)          # cap would be 60 min; window is 3 s
            await asyncio.wait_for(b._restart_task, 5)
        asyncio.run(go())
        assert calls == [1]
    finally:
        bot_mod.manager.workers.clear()
        bot_mod.manager.workers.update(orig_workers)
        bot_mod.RESTART_CMD, bot_mod.RESTART_IDLE_SECONDS, bot_mod.config.get = orig_cmd, orig_idle, orig_get


def test_restart_never_waits_for_the_worker_running_the_deploy():
    """The deploying builder's turn can't end while it waits for the restart: matched by id or by working in the
    deployed checkout, it never holds the restart (it used to hold every self-deploy for the whole worker cap)."""
    from aetheris import bot as botmod
    from aetheris.workers import manager

    class W:
        def __init__(self, wid, cwd, busy=True):
            self.id, self.cwd, self.busy = wid, cwd, busy
    saved = dict(manager.workers)
    manager.workers.clear()
    manager.workers.update({"wdep": W("wdep", "/srv/build/aetheris-src"), "wtil": W("wtil", "~/aetheris-src/"),
                            "woth": W("woth", "/srv/build/other")})
    try:
        dw = botmod.AetherisBot.deploying_workers
        assert dw("/srv/build/aetheris-src") == {"wdep", "wtil"}
        assert dw("", ["woth"]) == {"woth"}
        assert dw("") == set()
        b = botmod.AetherisBot.__new__(botmod.AetherisBot)
        b.busy = lambda: {"messages": 0, "turns": {}, "compacting": [], "workers": ["wdep", "woth"]}
        assert not b.is_idle(workers_too=True, exclude={"wdep"})          # another worker's turn still holds it
        assert b.is_idle(workers_too=True, exclude={"wdep", "woth"})
        assert b.is_idle(workers_too=False)
    finally:
        manager.workers.clear()
        manager.workers.update(saved)
