"""Offline: the status watchdog (plain code). A project not 'working' alerts once after two consecutive bad checks
or three flaps in 30 minutes; one alert per incident; flaps are logged; the alert wakes the brain, not the owner."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, watchdog  # noqa: E402

T0 = 1_800_000_000.0


def thread(run=None, worker=None, archived=False):
    return {"kind": "project", "project": "p", "archived": archived, "run": run, "worker": worker}


def test_classifier_matches_the_app_states():
    c = watchdog.classify
    assert c(thread(archived=True)) == (True, "archived")
    assert c(thread({"state": "running"}, {"state": "idle"}))[0] is True
    assert c(thread(None, {"state": "running"}))[0] is True
    assert c(thread({"state": "archived"})) == (False, "alert · not archived")
    assert c(thread({"state": "violation"})) == (False, "not running")
    assert c(thread({"state": "starting"})) == (False, "restarting")
    assert c(thread(None, {"state": "suspended"})) == (False, "suspended")
    assert c(thread(None, {"state": "exited"})) == (False, "exited")


def test_a_fake_bad_state_triggers_exactly_one_alert():
    st, al = watchdog.step({}, {"p": (False, "suspended")}, T0)
    assert al == []                                          # one bad check: debounced
    st, al = watchdog.step(st, {"p": (False, "suspended")}, T0 + 300)
    assert [a["project"] for a in al] == ["p"] and al[0]["state"] == "suspended" and al[0]["why"] == "persist"
    for i in range(2, 6):                                    # still bad: no second alert for the same incident
        st, al = watchdog.step(st, {"p": (False, "suspended")}, T0 + 300 * i)
        assert al == []
    st, _ = watchdog.step(st, {"p": (True, "working")}, T0 + 2000)
    st, _ = watchdog.step(st, {"p": (True, "working")}, T0 + 2300)
    st, al = watchdog.step(st, {"p": (False, "exited")}, T0 + 2600)
    st, al2 = watchdog.step(st, {"p": (False, "exited")}, T0 + 2900)
    assert al == [] and len(al2) == 1                        # a new incident alerts again


def test_flapping_alerts_once_and_every_flap_is_logged(tmp_path):
    config.C.setdefault("watchdog", {})["flap_log"] = str(tmp_path / "flaps.log")
    st, alerts = {}, []
    seq = [True, False, True, False, True, False, True]      # bad never persists two checks, but flaps 3 times
    for i, ok in enumerate(seq):
        st, al = watchdog.step(st, {"p": (ok, "working" if ok else "restarting")}, T0 + 120 * i)
        watchdog._log_flaps(st)
        alerts += al
    assert len(alerts) == 1 and alerts[0]["why"] == "flap" and alerts[0]["flaps"] == 3
    lines = [json.loads(x) for x in (tmp_path / "flaps.log").read_text().splitlines()]
    assert len(lines) == 3 and all(x["project"] == "p" and x["state"] == "restarting" for x in lines)
    config.C["watchdog"]["flap_log"] = ""


def test_the_alert_goes_to_the_brain_not_the_owner():
    txt = watchdog.alert_text([{"project": "cei", "state": "restarting", "since": T0, "why": "persist",
                                "flaps": 0}], T0 + 600)
    assert txt.startswith("(system: status watchdog)") and "cei: restarting (for 10 min)" in txt
    assert "Do not message the owner" in txt


def test_check_reads_the_app_list(monkeypatch):
    db.kv_set(watchdog.KV, {})
    from aetheris import app_api
    monkeypatch.setattr(app_api, "thread_list", lambda: [{"kind": "main"}, thread({"state": "violation"})])
    assert watchdog.check(T0, dry=True) == [{"project": "p", "state": "not running"}]
    assert watchdog.check(T0) == [] and watchdog.check(T0 + 300)[0]["project"] == "p"


def test_an_http_probe_alerts_once_after_two_failures():
    st, al = watchdog.probe_step({}, "site", 502, {200, 401}, T0)
    assert al is None
    st2, al = watchdog.probe_step({"site": st}, "site", 0, {200, 401}, T0 + 60)
    assert al and "site is not answering" in al
    st3, al = watchdog.probe_step({"site": st2}, "site", 504, {200, 401}, T0 + 120)
    assert al is None                                           # once per outage
    st4, al = watchdog.probe_step({"site": st3}, "site", 401, {200, 401}, T0 + 180)
    assert st4 == {"fails": 0, "alerted": False} and al is None
