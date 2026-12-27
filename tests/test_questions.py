"""Offline tests: worker questions are input for the MAIN conversation, which writes the one DM (never the worker's
text, never a second composer); simultaneous questions make one DM; buttons ride on that DM; DM replies answer
them; unanswered questions are handed to the main context again."""
import asyncio
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import bot as bot_mod, config, db, threads  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.workers import manager  # noqa: E402
from test_typing import make_bot, patched  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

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


MAIN_PROMPTS: list[str] = []


def setup_bot(w, threads_by_id, owner, projects=None, reply="Quick one from me: {q}"):
    """A bot whose main conversation is faked: it records every prompt it is given and replies in its own words
    (`reply`, {q} = the question ids it saw)."""
    b = make_bot()
    MAIN_PROMPTS.clear()

    async def get_thread(tid):
        return threads_by_id.get(tid)

    async def get_owner():
        return owner

    async def no_auto(*a):
        return None

    async def main_handle(key, text, where, **kw):
        assert key == "main"
        MAIN_PROMPTS.append(text)
        brain.failed[key] = False
        import re
        return reply.format(q=", ".join(sorted(set(re.findall(r"question (q\w+)", text)))))
    b.get_thread, b.owner = get_thread, get_owner
    b.chan = lambda name: projects if name == "projects" else None
    b.get_channel = lambda cid: None
    b.typing_poke = lambda ch: None
    return b, [(manager, "get", lambda wid: w if w and wid == w.id else None),
               (bot_mod.av, "route", lambda u, a=None: "dm"), (brain, "try_autoanswer", no_auto),
               (brain, "handle", main_handle), (bot_mod, "EVENT_BATCH_SECONDS", 0.01),
               (bot_mod, "DM_DEDUPE_SECONDS", 0)]


def drive(b, coro):
    """Run coro, then let the queued worker events reach the (fake) main conversation and the DM."""
    async def go():
        out = await coro
        t = b.__dict__.get("_events_task")
        if t:
            await t
        return out
    return asyncio.run(go())


def test_question_goes_to_main_context_not_dm():
    db.ex("DELETE FROM questions")
    q = "❓ **[demo] Pending question for Pat:** Which database should the service use? " + ("Context. " * 300)
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("q1", q, ["Postgres", "SQLite", "MySQL"])
    b, p = setup_bot(w, {900: th}, owner)
    with patched(*p):
        drive(b, b.post_question("q1"))
    assert len(MAIN_PROMPTS) == 1 and "Which database should the service use?" in MAIN_PROMPTS[0]
    assert "Pending question" not in MAIN_PROMPTS[0] and "[demo]" not in MAIN_PROMPTS[0]
    assert "Postgres" in MAIN_PROMPTS[0]
    dm = "\n".join(m.content for m in owner.sent)
    assert len(owner.sent) == 1 and dm.startswith("Quick one from me: q1")  # only the main context's words
    assert "Which database" not in dm and th.jump_url not in dm
    assert owner.sent[-1].view is not None
    assert th.sent == []  # the owner never opened the thread: worker text is not posted anywhere they read
    assert set((db.kv_get("question_msgs") or {}).values()) == {"q1"}


def test_missing_thread_is_recreated_never_dead_link():
    db.ex("DELETE FROM questions")
    w, owner, pc = worker(thread_id=901), Owner(), Projects()
    add_question("q2", "Deploy now?", ["yes", "no"])
    b, p = setup_bot(w, {}, owner, projects=pc)
    threads.open_thread(901)  # the owner had opened the (now deleted) thread
    with patched(*p):
        drive(b, b.post_question("q2"))
    dm = "\n".join(m.content for m in owner.sent)
    assert pc.created and w.thread_id == 5000 and threads.thread_for("demo") == 5000
    assert threads.thread_is_open(5000)
    assert "channels/" not in dm and "#unknown" not in dm and len(owner.sent) == 1


def test_two_questions_at_once_make_one_dm():
    """Regression (22:09:58-59): two workers asked about the same thing 1s apart and each was phrased and sent
    separately. Now both are one main-context turn and exactly one DM."""
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("qa", "Apple sent a code to the phone ending 51, what is it?")
    add_question("qb", "Need the Apple 2FA code that was just texted.")
    b, p = setup_bot(w, {900: th}, owner)

    async def both():
        await b.post_question("qa")
        await b.post_question("qb")
    with patched(*p):
        drive(b, both())
    assert len(MAIN_PROMPTS) == 1 and "qa" in MAIN_PROMPTS[0] and "qb" in MAIN_PROMPTS[0]
    assert len(owner.sent) == 1 and owner.sent[0].content.startswith("Quick one from me: qa, qb")


def test_main_context_failure_sends_nothing():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("qf", "Deploy now?")
    b, p = setup_bot(w, {900: th}, owner)

    async def broken(key, text, where, **kw):
        brain.failed[key] = True
        return "My API budget is spent."
    b.audit_post = lambda t: asyncio.sleep(0)
    with patched(*p, (brain, "handle", broken)):
        drive(b, b.post_question("qf"))
    assert owner.sent == []  # nobody else may speak for the main context
    assert status("qf")["status"] == "pending"


def test_dm_reply_answers_question_and_number_picks_option():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("q4", "Pick a color", ["red", "green", "blue"])
    b, p = setup_bot(w, {900: th}, owner)
    ch = Chan()
    with patched(*p):
        drive(b, b.post_question("q4"))
        msg = types.SimpleNamespace(reference=types.SimpleNamespace(message_id=owner.sent[-1].id), channel=ch)
        assert asyncio.run(b.answer_from_dm(msg, "2"))
    assert status("q4")["status"] == "answered" and status("q4")["answer"] == "green"
    # replying again: no system text in the DM, the main conversation reads it as a normal message
    with patched(*p):
        assert not asyncio.run(b.answer_from_dm(msg, "3"))
    assert ch.sent == [] and status("q4")["answer"] == "green"


def test_bare_number_answers_only_open_question_and_ignores_chat():
    db.ex("DELETE FROM questions")
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("q5", "Pick one", ["a", "b"])
    b, p = setup_bot(w, {900: th}, owner)
    ch = Chan()
    with patched(*p):
        drive(b, b.post_question("q5"))
        plain = types.SimpleNamespace(reference=None, channel=ch)
        assert not asyncio.run(b.answer_from_dm(plain, "how is the server doing?"))
        assert status("q5")["status"] == "pending"
        add_question("q6", "Another", ["x", "y"])
        drive(b, b.post_question("q6"))
        assert not asyncio.run(b.answer_from_dm(plain, "1"))  # ambiguous: the main conversation asks which one
        assert ch.sent == [] and status("q5")["status"] == "pending"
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
        drive(b, b.remind_questions())
    seen = "\n".join(MAIN_PROMPTS)
    assert "Old one" in seen and "Still there?" not in seen and "Capped" not in seen
    assert "still unanswered" in seen and len(owner.sent) == 1 and th.jump_url not in owner.sent[0].content
    assert status("q8")["pings"] == 2
    with patched(*p):
        drive(b, b.remind_questions())  # not again right away
    assert len(owner.sent) == 1


def test_a_waiting_on_owner_question_reaches_the_app_before_the_main_turn(monkeypatch):
    """Live 12-26: owner-only questions never reached the owner: the card appeared only if the question was still
    pending after the main conversation's turn, and that turn answered them itself. Triage's ASK now shows the card
    in the app (pushed to the phone) at once."""
    from aetheris import api, app_hub
    db.ex("DELETE FROM questions")
    for k in (api.CARDS, api.CARDS_SHOWN):
        db.kv_set(k, None)
    cards = []
    monkeypatch.setattr(app_hub, "enabled", lambda: True)
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: cards.append((thread, kind, data)))
    monkeypatch.setattr(app_hub, "threads_changed", lambda: None)
    w, owner, th = worker(), Owner(), Thread(900)
    add_question("qo", "Only you can create the Stripe account: should I use the sandbox until then?", ["Yes", "No"])
    api.hold_question_card("qo", {"qid": "qo", "worker_id": "w1", "project": "demo", "question": "Stripe?",
                                  "options": ["Yes", "No"], "urgency": "normal"})
    b, p = setup_bot(w, {900: th}, owner)
    seen_before_main = []
    orig = brain.handle

    async def main_answers_itself(key, text, where, **kw):
        seen_before_main.append([c[1] for c in cards])
        api.answer_question("qo", "Yes", by="aetheris")        # the main turn answering it does not hide it any more
        return "NOTHING"
    with patched(*p, (brain, "handle", main_answers_itself)):
        drive(b, b.post_question("qo"))
    assert seen_before_main and "question" in seen_before_main[0]
    q = [c for c in cards if c[1] == "question"]
    assert q and q[0][2]["qid"] == "qo" and {c[0] for c in q} >= {"main"}
    assert orig is brain.handle


def test_owner_item_bundle_goes_straight_to_the_owner_channel(monkeypatch):
    from aetheris import enforce, runstate
    db.kv_set(runstate.KV_OWNER, {})
    db.kv_set(enforce.BUNDLE_KV, [])
    runstate.bundle_owner("jobrythm", "create the Stripe account (Connect Express) for the payouts")
    a = types.SimpleNamespace(info=[], alerts=[])
    line = runstate.flush_owner_bundle(a)
    assert line and "Stripe account" in line and not a.alerts      # never handed to the main turn to answer
    assert any("Stripe account" in i["text"] for i in enforce.pending())
    assert runstate.flush_owner_bundle(a) is None                  # told once


def test_hygiene_lets_finished_results_and_owner_items_through():
    from aetheris import hygiene
    for t in ("CEI now works end to end on the dev server: all six sites return 200.",
              "eDEX-OS v2.1.2 is now the latest release on GitHub; it fixes the installer's boot problems.",
              "The budget governor going red was a bug and is fixed: 85% vs 99% pace is green now.",
              "Jobrythm: only you can create its Stripe account; the agent uses the sandbox meanwhile."):
        assert hygiene.carries(t), t
    assert hygiene.carries("Still checking the logs.") is None
