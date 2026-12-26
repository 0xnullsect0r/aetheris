"""Chaos scenarios against a local brain + app backend (tests/chaos/harness.py). Each test asserts what Alex would see:
an acknowledgement within 5 s, Stop works, nothing context-free leaks into chat, state recovers by itself.
Run: .venv/bin/python -m pytest -q tests/chaos/test_chaos_inprocess.py"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness as h  # noqa: E402
import pytest  # noqa: E402

from aetheris import app_hub, hold, inbox  # noqa: E402
from aetheris import brain as brain_mod  # noqa: E402

ACK_S = 5.0


@pytest.fixture
def model(monkeypatch):
    m = h.install(monkeypatch)
    yield m
    h.reset_state()


def ack_after(sse, t0):
    return [t - t0 for t, _ in sse.acks() if t >= t0]


def test_flood_of_worker_events_and_proactive_ticks_while_ari_writes(model):
    """200 worker events + 50 proactive ticks in flight; Alex sends 5 messages. Each gets an ack < 5 s, all are
    answered (batched), the background turns don't block or leak."""
    model.delay = 0.02

    async def go():
        async with h.Server() as srv, h.Sse(srv.port) as sse:
            bg = [asyncio.create_task(h.worker_event(i % 20)) for i in range(200)]
            bg += [asyncio.create_task(brain_mod.brain.handle("main", f"tick {i}", h.PROACTIVE)) for i in range(50)]
            await asyncio.sleep(0.05)
            t0s = []
            for i in range(5):
                st, t0 = await h.post(srv.port, f"alex message {i}")
                assert st == 202
                t0s.append(t0)
                await asyncio.sleep(0.02)
            assert await sse.wait(lambda: len(sse.acks()) >= 5, ACK_S)
            first_ack = min(t for t, _ in sse.acks()) - t0s[0]
            assert first_ack < ACK_S
            assert await sse.wait(lambda: "alex message 4" in sse.chat_text() and
                                  any("reply to" in str(e.get("data")) for _, e in sse.events), 20)
            await asyncio.wait_for(asyncio.gather(*bg), 30)
            assert h.LEAK not in sse.chat_text()
            return first_ack
    first = h.run(go())
    owner = [c for c in model.calls if not c["where"].startswith("background")]
    assert owner, "Alex's messages were never read"
    assert first < ACK_S


def test_stop_while_flooded_and_a_tool_call_hangs(model):
    """The owner turn is stuck in a tool call that never returns, worker events keep arriving. Stop kills it at
    once, nothing from the killed turn reaches the chat, and the next message is answered."""
    model.mode = "hang_tool"

    async def go():
        async with h.Server() as srv, h.Sse(srv.port) as sse:
            st, t0 = await h.post(srv.port, "do the long thing")
            assert await sse.wait(lambda: ack_after(sse, t0), ACK_S)
            await asyncio.sleep(0.2)
            bg = [asyncio.create_task(h.worker_event(i)) for i in range(20)]
            assert brain_mod.brain.tool_tasks.get("main")
            t1 = time.monotonic()
            r = await h.control(srv.port, "stop")
            stop_s = time.monotonic() - t1
            assert r["status"] == 200 and r["killed"] and r["tools"] >= 1
            assert stop_s < 2
            for t in bg:
                await asyncio.wait_for(t, 5)        # background turns skip while stopped
            model.mode = "reply"
            st, t2 = await h.post(srv.port, "are you there?")
            assert await sse.wait(lambda: ack_after(sse, t2), ACK_S)
            assert await sse.wait(lambda: "reply to: are you there?" in sse.chat_text(), 5)
            assert h.LEAK not in sse.chat_text()
            assert not hold.brain_stopped()
    h.run(go())


def test_slow_network_between_app_and_backend(model):
    """300 ms each way per chunk: the ack still arrives well inside 5 s and the reply arrives."""
    async def go():
        async with h.Server() as srv, h.Proxy(srv.port) as px:
            px.latency = 0.3
            async with h.Sse(px.port) as sse:
                st, t0 = await h.post(px.port, "hello over a slow link")
                assert st == 202
                assert await sse.wait(lambda: ack_after(sse, t0), ACK_S)
                assert await sse.wait(lambda: "reply to: hello over a slow link" in sse.chat_text(), 10)
    h.run(go())


def test_network_drop_mid_turn_reconnect_replays_the_reply(model):
    """The link drops while Aetheris is answering; the app reconnects with Last-Event-ID and gets the reply."""
    model.mode, model.delay = "slow", 0.6

    async def go():
        async with h.Server() as srv, h.Proxy(srv.port) as px:
            async with h.Sse(px.port) as sse:
                st, t0 = await h.post(px.port, "answer me through a flaky link")
                await sse.wait(lambda: ack_after(sse, t0), ACK_S)
                px.stalled = True
                await asyncio.sleep(0.1)
                px.cut()
                await asyncio.sleep(0.8)            # the reply is written while the app is offline
                px.stalled = False
                assert await sse.wait(lambda: sse.connects >= 2, 5)
                assert await sse.wait(lambda: "reply to: answer me through a flaky link" in sse.chat_text(), 5)
    h.run(go())


def test_ack_survives_a_network_blip(model):
    """The link drops right as Alex sends: the ack must still be visible after the app reconnects (it was a
    live-only event: lost on any reconnect, so Alex saw nothing for a whole long turn)."""
    model.mode = "block"

    async def go():
        async with h.Server() as srv, h.Proxy(srv.port) as px:
            async with h.Sse(px.port) as sse:
                px.stalled = True
                st, t0 = await h.post(srv.port, "sent while the stream was down")   # the POST got through
                await asyncio.sleep(0.2)
                px.cut()
                px.stalled = False
                assert await sse.wait(lambda: sse.connects >= 2, 5)
                assert await sse.wait(lambda: sse.acks(), ACK_S), "no acknowledgement after reconnect"
                await brain_mod.brain.kill_turn("main")
    h.run(go())


def test_twenty_fake_workers_flood_the_worker_api(model):
    """20 workers each post 25 notes through the worker API at once while Alex writes: the API stays responsive."""
    import aiohttp

    async def go():
        async with h.Server() as srv, h.Sse(srv.port) as sse:
            async def wk(i):
                async with aiohttp.ClientSession() as s:
                    for j in range(25):
                        async with s.get(f"http://127.0.0.1:{srv.port}/health",
                                         headers={"X-Aetheris-Token": "chaos-worker-token"}) as r:
                            assert r.status == 200
                    await h.worker_event(i, "posted 25 notes")
            ws = [asyncio.create_task(wk(i)) for i in range(20)]
            st, t0 = await h.post(srv.port, "status?")
            assert await sse.wait(lambda: ack_after(sse, t0), ACK_S)
            await asyncio.wait_for(asyncio.gather(*ws), 30)
            assert await sse.wait(lambda: "reply to: status?" in sse.chat_text(), 10)
    h.run(go())


def test_slow_reader_is_dropped_not_waited_on_and_memory_stays_bounded(model):
    """An SSE client that never reads + 10k events: the hub drops it (bounded queue) instead of buffering forever,
    and a healthy client keeps getting events."""
    async def go():
        async with h.Server() as srv:
            stuck = app_hub.hub.subscribe()           # a subscriber whose reader is frozen
            async with h.Sse(srv.port) as sse:
                for i in range(10_000):
                    app_hub.hub.emit("main", "notice", {"text": f"n{i}"}, persist=False)
                    if i % 500 == 0:
                        await asyncio.sleep(0)
                assert stuck.dropped and stuck.q.qsize() <= app_hub.SUB_QUEUE
                assert stuck not in app_hub.hub.subs
                st, t0 = await h.post(srv.port, "still there?")
                assert await sse.wait(lambda: "reply to: still there?" in sse.chat_text(), 10)
    h.run(go())


def test_expired_token_closes_open_streams(model):
    """The app token is rotated/expired: new requests get 401 and an already open stream is closed too (it kept
    streaming Alex's chat to whoever held the old token)."""
    async def go():
        async with h.Server() as srv:
            sse = h.Sse(srv.port, reconnect=False)
            async with sse:
                h.config.APP_TOKEN = "rotated-token"
                st, _ = await h.post(srv.port, "with the old token")
                assert st == 401
                app_hub.hub.emit("main", "notice", {"text": "secret after rotation"})
                await asyncio.sleep(0.3)
                assert "secret after rotation" not in sse.chat_text()
                assert await sse.wait(lambda: sse.task.done(), h.app_api_ping() + 2)
    h.run(go())


def _real_dispatch(monkeypatch):
    from types import SimpleNamespace as NS
    from aetheris import llm, sub_brain
    monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", REAL_DISPATCH)
    monkeypatch.setattr(sub_brain, "enabled", lambda: True)

    async def sub_turn(*a, **k):
        raise sub_brain.Unavailable("OAuth token has expired")
    monkeypatch.setattr(sub_brain, "turn", sub_turn)

    class Boom:
        def stream(self, **kw):
            raise RuntimeError("Error code: 401 - authentication_error: OAuth token has expired")

        async def create(self, **kw):
            raise RuntimeError("Error code: 401 - authentication_error: OAuth token has expired")
    monkeypatch.setattr(llm, "client", NS(beta=NS(messages=Boom()), messages=Boom()))


REAL_DISPATCH = brain_mod.Brain._dispatch_turn


def test_expired_login_says_what_to_do(model, monkeypatch):
    """Both the subscription and the API refuse the login: Alex gets the ack, then a reply that says the login
    expired and how to fix it (before: "Something went wrong on my side: RuntimeError: Error code: 401 ...")."""
    _real_dispatch(monkeypatch)

    async def go():
        async with h.Server() as srv, h.Sse(srv.port) as sse:
            st, t0 = await h.post(srv.port, "hi")
            assert await sse.wait(lambda: ack_after(sse, t0), ACK_S)
            assert await sse.wait(lambda: sse.kinds("turn_end", status="error"), 5)
            msgs = [e["data"]["text"] for _, e in sse.kinds("message", role="assistant")]
            assert msgs and "login" in msgs[-1] and "claude login" in msgs[-1]
            # it recovers by itself once the login works again
            monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", lambda self, *a: model.dispatch(self, *a))
            await h.post(srv.port, "and now?")
            assert await sse.wait(lambda: "reply to: and now?" in sse.chat_text(), 5)
    h.run(go())


def test_an_error_escaping_the_turn_is_never_a_silent_interrupted(model, monkeypatch):
    """A bug raises out of the turn: the app shows an error message, not just the ack and a turn that ends
    'interrupted' with nothing said."""
    async def boom(self, *a):
        raise KeyError("surprise")
    monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", boom)

    async def go():
        async with h.Server() as srv, h.Sse(srv.port) as sse:
            await h.post(srv.port, "hello")
            assert await sse.wait(lambda: sse.kinds("turn_end"), 5)
            assert sse.kinds("turn_end", status="error"), [e for _, e in sse.events]
            assert any("send it again" in e["data"]["text"] for _, e in sse.kinds("message", role="assistant"))
    h.run(go())


def test_stop_and_preemption_still_end_interrupted_without_text(model):
    """The error path above must not fire for Stop: a killed turn says nothing."""
    model.mode = "block"

    async def go():
        async with h.Server() as srv, h.Sse(srv.port) as sse:
            await h.post(srv.port, "long one")
            await asyncio.sleep(0.2)
            await h.control(srv.port, "stop")
            assert await sse.wait(lambda: sse.kinds("turn_end"), 5)
            assert sse.kinds("turn_end", status="interrupted") and not sse.kinds("turn_end", status="error")
            assert not sse.kinds("message", role="assistant")
    h.run(go())


def test_twenty_workers_killed_during_a_restart_are_suspended_not_ghosts(model):
    """20 workers (some mid-turn) die with the restart: on load none claims a live process, the mid-turn ones are
    queued for resumption, and the app's thread list shows no 'running' ghost."""
    from aetheris import app_api, db
    from aetheris.workers import manager
    now = time.time()
    for i in range(20):
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", f"wk{i:02d}", f"Proj{i}", "/tmp", "builder", f"s{i}", None,
              "running" if i % 2 else "idle", now, "t", 1)
    db.kv_set("interrupted_workers", {})
    manager.workers.clear()
    manager.load()
    st = {r["status"] for r in db.q("SELECT status FROM workers WHERE id LIKE 'wk%'")}
    assert st == {"suspended"}
    assert len(db.kv_get("interrupted_workers", {})) == 10
    assert not any(t.get("state") == "running" or (t.get("worker") or {}).get("status") == "running"
                   for t in app_api.thread_list())
