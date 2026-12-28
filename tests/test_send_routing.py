"""Offline: a message for one project never reaches another project's agent (live 12-27: an order for unifi-wan went
to the aetheris agent, another project's to the unifi-wan agent). workers action=send with project refuses a
worker of another project and names the right one; worker_id null sends to the project's own agent."""
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import db, governor, workers  # noqa: E402
from aetheris.brain import brain  # noqa: E402


def _world(monkeypatch):
    db.ex("DELETE FROM workers")
    sent = {}
    ws = {}
    for wid, proj in (("waaa1", "aetheris"), ("wbbb2", "unifi-wan")):
        db.ex("INSERT INTO workers(id, project, cwd, status, created) VALUES(?,?,?,?,?)", wid, proj, f"/tmp/{proj}",
              "idle", time.time())

        async def send(text, wid=wid):
            sent.setdefault(wid, []).append(text)
        ws[wid] = types.SimpleNamespace(id=wid, project=proj, send=send, busy=False)
    monkeypatch.setattr(workers.manager, "get", lambda wid: ws.get(wid))

    async def verify(w, s):
        return True, "running"
    monkeypatch.setattr(workers.manager, "verify_started", verify)
    monkeypatch.setattr(governor, "may_run", lambda w, m, now=None: (True, ""))
    return sent


def call(inp):
    base = {"action": "send", "project": None, "cwd": None, "text": None, "worker_id": None, "thread_id": None,
            "host": None}
    return asyncio.run(brain._tool("workers", {**base, **inp}, "test"))


def test_a_worker_of_another_project_is_refused(monkeypatch):
    sent = _world(monkeypatch)
    out = call({"project": "unifi-wan", "worker_id": "waaa1", "text": "finish every open item"})
    assert out.startswith("ERROR: not sent") and "wbbb2" in out and sent == {}
    assert db.one("SELECT 1 FROM audit WHERE action='send_misrouted_refused'")


def test_project_without_worker_id_goes_to_its_own_agent(monkeypatch):
    sent = _world(monkeypatch)
    out = call({"project": "unifi-wan", "text": "finish every open item"})
    assert out.startswith("sent to wbbb2") and sent == {"wbbb2": ["finish every open item"]}
    out = call({"project": "aetheris", "worker_id": "waaa1", "text": "next"})
    assert out.startswith("sent to waaa1")
    out = call({"worker_id": "waaa1", "text": "no project given: as before"})
    assert out.startswith("sent to waaa1")
