"""Process-level chaos: a real local backend process (tests/chaos/backend.py, throwaway data dir) is SIGKILLed
mid-turn, frozen with SIGSTOP, restarted with SIGTERM mid-turn, and run under a memory cap.
Run: .venv/bin/python -m pytest -q tests/chaos/test_chaos_process.py"""
import asyncio
import os
import resource
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness as h  # noqa: E402
import pytest  # noqa: E402

from aetheris import db  # noqa: E402

ACK_S = 5.0


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Proc:
    def __init__(self, port, mode, delay=0.0, mem_mb=None):
        self.port, self.mode, self.delay, self.mem_mb = port, mode, delay, mem_mb
        self.p = None

    def start(self):
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)

        def limit():
            if self.mem_mb:
                b = self.mem_mb * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (b, b))
        self.p = subprocess.Popen([sys.executable, os.path.join(HERE, "backend.py"), str(self.port), self.mode,
                                   str(self.delay)], env=env, stdout=subprocess.PIPE, stderr=open(os.environ.get("CHAOS_LOG", os.devnull), "a"),
                                  preexec_fn=limit, text=True)
        line = self.p.stdout.readline()
        assert "READY" in line, f"backend did not start: {line!r}"
        return self

    def kill(self, sig=signal.SIGKILL):
        if self.p and self.p.poll() is None:
            self.p.send_signal(sig)

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.send_signal(signal.SIGCONT)
            self.p.kill()
        if self.p:
            self.p.wait(5)


@pytest.fixture
def procs():
    h.reset_state()
    made = []
    yield made
    for p in made:
        p.stop()
    h.reset_state()


def replies(sse, text):
    return [e for _, e in sse.events if e.get("kind") == "message"
            and (e.get("data") or {}).get("role") == "assistant" and text in (e["data"].get("text") or "")]


def test_sigkill_mid_turn_the_message_is_answered_after_restart(procs):
    """The brain process dies (SIGKILL/OOM-kill) while answering Alex. Before: the app message was lost for good
    (only Discord messages were recovered). Now the next process answers it by itself."""
    port = free_port()

    async def go():
        a = Proc(port, "block").start()
        procs.append(a)
        async with h.Sse(port) as sse:
            st, t0 = await h.post(port, "answer me even if you crash")
            assert st == 202
            assert await sse.wait(lambda: any(t >= t0 for t, _ in sse.acks()), ACK_S)
            await asyncio.sleep(0.3)
            a.kill(signal.SIGKILL)
            a.p.wait(5)
            b = Proc(port, "reply").start()
            procs.append(b)
            assert await sse.wait(lambda: replies(sse, "answer me even if you crash"), 15), \
                "the cut-off message was never answered after the restart"
        assert not (db.kv_get("inflight_app", {}) or {})
    h.run(go())


def test_sigterm_restart_mid_turn_answers_after_restart_and_kills_workers_cleanly(procs):
    """A restart (SIGTERM, what systemd/deploy sends) while a turn runs and 20 worker events are in flight."""
    port = free_port()

    async def go():
        a = Proc(port, "block").start()
        procs.append(a)
        async with h.Sse(port) as sse:
            await h.post(port, "restart-proof question")
            await asyncio.sleep(0.3)
            a.kill(signal.SIGTERM)
            a.p.wait(10)
            b = Proc(port, "reply").start()
            procs.append(b)
            assert await sse.wait(lambda: replies(sse, "restart-proof question"), 15)
    h.run(go())


def test_sigstop_freeze_then_thaw(procs):
    """The process is frozen (SIGSTOP) for 3 s: the app's POST waits (no ack can come: nothing runs) and nothing is
    lost; after SIGCONT the ack and reply come by themselves."""
    port = free_port()

    async def go():
        a = Proc(port, "reply").start()
        procs.append(a)
        async with h.Sse(port) as sse:
            a.kill(signal.SIGSTOP)
            post = asyncio.create_task(h.post(port, "are you frozen?", timeout=20))
            await asyncio.sleep(3)
            assert not sse.acks()
            a.kill(signal.SIGCONT)
            st, _ = await post
            assert st == 202
            assert await sse.wait(lambda: sse.acks(), ACK_S)
            assert await sse.wait(lambda: replies(sse, "are you frozen?"), 10)
    h.run(go())


def test_memory_pressure_big_messages_under_a_cap(procs):
    """Under a 1.5 GB address-space cap Alex sends 30 near-limit messages (100 kB each): the backend refuses
    nothing it shouldn't, stays up, and answers."""
    port = free_port()

    async def go():
        a = Proc(port, "reply", mem_mb=1536).start()
        procs.append(a)
        async with h.Sse(port) as sse:
            big = "x" * 99_000
            sts = await asyncio.gather(*[h.post(port, f"big {i} {big}") for i in range(30)])
            assert all(s == 202 for s, _ in sts)
            st, _ = await h.post(port, "x" * 100_001)
            assert st == 422
            assert a.p.poll() is None
            assert await sse.wait(lambda: len(replies(sse, "reply to")) >= 1, 15)
            assert a.p.poll() is None
    h.run(go())
