"""Share: publishing files and documents on the owner's Share server, through the brain's `share` tool.

The client (`share-launch`, the `share` repository's CLI + MCP server in one file) runs on the host where pass-cli runs
(secrets_vault.local: the brain's host), inside `pass-cli run`, which injects the Share API token from the vault
(share.token_ref) as SHARE_TOKEN and masks it. The token never enters this process. Only the brain publishes;
builders never get the token (they tell the brain a file path instead).
"""
from __future__ import annotations

import base64
import json
import re
import shlex

from . import config, db

ACTIONS = ("publish", "list", "get", "delete", "restore", "comments", "stats", "check")
VISIBILITY = ("public", "unlisted", "password")


def cfg(key: str, default=None):
    return config.get(f"share.{key}", default)


def enabled() -> bool:
    return bool(cfg("enabled")) and bool(cfg("token_ref"))


def _q(x) -> str:
    return shlex.quote(str(x))


def argv(action: str, inp: dict) -> list[str] | str:
    """The share CLI arguments for one tool call, or an error string. inp: paths, content, filename, title,
    visibility, password, expires, slug, query, item."""
    g = lambda k: (inp.get(k) or "").strip()  # noqa: E731
    if action not in ACTIONS:
        return f"ERROR: unknown share action {action!r}"
    if action == "check":
        return ["token", "check"]
    if action == "list":
        return ["ls"] + ([g("query")] if g("query") else []) + ["--limit", "30"]
    if action in ("get", "delete", "restore", "stats"):
        if not g("item"):
            return f"ERROR: {action} needs item (an id or URL; see action=list)"
        return [{"get": "get", "delete": "rm", "restore": "restore", "stats": "stats"}[action], g("item")]
    if action == "comments":
        return ["comments"] + ([g("item")] if g("item") else [])
    # publish
    paths = [p.strip() for p in re.split(r"[\n,]", g("paths")) if p.strip()]
    if not paths and not g("content"):
        return "ERROR: publish needs paths (files or a directory on the publishing host) or content + filename"
    if g("content") and not g("filename"):
        return "ERROR: inline content needs a filename (its extension decides how it is shown)"
    vis = g("visibility") or cfg("default_visibility") or "unlisted"
    if vis not in VISIBILITY:
        return "ERROR: visibility must be public, unlisted or password"
    out = ["put", *paths, "--visibility", vis, "--json"]
    for k, flag in (("title", "--title"), ("expires", "--expires"), ("slug", "--slug")):
        if g(k):
            out += [flag, g(k)]
    if vis == "password" and g("password"):
        out += ["--password", g("password")]
    return out


def command(args: list[str], inp: dict) -> str:
    """The shell command for pass_vault.run_with_secrets: inline content goes to a temp file first."""
    cmd = cfg("command") or "share-launch"
    env = f"SHARE_URL={_q(cfg('url'))} " if cfg("url") else ""
    run = f"{env}{cmd} " + " ".join(_q(a) for a in args)
    content = inp.get("content") or ""
    if args[:1] == ["put"] and content:
        name = re.sub(r"[^\w.-]+", "_", (inp.get("filename") or "content.txt").strip())[:80] or "content.txt"
        b64 = base64.b64encode(content.encode()).decode()
        return (f"d=$(mktemp -d) && printf %s {b64} | base64 -d > \"$d\"/{_q(name)} && "
                f"{run} \"$d\"/{_q(name)}; rc=$?; rm -rf \"$d\"; exit $rc")
    return run


def summarize(action: str, out: str) -> str:
    """put --json -> a compact answer (URL first); everything else as the CLI printed it."""
    if action != "publish":
        return out.strip()[:4000]
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        return out.strip()[:2000]
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return out.strip()[:2000]
    item = d.get("item") if isinstance(d.get("item"), dict) else d
    url = item.get("url") or item.get("page_url") or d.get("url")
    bits = [f"published: {url}"] if url else ["published"]
    for k in ("download_url", "id", "visibility", "expires_at", "sha256"):
        v = item.get(k) or d.get(k)
        if v:
            bits.append(f"{k}: {v}")
    pw = d.get("password") or item.get("password")
    if pw:
        bits.append("password: (generated; send it to the owner by DM only, never in a public place) " + str(pw))
    return "\n".join(bits)


async def call(action: str, inp: dict) -> str:
    if not enabled():
        return "ERROR: Share isn't configured (share.enabled and share.token_ref in config.yaml)."
    args = argv(action, inp)
    if isinstance(args, str):
        return args
    from . import pass_vault
    if not pass_vault.enabled():
        return "ERROR: Share needs the Proton Pass integration (secrets_vault.provider) for its token."
    what = f"{action} " + " ".join(a for a in args[1:3] if not a.startswith("--"))
    db.audit("aetheris", "share", what[:300])
    out = await pass_vault.run_with_secrets(command(args, inp), {"SHARE_TOKEN": cfg("token_ref")},
                                            f"Share: {what}"[:200], timeout=int(cfg("timeout_seconds") or 600))
    if out.startswith("exit 0\n"):
        return summarize(action, out[7:])
    return out
