# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline: scripts/migrate_rooms_to_threads.py. A dry run changes nothing; --apply makes the group's member a
guest (grants = the union of their groups' agents, token ids kept, permissions folded), copies the guests'
conversations and the room's agent-tied messages into the agents' threads with their original times (mirror copies
and texts the thread already has are skipped), archives room chatter tied to no agent, maps old ids, deletes the
groups and their room threads; a second run does nothing; the guest's AI token then reads its threads."""
import base64
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import asyncio  # noqa: E402

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, config, db, groups  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import migrate_rooms_to_threads as mig  # noqa: E402

APP = "app-secret-token-1234"
TOKEN = {"type": "guest_agent", "id": "7", "name": "Sam's Claude", "guest_id": "3"}


def ev(thread, kind, data, ts):
    return db.ex("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)", ts, thread, kind, None,
                 json.dumps(data))


def setup_groups():
    config.APP_TOKEN = APP
    for t in ("app_events", "guests", "groups", "group_turns", "questions"):
        db.ex(f"DELETE FROM {t}")
    db.kv_set(groups.ID_MAP_KEY, {})
    groups._invalidate()
    addr = [{"id": "sam", "guest_id": "3", "kind": "person", "name": "Sam"},
            {"id": "sam-claude", "guest_id": "3", "kind": "ai", "name": "Sam's Claude"}]
    base = {"members": [{"id": "3", "name": "Sam"}], "tokens": [{"id": "7", "name": "Sam's Claude", "guest_id": "3"}],
            "addresses": addr, "default_agent": None}
    g1 = {**base, "name": "Sam", "agents": ["alpha-site", "beta-tool"], "rules": "Be brief.",
          "permissions": {"default": {"edit": "allow"}, "guests": {}, "tokens": {"7": {"push": "deny"}}}}
    g2 = {**base, "name": "Work", "agents": ["gamma-docker"], "rules": "",
          "permissions": {"default": {"edit": "ask"}, "guests": {"3": {"deploy": "allow"}}, "tokens": {}}}
    now = time.time()
    for gid, s in (("sam", g1), ("work", g2)):
        db.ex("INSERT INTO groups(id,name,snapshot,created,updated) VALUES(?,?,?,?,?)", gid, s["name"], json.dumps(s),
              now, now)
    db.ex("INSERT INTO groups(id,name,snapshot,created,updated,archived) VALUES('old','Old',?,?,?,?)",
          json.dumps({**base, "name": "Old", "agents": ["zeta"], "permissions": {}}), now, now, now)
    t0 = now - 5000
    sam = {"type": "guest", "id": "3", "name": "Sam"}
    # the project thread already has the guest's message (its copy) and the agent's reply
    p1 = ev("project:alpha-site", "message", {"role": "user", "text": "Fix the header?", "source": "group",
                                              "actor": sam, "sender_tag": "Sam"}, t0 + 1)
    p2 = ev("project:alpha-site", "message", {"role": "assistant", "text": "Done, header fixed."}, t0 + 5)
    # the guests' conversation with alpha-site: the message (dup by text), a mirror (dup), a notice (new)
    ev("group:sam/alpha-site", "message", {"role": "user", "text": "Fix the header?", "source": "group", "actor": sam,
                                           "sender_tag": "Sam", "to": "alpha-site"}, t0)
    ev("group:sam/alpha-site", "message", {"role": "assistant", "text": "Done, header fixed.", "mirror_of": p2,
                                           "source": "group"}, t0 + 5)
    n = ev("group:sam/alpha-site", "notice", {"text": "alpha-site is in the middle of something", "level": "info",
                                              "source": "group"}, t0 + 2)
    # the room: chatter (archived), a post naming an agent, a reply to it, an Aetheris talk (archived)
    ev("group:sam", "message", {"role": "user", "text": "Hi room!", "source": "group", "actor": sam, "to": "room"},
       t0 + 10)
    named = ev("group:sam", "message", {"role": "user", "text": "To: sam, sam-claude\nBeta tool question: ok?",
                                        "source": "group", "actor": {**TOKEN}, "to": "room",
                                        "addresses": ["sam", "sam-claude"]}, t0 + 20)
    reply = ev("group:sam", "message", {"role": "user", "text": "yes, fine", "source": "group", "actor": sam,
                                        "to": "room"}, t0 + 30)
    ev("group:sam", "message", {"role": "user", "text": "who reads this?", "source": "group", "actor": sam,
                                "to": "aetheris"}, t0 + 4000)
    ev("group:sam", "message", {"role": "assistant", "text": "Everyone in the room.", "source": "group",
                                "actor": {"type": "aetheris"}}, t0 + 4001)
    ev("group:work/gamma-docker", "message", {"role": "user", "text": "deploy please", "source": "group",
                                              "actor": sam}, t0 + 50)
    ev("group-archived:old:1", "message", {"text": "old"}, t0)
    return {"p1": p1, "n": n, "named": named, "reply": reply}


def test_dry_run_apply_and_idempotence(tmp_path):
    ids = setup_groups()
    path = config.DB_PATH
    before = db.one("SELECT COUNT(*) n FROM app_events")["n"]
    rep = mig.run(path, False, ["sam"], tmp_path, False)
    assert db.one("SELECT COUNT(*) n FROM app_events")["n"] == before and db.one("SELECT COUNT(*) n FROM groups")["n"] == 3
    assert rep["groups"] == ["sam", "work"] and rep["archived_groups"] == ["old"]
    g = rep["guests"]["3"]
    assert g["agents"] == ["alpha-site", "beta-tool", "gamma-docker"] and g["full_history"] == ["alpha-site", "beta-tool"]
    assert g["tokens"] == ["7 (Sam's Claude)"] and rep["tokens_kept"] == ["7"]
    assert g["permissions"] == {"default": {}, "agents": {
        "alpha-site": {"edit": "allow"}, "beta-tool": {"edit": "allow"},
        "gamma-docker": {"edit": "ask", "deploy": "allow"}}, "tokens": {"7": {"push": "deny"}}}
    assert rep["messages_moved"] == {"project:alpha-site": 1, "project:beta-tool": 2, "project:gamma-docker": 1}
    assert rep["skipped_duplicates"] == {"project:alpha-site": 2}
    assert [x["preview"] for x in rep["archived_leftovers"]["3"]] == ["Hi room!", "who reads this?",
                                                                       "Everyone in the room."]
    assert mig.run(path, False, ["sam"], tmp_path, False) == rep          # a dry run is repeatable

    rep2 = mig.run(path, True, ["sam"], tmp_path, False)
    assert rep2["messages_moved"] == rep["messages_moved"]
    assert not db.q("SELECT 1 FROM groups") and not db.q("SELECT 1 FROM app_events WHERE thread LIKE 'group:%'")
    assert db.q("SELECT 1 FROM app_events WHERE thread LIKE 'group-archived:%'")   # kept without --purge-archived
    assert list(tmp_path.glob("guest-3-room-leftovers-*.json"))
    beta = [json.loads(r["data"]) for r in db.q("SELECT data FROM app_events WHERE thread='project:beta-tool' "
                                                "ORDER BY id")]
    assert [d["text"] for d in beta] == ["To: sam, sam-claude\nBeta tool question: ok?", "yes, fine"]
    assert beta[0]["migrated_from"] == {"thread": "group:sam", "id": ids["named"]} and beta[0]["guest_id"] == "3"
    ts = db.one("SELECT ts FROM app_events WHERE thread='project:beta-tool' ORDER BY id LIMIT 1")["ts"]
    assert abs(ts - (time.time() - 5000 + 20)) < 5                        # the original time
    groups._invalidate()
    snap = groups.get("3")
    assert snap["name"] == "Sam" and snap["agent_rules"] == {"alpha-site": "Be brief.", "beta-tool": "Be brief."}
    idmap = db.kv_get(groups.ID_MAP_KEY)
    assert str(ids["named"]) in idmap and idmap[str(ids["n"])]
    # a second apply finds nothing to do
    rep3 = mig.run(path, True, ["sam"], tmp_path, False)
    assert rep3["groups"] == [] and rep3["messages_moved"] == {} and rep3["guests"] == {}
    assert db.one("SELECT COUNT(*) n FROM app_events WHERE thread='project:beta-tool'")["n"] == 2

    # the guest's AI token (same id) reads its granted threads and the old room id still resolves
    async def go():
        h = {"Authorization": f"Bearer {APP}",
             "X-Aetheris-Actor": base64.urlsafe_b64encode(json.dumps(TOKEN).encode()).decode().rstrip("=")}
        async with TestClient(TestServer(api.make_app(None))) as c:
            r = await c.get("/app/v1/guest/threads", headers=h)
            assert [t["agent"] for t in (await r.json())["threads"]] == ["alpha-site", "beta-tool", "gamma-docker"]
            r = await c.get("/app/v1/guest/threads/beta-tool/events", headers=h)
            assert [e["data"]["text"] for e in (await r.json())["events"]][-1] == "yes, fine"
            r = await c.get(f"/app/v1/guest/messages/{ids['named']}", headers=h)
            assert r.status == 200 and (await r.json())["agent"] == "beta-tool"
            assert (await c.get("/app/v1/guest/threads/zeta/events", headers=h)).status == 404
    asyncio.run(go())
