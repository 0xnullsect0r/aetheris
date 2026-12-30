"""Owner intent, tolerant of dictation (aetheris/intent.py): misheard and spoken project names, "it"/"that agent"
for the project just discussed, ambiguity returned as candidates, and no owner intent -> refused."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import approvals, config, db, enforce, intent, proactive  # noqa: E402

KEYS = {"sixinone-docker", "soc2-tenancy", "claude-trader-build", "claude-trader", "edex-de", "edex-os",
        "edex-launcher", "blue-moon", "pitboard", "pitboard-simracing"}


def best(text):
    r = intent.resolve(text, KEYS)
    return r[0][0] if r else None


@pytest.mark.parametrize("said,key", [("Sixmo Docker", "sixinone-docker"), ("6-in-1 Docker", "sixinone-docker"),
                                      ("six in one docker", "sixinone-docker"), ("SOC 2 tendency", "soc2-tenancy"),
                                      ("Cloud Trader build", "claude-trader-build"), ("Edexte", "edex-de"),
                                      ("blue moon", "blue-moon"), ("Pitboard Sim Racing", "pitboard-simracing")])
def test_misheard_and_spoken_names_resolve(said, key):
    assert best(said) == key, intent.resolve(said, KEYS)


def _setup_projects(*keys):
    config.C.setdefault("runstate", {})["enabled"] = True
    db.kv_set("project_state", {k: {"state": "active"} for k in keys})
    db.ex("DELETE FROM archive_approvals")
    db.kv_set(intent.KV_RECENT, {})
    db.kv_set(intent.KV_DISCUSSED, {})


def test_save_for_later_with_a_misheard_name():
    _setup_projects(*KEYS)
    with enforce.turn("main", True, "Sixmo Docker can wait, save it for later."):
        proactive.mark_project("sixinone-docker", "later", "deferred", by="brain")
    assert db.kv_get("project_state")["sixinone-docker"]["archive"] == "later"


def test_approval_with_a_misheard_name_and_from_a_recent_message():
    _setup_projects(*KEYS)
    assert approvals.approves("Go ahead and archive the Cloud Trader build.", "claude-trader-build")
    assert not approvals.approves("Go ahead and archive the Cloud Trader build.", "claude-trader")
    intent.note_owner_text("main", "SOC 2 tendency is finished, archive it.")
    with enforce.turn("main", True, "thanks"):
        ok, cands, _ = intent.owner_intends("soc2-tenancy", approvals.ARCHIVE_VERB_RX, "main")
    assert ok


def test_it_and_that_agent_resolve_to_the_project_just_discussed():
    _setup_projects(*KEYS)
    intent.note_discussed("edex-launcher", "main")
    with enforce.turn("main", True, "Restore that agent and let it continue."):
        assert proactive._owner_asked_restore("edex-launcher")
        assert not proactive._owner_asked_restore("edex-os")


def test_ambiguity_returns_candidates_instead_of_guessing():
    _setup_projects(*KEYS)
    ok, cands, _ = intent.owner_intends("edex-de", approvals.ARCHIVE_VERB_RX, "main", texts=["archive edex"])
    assert not ok and {k for k, _ in cands} >= {"edex-de", "edex-os"}
    assert "several projects" in intent.ambiguity_text(cands)


def test_no_owner_intent_is_refused():
    _setup_projects(*KEYS)
    db.kv_set("project_state", {"blue-moon": {"state": "done"}})
    db.ex("INSERT INTO archive_approvals(project, approved_by, approved_at, text) VALUES('blue-moon','owner',1,'y')")
    with pytest.raises(approvals.RestoreRefused):
        proactive.mark_project("blue-moon", "active", "restore", by="brain")          # no turn at all
    with enforce.turn("main", True, "How is blue moon doing?"):                        # mentioned, no intent
        with pytest.raises(approvals.RestoreRefused):
            proactive.mark_project("blue-moon", "active", "restore", by="brain")
    with enforce.turn("main", False, "(system: proactive tick) restore blue moon"):    # not the owner
        with pytest.raises(approvals.RestoreRefused):
            proactive.mark_project("blue-moon", "active", "restore", by="brain")
    with pytest.raises(approvals.NotApproved):
        proactive.mark_project("sixinone-docker", "later", "x", by="brain")             # later without the owner
    ok, why = proactive.restore_for_owner("blue-moon", "a send")
    assert not ok
    with enforce.turn("main", True, "Restore Blue Moon and keep going."):
        proactive.mark_project("blue-moon", "active", "restore", by="brain")
    assert db.kv_get("project_state")["blue-moon"]["state"] == "active"


def test_the_intent_word_never_reads_as_a_project_name():
    """Live 12-29: "archive it" matched a project called archive-audit better than the misheard name."""
    keys = KEYS | {"archive-audit", "critic-archive"}
    assert intent.resolve("Sixmo Docker can wait, archive it for now.", keys)[0][0] == "sixinone-docker"
    assert intent.resolve("SOC 2 tendency is finished, archive it.", keys)[0][0] == "soc2-tenancy"
    assert intent.resolve("archive the archive audit", keys)[0][0] == "archive-audit"
