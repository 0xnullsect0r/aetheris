"""Internal turns never show in the app's visible thread (2026-12-26: the owner's main chat was buried under
"(system: worker events ...)" inputs, proactive ticks, background-job reports, other-lane notes and "Worked for N s"
rows of background turns). New ones are never emitted visibly; old ones are tagged internal at startup."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, app_hub, app_stream, config, db  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402

APP = "app-secret-token"
H = {"Authorization": f"Bearer {APP}"}
WORKER_EVENTS = ("(system: worker events, not a message from Alex. They are NOT watching this turn.)\n"
                 "You just checked on the workers and found the following.")


class Bot:
    def busy(self):
        return {"messages": 0, "turns": {}, "compacting": []}

    def __getattr__(self, name):
        async def noop(*a, **k):
            return None
        return noop


def fresh():
    config.APP_TOKEN, config.API_TOKEN = APP, "worker-token"
    db.ex("DELETE FROM app_events")


def visible(thread="main"):
    async def go():
        async with TestClient(TestServer(api.make_app(Bot()))) as c:
            r = await c.get(f"/app/v1/threads/{thread}/events", headers=H)
            assert r.status == 200
            return (await r.json())["events"]
    return asyncio.run(go())


def texts(evs):
    return [str(e["data"].get("text") or "") for e in evs]


def test_injected_system_turn_is_not_in_the_visible_thread():
    fresh()
    app_stream.brain_input("main", WORKER_EVENTS, "background (worker events)")
    app_stream.brain_input("main", "(system: proactive loop tick, 14:00)", "background (proactive)")
    em = app_stream.BrainTurn("main", "main", True)            # a background turn: no rows at all
    em.message("draft")
    em.end("done", "draft")
    app_hub.emit("main", "message", {"role": "user", "text": "(system: worker events ...)", "source": "events"})
    app_hub.emit("main", "notice", {"text": "<other-lane>\n[10:00 chat] hi</other-lane>", "source": "activity"})
    app_hub.emit("main", "notice", {"text": "While you were away:\n• background job finished: Background job j72a3 "
                                            "done after 7s", "source": "activity", "kind": "welcome_back"})
    # what must stay: the owner, the reply, a real worker question, an ordinary activity notice
    app_hub.emit("main", "message", {"role": "user", "text": "how is the deploy?", "source": "app"})
    owner = app_stream.BrainTurn("main", "main", False)
    owner.end("done", "The deploy is live; health checks pass.")
    app_hub.emit("main", "question", {"qid": "q1", "question": "Ship v2 now?", "options": []})
    app_hub.emit("main", "notice", {"text": "Archived **usb-stick**.", "source": "activity", "kind": "archived"})
    evs = visible()
    t = texts(evs)
    assert not any(x.lstrip().startswith(("(system:", "<other-lane>")) or "background job finished" in x for x in t), t
    assert "draft" not in t
    assert "how is the deploy?" in t and "The deploy is live; health checks pass." in t
    assert any(e["kind"] == "question" for e in evs) and "Archived **usb-stick**." in t
    assert sum(e["kind"] == "turn_end" for e in evs) == 1       # only the owner's turn has a "Worked for" row


def test_old_history_is_hidden_at_startup():
    fresh()
    t0 = time.time()
    rows = [
        ("message", None, '{"role":"system","text":"(system: worker events, not a message from Alex.)","source":"events"}'),
        ("notice", None, '{"text":"(system: proactive loop tick)","source":"activity","kind":"background_turn"}'),
        ("turn_start", "tb", '{"actor":"aetheris"}'),
        ("tool_call", "tb", '{"name":"workers"}'),
        ("turn_end", "tb", '{"seconds":12}'),
        ("message", None, '{"role":"user","text":"hello?","source":"app"}'),
        ("turn_start", "to", '{"actor":"aetheris"}'),
        ("message", "to", '{"role":"assistant","text":"Here.","source":"aetheris"}'),
        ("turn_end", "to", '{"seconds":3}'),
    ]
    for i, (k, turn, data) in enumerate(rows):
        db.ex("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)", t0 + i * 0.5 if i < 5 else t0 + 60 + i,
              "main", k, turn, data)
    db.kv_set(app_hub.HIDE_KV, 0)
    assert app_hub.hide_internal_history() > 0
    evs = visible()
    kinds = [(e["kind"], e.get("turn")) for e in evs]
    assert kinds == [("message", None), ("turn_start", "to"), ("message", "to"), ("turn_end", "to")], kinds
    assert app_hub.hide_internal_history() == 0 and app_hub.hide_internal_history(force=True) == 0   # once; idempotent
    assert hub.since(0) == [e for e in hub.since(0) if not e["kind"].startswith("internal:")]
