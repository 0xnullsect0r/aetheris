#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Claude Code PreToolUse hook for Aetheris workers: the guest-turn policy (docs/groups.md, "Enforcement").

Every worker session gets this hook through --settings (workers.py, Worker.hook_settings). While a worker's turn
answers a message from a group guest (origin guest:<id>@<gid> or guest_agent:<id>@<gid>), it blocks:
  - Edit / Write / MultiEdit / NotebookEdit and mutating shell commands (git commit, merge, rebase, reset, rm, mv,
    redirects into files, sed -i, ...) unless the request's `edit` permission is allow;
  - git push (tags too), gh pr create/merge, gh release, gh repo changes unless `push` is allow;
  - deploy scripts, release tags, ssh/scp/rsync to hosts, systemctl, docker/npm/cargo publishing unless `deploy`
    is allow;
  - mail and POST requests to the outside, and MCP tools of other servers, unless `outward` is allow;
  - always: the orchestrator's ssh, send_image, sunshine, memory_search, archive_search and aetheris_status
    tools, and any Pass access (pass, pass-cli, gopass, the pass session file).
An approval (request_approval, answered by the owner) gives a grant: `edit` for the rest of that turn, every other
action for one call. Outside guest turns it allows everything.

Fast path: a call that would never be blocked (Read, Grep, plain Bash, ...) is allowed without asking anything.
Only a call that could be blocked asks the backend (GET /turn-policy?worker=<id>).

Backend unreachable: the last answer for this worker is cached (/tmp/aetheris-hook-<worker>.json). If it said a
guest turn was running (or the cache is unreadable but exists), the call is blocked (fail closed); with no cache,
or a cache that said "not a guest turn", it is allowed (fail open: the owner's own work must not stop when the
backend restarts). Every answer from the backend refreshes the cache.

Stdlib only. Reads the hook JSON on stdin; prints a PreToolUse decision on stdout (exit 0) when it blocks.
The API address and token come from the worker's MCP config (--mcp-config <path>), never the command line.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

BUILTIN = {"answer": "allow", "edit": "ask", "push": "ask", "deploy": "ask", "outward": "deny", "spend": "deny",
           "new_work": "ask"}
NEVER = "never"
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
NEVER_TOOLS = {"mcp__aetheris__ssh", "mcp__aetheris__send_image", "mcp__aetheris__sunshine",
               "mcp__aetheris__memory_search", "mcp__aetheris__archive_search", "mcp__aetheris__aetheris_status",
               "mcp__aetheris__post_to_room"}   # a guest turn's reply already goes to its group, and only there
SAFE_MCP = {"mcp__aetheris__ask_human", "mcp__aetheris__tell_owner", "mcp__aetheris__request_approval",
            "mcp__aetheris__job_status"}

_S = r"(?:^|[\s;&|(`$])"     # start of a shell word
# start of a command (after ; && || | ( $( ` or a newline), with prefixes like sudo, env, VAR=x, xargs, time
_C = r"(?:^|[;&|(`\n]|\$\()\s*(?:(?:sudo|env|xargs|time|nohup|exec|command|builtin)\s+(?:-\S+\s+)*|\S+=\S*\s+)*"
PASS_RX = re.compile(_S + r"(?:pass-cli|gopass|pass\s+(?:show|ls|list|find|search|grep|insert|edit|generate|rm|mv|cp|"
                     r"git|otp|init))\b|PROTON_PASS|pass\.env\b|\.password-store|pass_vault", re.I)
PUSH_RX = re.compile(_C + r"(?:git\b[^;&|\n]*\bpush\b|gh\s+pr\s+(?:create|merge|close|reopen|edit|ready)\b|"
                     r"gh\s+release\b|gh\s+repo\s+(?:create|delete|edit|rename|archive|sync|fork)\b|"
                     r"gh\s+workflow\s+run\b|gh\s+api\b[^;&|\n]*(?:-X|--method)\s*(?:POST|PUT|PATCH|DELETE)\b)", re.I)
DEPLOY_RX = re.compile(_C + r"(?:(?:bash\s+|sh\s+)?[\w./-]*deploy[\w.-]*(?=\s|$|;|&|\|)|"
                       r"(?:npm|pnpm|yarn|bun|make|just|task|uv\s+run|poetry\s+run)\s+(?:run\s+)?[\w:.-]*deploy|"
                       r"git\b[^;&|\n]*\btag\b|ssh\s|scp\s|sftp\s|rsync\b[^;&|\n]*\s[\w.@-]+:|"
                       r"systemctl\s+(?:--user\s+)?(?:restart|stop|start|reload|enable|disable|kill)\b|"
                       r"docker\s+(?:push|login)\b|kubectl\s+(?:apply|delete|rollout|scale|set|edit|patch|replace)\b|"
                       r"helm\s+(?:install|upgrade|uninstall|rollback)\b|terraform\s+(?:apply|destroy|import)\b|"
                       r"ansible(?:-playbook)?\s|(?:npm|pnpm|yarn)\s+publish\b|cargo\s+publish\b|twine\s+upload\b|"
                       r"uv\s+publish\b|fly(?:ctl)?\s+deploy\b|vercel\b[^;&|\n]*--prod)", re.I)
EDIT_RX = re.compile(_C + r"(?:git\b[^;&|\n]*\b(?:commit|merge|rebase|cherry-pick|revert|am|apply|reset|restore|"
                     r"stash|clean)\b|git\s+(?:rm|mv)\s|git\s+checkout\s+--|sed\s+(?:-\w+\s+)*-\w*i|perl\s+-\w*i|"
                     r"tee\s|rm\s|mv\s|cp\s|touch\s|mkdir\s|rmdir\s|chmod\s|chown\s|ln\s|truncate\s|patch\s|dd\s)"
                     r"|\|\s*tee\s|(?<![0-9&>=<-])>>?\s*(?!/dev/null|&)[\"']?[\w./~$-]", re.I)
OUTWARD_RX = re.compile(_C + r"(?:sendmail|mailx?|mutt|msmtp|swaks)\s|"
                        r"\bcurl\b[^;&|\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--data\b|--data-\w+|\s-d\s|\s-F\s|"
                        r"--form\b|--upload-file|\s-T\s)|\bwget\b[^;&|\n]*--post", re.I)
LOCAL_RX = re.compile(r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])")


def classify(tool: str, inp: dict) -> list[str]:
    """The actions a tool call needs (subset of edit, push, deploy, outward, plus 'never'); [] = harmless."""
    tool = tool or ""
    inp = inp if isinstance(inp, dict) else {}
    if tool in NEVER_TOOLS:
        return [NEVER]
    if tool in EDIT_TOOLS:
        return ["edit"]
    if tool.startswith("mcp__"):
        if tool in SAFE_MCP or tool.startswith("mcp__aetheris__"):
            return []
        return ["outward"]   # another MCP server (a desktop, a SaaS): reaches outside the repo
    if tool != "Bash":
        return []
    cmd = str(inp.get("command") or "")
    out: list[str] = []
    if PASS_RX.search(cmd):
        return [NEVER]
    if EDIT_RX.search(cmd):
        out.append("edit")
    if PUSH_RX.search(cmd):
        out.append("push")
    if DEPLOY_RX.search(cmd):
        out.append("deploy")
    if OUTWARD_RX.search(cmd) and not LOCAL_RX.search(cmd):
        out.append("outward")
    return out


def decide(actions: list[str], policy: dict, owner: str = "the owner", tool: str = "") -> tuple[str, list, str]:
    """-> ("allow", [grants to consume], "") or ("deny", [blocked actions], reason)."""
    if not actions or not (policy or {}).get("origin"):
        return "allow", [], ""
    perms = {**BUILTIN, **(policy.get("permissions") or {})}
    grants = list(policy.get("grants") or [])
    use: list[str] = []
    for a in actions:
        if a == NEVER:
            return "deny", [a], (f"not available while answering a group guest: {tool or 'this'} is never used for "
                                 f"a guest's request ({owner} does that personally)")
        if perms.get(a) == "allow":
            continue
        if a in grants:
            use.append(a)
            continue
        return "deny", [a], f"needs {owner}'s approval: call request_approval ({a}={perms.get(a)} for this group request)"
    return "allow", use, ""


# ---------------------------------------------------------------- I/O
def _cfg(argv: list[str]) -> dict:
    env: dict = {}
    if "--mcp-config" in argv:
        try:
            with open(argv[argv.index("--mcp-config") + 1]) as f:
                env = (json.load(f).get("mcpServers") or {}).get("aetheris", {}).get("env") or {}
        except (OSError, ValueError, IndexError, AttributeError):
            env = {}
    api = env.get("AETHERIS_API_URL") or os.environ.get("AETHERIS_API_URL") or \
        f"http://127.0.0.1:{env.get('AETHERIS_API_PORT') or os.environ.get('AETHERIS_API_PORT') or '8787'}"
    return {"api": api.rstrip("/"), "token": env.get("AETHERIS_API_TOKEN") or os.environ.get("AETHERIS_API_TOKEN", ""),
            "worker": os.environ.get("AETHERIS_WORKER_ID") or env.get("AETHERIS_WORKER_ID") or "",
            "owner": env.get("AETHERIS_OWNER") or os.environ.get("AETHERIS_OWNER") or "the owner"}


def _req(cfg: dict, path: str, payload: dict | None = None, timeout: float = 6):
    h = {"Content-Type": "application/json"}
    if cfg["token"]:
        h["X-Aetheris-Token"] = cfg["token"]
    data = json.dumps(payload).encode() if payload is not None else None
    with urllib.request.urlopen(urllib.request.Request(cfg["api"] + path, data=data, headers=h), timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _cache_path(wid: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "", wid) or "unknown"
    return os.path.join(os.environ.get("AETHERIS_HOOK_CACHE") or tempfile.gettempdir(), f"aetheris-hook-{safe}.json")


def policy(cfg: dict) -> dict:
    """The worker's turn policy from the backend (cached); unreachable -> the fail-closed/open rule above."""
    path = _cache_path(cfg["worker"])
    try:
        p = _req(cfg, "/turn-policy?worker=" + urllib.parse.quote(cfg["worker"]))
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"origin": p.get("origin")}, f)
        except OSError:
            pass
        return p
    except (urllib.error.URLError, OSError, ValueError):
        if not os.path.exists(path):
            return {"origin": None}
        try:
            with open(path) as f:
                origin = json.load(f).get("origin")
        except (OSError, ValueError):
            origin = "unknown"
        if not origin:
            return {"origin": None}
        return {"origin": origin, "permissions": {k: ("deny" if v != "allow" else "allow") for k, v in BUILTIN.items()},
                "grants": [], "unreachable": True}


def deny_json(reason: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}})


def run(event: dict, cfg: dict) -> tuple[str, str]:
    """One hook call. -> ("allow" | "deny", reason)."""
    tool = str(event.get("tool_name") or "")
    inp = event.get("tool_input") or {}
    actions = classify(tool, inp)
    if not actions or not cfg["worker"]:
        return "allow", ""
    pol = policy(cfg)
    decision, acts, reason = decide(actions, pol, cfg["owner"], tool)
    if decision == "allow":
        for a in acts:   # approval grants: each is used (edit holds for the turn, the backend knows)
            try:
                _req(cfg, "/turn-policy/consume", {"worker": cfg["worker"], "action": a})
            except (urllib.error.URLError, OSError, ValueError):
                return "deny", f"needs {cfg['owner']}'s approval: call request_approval (the {a} approval was used up)"
        return "allow", ""
    if pol.get("unreachable"):
        reason += " (the policy service is unreachable; try again in a minute)"
    detail = (str(inp.get("command") or inp.get("file_path") or "") if isinstance(inp, dict) else "")[:200]
    try:
        _req(cfg, "/turn-policy/blocked", {"worker": cfg["worker"], "tool": tool, "actions": acts, "reason": reason,
                                           "detail": detail}, timeout=4)
    except (urllib.error.URLError, OSError, ValueError):
        pass
    return "deny", reason


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(event, dict):
        return 0
    decision, reason = run(event, _cfg(argv))
    if decision == "deny":
        print(deny_json(reason))
    return 0


if __name__ == "__main__":
    sys.exit(main())
