"""Offline: the capability self-test runs every offline probe with no error, and covers every offered tool.
Live run: python -m aetheris.selftest --live (read-only, sandboxed deliveries)."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import selftest  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py


def test_offline_selftest_has_no_errors():
    st = selftest.SelfTest(live=False)
    asyncio.run(st.run())
    bad = [r for r in st.results if r.status in ("error", "inconsistent")]
    assert not bad, "\n".join(f"{r.tool} {r.action}: {r.note}" for r in bad)
    tools = {r.tool for r in st.results}
    for t in ("memory", "workers", "run_shell", "pass", "ssh", "job_status", "archive", "notify", "proxmox",
              "sunshine", "community", "self_evolve", "voice", "proactive", "promises", "typing", "delivery",
              "transcripts"):
        assert t in tools, t


def test_failed_dm_does_not_block_its_retry():
    """Found by the self-test: deliver() recorded the text in the DM dedupe window BEFORE sending, so after a
    failed send the retry was suppressed as a duplicate and the owner never got it."""
    from aetheris import availability as av, bot as bot_mod
    owner = selftest.FakeOwner()
    b = selftest.make_bot(owner)
    route, retries = av.route, bot_mod.DM_RETRIES
    av.route, bot_mod.DM_RETRIES = (lambda urgency, a=None: "dm"), (0, 0, 0)
    try:
        owner.fail_first = 99
        assert asyncio.run(b.deliver("deploy finished, all green", "normal")) == []
        owner.fail_first = 0
        assert asyncio.run(b.deliver("deploy finished, all green", "normal"))      # goes out now
        assert asyncio.run(b.deliver("deploy finished, all green", "normal")) == []  # a real duplicate is still held
    finally:
        av.route, bot_mod.DM_RETRIES = route, retries
