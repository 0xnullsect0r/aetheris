"""Offline: Home Assistant through the device tool's ha_* actions. ha_remote against a fake HA (REST): areas,
filtered entities, state, summary, history, scenes, service calls; locks/alarms/garage covers/open-unlock-disarm
refused without confirm; the LAN URL as fallback; the token never printed. home.call runs the client through
pass_vault.run_with_secrets with the token reference (the brain never holds the token)."""
import asyncio
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, ha_remote, home  # noqa: E402
from aetheris.brain import GROUPED  # noqa: E402

TOKEN = "fake"  # test value; not a real token
STATES = [
    {"entity_id": "light.kitchen", "state": "on", "attributes": {"friendly_name": "Kitchen Light"}, "last_changed": "2026-12-18T10:00:00"},
    {"entity_id": "light.bed", "state": "off", "attributes": {"friendly_name": "Bed Lamp"}},
    {"entity_id": "sensor.kitchen_temp", "state": "21.5", "attributes": {"friendly_name": "Kitchen Temp", "unit_of_measurement": "°C", "device_class": "temperature"}},
    {"entity_id": "lock.front", "state": "locked", "attributes": {"friendly_name": "Front Door"}},
    {"entity_id": "cover.garage", "state": "closed", "attributes": {"friendly_name": "Garage", "device_class": "garage"}},
    {"entity_id": "cover.blinds", "state": "open", "attributes": {"friendly_name": "Blinds", "device_class": "blind"}},
    {"entity_id": "scene.movie", "state": "unknown", "attributes": {"friendly_name": "Movie"}},
    {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
]
CALLS = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send({"message": "unauthorized"}, 401)
        p = self.path
        if p == "/api/states":
            return self._send(STATES)
        if p.startswith("/api/states/"):
            e = p.rsplit("/", 1)[1]
            return self._send(next(s for s in STATES if s["entity_id"] == e))
        if p.startswith("/api/history/period/"):
            return self._send([[{"state": "20.0", "last_changed": "2026-12-18T08:00:00"},
                                {"state": "21.5", "last_changed": "2026-12-18T09:00:00"}]])
        if p.startswith("/api/logbook/"):
            return self._send([{"when": "2026-12-18T09:00:00", "message": "changed to 21.5"}])
        self._send({}, 404)

    def do_POST(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send({"message": "unauthorized"}, 401)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path == "/api/template":
            t = body["template"]
            if "area_devices" in t:
                return self._send([["Hue Bridge", "Kitchen", "Signify", "BSB002"]])
            return self._send({"areas": ["Kitchen", "Bedroom"], "map": [["light.kitchen", "Kitchen"],
                               ["sensor.kitchen_temp", "Kitchen"], ["light.bed", "Bedroom"]]})
        if self.path.startswith("/api/services/"):
            CALLS.append((self.path, body))
            return self._send([{"entity_id": body.get("entity_id", "x.y"), "state": "on", "attributes": {}}])
        if self.path == "/api/conversation/process":
            return self._send({"response": {"speech": {"plain": {"speech": "Turned on the light"}}}})
        self._send({}, 404)


def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def run(action, **kw):
    srv, url = server()
    try:
        return ha_remote.run({"action": action, "urls": ["http://127.0.0.1:1", url], "timeout": 3, **kw}, TOKEN)
    finally:
        srv.shutdown()


def test_reads():
    out = run("list")                                  # also: the unreachable first URL falls back to the LAN one
    assert out.startswith("2 areas, 8 entities") and "Kitchen: 1 light, 1 sensor" in out
    out = run("list", filter="area=kitchen domain=light")
    assert out.splitlines() == ["1 entities:", "light.kitchen | Kitchen Light | on | Kitchen"]
    assert "Hue Bridge | Kitchen | Signify BSB002" in run("list", filter="devices")
    assert run("state", entity="sensor.kitchen_temp").startswith("sensor.kitchen_temp (Kitchen Temp): 21.5 °C")
    s = run("summary")
    assert "people: Alex home" in s and "locks: Front Door locked" in s and "Kitchen: Kitchen Light" in s
    assert "Kitchen temp 21.5°C" in s
    h = run("history", entity="sensor.kitchen_temp", hours=6)
    assert "2 state records" in h and "12-18 09:00 21.5" in h and "changed to 21.5" in h
    assert "scene.movie | Movie" in run("scenes")
    assert TOKEN not in out + s + h


def test_calls_and_confirm():
    CALLS.clear()
    assert run("call", service="light.turn_on", entity="light.bed", data={"brightness": 120}).startswith(
        "called light.turn_on: light.bed = on")
    assert CALLS[-1] == ("/api/services/light/turn_on", {"brightness": 120, "entity_id": "light.bed"})
    n = len(CALLS)
    for kw in ({"service": "lock.unlock", "entity": "lock.front"}, {"service": "cover.open_cover", "entity": "cover.garage"},
               {"service": "cover.close_cover", "entity": "cover.garage"}, {"service": "cover.close_cover"},
               {"service": "alarm_control_panel.alarm_disarm", "entity": "alarm_control_panel.home"}):
        out = run("call", **kw)
        assert out.startswith("NOT CALLED") and "confirm=true" in out, (kw, out)
    assert len(CALLS) == n                                                 # nothing reached Home Assistant
    assert run("call", service="cover.close_cover", entity="cover.blinds").startswith("called")
    assert "(confirmed)" in run("call", service="lock.unlock", entity="lock.front", confirm=True)
    assert run("assist", text="unlock the front door").startswith("NOT SENT")
    assert run("assist", text="turn on the kitchen light") == "Assist: Turned on the light"
    assert run("scene", entity="movie") == "activated scene.movie"


def test_spec_validation_and_brain_mapping():
    config.C["home_assistant"] = {"enabled": True, "url": "https://ha.example", "lan_url": "", "token_ref": "pass://V/I/password"}
    assert home.spec_for("state", {"entity": "nope"}).startswith("ERROR")
    assert home.spec_for("call", {"service": "light"}).startswith("ERROR")
    assert home.spec_for("call", {"service": "light.turn_on", "data": "[1]"}).startswith("ERROR")
    s = home.spec_for("history", {"entity": "sensor.x", "filter": "hours=6"})
    assert s["hours"] == 6 and s["urls"] == ["https://ha.example"]
    name, inp = GROUPED["device"]({"action": "ha_call", "service": "light.turn_on", "entity": "light.a", "data": "{}",
                                   "command": "", "confirm": False})
    assert name == "home_assistant" and inp["action"] == "call" and inp["service"] == "light.turn_on"
    assert GROUPED["device"]({"action": "ha_assist", "command": "hello"})[1]["text"] == "hello"


def test_call_goes_through_pass_and_the_command_runs():
    srv, url = server()
    config.C["home_assistant"] = {"enabled": True, "url": url, "lan_url": "", "token_ref": "pass://V/HA token/password",
                                  "timeout_seconds": 3}
    config.C.setdefault("secrets_vault", {})["provider"] = "proton-pass"
    from aetheris import pass_vault
    seen = {}

    async def fake(command, refs, reason, timeout=120):
        seen.update(refs=refs, reason=reason)
        assert TOKEN not in command
        r = subprocess.run(["bash", "-c", command], capture_output=True, text=True, env={**os.environ, "HA_TOKEN": TOKEN})
        return f"exit {r.returncode}\n{r.stdout}{r.stderr}"
    real = pass_vault.run_with_secrets
    pass_vault.run_with_secrets = fake
    try:
        out = asyncio.run(home.call("state", {"entity": "light.kitchen"}))
    finally:
        pass_vault.run_with_secrets = real
        srv.shutdown()
    assert out.startswith("light.kitchen (Kitchen Light): on"), out
    assert seen["refs"] == {"HA_TOKEN": "pass://V/HA token/password"} and "state light.kitchen" in seen["reason"]
