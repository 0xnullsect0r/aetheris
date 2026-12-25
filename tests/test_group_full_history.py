# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline: groups full history (groups.full_history). The owner's project thread is mirrored into the guests'
conversation with that agent (group:<gid>/<project>): owner messages, agent replies (reply_to = the actor of the
running room turn, else the owner), Aetheris relays, questions as notices; group-origin and already-mirrored events
are skipped; backfill_history copies earlier history once with the original times; on_turn_end doesn't say() the
reply a second time; say(reply_to=) is stored; _project_notice is a user message; mentions() reads a To: line."""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, db, groups, threads  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
import test_groups as tg  # noqa: E402  (helpers only; module import, its tests are not collected here)

P = "TestProject"
PT = app_hub.project_thread(P)
ROOM = groups.room("dad", P)


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    tg.fresh()
    config.C.setdefault("groups", {})["full_history"] = ["dad"]
    woken = []
    from aetheris import wake
    monkeypatch.setattr(wake, "note", lambda addr, gid, eid: woken.append((addr, gid, eid)))
    snap = tg.snapshot(addresses=[{"id": "andrew", "guest_id": "3", "kind": "person", "name": "Andrew"},
                                  {"id": "andrew-claude", "guest_id": "3", "kind": "ai", "name": "Andrew's Claude"}])
    groups.put("dad", groups.validate(snap))
    yield woken
    config.C["groups"]["full_history"] = []


def room_msgs(thread=ROOM):
    return [hub.row(r) for r in db.q("SELECT * FROM app_events WHERE thread=? ORDER BY id", thread)]


def running_turn(actor, project="testproject", wid=None, gid="dad"):
    return db.ex("INSERT INTO group_turns(group_id,project,worker_id,actor,text,status,created,updated) "
                 "VALUES(?,?,?,?,?,?,?,?)", gid, project, wid, json.dumps(actor), "hi", "running", time.time(),
                 time.time())


# ---------------------------------------------------------------- live mirror via app_hub.emit
def test_owner_message_mirrored_as_owner():
    ev = hub.emit(PT, "message", {"role": "user", "text": "please fix the login page", "source": "discord"})
    out = room_msgs()
    assert len(out) == 1
    d = out[0]["data"]
    assert out[0]["kind"] == "message" and d["mirror_of"] == ev["id"] and d["source"] == "group"
    assert d["role"] == "user" and d["actor"]["type"] == "owner" and d["sender_tag"] == groups.owner_name()
    assert d["text"] == "please fix the login page" and "reply_to" not in d


def test_agent_reply_reply_to_running_turn_actor_else_owner():
    tg.add_worker()
    hub.emit(PT, "message", {"role": "assistant", "text": "done, no turn", "source": "worker"})
    running_turn(tg.GUEST)
    hub.emit(PT, "message", {"role": "assistant", "text": "answer for the guest", "source": "worker"})
    a, b = [e["data"] for e in room_msgs()]
    assert a["actor"] == {"type": "agent", "id": "testproject", "name": groups.agent_title("testproject")}
    assert a["role"] == "assistant" and a["reply_to"]["type"] == "owner"
    assert b["reply_to"] == {"type": "guest", "id": "3", "name": "Guest A"}
    # a running turn of another project doesn't count
    db.ex("DELETE FROM group_turns")
    running_turn(tg.GUEST, project="other")
    hub.emit(PT, "message", {"role": "assistant", "text": "x", "source": "worker"})
    assert room_msgs()[-1]["data"]["reply_to"]["type"] == "owner"


def test_aetheris_relay_assistant_and_events_mirrored_as_aetheris():
    hub.emit(PT, "message", {"role": "assistant", "text": "relayed by Aetheris", "source": "aetheris"})
    hub.emit(PT, "message", {"role": "system", "text": "background: job done", "source": "events"})
    for e in room_msgs():
        assert e["data"]["actor"]["type"] == "aetheris" and e["data"]["sender_tag"] == config.NAME
        assert "reply_to" not in e["data"]


def test_aetheris_relay_sent_to_worker_is_not_the_owner():
    hub.emit(PT, "message", {"role": "user", "text": "Aetheris: also check the tests", "source": "aetheris"})
    d = room_msgs()[0]["data"]
    assert d["actor"]["type"] == "aetheris"


def test_question_becomes_notice_and_notice_keeps_level():
    tg.add_worker()
    hub.emit(PT, "question", {"qid": "q1", "question": "Which colour?", "options": []})
    hub.emit(PT, "notice", {"text": "Restored from the archive.", "level": "warn"})
    q, n = room_msgs()
    assert q["kind"] == "notice" and q["data"]["level"] == "info"
    assert q["data"]["text"] == f"{groups.agent_title('testproject')} is waiting for {groups.owner_name()}: Which colour?"
    assert n["kind"] == "notice" and n["data"]["level"] == "warn" and n["data"]["text"] == "Restored from the archive."
    assert all(e["data"]["mirror_of"] for e in (q, n))


def test_skips_group_source_mirror_of_other_kinds_and_other_groups():
    hub.emit(PT, "message", {"role": "user", "text": "guest words", "source": "group"})
    hub.emit(PT, "message", {"role": "assistant", "text": "copy", "mirror_of": 5})
    hub.emit(PT, "turn_end", {"status": "ok"})
    hub.emit(PT, "message", {"role": "assistant", "text": ""})
    hub.emit("main", "message", {"role": "user", "text": "main thread"})
    assert room_msgs() == []
    # a group not in full_history, and a full-history group without this agent: nothing there
    groups.put("other", groups.validate(tg.snapshot(name="Other")))
    groups.put("nope", groups.validate(tg.snapshot(name="Nope", agents=["else"], default_agent=None)))
    config.C["groups"]["full_history"] = ["dad", "nope"]
    hub.emit(PT, "message", {"role": "user", "text": "hello"})
    assert len(room_msgs()) == 1
    assert room_msgs(groups.room("other", P)) == [] and room_msgs(groups.room("nope", P)) == []
    # true = every group sharing the agent
    config.C["groups"]["full_history"] = True
    hub.emit(PT, "message", {"role": "user", "text": "hello all"})
    assert len(room_msgs()) == 2 and len(room_msgs(groups.room("other", P))) == 1
    # off: nothing
    config.C["groups"]["full_history"] = []
    hub.emit(PT, "message", {"role": "user", "text": "private"})
    assert len(room_msgs()) == 2


def test_mirror_redacts_secrets(monkeypatch):
    monkeypatch.setattr(groups, "secret_values", lambda: ["hunter2-very-secret"])
    hub.emit(PT, "message", {"role": "assistant", "text": "the pw is hunter2-very-secret", "source": "worker"})
    d = room_msgs()[0]["data"]
    assert "hunter2-very-secret" not in d["text"]


def test_agent_reply_mention_wakes_ai_owner_message_does_not(setup):
    woken = setup
    hub.emit(PT, "message", {"role": "assistant", "text": "@andrew-claude can you confirm?", "source": "worker"})
    e = room_msgs()[-1]
    assert e["data"]["addresses"] == ["andrew-claude"] and woken == [("andrew-claude", "dad", e["id"])]
    hub.emit(PT, "message", {"role": "user", "text": "@andrew-claude fyi", "source": "discord"})
    assert room_msgs()[-1]["data"]["addresses"] == ["andrew-claude"] and len(woken) == 1


# ---------------------------------------------------------------- backfill
def test_backfill_copies_once_with_original_ts():
    config.C["groups"]["full_history"] = []
    e1 = hub.emit(PT, "message", {"role": "user", "text": "old owner msg", "source": "discord"})
    e2 = hub.emit(PT, "message", {"role": "assistant", "text": "old reply", "source": "worker"})
    hub.emit(PT, "message", {"role": "user", "text": "guest via group", "source": "group"})
    e3 = hub.emit(PT, "question", {"qid": "q", "question": "Old question?"})
    hub.emit(PT, "turn_end", {"status": "ok"})
    db.ex("UPDATE app_events SET ts=ts-1000 WHERE thread=?", PT)
    assert room_msgs() == []
    config.C["groups"]["full_history"] = ["dad"]
    res = groups.backfill_history()
    assert res == {ROOM: 3}
    out = room_msgs()
    src = {r["id"]: r["ts"] for r in db.q("SELECT id, ts FROM app_events WHERE thread=?", PT)}
    assert [e["data"]["mirror_of"] for e in out] == [e1["id"], e2["id"], e3["id"]]
    assert all(e["ts"] == src[e["data"]["mirror_of"]] for e in out)
    assert out[2]["kind"] == "notice"
    assert groups.backfill_history() == {ROOM: 0}
    # a live mirrored event isn't copied again by a later backfill
    hub.emit(PT, "message", {"role": "user", "text": "new"})
    assert groups.backfill_history() == {ROOM: 0} and len(room_msgs()) == 4
    # gid filter
    assert groups.backfill_history("other") == {}


def test_backfill_reply_to_not_from_current_running_turn():
    config.C["groups"]["full_history"] = []
    hub.emit(PT, "message", {"role": "assistant", "text": "old reply to owner", "source": "worker"})
    config.C["groups"]["full_history"] = ["dad"]
    running_turn(tg.GUEST)
    groups.backfill_history()
    assert room_msgs()[0]["data"]["reply_to"]["type"] == "owner"


# ---------------------------------------------------------------- on_turn_end, say, _project_notice
def _say_msgs():
    return [e for e in room_msgs() if e["kind"] == "message" and not e["data"].get("mirror_of")]


def test_on_turn_end_does_not_say_twice_for_full_history(monkeypatch):
    monkeypatch.setattr(groups, "REPLAY", False)
    w = tg.add_worker()
    rid = running_turn(tg.GUEST, wid=w.id)
    groups.on_turn_end(w, "the final answer")
    assert db.one("SELECT status FROM group_turns WHERE id=?", rid)["status"] == "done"
    assert _say_msgs() == []
    # without full history, the reply is said once, with reply_to = the turn's actor
    config.C["groups"]["full_history"] = []
    rid = running_turn(tg.GUEST, wid=w.id)
    groups.on_turn_end(w, "second answer")
    m = _say_msgs()
    assert len(m) == 1 and m[0]["data"]["text"] == "second answer"
    assert m[0]["data"]["reply_to"] == {"type": "guest", "id": "3", "name": "Guest A"}


def test_end_replayed_does_not_say_for_full_history(monkeypatch):
    w = tg.add_worker()
    rid = running_turn(tg.GUEST, wid=w.id)
    monkeypatch.setattr(groups, "REPLAY", True)
    groups._LIVE[w.id] = rid
    groups.on_turn_end(w, "replayed answer")
    assert db.one("SELECT status FROM group_turns WHERE id=?", rid)["status"] == "done"
    assert _say_msgs() == []


def test_say_stores_reply_to_and_addresses(setup):
    g = groups.get("dad")
    agent = {"type": "agent", "id": "testproject", "name": "TestProject"}
    ev = groups.say(g, agent, "To: andrew, andrew-claude\nhere it is", project=P, reply_to=tg.GUEST)
    d = room_msgs()[-1]["data"]
    assert room_msgs()[-1]["id"] == ev["id"]
    assert d["reply_to"] == {"type": "guest", "id": "3", "name": "Guest A"}
    assert d["addresses"] == ["andrew", "andrew-claude"] and setup == [("andrew-claude", "dad", ev["id"])]
    groups.say(g, agent, "no reply_to", project=P)
    assert "reply_to" not in room_msgs()[-1]["data"]
    groups.say(g, agent, "owner", project=P, reply_to={"type": "owner"})
    assert room_msgs()[-1]["data"]["reply_to"] == {"type": "owner", "id": "", "name": groups.owner_name()}


def test_project_notice_is_user_message_not_mirrored_back():
    g = groups.get("dad")
    groups._project_notice(g, tg.TOKEN, P, "a long message " * 30)
    evs = [hub.row(r) for r in db.q("SELECT * FROM app_events WHERE thread=?", PT)]
    assert len(evs) == 1 and evs[0]["kind"] == "message"
    d = evs[0]["data"]
    assert d["role"] == "user" and d["source"] == "group" and d["text"] == "a long message " * 30
    assert d["actor"] == {"type": "guest_agent", "id": "7", "name": "Guest A's Claude"}
    assert d["sender_tag"] == "Guest A's Claude" and d["group_id"] == "dad" and d["group"] == "Dad"
    assert room_msgs() == []   # the guest's own message is already in their conversation


# ---------------------------------------------------------------- mentions
def test_mentions_to_line_and_at():
    g = groups.get("dad")
    assert groups.mentions(g, "To: andrew, andrew-claude\nbody") == {"andrew", "andrew-claude"}
    assert groups.mentions(g, "**To:** @andrew-claude\nbody") == {"andrew-claude"}
    assert groups.mentions(g, "to: Andrew and andrew-claude") == {"andrew", "andrew-claude"}
    assert groups.mentions(g, "  To: andrew\n") == {"andrew"}
    assert groups.mentions(g, "hi @andrew-claude, see this") == {"andrew-claude"}
    assert groups.mentions(g, "hi @andrew") == {"andrew"}
    assert groups.mentions(g, "mail andrew@x.com or @andrewx") == set()
    assert groups.mentions(g, "body\nTo: andrew") == set()          # only the first line is a To: line
    assert groups.mentions(g, "Today: andrew-claude is away") == set()
    assert groups.mentions(g, "") == set()


# ---------------------------------------------------------------- real senders and addressees
def test_another_groups_guest_message_is_copied_as_that_guest_and_this_groups_is_skipped(setup):
    groups.put("lgi", groups.validate(tg.snapshot(name="LGI")))
    g_lgi = groups.get("lgi")
    groups._project_notice(groups.get("dad"), tg.GUEST, P, "from this group")      # already in dad's conversation
    groups._project_notice(g_lgi, {**tg.TOKEN, "sign": "Report helper"}, P, "from the LGI group")
    out = room_msgs()
    assert [e["data"]["text"] for e in out] == ["from the LGI group"]
    d = out[0]["data"]
    assert d["actor"] == {"type": "guest_agent", "id": "7", "name": "Report helper (via Guest A's Claude)"}
    assert d["sender_tag"] == "Report helper (via Guest A's Claude)" and d["role"] == "user"
    assert setup == []   # a guest's mirrored words never wake anyone


def test_agent_reply_is_to_whoever_wrote_last_live_and_in_backfill():
    groups.put("lgi", groups.validate(tg.snapshot(name="LGI")))
    groups._project_notice(groups.get("lgi"), tg.TOKEN, P, "question from a guest's AI")
    hub.emit(PT, "message", {"role": "assistant", "text": "live answer", "source": "worker"})
    assert room_msgs()[-1]["data"]["reply_to"] == {"type": "guest_agent", "id": "7", "name": "Guest A's Claude"}
    hub.emit(PT, "message", {"role": "user", "text": "owner asks", "source": "discord"})
    hub.emit(PT, "message", {"role": "assistant", "text": "answer to owner", "source": "worker"})
    assert room_msgs()[-1]["data"]["reply_to"]["type"] == "owner"
    # backfill: the same rule, from the rows before each reply
    db.ex("DELETE FROM app_events WHERE thread=?", ROOM)
    assert groups.backfill_history() == {ROOM: 4}
    by_text = {e["data"]["text"]: e["data"] for e in room_msgs()}
    assert by_text["live answer"]["reply_to"]["name"] == "Guest A's Claude"
    assert by_text["answer to owner"]["reply_to"]["type"] == "owner"


def test_addresses_come_with_display_names():
    hub.emit(PT, "message", {"role": "assistant", "text": "To: andrew, andrew-claude\nready?", "source": "worker"})
    d = room_msgs()[-1]["data"]
    assert d["addresses"] == ["andrew", "andrew-claude"] and d["to_names"] == ["Andrew", "Andrew's Claude"]
    # older rows without to_names get them in the events API
    db.ex("INSERT INTO app_events(ts,thread,kind,data) VALUES(?,?,?,?)", time.time(), ROOM, "message",
          json.dumps({"role": "user", "text": "x", "addresses": ["andrew-claude"], "actor": {"type": "owner"}}))
    db.ex("INSERT INTO app_events(ts,thread,kind,data) VALUES(?,?,?,?)", time.time(), ROOM, "message",
          json.dumps({"role": "user", "text": "y", "to": "testproject", "actor": {"type": "guest"}}))
    evs, _ = groups.page("dad", project=P)
    assert evs[-2]["data"]["to_names"] == ["Andrew's Claude"]
    assert evs[-1]["data"]["to_names"] == [groups.agent_title("testproject")]
