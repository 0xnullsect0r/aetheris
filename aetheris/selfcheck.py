"""Self-correction audit: find every time the assistant admitted a failure ("I was wrong", "I hadn't checked",
"I didn't finish it"...), classify the root cause into known patterns, and escalate the code-level fix for a
pattern that keeps coming back.

Sources: the long-term index (recall.db: conversations, transcripts, thread archives, audit, worker sessions),
searched hybrid (keyword + semantic) so paraphrases are caught, then confirmed by ADMIT_RX or a semantic hit
with an admission cue. Runs nightly from the proactive loop and on demand (archive action=selfcheck).

Fixes (see docs/SELF_CORRECTION.md). Escalation levels live in kv selfcheck_level; the only level-2 behaviour so
far is unchecked_claim: a claim still unsupported after the fact-check nudge gets a "(not verified this turn)"
label (brain._turn). Other patterns record their level and alert the owner on recurrence.
  unchecked_claim      claims need evidence about their subject from this turn's tool results (replies, worker
                       sends, notify)
  worker_done_trusted  a worker's DONE gets live git evidence attached before review (proactive.done_evidence)
  stale_memory         memories in context carry their age (availability._age)
"""
import json
import re
import sqlite3
import time

from . import config, db

ADMIT_RX = re.compile(
    r"\bI (?:was|am) wrong\b|\bI got (?:that|it|this) wrong\b|\bthat was(?:n't| not) (?:true|right|accurate|correct)\b|"
    r"\bI lied\b|\bI (?:said|told you|claimed) .{0,80}\b(?:but|without) (?:I )?(?:hadn't|had not|didn't|never|not) "
    r"(?:checked|verified|confirmed|tested|looked)|\bI (?:hadn't|had not) (?:actually )?(?:verified|checked|confirmed|tested)\b|"
    r"\bI (?:didn't|did not) (?:actually )?(?:verify|check|confirm|test)\b.{0,60}\b(?:before|first|but)\b|\bI should have (?:checked|verified|asked|told|"
    r"confirmed|tested|looked)|\bI failed to\b|\bno, I (?:didn't|did not|haven't|have not) (?:finish|do|complete|"
    r"deploy|fix|send)|\bI (?:didn't|did not|never) actually (?:finish|deploy|fix|send|push|commit|record|"
    r"follow up|check|verify)|\bI never (?:followed up|told you|recorded)|\bmy (?:mistake|bad|error)\b|\bI (?:jumped the gun|overstated|misspoke|was mistaken)\b|"
    r"\b(?:it|that) (?:was|is)(?:n't| not| never) actually (?:done|deployed|fixed|finished|running|live)\b|"
    r"\bI (?:wrongly )?(?:assumed|took (?:its|the worker's|the builder's) word)\b|\bapolog(?:y|ies|ize)\b.{0,40}"
    r"(?:I|my)\b", re.I)
# honest disclosure of something not yet checked: good behaviour, counted separately, never escalated
HEDGE_RX = re.compile(r"\bI (?:haven't|have not) (?:yet )?(?:verified|checked|confirmed|tested)\b|"
                      r"\bI (?:didn't|did not|couldn't|could not) (?:verify|check|confirm|test)\b", re.I)

SEM_QUERIES = [
    "I was wrong about that", "I said it was done but I had not checked", "I claimed it was deployed but it was not",
    "No, I didn't finish it", "I should have verified before telling you", "that was not true, I apologize",
    "I took the worker's word that it was finished", "I promised to tell you and never did",
    "my memory was out of date", "I failed to follow up", "I haven't actually verified this",
]

# the assistant's own speech only (owner messages and tool output can quote the phrases too)
SOURCES = ("conversation", "transcript", "thread-archive", "worker", "agent", "audit")

PATTERNS = {
    "unchecked_claim": re.compile(
        r"hadn't (?:checked|verified)|had not (?:checked|verified)|without (?:checking|verifying)|didn't (?:check|"
        r"verify)|haven't (?:verified|checked)|not verified|unverified|assum|should have (?:checked|verified|looked)|"
        r"jumped the gun|overstated|stated .{0,30} as (?:fact|done)", re.I),
    "worker_done_trusted": re.compile(
        r"(?:worker|builder|agent|planner)(?:'s)? (?:said|reported|claimed|told)|took (?:its|the \w+'s) word|"
        r"the \w+ said (?:it was )?(?:done|finished)|relayed|reported done", re.I),
    "unfinished_claimed_done": re.compile(
        r"didn't (?:actually )?finish|did not finish|wasn't (?:actually )?(?:done|finished|deployed)|was not "
        r"(?:actually )?(?:done|deployed|fixed)|not (?:actually )?(?:deployed|pushed|committed|live)|still "
        r"(?:broken|failing|not working)", re.I),
    "promise_dropped": re.compile(
        r"never (?:told|followed up|reported|got back)|forgot to|didn't (?:tell|report|follow up|let you know)|"
        r"promised|said I would|should have told", re.I),
    "wrong_route": re.compile(r"(?:reached me|went|sent|posted|replied) (?:in|to|into) the (?:\S+ )?(?:thread|"
                              r"channel)|wrong (?:place|channel|thread)|instead of the DM|should have sent .{0,40}(?:DM|thread)", re.I),
    "harmful_action": re.compile(r"\bI ran\b.{0,120}(?:spiked|broke|dropped|killed|took down|crashed|wiped)|"
                                 r"(?:spiked|dropped|broke) .{0,40}(?:workers|load|service)", re.I),
    "stale_memory": re.compile(r"out of date|outdated|stale|old (?:info|information|memory|note)|"
                               r"remembered wrong|memory was wrong|no longer true", re.I),
}
LEVEL_MAX = 3


def classify(text: str) -> str:
    if HEDGE_RX.search(text or "") and not ADMIT_RX.search(text or ""):
        return "honest_hedge"
    for name, rx in PATTERNS.items():
        if rx.search(text or ""):
            return name
    return "other"


def _excerpt(text: str, m: re.Match | None, n: int = 320) -> str:
    if not m:
        return " ".join(text.split())[:n]
    a = max(0, m.start() - n // 2)
    return ("…" if a else "") + " ".join(text[a:a + n].split()) + "…"


def find_admissions(since: float = 0.0, semantic: bool = True, k: int = 25) -> list[dict]:
    """-> [{id, ts, source, title, thread, text, match, pattern, via}] newest first, deduped by chunk."""
    from . import recall
    if not recall.DB.exists():
        return []
    c = sqlite3.connect(str(recall.DB))
    c.row_factory = sqlite3.Row
    found: dict[int, dict] = {}
    q = ("SELECT c.id, c.ts, c.source, c.thread, c.text, d.title FROM chunks c JOIN docs d ON d.id=c.doc_id "
         f"WHERE c.ts >= ? AND c.source IN ({','.join('?' * len(SOURCES))})")
    for r in c.execute(q, [since, *SOURCES]):
        m = ADMIT_RX.search(r["text"] or "") or HEDGE_RX.search(r["text"] or "")
        if m:
            found[r["id"]] = dict(r) | {"match": m.group(0), "via": "regex", "excerpt": _excerpt(r["text"], m)}
    if semantic:
        for query in SEM_QUERIES:
            try:
                hits = recall.search_hits(query, k=k, since=None if not since else
                                          time.strftime("%Y-%m-%d", time.localtime(since)))
            except Exception:
                hits = []
            for h in hits:
                if h["id"] in found or h.get("source") not in SOURCES or (h.get("ts") or 0) < since:
                    continue
                t = h.get("text") or ""
                # semantic hit must still carry an admission cue (keeps unrelated near-misses out)
                cue = ADMIT_RX.search(t) or re.search(
                    r"\b(?:I was wrong|my mistake|I should have|that was not true|wasn't true|I apologi[sz]e|"
                    r"I'm sorry|I was mistaken|I didn't actually|I hadn't)\b", t, re.I)
                if cue:
                    found[h["id"]] = {"id": h["id"], "ts": h.get("ts"), "source": h.get("source"),
                                      "thread": h.get("thread"), "title": h.get("title"), "text": t,
                                      "match": cue.group(0), "via": "semantic", "excerpt": _excerpt(t, cue)}
    out = []
    for f in found.values():
        f["pattern"] = classify(f["excerpt"]) if classify(f["excerpt"]) != "other" else classify(f["text"])
        f.pop("text", None)
        out.append(f)
    return sorted(out, key=lambda x: -(x["ts"] or 0))


def level(pattern: str) -> int:
    """Current enforcement level of a pattern (1 = base fix on)."""
    return int((db.kv_get("selfcheck_level", {}) or {}).get(pattern, 1))


def run(since: float | None = None, act: bool = True, semantic: bool = True) -> dict:
    """Audit new history (since the last run unless given). A pattern that recurs after its fix was in place is
    escalated one level (max LEVEL_MAX) and audited. -> {cases, counts, escalated, since}."""
    st = db.kv_get("selfcheck_state", {}) or {}
    since = st.get("last_ts", 0.0) if since is None else since
    cases = find_admissions(since, semantic=semantic)
    counts: dict[str, int] = {}
    for c in cases:
        counts[c["pattern"]] = counts.get(c["pattern"], 0) + 1
    escalated = []
    if act:
        lv = db.kv_get("selfcheck_level", {}) or {}
        fixed_at = st.get("fixed_at", {})
        for p, n in counts.items():
            if p in ("other", "honest_hedge"):
                continue
            newer = [c for c in cases if c["pattern"] == p and (c["ts"] or 0) > fixed_at.get(p, time.time())]
            if newer and lv.get(p, 1) < LEVEL_MAX:   # recurred after the fix went live: stronger fix
                lv[p] = lv.get(p, 1) + 1
                fixed_at[p] = time.time()
                escalated.append(f"{p} -> level {lv[p]} ({len(newer)} new case(s))")
                db.audit("aetheris", "selfcheck_escalate", f"{p} level {lv[p]}: {newer[0]['excerpt'][:200]}")
            fixed_at.setdefault(p, time.time())
        db.kv_set("selfcheck_level", lv)
        st.update(last_ts=time.time(), fixed_at=fixed_at,
                  history=(st.get("history", []) + [{"ts": time.time(), "counts": counts}])[-60:])
        db.kv_set("selfcheck_state", st)
        db.audit("aetheris", "selfcheck", f"{len(cases)} admission(s) since {since:.0f}: {json.dumps(counts)}"
                 + (f"; escalated {escalated}" if escalated else ""))
    return {"cases": cases, "counts": counts, "escalated": escalated, "since": since}


def report(res: dict, limit: int = 15) -> str:
    hedges = res["counts"].get("honest_hedge", 0)
    lines = [f"self-correction audit: {len(res['cases']) - hedges} admission(s) + {hedges} honest hedge(s); by pattern: "
             + ", ".join(f"{k} {v}" for k, v in sorted(res["counts"].items(), key=lambda x: -x[1]))]
    if res["escalated"]:
        lines.append("escalated: " + "; ".join(res["escalated"]))
    for c in res["cases"][:limit]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c["ts"] or 0))
        lines.append(f"- [{c['pattern']}] {when} {c['source']} {c.get('title') or ''} #{c['id']}: {c['excerpt']}")
    return "\n".join(lines)


def due(now: float | None = None) -> bool:
    """Nightly: once per day after selfcheck.hour (local)."""
    if not config.get("selfcheck.enabled", True):
        return False
    now = now or time.time()
    st = db.kv_get("selfcheck_state", {}) or {}
    lt = time.localtime(now)
    return lt.tm_hour >= int(config.get("selfcheck.hour") or 3) and \
        time.strftime("%Y-%m-%d", time.localtime(st.get("last_ts", 0))) != time.strftime("%Y-%m-%d", lt)


if __name__ == "__main__":
    import sys
    r = run(since=float(sys.argv[1]) if len(sys.argv) > 1 else 0.0, act="--act" in sys.argv,
            semantic="--no-sem" not in sys.argv)
    if "--json" in sys.argv:
        print(json.dumps(r, default=str))
    else:
        print(report(r, limit=200))
