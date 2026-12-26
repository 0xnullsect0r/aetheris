#!/usr/bin/env python3
"""Measure what a brain turn carries, per turn type (prompt audit, AUDIT-prompts.md).

Usage: AETHERIS_CONFIG=<config.yaml> python3 scripts/prompt_audit.py <memories.json> [history.json]
  memories.json: `sqlite3 -json aetheris.db "select * from memories where active=1 order by id"`
  history.json:  `sqlite3 aetheris.db "select messages from history where key='main'"`
Prints chars and estimated tokens (chars/4; the API's count is within ~10% for English prose) for the system
prompt, the tool schemas and the memories section of <context>, the old way (every active memory) and the new
way (aetheris.ctxmem.select) for an owner message, a worker event and a proactive tick, plus how much of the
stored history is old <context> snapshots (now stripped on save).
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aetheris import availability as av, ctxmem, prompts  # noqa: E402

SAMPLES = {
    "owner": "Is the eDEX launcher build done yet, and did the Play listing go out?",
    "events": prompts.events_brief("- builder for jobrythm finished: tests pass, pushed 3 commits"),
    "proactive": prompts.proactive_brief() + "\n\nAudit:\nall projects have live workers; 1 open promise",
}


def tok(n: int) -> int:
    return round(n / 4)


def main() -> None:
    rows = json.load(open(sys.argv[1]))
    for r in rows:
        for k in ("rrule", "start_ts", "end_ts", "created", "duration_min", "mode", "break_through"):
            r.setdefault(k, None)
    now = time.time()
    rows = [r for r in rows if not (r["end_ts"] and r["end_ts"] < now and not r["rrule"])]   # active_memories()
    before = "\n".join(av.describe(r) for r in rows)
    sysp = prompts.system_prompt()
    try:
        from aetheris import brain
        tools = len(json.dumps(brain.TOOLS))
    except Exception:
        tools = 0
    print(f"system prompt: {len(sysp)} chars ~{tok(len(sysp))} tok;  tool schemas: {tools} chars ~{tok(tools)} tok")
    print(f"memories before (all {len(rows)} active, every turn type): {len(before)} chars ~{tok(len(before))} tok")
    for kind, text in SAMPLES.items():
        shown, left = ctxmem.select(rows, text, kind, now=now)
        after = "\n".join(av.describe(r) for r in shown)
        print(f"memories after [{kind}]: {len(shown)} shown, {left} left out: {len(after)} chars ~{tok(len(after))} tok")
        print(f"  brief [{kind}]: {len(text)} chars ~{tok(len(text))} tok")
    if len(sys.argv) > 2:
        h = json.load(open(sys.argv[2]))
        ctx = sum(len(b["text"]) for m in h if isinstance(m.get("content"), list) for b in m["content"]
                  if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").lstrip().startswith("<context>"))
        tot = len(json.dumps(h))
        print(f"stored history: {tot} chars, of which old <context> snapshots {ctx} ({100 * ctx // max(tot, 1)}%)")


if __name__ == "__main__":
    main()
