"""The brain on the owner's Claude subscription instead of the API (brain.backend: subscription).

Each brain turn runs through the Claude Agent SDK (Claude Code under the hood), logged in with the owner's
subscription (CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`, or an existing `claude` login). Aetheris's own
tools are exposed in-process as an SDK MCP server and run through the same guards as the API path
(Brain._checked_tool: fact-check, worker-echo); the final reply gets the same answer-first / fact-check / echo
nudges, sent as follow-up messages in the same session. One resumable Claude Code session per conversation key
(kv sub_sessions); Claude Code compacts it itself. Every exchange is mirrored into Aetheris's own history, so an
API turn (fallback) still has the context.

When the subscription can't serve a turn (usage limit, auth, CLI missing) Unavailable is raised and the brain
falls back to the API path (brain.fallback_to_api, default on), within the API spend cap.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import time
import types
from pathlib import Path

from . import config, db

log = logging.getLogger("aetheris.sub_brain")

LIMIT_RX = re.compile(r"usage limit|hit your (?:weekly|session|5-hour|daily)?\s*limit|limit (?:reached|resets)|"
                      r"rate.?limit|resets \d|overloaded|credit balance|quota", re.I)
AUTH_RX = re.compile(r"invalid api key|not logged in|please run /login|authentication|oauth|unauthori[sz]ed|\b401\b",
                     re.I)
MAX_NUDGES = 3          # follow-up guard messages per turn (answer-first, fact-check, echo)
SEED_MESSAGES = 14      # mirror messages replayed as context when a new session has to start


_last_tools: dict = {}


class Unavailable(Exception):
    """The subscription could not serve this turn (limit, auth, CLI): the API path takes over."""


def enabled() -> bool:
    return (config.get("brain.backend") or "api") == "subscription"


def _cli_wrapper() -> str | None:
    """The bundled Claude Code CLI, run with ANTHROPIC_API_KEY removed: Claude Code prefers an API key over the
    subscription login when both are present, and the API key is in the brain's environment for the fallback."""
    import claude_agent_sdk
    base = Path(claude_agent_sdk.__file__).parent / "_bundled"
    cands = [p for p in base.glob("claude*") if p.is_file()] if base.exists() else []
    real = str(cands[0]) if cands else (config.get("brain.claude_cli") or "claude")
    wrap = config.DATA / "sub-brain" / "claude-subscription"
    wrap.parent.mkdir(parents=True, exist_ok=True)
    body = f'#!/bin/sh\nexec env -u ANTHROPIC_API_KEY "{real}" "$@"\n'
    if not wrap.exists() or wrap.read_text() != body:
        wrap.write_text(body)
        wrap.chmod(wrap.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(wrap)


def _sessions() -> dict:
    return db.kv_get("sub_sessions", {}) or {}


def _set_session(key: str, sid: str | None) -> None:
    s = _sessions()
    if sid:
        s[key] = sid
    else:
        s.pop(key, None)
    db.kv_set("sub_sessions", s)


def _seed(brain, key: str) -> str:
    """The recent mirrored conversation, for the first message of a new session (so it isn't amnesic)."""
    lines = []
    for m in brain._load(key)[-SEED_MESSAGES:]:
        c = m.get("content")
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else (c or [])
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text":
                t = b.get("text") or ""
                if t.lstrip().startswith("<context>"):
                    continue
                lines.append(f"{m['role']}: {t[:2000]}")
    if not lines:
        return ""
    return ("<recent-conversation-from-records>\n(earlier exchanges of this conversation, for continuity; states in "
            "them may be stale)\n" + "\n".join(lines[-SEED_MESSAGES:]) + "\n</recent-conversation-from-records>\n\n")


def _shim(msg) -> types.SimpleNamespace:
    """An SDK AssistantMessage in the shape the app emitter (app_stream.BrainTurn.on_response) reads."""
    blocks = []
    for b in getattr(msg, "content", []) or []:
        n = type(b).__name__
        if n == "TextBlock":
            blocks.append(types.SimpleNamespace(type="text", text=b.text))
        elif n == "ThinkingBlock":
            blocks.append(types.SimpleNamespace(type="thinking", thinking=getattr(b, "thinking", "")))
        elif n == "ToolUseBlock":
            blocks.append(types.SimpleNamespace(type="tool_use", id=b.id, name=_bare(b.name), input=b.input or {}))
    return types.SimpleNamespace(content=blocks, usage=None)


def _bare(name: str) -> str:
    return name.split("__", 2)[-1] if name.startswith("mcp__") else name


def _client_factory(options):
    from claude_agent_sdk import ClaudeSDKClient
    return ClaudeSDKClient(options=options)


async def turn(brain, key: str, text: str, where: str, on_progress=None, auto_ack: bool = False) -> str:
    """One brain turn on the subscription. Same contract as Brain._turn: returns the final text ('' if it was
    already sent as progress). Raises Unavailable when the subscription can't serve it."""
    from . import brain as B
    try:
        from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server, tool
    except ImportError as e:
        raise Unavailable(f"claude-agent-sdk not installed: {e}")
    em = brain.__dict__.get("app_turns", {}).get(key)
    evidence: list[str] = []
    checked: set[str] = set()
    tools_used = [0]

    def make(t):
        async def handler(args):
            u = types.SimpleNamespace(name=t["name"], input=dict(args or {}), id=f"sub{time.time_ns()}")
            brain.activity[key] = B.describe_tool(u.name, u.input)[:200]
            out = await brain._checked_tool(u, key, evidence, checked)
            tools_used[0] += 1
            if not out.startswith("ERROR: not sent. (system fact-check"):
                evidence.append(out)
            if em:
                em.results([u], [out])
            return {"content": [{"type": "text", "text": out[:12000]}], "is_error": out.startswith("ERROR")}
        return tool(t["name"], t.get("description", ""), t["input_schema"])(handler)

    sdk_tools = [make(t) for t in B.TOOLS if "input_schema" in t]
    global _last_tools
    _last_tools = {t.name: t for t in sdk_tools}   # for tests: the handlers the model's tool calls reach
    server = create_sdk_mcp_server(name="aetheris", tools=sdk_tools)
    sid = _sessions().get(key)
    opts = ClaudeAgentOptions(
        system_prompt=B.SYSTEM, mcp_servers={"aetheris": server}, tools=["WebSearch", "WebFetch"],
        allowed_tools=["WebSearch", "WebFetch"] + [f"mcp__aetheris__{t['name']}" for t in B.TOOLS if "input_schema" in t],
        permission_mode="bypassPermissions", model=config.get("brain.subscription_model") or config.BRAIN_MODEL,
        resume=sid, setting_sources=[], cwd=str(config.DATA / "sub-brain"),
        max_turns=int(config.get("models.max_tool_rounds") or 14) * 2, cli_path=_cli_wrapper())
    prompt = brain.context_block(where) + "\n\n" + (text or "")
    if not sid:
        prompt = _seed(brain, key) + prompt
    question = B.asks_question(text) if config.get("behaviour.answer_questions", True) else None
    owner_turn = not (text or "").lstrip().startswith("(")
    said: list[str] = []
    sent: set[str] = set()
    final = ""
    nudges = {"answer": 0, "fact": 0, "echo": 0}

    async def run(client, message: str) -> str:
        nonlocal final
        await client.query(message)
        last = ""
        async for msg in client.receive_response():
            n = type(msg).__name__
            if n == "AssistantMessage":
                err = getattr(msg, "error", None)
                if err:
                    raise Unavailable(f"assistant error: {err}")
                if em:
                    em.on_response(_shim(msg), opts.model or "")
                texts = [b.text for b in msg.content if type(b).__name__ == "TextBlock" and b.text.strip()]
                uses = [b for b in msg.content if type(b).__name__ == "ToolUseBlock"]
                said.extend(texts)
                if texts:
                    last = "\n".join(t.strip() for t in texts)
                    if uses and on_progress and last not in sent:   # what it is doing, before the tools run
                        sent.add(last)
                        if em:
                            em.message(last)
                        try:
                            await on_progress(last)
                        except Exception:
                            log.exception("progress send failed")
            elif n == "ResultMessage":
                if getattr(msg, "session_id", None):
                    _set_session(key, msg.session_id)
                detail = " ".join(str(x) for x in ([msg.result] + list(getattr(msg, "errors", None) or [])) if x)
                if msg.is_error:
                    if getattr(msg, "api_error_status", None) == 429 or LIMIT_RX.search(detail):
                        raise Unavailable(f"subscription limit: {detail[:200]}")
                    if AUTH_RX.search(detail):
                        raise Unavailable(f"subscription auth: {detail[:200]}")
                    raise Unavailable(f"subscription turn failed: {msg.subtype} {detail[:200]}")
                if msg.result and LIMIT_RX.search(msg.result) and len(msg.result) < 300 and not last:
                    raise Unavailable(f"subscription limit: {msg.result[:200]}")
                last = (msg.result or last).strip()
        final = last
        return last

    try:
        async with _client_factory(opts) as client:
            await run(client, prompt)
            # the same guards as the API path, as follow-up messages in the same session
            while sum(nudges.values()) < MAX_NUDGES:
                if key == "main" and not owner_turn and final and nudges["echo"] < 1:
                    who = B.worker_echo(final)
                    if who:
                        nudges["echo"] += 1
                        db.audit("aetheris", "dm_echo_nudge", f"{key}: reply repeats {who} (subscription)")
                        await run(client, B.ECHO_NUDGE.format(who=who))
                        continue
                if question and nudges["answer"] < 2 and not B.answered(said):
                    nudges["answer"] += 1
                    db.audit("aetheris", "answer_guard", f"{key}: unanswered {question!r}, sent back (subscription)")
                    await run(client, B.ANSWER_NUDGE.format(owner=config.OWNER, question=question))
                    continue
                if config.get("behaviour.fact_check", True) and nudges["fact"] < 1:
                    claim = B.unsupported_claim(final, evidence)
                    if claim:
                        nudges["fact"] += 1
                        db.audit("aetheris", "fact_check", f"{key}: unverified claim {claim!r} sent back (subscription)")
                        await run(client, B.FACT_CHECK_NUDGE.format(claim=claim))
                        continue
                break
    except Unavailable:
        raise
    except Exception as e:   # CLI missing, connection errors: the API path takes over
        msg = f"{type(e).__name__}: {e}"
        if "resume" in msg.lower() or "session" in msg.lower():
            _set_session(key, None)   # a lost session: the next turn starts a fresh one (seeded from records)
        raise Unavailable(msg[:300])
    if key == "main" and not owner_turn and final and B.worker_echo(final):
        db.audit("aetheris", "dm_echo_blocked", f"{key}: reply repeats a worker (subscription)")
        final = ""
    # mirror the exchange into Aetheris's own history (transcripts, recall, API fallback context)
    msgs = brain._load(key)
    msgs.append({"role": "user", "content": [{"type": "text", "text": brain.context_block(where)},
                                             {"type": "text", "text": text or "(no text)"}]})
    msgs.append({"role": "assistant", "content": [{"type": "text", "text": final or "(no reply)"}]})
    brain._save(key, msgs)
    brain._last_text[key] = "\n".join(sent | ({final} if final else set()))
    db.audit("aetheris", "sub_turn", f"{key}: {tools_used[0]} tool call(s), session {(_sessions().get(key) or '')[:8]}")
    if final and final in sent:
        return ""
    return final or "Done."
