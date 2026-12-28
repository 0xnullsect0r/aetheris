import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401


def pytest_collection_finish(session):
    """Fail loudly if any aetheris module was imported from outside this checkout (see _setup._pin_checkout)."""
    from pathlib import Path
    foreign = sorted(n for n, m in list(sys.modules.items())
                     if (n == "aetheris" or n.startswith("aetheris.")) and getattr(m, "__file__", None)
                     and not Path(m.__file__).resolve().is_relative_to(_setup.ROOT))
    if foreign:
        raise SystemExit(f"aetheris modules imported from outside {_setup.ROOT}: {foreign}")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _delivery_mechanics_owner_turn(request):
    """Test files that exercise bot.deliver's own mechanics (routing, chunking, dedupe, app/DM split, retries) set
    DELIVERY_MECHANICS = True and run inside an owner turn, as real deliveries do (an owner turn or
    enforce.flush). The gate itself (background -> bundle) is proven in test_enforce.py / test_owner_dm_guard.py."""
    if not getattr(request.module, "DELIVERY_MECHANICS", False):
        yield
        return
    from aetheris import enforce
    with enforce.turn("main", True):
        yield


@pytest.fixture(autouse=True)
def _legacy_setups_archive_with_an_approval(request, monkeypatch):
    """Test files written before the archive-approval rule (12-27) that only need an archived project as SETUP set
    LEGACY_ARCHIVE_SETUP = True: their mark_project(..., "done") gets an approval recorded first. The rule itself is
    proven in test_archive_approval.py (and no product code path can do this)."""
    if not getattr(request.module, "LEGACY_ARCHIVE_SETUP", False):
        yield
        return
    from aetheris import approvals
    orig = approvals.consume

    def consume(project):
        if approvals.pending_approval(project) is None:
            approvals.record(project, "owner (test setup)", "test setup: archived")
        return orig(project)
    monkeypatch.setattr(approvals, "consume", consume)
    yield


@pytest.fixture(autouse=True)
def _legacy_runstate_rules(request):
    """Test files of behaviour the owner's 12-27 rule replaced (pauses, capacity holds, budget holds) set
    LEGACY_RUNSTATE = True: the two-state run rule is off for them (it has its own tests)."""
    if not getattr(request.module, "LEGACY_RUNSTATE", False):
        yield
        return
    from aetheris import config
    saved = dict(config.C.get("runstate") or {})
    config.C["runstate"] = {**saved, "enabled": False}
    yield
    config.C["runstate"] = saved
