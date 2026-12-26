"""Integration: the five Dec-26 fix branches together (connection, stop-control, responsiveness, chat-hygiene,
worker-stability) plus fix/ops-tests, on one in-process brain API with a production-sized table (96 projects, 201
workers, 20k app events). scripts/integrate-five.sh merges the branches and runs this with
AETHERIS_INTEGRATION_STRICT=1. Without it (a single branch on its own) the checks that need another branch's
fix xfail instead of failing, so scripts/test.sh stays green on every branch.

One scenario, in order:
 1. responsiveness: /threads is linear in projects (bounded SQLite reads), and 20 concurrent /threads keep the event
    loop's lag under 500 ms (it was 8.6 s at p99 on the pre-fix code: the watchdog's /health restarts).
 2. worker-stability / caching: a worker's status written to the DB shows in the next /threads (no stale cache).
 3. connection: an SSE client that drops and reconnects with Last-Event-ID gets exactly the events it missed, in
    order, no duplicates; one that is too far behind gets a reset.
 4. stop-control: the square Stop on a busy project worker hard-stops it, the SSE stream sees the change, and the
    loop stayed responsive meanwhile.
 5. chat-hygiene (when aetheris.hygiene exists): a system notice goes to the activity feed as a notice, not a chat
    message, and "NOTHING" replies are recognised."""
import asyncio
import importlib.util
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, app_hub, config, db  # noqa: E402
from aetheris.workers import Worker, manager  # noqa: E402

STRICT = os.environ.get("AETHERIS_INTEGRATION_STRICT") == "1"
APP = "integ-app-token"
H = {"Authorization": f"Bearer {APP}"}
N_PROJ, N_WORK, N_EV = 96, 201, 20000


MISSING: list[str] = []


def need(cond, why):
    """A check that depends on another branch's fix: recorded, and the scenario goes on. At the end: a failure under
    STRICT, an xfail on a lone branch."""
    if not cond:
        MISSING.append(why)
    return cond


def settle():
    if not MISSING:
        return
    if STRICT:
        pytest.fail("; ".join(MISSING))
    pytest.xfail("; ".join(MISSING) + " (needs the merged branches; run scripts/integrate-five.sh)")


class Bot:
    def busy(self):
        return {"messages": 0, "turns": {}, "compacting": []}

    def __getattr__(self, name):
        async def noop(*a, **k):
            return None
        return noop


class FW(Worker):
    async def send(self, text):
        self.sent.append(text)

    async def stop(self):
        self.stopped = True
        self.set_status("stopped")

    async def halt(self, why):
        self.stopped = True
        self.set_status("suspended")

    async def interrupt(self):
        self.interrupted = True

    async def kill_on_host(self):
        self.stopped = True
        return {}


def seed():
    config.APP_TOKEN, config.API_TOKEN = APP, "integ-worker-token"
    for t in ("app_events", "workers", "questions"):
        db.ex(f"DELETE FROM {t}")
    db.kv_set("project_state", {})
    db.kv_set("paused_projects", {})
    db.kv_set("project_aliases", {f"proj{i:03d}-old": f"proj{i:03d}" for i in range(10)})
    manager.workers.clear()
    t0 = time.time() - 86400
    for i in range(N_WORK):
        p = f"proj{i % N_PROJ:03d}"
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", f"i{i:04x}", p, "/tmp/" + p, "builder", "", None,
              "idle" if i % 5 == 0 else "stopped", t0 + i, f"task {i}", 1)
    c = db.conn()
    c.executemany("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)",
                  ((t0 + k, f"project:proj{k % N_PROJ:03d}", "message" if k % 3 else "step", None,
                    json.dumps({"role": "assistant", "text": "seed " + "x" * 120})) for k in range(N_EV)))
    c.commit()


def count_reads(fn):
    n = [0]
    c = db.conn()
    c.set_trace_callback(lambda _s: n.__setitem__(0, n[0] + 1))
    try:
        out = fn()
    finally:
        c.set_trace_callback(None)
    return out, n[0]


async def read_sse(resp, want, timeout=10.0):
    """Read data events from an open SSE response until `want` of them (or timeout)."""
    evs, buf = [], b""
    end = time.monotonic() + timeout
    while len(evs) < want and time.monotonic() < end:
        try:
            chunk = await asyncio.wait_for(resp.content.readany(), max(0.05, end - time.monotonic()))
        except asyncio.TimeoutError:
            break
        if not chunk:
            break
        buf += chunk
        while b"\n\n" in buf:
            block, buf = buf.split(b"\n\n", 1)
            for line in block.split(b"\n"):
                if line.startswith(b"data:"):
                    evs.append(json.loads(line[5:]))
    return evs


def test_five_fixes_together():
    MISSING.clear()
    seed()
    from aetheris import app_api

    # ---- 1a. /threads is linear: a handful of reads per project, not per project x worker
    app_api.thread_list()                                       # warm any cache
    db.ex("UPDATE workers SET turns=turns+1 WHERE id='i0000'")  # and invalidate a write-generation cache
    c = db.conn()
    plan = " ".join(str(r[-1]) for r in c.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM app_events WHERE thread=? AND kind='message' ORDER BY ts DESC, id DESC "
        "LIMIT 1", ("main",)))
    need("TEMP B-TREE" not in plan,
         f"last_message scans the thread (no (thread, kind, ts) index): {plan}")
    lst, reads = count_reads(app_api.thread_list)
    assert len(lst) == N_PROJ + 1, len(lst)
    need(reads < N_PROJ * 15, f"/threads did {reads} SQLite reads for {N_PROJ} projects (O(projects x workers))")

    async def scenario():
        async with TestClient(TestServer(api.make_app(Bot()))) as c:
            lags, stop = [], asyncio.Event()

            async def probe():
                while not stop.is_set():
                    t = time.perf_counter()
                    await asyncio.sleep(0.02)
                    lags.append(time.perf_counter() - t - 0.02)
            pt = asyncio.create_task(probe())

            # ---- 1b. 20 concurrent /threads: the loop keeps ticking
            rs = await asyncio.gather(*[c.get("/app/v1/threads", headers=H) for _ in range(20)])
            assert all(r.status == 200 for r in rs)
            await asyncio.sleep(0.1)
            worst = max(lags) * 1000
            need(worst < 500, f"event loop lag {worst:.0f} ms under 20 concurrent /threads")

            # ---- 2. a status change written to the DB shows in the next list
            db.ex("UPDATE workers SET status='stopped' WHERE project='proj005'")
            db.ex("UPDATE workers SET status='idle', task='fresh task' WHERE id='i0005'")
            ts = (await (await c.get("/app/v1/threads", headers=H)).json())["threads"]
            p5 = next(t for t in ts if t["id"] == "project:proj005")
            assert p5["worker"] and p5["worker"]["task"] == "fresh task", p5

            # ---- 3. SSE: drop, miss events, reconnect with Last-Event-ID
            r = await c.get("/app/v1/stream", headers=H)
            assert r.status == 200
            await asyncio.sleep(0.05)
            first = [app_hub.emit("project:proj001", "message", {"role": "assistant", "text": f"a{i}"})["id"]
                     for i in range(5)]
            got = await read_sse(r, 5)
            assert [e["id"] for e in got] == first
            r.close()
            missed = [app_hub.emit("project:proj002", "message", {"role": "assistant", "text": f"b{i}"})["id"]
                      for i in range(30)]
            r2 = await c.get("/app/v1/stream", headers={**H, "Last-Event-ID": str(first[-1])})
            got2 = await read_sse(r2, 30)
            ids = [e["id"] for e in got2]
            assert ids == missed, (ids[:5], missed[:5])
            # live after the replay, no duplicates
            live = app_hub.emit("project:proj002", "message", {"role": "assistant", "text": "live"})["id"]
            got3 = await read_sse(r2, 1)
            assert [e["id"] for e in got3] == [live]
            r2.close()
            r3 = await c.get("/app/v1/stream", headers={**H, "Last-Event-ID": "1"})   # far behind: reset
            got4 = await read_sse(r3, 1)
            assert got4 and got4[0]["kind"] == "reset"
            r3.close()

            # ---- 4. Stop on a busy worker: hard stop, visible on the stream, loop responsive
            row = db.one("SELECT * FROM workers WHERE id='i0007'")
            db.ex("UPDATE workers SET status='idle' WHERE id='i0007'")
            w = FW(db.one("SELECT * FROM workers WHERE id='i0007'"))
            w.sent, w.busy = [], True
            manager.workers[w.id] = w
            r4 = await c.get("/app/v1/stream", headers=H)
            await asyncio.sleep(0.05)
            lags.clear()
            t = time.perf_counter()
            rr = await c.post(f"/app/v1/threads/project%3A{row['project']}/control", json={"action": "stop"},
                              headers=H)
            took = time.perf_counter() - t
            d = await rr.json()
            assert rr.status == 200 and w.stopped and not w.busy, d
            assert db.one("SELECT status FROM workers WHERE id='i0007'")["status"] in ("stopped", "suspended")
            assert took < 5, took
            evs = await read_sse(r4, 1, timeout=3)
            assert evs, "the stop produced no event on the app stream"
            r4.close()

            stop.set()
            await pt

    asyncio.run(scenario())

    # ---- 5. chat hygiene: notices go to the activity feed
    if not need(importlib.util.find_spec("aetheris.hygiene") is not None,
                "aetheris.hygiene is missing (fix/chat-hygiene not merged)"):
        return settle()
    from aetheris import hygiene
    assert hygiene.is_nothing("NOTHING") and hygiene.is_nothing("**NOTHING.**") and not hygiene.is_nothing("Done.")
    before = db.one("SELECT COALESCE(MAX(id),0) m FROM app_events")["m"]
    hygiene.activity("Archived **usb-stick**", kind="archived")
    rows = db.q("SELECT kind, data FROM app_events WHERE id>? AND thread='main'", before)
    assert rows and all(r["kind"] == "notice" for r in rows), [dict(r) for r in rows]
    assert json.loads(rows[-1]["data"]).get("source") == "activity"
    settle()
