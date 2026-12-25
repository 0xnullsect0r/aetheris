"""SSH reach into the owner's machines (config: ssh.hosts).

The key (ssh.key, default ~/.ssh/aetheris_master) lives on the brain host and is authorized on every host.
The brain calls run() directly; builders reach the same thing through the aetheris MCP `ssh` tool, which
posts to the API and runs here. Every call is logged to the audit table (and surfaced in #audit).
"""
import asyncio
import shlex

from . import config, db


def key() -> str:
    return str(config.local(config.get("ssh.key") or "~/.ssh/aetheris_master"))


def hosts() -> dict[str, tuple]:
    """alias -> (user, address, port) from config ssh.hosts (only when ssh.enabled)."""
    if not config.enabled("ssh"):
        return {}
    out = {}
    for name, h in (config.get("ssh.hosts") or {}).items():
        if isinstance(h, dict) and h.get("address"):
            out[str(name)] = (h.get("user") or "root", str(h["address"]), int(h.get("port") or 22))
    return out


def describe() -> str:
    """'alias=description' list for prompts and tool descriptions."""
    parts = []
    for name, h in (config.get("ssh.hosts") or {}).items() if config.enabled("ssh") else []:
        d = (h or {}).get("description") or ""
        parts.append(f"{name}" + (f" ({d})" if d else ""))
    return ", ".join(parts)


def known() -> str:
    return ", ".join(sorted(hosts())) or "(none configured)"


async def run(host: str, command: str, timeout: int = 120, audit: bool = True) -> str:
    ent = hosts().get(host)
    if not ent:
        return f"ERROR: unknown host '{host}'. Known: {known()}."
    user, addr = ent[0], ent[1]
    port = ent[2]
    if audit:  # the proactive loop's reachability probes are not logged
        db.audit("aetheris", "ssh", f"{host}({user}@{addr}:{port}): {command[:400]}")
    from .host import abort_soon, killable
    prefix = ["ssh", "-i", key(), "-p", str(port), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
              "-o", "ConnectTimeout=12", f"{user}@{addr}"]
    wrapped, kill_cmd = killable(command)   # an abort (Stop, timeout) kills the command on the host too
    argv = prefix + [wrapped]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        abort_soon(prefix, kill_cmd)
        proc.kill()
        return f"(timed out after {timeout}s on {host})"
    except asyncio.CancelledError:
        if proc and proc.returncode is None:
            abort_soon(prefix, kill_cmd)
            proc.kill()
        raise
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"
    text = out.decode(errors="replace")
    if len(text) > 7000:
        text = text[:3000] + "\n…[truncated]…\n" + text[-3500:]
    return f"exit {proc.returncode} [{host} {addr}]\n{text}"


async def scp_to(host: str, local_path: str, remote_path: str, timeout: int = 180) -> str:
    """Copy a local file (on the brain host) to a host."""
    ent = hosts().get(host)
    if not ent:
        return f"ERROR: unknown host '{host}'. Known: {known()}"
    user, addr = ent[0], ent[1]
    port = ent[2]
    db.audit("aetheris", "scp", f"{host}: {local_path} -> {remote_path}")
    argv = ["scp", "-i", key(), "-P", str(port), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            local_path, f"{user}@{addr}:{shlex.quote(remote_path)}"]
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return f"(timed out)"
    return f"exit {proc.returncode}\n{out.decode(errors='replace')[:2000]}"
