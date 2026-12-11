"""Offline tests: worker questions reach the owner's DM rewritten in the assistant's voice (never raw: no tag,
header, thread link or options template; the rewrite falls back to the sanitized text), with buttons on the last
part; DM replies answer them; unanswered questions are re-delivered with the same wording."""
import asyncio
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import bot as bot_mod, config, db, relay, threads  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.workers import manager  # noqa: E402
from test_typing import make_bot, patched  # noqa: E402

_ids = iter(range(10_000, 99_999))


class SentMsg:
    def __init__(self, text, view):
        self.id, self.content, self.view = next(_ids), text, view


class Owner:
    def __init__(self):
        self.dm_channel = None
        self.sent: list[SentMsg] = []

    async def send(self, text, view=None, **kw):
        m = SentMsg(text, view)
        self.sent.append(m)
        return m


class Thread:
    def __init__(self, tid):
        self.id, self.jump_url, self.sent = tid, f"https://discord.com/channels/1/{tid}", []

    async def send(self, text, view=None, **kw):
        self.sent.append(text)
        return SentMsg(text, view)


class Projects:
    def __init__(self):
        self.created = []

    async def create_thread(self, name, **kw):
        t = Thread(5000 + len(self.created))
        self.created.append(name)
        return t


class Chan:
    def __init__(self):
        self.id, self.sent = 4321, []

    async def send(self, text, **kw):
        self.sent.append(text)


def worker(wid="w1", project="demo", thread_id=900):
    return types.SimpleNamespace(id=wid, project=project, thread_id=thread_id, line=lambda: f"{wid} {project}")


def add_question(qid, question, options=(), urgency="normal", wid="w1", pings=0, last_ping=None, created=None):
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,pings,last_ping) "
          "VALUES(?,?,?,?,?,?,?,?,?)", qid, wid, question, json.dumps(list(options)), urgency, "pending",
          created or time.time(), pings, last_ping)


def status(qid):
    return db.one("SELECT status, answer, pings FROM questions WHERE id=?", qid)


def setup_bot(w, threads_by_id, owner, projects=None):
    b = make_bot()

    async def get_thread(tid):
        return threads_by_id.get(tid)

    async def get_owner():
        return owner

    async def no_auto(*a):
        return None

    async def no_llm(*a, **k):
        raise RuntimeError("offline")  # the rewrite falls back to the sanitized worker text
    b.get_thread, b.owner = get_thread, get_owner
    b.chan = lambda name: projects if name == "projects" else None
    b.typing_poke = lambda ch: None
    return b, [(manager, "get", lambda wid: w if w and wid == w.id else None),
               (bot_mod.av, "route", lambda u: "dm"), (brain, "try_autoanswer", no_auto),
               (relay.llm, "quick", no_llm)]


def test_full_long_question_with_options_no_template_no_link():
    db.ex("DELETE FROM questions")
    q = "Which database should the service use? " + ("Context line about tradeoffs. " * 150)
    assert len(q) > 2000
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("q1", q, ["Postgres", "SQLite", "MySQL"])
    b, p = setup_bot(w, {900: th}, owner)
    with patched(*p):
        asyncio.run(b.post_question("q1"))
    dm = "\n".join(m.content for m in owner.sent)
    assert len(owner.sent) >= 2 and all(len(m.content) <= 2000 for m in owner.sent)
    assert q.strip() in "".join(m.content for m in owner.sent)  # fallback: the full question, not cut
    assert "**1.**" not in dm and "Options" not in dm and "asks:**" not in dm  # no template
    assert th.jump_url not in dm and "http" not in dm  # no thread link in the DM
    assert th.sent and "Postgres" in "\n".join(th.sent)  # the thread keeps the full question + options
    assert owner.sent[-1].view is not None and all(m.view is None for m in owner.sent[:-1])
    assert set((db.kv_get("question_msgs") or {}).values()) == {"q1"}


def test_missing_thread_is_recreated_never_dead_link():
    db.ex("DELETE FROM questions")
    w, owner, pc = worker(thread_id=901), Owner(), Projects()
    add_question("q2", "Deploy now?", ["yes", "no"])
    b, p = setup_bot(w, {}, owner, projects=pc)
    with patched(*p):
        asyncio.run(b.post_question("q2"))
    dm = "\n".join(m.content for m in owner.sent)
    assert pc.created and w.thread_id == 5000 and threads.thread_for("demo") == 5000
    assert "Deploy now?" in dm and "channels/" not in dm and "#unknown" not in dm


def test_missing_thread_without_projects_channel_skips_link():
    db.ex("DELETE FROM questions")
    w, owner = worker(thread_id=902), Owner()
    add_question("q3", "Deploy now?")
    b, p = setup_bot(w, {}, owner, projects=None)
    with patched(*p):
        asyncio.run(b.post_question("q3"))
    dm = "\n".join(m.content for m in owner.sent)
    assert "Deploy now?" in dm and "http" not in dm and "Thread:" not in dm


def test_dm_reply_answers_question_and_number_picks_option():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("q4", "Pick a color", ["red", "green", "blue"])
    b, p = setup_bot(w, {900: th}, owner)
    ch = Chan()
    with patched(*p):
        asyncio.run(b.post_question("q4"))
        msg = types.SimpleNamespace(reference=types.SimpleNamespace(message_id=owner.sent[-1].id), channel=ch)
        assert asyncio.run(b.answer_from_dm(msg, "2"))
    assert status("q4")["status"] == "answered" and status("q4")["answer"] == "green"
    # replying again: told it was already answered, not sent to the brain
    with patched(*p):
        assert asyncio.run(b.answer_from_dm(msg, "3"))
    assert "already answered" in ch.sent[-1] and status("q4")["answer"] == "green"


def test_bare_number_answers_only_open_question_and_ignores_chat():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("q5", "Pick one", ["a", "b"])
    b, p = setup_bot(w, {900: th}, owner)
    ch = Chan()
    with patched(*p):
        asyncio.run(b.post_question("q5"))
        plain = types.SimpleNamespace(reference=None, channel=ch)
        assert not asyncio.run(b.answer_from_dm(plain, "how is the server doing?"))
        assert status("q5")["status"] == "pending"
        add_question("q6", "Another", ["x", "y"])
        asyncio.run(b.post_question("q6"))
        assert asyncio.run(b.answer_from_dm(plain, "1"))  # ambiguous: asks which one
        assert "Several questions" in ch.sent[-1] and status("q5")["status"] == "pending"
        db.ex("UPDATE questions SET status='answered' WHERE id='q6'")
        assert asyncio.run(b.answer_from_dm(plain, "2"))
    assert status("q5")["answer"] == "b"


def test_free_text_dm_reply_is_answer_verbatim():
    assert bot_mod.resolve_choice("use postgres please", ["a"]) == "use postgres please"
    assert bot_mod.resolve_choice("#1", ["a", "b"]) == "a"
    assert bot_mod.resolve_choice("9", ["a", "b"]) == "9"


def test_redeliver_after_30_minutes_then_stop_at_cap():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    now = time.time()
    add_question("q7", "Still there? " + "x" * 400, ["yes"], pings=1, last_ping=now - 29 * 60)
    add_question("q8", "Old one", ["ok"], pings=1, last_ping=now - 31 * 60)
    add_question("q9", "Capped", pings=1 + config.get("behaviour.question_redeliver_max"), last_ping=now - 7200)
    b, p = setup_bot(w, {900: th}, owner)
    with patched(*p):
        asyncio.run(b.remind_questions())
    dm = "\n".join(m.content for m in owner.sent)
    assert "Old one" in dm and "Still there?" not in dm and "Capped" not in dm
    assert "Still need your call" in dm and th.jump_url not in dm
    assert status("q8")["pings"] == 2
    with patched(*p):
        asyncio.run(b.remind_questions())  # not again right away
    assert len(owner.sent) == 1
