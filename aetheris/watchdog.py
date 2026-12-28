"""Status watchdog (config `watchdog`): plain code, no model. Every watchdog.interval_minutes (5) it reads the same
project list the app shows (app_api.thread_list) and flags every project that is not "working":

  working   the agent's turn is in flight, or the run state is running (or the owner's hold), or archived
  bad       anything else, labelled like the app: restarting (starting), not running (violation),
            alert · not archived (the run says archived, the project isn't), suspended, exited, stopped, errored,
            idle

Debounce: a project alerts when it is bad on watchdog.persist_checks (2) consecutive checks, or flaps (goes from
working to bad) watchdog.flap_count (3) times within watchdog.flap_window_minutes (30). One alert per project per
incident: the incident ends when the project is working again on two consecutive checks. An alert wakes the brain
(bot.report_to_main: a main-conversation turn, never a DM to the owner) with the project, its state and how long.
Every flap is appended to watchdog.flap_log (default <data>/watchdog-flaps.log)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from . import config, db

log = logging.getLogger("aetheris.watchdog")
KV = "watchdog_state"     # project -> {"bad", "label", "since", "streak", "good", "flaps": [ts], "alerted"}


def cfg(key: str, default=None):
    return config.get(f"watchdog.{key}", default)


def classify(t: dict) -> tuple[bool, str]:
    """(working, label) of one project thread of the app's list (pure)."""
    run = t.get("run") or {}
    rs = run.get("state")
    w = t.get("worker") or {}
    ws = w.get("state")
    if t.get("archived"):
        return True, "archived"
    if ws == "running" or rs in ("running", "held", "approval", "scheduled", "watching"):
        return True, "working"
    if rs == "archived":
        return False, "alert · not archived"
    if rs == "violation":
        return False, "not running"
    if rs == "starting":
        return False, "restarting"
    if ws in ("suspended", "exited", "stopped", "errored", "error", "idle", "new"):
        return False, ws
    return False, (rs or ws or "unknown")


def step(states: dict, rows: dict[str, tuple[bool, str]], now: float) -> tuple[dict, list[dict]]:
    """One check (pure): new states and the alerts due. rows: project -> (working, label)."""
    persist = int(cfg("persist_checks", 2) or 2)
    flap_n = int(cfg("flap_count", 3) or 3)
    win = float(cfg("flap_window_minutes", 30) or 30) * 60
    out, alerts = {}, []
    for key, (ok, label) in rows.items():
        e = dict(states.get(key) or {"bad": False, "streak": 0, "good": 0, "flaps": [], "alerted": False})
        e["flaps"] = [t for t in e.get("flaps", []) if now - t < win]
        if ok:
            e["good"] = e.get("good", 0) + 1
            e["streak"] = 0
            if e["good"] >= 2:
                e["alerted"] = False       # the incident is over
            e["bad"] = False
            e["label"] = label
        else:
            if not e.get("bad"):
                e["since"] = now
                if e.get("good", 0) > 0 or e.get("seen"):
                    e["flaps"].append(now)
                    e.setdefault("new_flaps", []).append({"at": now, "label": label})
            e["bad"], e["label"], e["good"] = True, label, 0
            e["streak"] = e.get("streak", 0) + 1
            why = ("persist" if e["streak"] >= persist else "flap" if len(e["flaps"]) >= flap_n else "")
            if why and not e.get("alerted"):
                e["alerted"] = True
                alerts.append({"project": key, "state": label, "since": e.get("since", now), "why": why,
                               "flaps": len(e["flaps"])})
        e["seen"] = True
        out[key] = e
    return out, alerts


def alert_text(alerts: list[dict], now: float) -> str:
    lines = []
    for a in alerts:
        mins = int((now - a["since"]) / 60)
        how = (f"flapping: {a['flaps']} times in {int(float(cfg('flap_window_minutes', 30) or 30))} min"
               if a["why"] == "flap" else f"for {mins} min")
        lines.append(f"- {a['project']}: {a['state']} ({how})")
    return ("(system: status watchdog) These projects are not working; look at each and fix it (restart its agent, "
            "or find why it keeps flapping). Do not message the owner about this:\n" + "\n".join(lines))


def flap_log_path() -> Path:
    p = cfg("flap_log") or ""
    return Path(config.expand(p)) if p else config.DATA / "watchdog-flaps.log"


def _log_flaps(states: dict) -> None:
    rows = []
    for key, e in states.items():
        for f in e.pop("new_flaps", []) or []:
            rows.append(json.dumps({"at": f["at"], "time": time.strftime("%Y-%m-%d %H:%M:%S",
                                                                       time.localtime(f["at"])),
                                    "project": key, "state": f["label"]}))
    if rows:
        try:
            with open(flap_log_path(), "a") as fh:
                fh.write("\n".join(rows) + "\n")
        except OSError:
            log.exception("watchdog: flap log not written")


def rows_now() -> dict[str, tuple[bool, str]]:
    from . import app_api
    return {t["project"]: classify(t) for t in app_api.thread_list() if t.get("kind") == "project" and t.get("project")}


def check(now: float | None = None, dry: bool = False) -> list[dict]:
    """One watchdog check. dry: report only (no state written, no alert). -> the alerts (dry: every bad project)."""
    now = now or time.time()
    rows = rows_now()
    if dry:
        return [{"project": k, "state": lbl} for k, (ok, lbl) in sorted(rows.items()) if not ok]
    states, alerts = step(db.kv_get(KV, {}) or {}, rows, now)
    _log_flaps(states)
    db.kv_set(KV, states)
    return alerts


# ---------------------------------------------------------------- HTTP probes (watchdog.http_probes)
KV_PROBES = "watchdog_probes"   # name -> {"fails", "alerted", "since"}


async def probe(url: str, timeout: float = 10) -> int:
    """HTTP status of url (0 = no answer). curl, so TLS/SNI behave like a browser's."""
    try:
        p = await asyncio.create_subprocess_exec("curl", "-s", "-o", "/dev/null", "-m", str(int(timeout)), "-w",
                                                 "%{http_code}", url, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), timeout + 5)
        return int((out or b"0").decode().strip()[-3:] or 0)
    except Exception:
        return 0


def probe_step(state: dict, name: str, code: int, ok_codes, now: float, need: int = 2) -> tuple[dict, str | None]:
    """(new state, alert text or None) for one probe result (pure): alert once after `need` failures in a row."""
    e = dict(state.get(name) or {"fails": 0, "alerted": False})
    if code in ok_codes:
        return {"fails": 0, "alerted": False}, None
    if not e["fails"]:
        e["since"] = now
    e["fails"] += 1
    if e["fails"] >= need and not e["alerted"]:
        e["alerted"] = True
        return e, f"{name} is not answering ({code or 'no answer'}, {e['fails']} probes in a row)"
    return e, None


async def probes_once(now: float | None = None) -> list[str]:
    now = now or time.time()
    st = db.kv_get(KV_PROBES, {}) or {}
    alerts = []
    for pr in cfg("http_probes") or []:
        name, url = pr.get("name") or pr.get("url"), pr.get("url")
        if not url:
            continue
        code = await probe(url, float(pr.get("timeout") or 10))
        st[name], al = probe_step(st, name, code, set(pr.get("ok") or [200]), now, int(pr.get("fails") or 2))
        if al:
            alerts.append(al)
    db.kv_set(KV_PROBES, st)
    return alerts


async def probe_loop(bot) -> None:
    if not cfg("http_probes"):
        return
    while True:
        try:
            alerts = await probes_once()
            if alerts:
                db.audit("aetheris", "watchdog_probe_alert", "; ".join(alerts)[:400])
                await bot.report_to_main("(system: status watchdog) " + "; ".join(alerts) + ". Look at it and fix "
                                         "it. Do not message the owner about this.", "normal")
        except Exception:
            log.exception("watchdog probes failed")
        await asyncio.sleep(60 * float(cfg("probe_minutes", 1) or 1))


async def loop(bot) -> None:
    if not cfg("enabled", True):
        return
    asyncio.get_running_loop().create_task(probe_loop(bot))
    await asyncio.sleep(60)
    while True:
        try:
            from . import hold
            alerts = check()
            if alerts and not hold.active():
                db.audit("aetheris", "watchdog_alert", ", ".join(f"{a['project']}={a['state']}" for a in alerts)[:400])
                await bot.report_to_main(alert_text(alerts, time.time()), "normal")
        except Exception:
            log.exception("watchdog check failed")
        await asyncio.sleep(60 * float(cfg("interval_minutes", 5) or 5))
