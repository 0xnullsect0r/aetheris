"""Offline tests: the self-correction audit and the fixes it drove. Each fix is tested against a REAL past case
from the archive (quoted verbatim, owner-specific names generalised)."""
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import availability as av, brain as brain_mod, db, proactive, recall, selfcheck  # noqa: E402

# real admissions from the archive (2026-11-29 .. 2026-12-10)
REAL = {
    "unchecked_claim": "Autologin (my mistake): I configured SDDM without checking that this PC uses it.",
    "harmful_action": ("Apology: about 23:05 I ran a one-off 24-thread embedding backfill on the workstation to "
                       "speed up the memory index, and it spiked the load and dropped workers. That was my mistake."),
    "wrong_route": ("Your last two messages reached me in the project thread, not the DM, so my replies went back "
                    "into that thread. That was my mistake. I should have sent the summary to the DM."),
    "stale_memory": "I was wrong to tell you the cap was spent: that came from an old test process, not the service.",
}
HEDGES = ["I haven't confirmed it's live on the VM, so you'll find out at the next restart.",
          "I didn't test a write because you asked me not to."]
NOT_ADMISSIONS = ["it was never deployed: nothing on Web, no package.", "I didn't commit anything."]


def test_regex_catches_real_admissions_and_skips_hedges():
    for p, t in REAL.items():
        assert selfcheck.ADMIT_RX.search(t), t
    for t in HEDGES:
        assert selfcheck.classify(t) == "honest_hedge", t
    for t in NOT_ADMISSIONS:
        assert not selfcheck.ADMIT_RX.search(t), t
    assert selfcheck.classify(REAL["harmful_action"]) == "harmful_action"
    assert selfcheck.classify(REAL["wrong_route"]) == "wrong_route"
    assert selfcheck.classify(REAL["unchecked_claim"]) == "unchecked_claim"


def _index(rows):
    d = Path(tempfile.mkdtemp()) / "recall.db"
    c = sqlite3.connect(d)
    c.executescript("CREATE TABLE docs(id INTEGER PRIMARY KEY, source, title, agent, thread, ts, sig, text, updated);"
                    "CREATE TABLE chunks(id INTEGER PRIMARY KEY, doc_id, ord, start, ts, source, agent, thread, hash, text);")
    for i, (src, ts, t) in enumerate(rows, 1):
        c.execute("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?)", (i, src, f"doc{i}", "", "", ts, "", t, ts))
        c.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?)", (i, i, 0, 0, ts, src, "", "", str(i), t))
    c.commit()
    return d


def test_run_counts_patterns_and_escalates_a_recurring_one():
    db.ex("DELETE FROM kv")
    now = time.time()
    orig = recall.DB
    recall.DB = _index([("transcript", now - 900, REAL["unchecked_claim"]),
                        ("transcript", now - 800, HEDGES[0]),
                        ("conversation", now - 700, REAL["wrong_route"])])
    try:
        r = selfcheck.run(since=0, semantic=False)
        assert r["counts"] == {"unchecked_claim": 1, "honest_hedge": 1, "wrong_route": 1}, r["counts"]
        assert r["escalated"] == [] and selfcheck.level("unchecked_claim") == 1   # first sighting: base fix
        recall.DB = _index([("transcript", time.time() + 5, "I said it was deployed but I hadn't checked.")])
        time.sleep(0.01)
        r2 = selfcheck.run(semantic=False)                                       # recurrence after the fix
        assert r2["escalated"] and selfcheck.level("unchecked_claim") == 2, r2
        assert "self-correction audit: 1 admission(s) + 0 honest" in selfcheck.report(r2)
    finally:
        recall.DB = orig


def test_nightly_due_once_per_day():
    db.ex("DELETE FROM kv")
    t = time.mktime(time.strptime("2026-12-11 04:00", "%Y-%m-%d %H:%M"))
    assert selfcheck.due(t)
    db.kv_set("selfcheck_state", {"last_ts": t - 60})
    assert not selfcheck.due(t + 3600)
    assert not selfcheck.due(time.mktime(time.strptime("2026-12-12 01:00", "%Y-%m-%d %H:%M")))  # before the hour


# ---- fix: claims must rest on evidence about the same subject (real case 2026-12-10 19:51)
REAL_CLAIM = ("The keyring is fixed and unlocked on the workstation. Verify Brave renders (Play Console loads), then proceed "
              "with the Play Console work.")
REAL_EVIDENCE = ["exit 0\n 19:41:39 up 18 min, 10 users, load average: 5.22, 2.20, 0.93\n13\n"
                 "main: 1 windows (created Thu Dec 10 19:29:31 2026)"]


def test_real_keyring_claim_is_caught_although_a_tool_ran():
    assert brain_mod.unverified_claim(REAL_CLAIM)          # it is a state claim
    claim = brain_mod.unsupported_claim(REAL_CLAIM, REAL_EVIDENCE)
    assert claim and "keyring" in claim                    # the old check (any tool ran) let this through
    good = REAL_EVIDENCE + ["gnome-keyring: Locked=false; kwalletd6: wallet kdewallet open"]
    assert brain_mod.unsupported_claim("The keyring is unlocked now.", good) is None


def test_progress_claim_without_action_is_a_claim():
    # real case 22:31: "Last time I also said I was unlocking the workstation keyring prompts. I hadn't actually started."
    assert brain_mod.unsupported_claim("I'm unlocking the keyring prompts now and will report back.", []) 


def test_worker_send_with_unsupported_claim_is_sent_back_once():
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    ran = []

    async def run_tool(name, inp, key):
        ran.append(inp["text"])
        return "sent to w1"
    b._run_tool = run_tool
    u = type("U", (), {"name": "workers", "input": {"action": "send", "worker_id": "w1", "text": REAL_CLAIM}})()
    checked: set = set()
    r1 = asyncio.run(b._checked_tool(u, "main", list(REAL_EVIDENCE), checked))
    assert r1.startswith("ERROR: not sent") and ran == []
    r2 = asyncio.run(b._checked_tool(u, "main", list(REAL_EVIDENCE), checked))   # deliberate resend goes through
    assert r2 == "sent to w1" and ran == [REAL_CLAIM]


# ---- fix: a worker's DONE is checked against git before it is relayed
def test_done_contradicted_by_live_git_state():
    assert proactive.done_contradicted("head: abc 2 min ago: x; uncommitted files: 3; branch: ## main...origin/main")
    assert "not pushed" in proactive.done_contradicted(
        "head: abc; uncommitted files: 0; branch: ## main...origin/main [ahead 2]")
    assert proactive.done_contradicted("head: abc; uncommitted files: 0; branch: ## main...origin/main") is None


def test_done_evidence_runs_git_on_the_worker_host():
    d = tempfile.mkdtemp()
    os.system(f"cd {d} && git init -q && git -c user.email=a@b -c user.name=t commit -q --allow-empty -m first "
              f"&& touch dirty")
    orig = proactive.host.sh

    async def sh(cmd, timeout=60):
        import subprocess
        p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        return p.returncode, p.stdout
    proactive.host.sh = sh
    try:
        ev = asyncio.run(proactive.done_evidence(d))
    finally:
        proactive.host.sh = orig
    assert "first" in ev and "uncommitted files: 1" in ev, ev
    assert proactive.done_contradicted(ev) == "1 uncommitted file(s)"


# ---- fix: memories carry their age
def test_old_memories_show_their_age():
    r = {"kind": "fact", "id": 1, "text": "the cap is spent", "end_ts": None, "created": time.time() - 3 * 86400}
    assert "saved 3d ago" in av.describe(r)
    r["created"] = time.time()
    assert "saved" not in av.describe(r)


def test_selfcheck_is_an_archive_action_not_a_new_tool():
    names = [t["name"] for t in brain_mod.TOOLS]
    assert "selfcheck" not in names
    arch = next(t for t in brain_mod.TOOLS if t["name"] == "archive")
    assert "selfcheck" in arch["input_schema"]["properties"]["action"]["enum"]
    assert brain_mod.GROUPED["archive"]({"action": "selfcheck", "since": None}) == ("selfcheck", {"since": None})
