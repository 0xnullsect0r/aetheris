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
