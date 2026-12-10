"""Sunshine / Moonlight game-stream control on the worker host (config: sunshine).

Sunshine's web API is usually bound to localhost on the streaming machine, so calls run curl there over
host.sh. Basic auth: sunshine.user plus the password read from sunshine.password_file on that machine.
"""
import shlex

from . import config, host


def _api() -> str:
    return (config.get("sunshine.api_url") or "https://localhost:47990").rstrip("/")


async def call(method: str, path: str, body: str = "") -> str:
    path = "/" + path.lstrip("/")
    pw_file = config.get("sunshine.password_file") or "~/.config/sunshine/password.txt"
    pw_file = ("~/" + shlex.quote(pw_file[2:])) if pw_file.startswith("~/") else shlex.quote(pw_file)
    user = shlex.quote(str(config.get("sunshine.user") or "sunshine"))
    parts = [f"U={user}; P=$(cat {pw_file})", "curl", "-sk", "-u", '"$U:$P"', "-X", shlex.quote(method.upper())]
    if body:
        parts += ["-H", "'Content-Type: application/json'", "--data", shlex.quote(body)]
    parts.append(shlex.quote(f"{_api()}{path}"))
    cmd = parts[0] + "; " + " ".join(parts[1:])
    rc, out = await host.sh(cmd, 30)
    return out.strip()[:6000] or f"(exit {rc}, no output)"


async def status() -> str:
    return await call("GET", "/api/apps")


async def restart() -> str:
    units = [u for u in (config.get("sunshine.units") or []) if u] or ["sunshine"]
    q = [shlex.quote(u) for u in units]
    cmd = " || ".join(f"systemctl --user restart {u} 2>/dev/null" for u in q)
    rc, out = await host.sh(f"{{ {cmd}; }}; sleep 2; systemctl --user is-active {' '.join(q)} 2>/dev/null | head -1",
                            40)
    return out.strip() or f"(exit {rc})"


async def wake_display() -> str:
    """Software attempts to bring the display back when Moonlight can't connect (display asleep): DPMS on
    (KDE kscreen-doctor) and restart Sunshine so its encoder probe sees an output again. If the compositor has
    zero outputs because the monitor is physically off, this reports that and it needs a hardware nudge."""
    env = ("export XDG_RUNTIME_DIR=/run/user/$(id -u); "
           "eval $(systemctl --user show-environment | grep -E '^(WAYLAND_DISPLAY|DISPLAY|DBUS_SESSION_BUS_ADDRESS)=' "
           "| sed 's/^/export /'); ")
    rc, out = await host.sh(
        env + "kscreen-doctor --dpms on 2>&1 | tail -2; echo ---; "
        "kscreen-doctor -o 2>&1 | grep -iE 'output|enabled|modes' | head -8", 30)
    r = await restart()
    return f"display:\n{out.strip()}\n---\nsunshine restart: {r}"
