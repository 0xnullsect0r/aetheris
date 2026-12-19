"""Home Assistant client that runs where the token is injected (the worker host, under `pass-cli run`).

Standard library only: aetheris.home sends this file's source and one JSON spec; it prints compact text and never
the token (HA_TOKEN in the environment; pass-cli also masks it). Talks to the REST API: /api/states,
/api/services/<domain>/<service>, /api/template (areas, devices), /api/history/period, /api/logbook,
/api/conversation/process (Assist).

Safety: locks, alarm panels, garage/gate/door covers and anything that opens, unlocks or disarms need
spec.confirm=true (set only after the owner agreed in chat); otherwise nothing is called.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

CONFIRM_DOMAINS = {"lock", "alarm_control_panel"}
RISKY_COVER_CLASSES = {"garage", "gate", "door"}
RISKY_SERVICE = re.compile(r"unlock|open|disarm", re.I)
RISKY_TEXT = re.compile(r"\b(unlock|open|disarm|garage|gate|alarm off)\b", re.I)
SUMMARY_DOMAINS = ("light", "switch", "fan", "climate", "cover", "lock", "alarm_control_panel", "media_player")

AREAS_TPL = ("{% set ns = namespace(l=[]) %}{% for a in areas() %}{% for e in area_entities(a) %}"
             "{% set ns.l = ns.l + [[e, area_name(a)]] %}{% endfor %}{% endfor %}"
             "{{ {'areas': areas()|map('area_name')|list, 'map': ns.l}|tojson }}")
DEVICES_TPL = ("{% set ns = namespace(l=[]) %}{% for a in areas() %}{% for d in area_devices(a) %}"
               "{% set ns.l = ns.l + [[device_attr(d, 'name_by_user') or device_attr(d, 'name'), area_name(a), "
               "device_attr(d, 'manufacturer') or '', device_attr(d, 'model') or '']] %}{% endfor %}{% endfor %}"
               "{{ ns.l|tojson }}")


class HAError(Exception):
    pass


class Client:
    def __init__(self, urls: list[str], token: str, timeout: float = 20):
        self.urls = [u.rstrip("/") for u in urls if u]
        self.token, self.timeout = token, timeout

    def req(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        last = None
        for base in self.urls:                     # the public URL first, the LAN one if it can't be reached
            r = urllib.request.Request(base + path, data=data, method=method, headers={
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    try:
                        return json.loads(raw)
                    except ValueError:
                        return raw
            except urllib.error.HTTPError as e:     # HA answered: no point trying the other URL
                raise HAError(f"HTTP {e.code} {e.reason} for {method} {path}: "
                              f"{e.read().decode('utf-8', 'replace')[:200]}") from None
            except (urllib.error.URLError, OSError) as e:
                last = e
        raise HAError(f"Home Assistant unreachable ({', '.join(self.urls)}): {last}")

    def states(self) -> list[dict]:
        return self.req("GET", "/api/states")

    def template(self, tpl: str):
        out = self.req("POST", "/api/template", {"template": tpl})
        return json.loads(out) if isinstance(out, str) else out


# ---------------------------------------------------------------- formatting helpers
def name_of(s: dict) -> str:
    return s.get("attributes", {}).get("friendly_name") or s["entity_id"]


def value_of(s: dict) -> str:
    a = s.get("attributes", {})
    v = s.get("state", "")
    unit = a.get("unit_of_measurement")
    return f"{v} {unit}" if unit and v not in ("unknown", "unavailable") else v


def parse_filter(f: str) -> dict:
    """'area=kitchen domain=light name=lamp' (any subset; bare words = name). Keys: area, domain, name, state."""
    out: dict = {}
    for tok in re.findall(r'(\w+=(?:"[^"]*"|\S+)|"[^"]*"|\S+)', f or ""):
        if "=" in tok and tok.split("=", 1)[0] in ("area", "domain", "name", "state"):
            k, v = tok.split("=", 1)
            out[k] = v.strip('"').lower()
        elif tok.lower() != "devices":
            out["name"] = (out.get("name", "") + " " + tok.strip('"')).strip().lower()
    return out


def cap(lines: list[str], max_lines: int, what: str = "more") -> list[str]:
    if len(lines) > max_lines:
        return lines[:max_lines] + [f"... {len(lines) - max_lines} {what} (narrow the filter)"]
    return lines


# ---------------------------------------------------------------- actions
def areas_map(c: Client) -> tuple[list[str], dict[str, str]]:
    d = c.template(AREAS_TPL)
    return d.get("areas", []), {e: a for e, a in d.get("map", [])}


def act_list(c: Client, spec: dict) -> str:
    f = spec.get("filter") or ""
    flt = parse_filter(f)
    areas, amap = areas_map(c)
    if re.search(r"\bdevices\b", f, re.I):
        devs = c.template(DEVICES_TPL)
        rows = [d for d in devs if not flt.get("area") or flt["area"] in (d[1] or "").lower()]
        rows = [d for d in rows if not flt.get("name") or flt["name"] in (d[0] or "").lower()]
        lines = [f"{d[0]} | {d[1]}" + (f" | {d[2]} {d[3]}".rstrip() if d[2] or d[3] else "") for d in rows]
        return f"{len(rows)} devices:\n" + "\n".join(cap(lines, spec.get("max_lines", 60)))
    states = c.states()
    if not flt:
        per: dict[str, dict[str, int]] = {}
        for s in states:
            a = amap.get(s["entity_id"], "(no area)")
            dom = s["entity_id"].split(".")[0]
            per.setdefault(a, {}).setdefault(dom, 0)
            per[a][dom] += 1
        lines = [f"{a}: " + ", ".join(f"{n} {d}" for d, n in sorted(per.get(a, {}).items(), key=lambda x: -x[1])[:8])
                 for a in areas + (["(no area)"] if "(no area)" in per else [])]
        return f"{len(areas)} areas, {len(states)} entities (filter: area=, domain=, name=, devices):\n" + "\n".join(lines)
    rows = []
    for s in states:
        eid = s["entity_id"]
        if flt.get("domain") and eid.split(".")[0] != flt["domain"]:
            continue
        if flt.get("area") and flt["area"] not in amap.get(eid, "").lower():
            continue
        if flt.get("name") and flt["name"] not in (eid + " " + name_of(s)).lower():
            continue
        if flt.get("state") and s.get("state", "").lower() != flt["state"]:
            continue
        rows.append(f"{eid} | {name_of(s)} | {value_of(s)}" + (f" | {amap[eid]}" if eid in amap else ""))
    return f"{len(rows)} entities:\n" + "\n".join(cap(sorted(rows), spec.get("max_lines", 60)))


def act_state(c: Client, spec: dict) -> str:
    eid = spec["entity"]
    s = c.req("GET", f"/api/states/{eid}")
    attrs = {k: v for k, v in s.get("attributes", {}).items() if k not in ("friendly_name", "icon", "entity_picture",
                                                                          "supported_features", "attribution")}
    a = json.dumps(attrs, default=str, separators=(",", ":"))
    return (f"{eid} ({name_of(s)}): {value_of(s)} since {s.get('last_changed', '')[:19]}"
            + (f"\nattributes: {a[:1500]}" if attrs else ""))


def targets(spec: dict, data: dict) -> list[str]:
    t = data.get("entity_id", spec.get("entity") or [])
    return [t] if isinstance(t, str) else list(t)


def needs_confirm(c: Client, domain: str, service: str, ents: list[str], data: dict) -> str | None:
    """Why this call needs the owner's explicit OK, or None."""
    if domain in CONFIRM_DOMAINS or any(e.split(".")[0] in CONFIRM_DOMAINS for e in ents):
        return f"{domain}.{service} acts on a lock or alarm panel"
    if RISKY_SERVICE.search(service):
        return f"{domain}.{service} opens, unlocks or disarms"
    covers = [e for e in ents if e.startswith("cover.")]
    if domain == "cover" and not covers:
        return "a cover call without explicit cover entities could reach a garage door or gate"
    for e in covers:
        cls = c.req("GET", f"/api/states/{e}").get("attributes", {}).get("device_class", "")
        if cls in RISKY_COVER_CLASSES or re.search(r"garage|gate", e):
            return f"{e} is a {cls or 'garage/gate'} cover"
    return None


def act_call(c: Client, spec: dict) -> str:
    svc = spec.get("service") or ""
    if "." not in svc:
        return "ERROR: service must be domain.service, e.g. light.turn_on"
    domain, service = svc.split(".", 1)
    data = dict(spec.get("data") or {})
    if spec.get("entity") and "entity_id" not in data:
        data["entity_id"] = spec["entity"]
    why = needs_confirm(c, domain, service, targets(spec, data), data)
    if why and not spec.get("confirm"):
        return (f"NOT CALLED: {why}. Ask the owner first; after they agree in chat, call again with "
                "confirm=true.")
    out = c.req("POST", f"/api/services/{domain}/{service}", data)
    changed = out if isinstance(out, list) else []
    lines = [f"{s['entity_id']} = {value_of(s)}" for s in changed if isinstance(s, dict) and "entity_id" in s]
    return f"called {svc}" + (" (confirmed)" if why else "") + (": " + "; ".join(cap(lines, 20)) if lines else
                                                                    " (no state changed yet)")


def act_assist(c: Client, spec: dict) -> str:
    text = spec.get("text") or ""
    if RISKY_TEXT.search(text) and not spec.get("confirm"):
        return ("NOT SENT: that Assist request could open, unlock or disarm something. Ask the owner first; after they "
                "agree in chat, send again with confirm=true.")
    out = c.req("POST", "/api/conversation/process", {"text": text})
    sp = (((out or {}).get("response") or {}).get("speech") or {}).get("plain", {}).get("speech", "")
    return f"Assist: {sp or json.dumps(out)[:500]}"


def act_history(c: Client, spec: dict) -> str:
    eid = spec["entity"]
    hours = max(1, min(int(spec.get("hours") or 24), 24 * 14))
    start = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    hist = c.req("GET", f"/api/history/period/{start}?filter_entity_id={eid}&minimal_response&no_attributes")
    rows = (hist or [[]])[0] if hist else []
    changes = [f"{(r.get('last_changed') or '')[5:16].replace('T', ' ')} {r.get('state')}" for r in rows]
    log = c.req("GET", f"/api/logbook/{start}?entity={eid}") or []
    lb = [f"{(e.get('when') or '')[5:16].replace('T', ' ')} {e.get('message') or e.get('state') or ''}"
          + (" (by a user)" if e.get("context_user_id") else "") for e in log]
    out = [f"{eid}, last {hours} h: {len(changes)} state records (UTC)"] + changes[-40:]
    if lb:
        out += [f"logbook ({len(lb)}):"] + lb[-20:]
    return "\n".join(out)


def act_scenes(c: Client, spec: dict) -> str:
    rows = [f"{s['entity_id']} | {name_of(s)}" for s in c.states() if s["entity_id"].startswith("scene.")]
    return f"{len(rows)} scenes:\n" + "\n".join(cap(sorted(rows), 80))


def act_scene(c: Client, spec: dict) -> str:
    eid = spec.get("entity") or ""
    if not eid.startswith("scene."):
        eid = "scene." + eid
    c.req("POST", "/api/services/scene/turn_on", {"entity_id": eid})
    return f"activated {eid}"


def act_summary(c: Client, spec: dict) -> str:
    states = c.states()
    _, amap = areas_map(c)
    out = []
    people = [f"{name_of(s)} {s['state']}" for s in states if s["entity_id"].startswith("person.")]
    if people:
        out.append("people: " + ", ".join(people))
    for s in states:
        if s["entity_id"].startswith("weather."):
            a = s.get("attributes", {})
            out.append(f"weather: {s['state']}, {a.get('temperature')}{a.get('temperature_unit', '')}")
            break
    for s in states:
        if s["entity_id"].startswith("alarm_control_panel."):
            out.append(f"alarm {name_of(s)}: {s['state']}")
    locks = [f"{name_of(s)} {s['state']}" for s in states if s["entity_id"].startswith("lock.")]
    if locks:
        out.append("locks: " + ", ".join(locks))
    on: dict[str, list[str]] = {}
    for s in states:
        dom = s["entity_id"].split(".")[0]
        st = s.get("state")
        if (dom in ("light", "switch", "fan") and st == "on") or (dom == "media_player" and st == "playing") or \
                (dom == "cover" and st in ("open", "opening")):
            on.setdefault(amap.get(s["entity_id"], "(no area)"), []).append(
                f"{name_of(s)}" + (f" {st}" if dom in ("media_player", "cover") else ""))
    for s in states:
        if s["entity_id"].startswith("climate."):
            a = s.get("attributes", {})
            out.append(f"climate {name_of(s)}: {s['state']}, {a.get('current_temperature')} now, target "
                       f"{a.get('temperature')}")
    temps: dict[str, list[float]] = {}
    for s in states:
        a = s.get("attributes", {})
        if s["entity_id"].startswith("sensor.") and a.get("device_class") in ("temperature", "humidity"):
            try:
                temps.setdefault(f"{amap.get(s['entity_id'], '')}|{a['device_class']}|{a.get('unit_of_measurement', '')}",
                                 []).append(float(s["state"]))
            except (TypeError, ValueError):
                pass
    if on:
        out.append("on/open: " + "; ".join(f"{a}: {', '.join(v[:6])}" + (f" +{len(v) - 6}" if len(v) > 6 else "")
                                            for a, v in sorted(on.items())))
    else:
        out.append("on/open: nothing")
    env = [f"{k.split('|')[0] or 'house'} {k.split('|')[1][:4]} {sum(v) / len(v):.1f}{k.split('|')[2]}"
           for k, v in sorted(temps.items()) if v]
    if env:
        out.append("sensors: " + ", ".join(cap(env, 16, "more")))
    unavailable = sum(1 for s in states if s.get("state") == "unavailable")
    out.append(f"{len(states)} entities, {unavailable} unavailable")
    return "\n".join(out)


ACTIONS = {"list": act_list, "state": act_state, "call": act_call, "assist": act_assist, "history": act_history,
           "scenes": act_scenes, "scene": act_scene, "summary": act_summary}


def run(spec: dict, token: str) -> str:
    c = Client(spec.get("urls") or [], token, float(spec.get("timeout") or 20))
    try:
        out = ACTIONS[spec["action"]](c, spec)
    except HAError as e:
        out = f"ERROR: {e}"
    except KeyError as e:
        out = f"ERROR: missing {e}"
    mx = int(spec.get("max_chars") or 4000)
    return out if len(out) <= mx else out[:mx - 40] + "\n…[cut; narrow the request]"


if __name__ == "__main__":
    tok = os.environ.get("HA_TOKEN", "")
    if not tok:
        print("ERROR: no HA_TOKEN in the environment (the Pass item/field reference is wrong?)")
        sys.exit(0)
    print(run(json.loads(sys.argv[1]), tok))
