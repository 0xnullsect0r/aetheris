"""Offline: every message that reaches the owner in the app is logged as audit action 'delivered' (thread, event id,
urgency, text) by app_hub.Hub.emit -> log_delivery. The owner's own messages (role user), system lines, group rooms
and non-message events are not logged."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import app_hub, db  # noqa: E402


@pytest.fixture(autouse=True)
def hub_on():
    db.ex("DELETE FROM audit")
    old = app_hub.hub.force
    app_hub.hub.force = True
    yield
    app_hub.hub.force = old


def delivered():
    return db.q("SELECT actor, detail FROM audit WHERE action='delivered' ORDER BY id")


def test_main_thread_assistant_message_logged():
    ev = app_hub.emit("main", "message", {"role": "assistant", "text": "The  release\n is   tagged.",
                                         "urgency": "high"})
    assert ev and ev["id"]
    rows = delivered()
    assert len(rows) == 1
    assert rows[0]["actor"] == "aetheris"
    assert rows[0]["detail"] == f"main #{ev['id']} [high] The release is tagged."


def test_project_thread_worker_message_logged_with_source():
    t = app_hub.project_thread("Messenger")
    ev = app_hub.emit(t, "message", {"role": "worker", "source": "worker:messenger", "text": "CI is green"})
    rows = delivered()
    assert len(rows) == 1
    assert rows[0]["actor"] == "worker:messenger"
    assert rows[0]["detail"] == f"{t} #{ev['id']} [-] CI is green"
    assert t.startswith("project:")


def test_message_without_role_is_logged():
    ev = app_hub.emit("main", "message", {"text": "hello"})
    assert [r["detail"] for r in delivered()] == [f"main #{ev['id']} [-] hello"]


@pytest.mark.parametrize("role", ["user", "system"])
def test_user_and_system_messages_not_logged(role):
    app_hub.emit("main", "message", {"role": role, "text": "x"})
    app_hub.emit("project:P", "message", {"role": role, "text": "x"})
    assert delivered() == []


def test_group_threads_not_logged():
    app_hub.emit("group:7", "message", {"role": "assistant", "text": "to a guest"})
    app_hub.emit("group:7:agent", "message", {"role": "worker", "text": "to a guest"})
    assert delivered() == []


def test_non_message_kinds_not_logged():
    for kind in ("notice", "question", "tool_call", "text_delta"):
        app_hub.emit("main", kind, {"role": "assistant", "text": "x"})
    assert delivered() == []


def test_disabled_hub_logs_nothing():
    app_hub.hub.force = False
    if app_hub.hub.enabled():   # a real token in the env: skip, nothing to check
        pytest.skip("APP_TOKEN set")
    assert app_hub.emit("main", "message", {"role": "assistant", "text": "x"}) is None
    assert delivered() == []


def test_long_text_cut_and_actor_cut():
    ev = app_hub.emit("main", "message", {"role": "assistant", "source": "s" * 100, "text": "a" * 1000})
    r = delivered()[0]
    assert r["actor"] == "s" * 40
    assert r["detail"] == f"main #{ev['id']} [-] " + "a" * 400


def test_audit_failure_never_breaks_emit(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(db, "audit", boom)
    ev = app_hub.emit("main", "message", {"role": "assistant", "text": "x"})
    assert ev and ev["id"]


def test_unpersisted_message_has_no_none_id():
    app_hub.emit("main", "message", {"role": "assistant", "text": "x"}, persist=False)
    rows = delivered()
    assert len(rows) == 1 and "#None" not in rows[0]["detail"]
