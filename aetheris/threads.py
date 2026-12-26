"""Project threads: one Discord thread per project, archived to disk and deleted when the project goes quiet.

- canonical(project): folds a worker's project label into its project key (config threads.families, e.g.
  myapp-* -> myapp), so follow-up workers reuse the project's single thread (kv 'project_threads').
- archive_thread(): saves the full transcript (every message + the workers' id/project/task/final result) as
  <ARCHIVE>/<project>-<thread_id>.md and .json on the brain host, rebuilds index.md, then deletes the thread.
- search()/read(): grep-style search and paged reading over the archive and the compaction transcripts
  (transcripts.py), for the brain's / builders' archive_search tool.
"""
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from . import config, db

log = logging.getLogger("aetheris.threads")

ARCHIVE = config.local(config.get("threads.archive_dir") or "~/archive/threads")
# A thread is archived when nothing on it is running and it has been silent this long:
IDLE_HOURS = float(config.get("threads.idle_hours"))        # idle (resumable) workers
STOPPED_HOURS = float(config.get("threads.stopped_hours"))  # all workers stopped

# Project families from config (threads.families: [{pattern, key, title}]); extra aliases live in kv
# 'project_aliases' {label: key}.
FAMILIES = [(re.compile(f["pattern"], re.I), str(f["key"])) for f in (config.get("threads.families") or [])
            if isinstance(f, dict) and f.get("pattern") and f.get("key")]
TITLES = {str(f["key"]): str(f["title"]) for f in (config.get("threads.families") or [])
          if isinstance(f, dict) and f.get("key") and f.get("title")}


# canonical() memo for one bulk read (the app's thread list folds every worker row of every project: without it each
# call re-read and re-parsed kv 'project_aliases', ~80k queries per /threads and the brain's event loop pinned)
_memo: ContextVar[dict | None] = ContextVar("threads_canonical_memo", default=None)


@contextmanager
def canonical_memo():
    """Within this block canonical() reads the aliases once and caches its answers (one synchronous read only)."""
    tok = _memo.set({}) if _memo.get() is None else None
    try:
        yield
    finally:
        if tok is not None:
            _memo.reset(tok)


def canonical(project: str) -> str:
    m = _memo.get()
    if m is None:
        return _canonical(project, db.kv_get("project_aliases", {}) or {})
    if project not in m:
        if "\0aliases" not in m:
            m["\0aliases"] = db.kv_get("project_aliases", {}) or {}
        m[project] = _canonical(project, m["\0aliases"])
    return m[project]


def _canonical(project: str, al: dict) -> str:
    p = (project or "").strip().lower()
    if p in al:
        return al[p]
    for rx, key in FAMILIES:
        if rx.match(p):
            return key
    return p


def title(project: str) -> str:
    key = canonical(project)
    return (db.kv_get("project_titles", {}) or {}).get(key) or TITLES.get(key) or project


def thread_for(project: str) -> int | None:
    return (db.kv_get("project_threads", {}) or {}).get(canonical(project))


def project_of_thread(tid: int) -> str | None:
    """The project key a Discord thread belongs to (kv 'project_threads', else its newest worker's project)."""
    m = {int(v): k for k, v in (db.kv_get("project_threads", {}) or {}).items() if v}
    if tid in m:
        return m[tid]
    r = db.one("SELECT project FROM workers WHERE thread_id=? ORDER BY created DESC LIMIT 1", tid)
    return canonical(r["project"]) if r else None


def set_thread(project: str, tid: int | None) -> None:
    m = db.kv_get("project_threads", {}) or {}
    key = canonical(project)
    if tid:
        m[key] = int(tid)
    else:
        m.pop(key, None)
    db.kv_set("project_threads", m)


def open_thread(tid: int | None, on: bool = True) -> None:
    """Mark a project thread as opened by the owner (they wrote there, asked to watch it, or chat with its planner).
    Worker output (text, tool lines, notes, questions) is posted only in opened threads, unless
    discord.relay_worker_text is on; otherwise it stays in the worker's transcript."""
    if not tid:
        return
    s = set(db.kv_get("open_threads", []) or [])
    s = (s | {int(tid)}) if on else (s - {int(tid)})
    db.kv_set("open_threads", sorted(s))


def thread_is_open(tid: int | None) -> bool:
    if not tid:
        return False
    return bool(config.get("discord.relay_worker_text")) or int(tid) in set(db.kv_get("open_threads", []) or [])


def forget_thread(tid: int) -> None:
    m = db.kv_get("project_threads", {}) or {}
    db.kv_set("project_threads", {k: v for k, v in m.items() if int(v) != int(tid)})


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", (s or "thread").lower()).strip("-")[:60] or "thread"


async def export(thread) -> list[dict]:
    msgs = []
    async for m in thread.history(limit=None, oldest_first=True):
        msgs.append({
            "id": m.id, "ts": m.created_at.isoformat(), "author": m.author.display_name,
            "bot": m.author.bot, "content": m.content,
            "attachments": [a.url for a in m.attachments],
            "embeds": [e.to_dict() for e in m.embeds] if m.embeds else [],
        })
    return msgs


def _worker_rows(tid: int) -> list[dict]:
    return [dict(r) for r in db.q("SELECT * FROM workers WHERE thread_id=? ORDER BY created", tid)]


def _render_md(meta: dict, workers: list[dict], msgs: list[dict]) -> str:
    out = [f"# {meta['name']} (thread {meta['thread_id']})", "",
           f"- project: {meta['project']}", f"- archived: {meta['archived_at']}",
           f"- messages: {len(msgs)}", ""]
    if workers:
        out.append("## Workers")
        for w in workers:
            created = datetime.fromtimestamp(w["created"]).isoformat(timespec="minutes") if w.get("created") else "?"
            out += [f"### {w['id']} [{w['kind']}] {w['project']}",
                    f"- cwd: {w['cwd']}", f"- created: {created}, turns: {w.get('turns')}, "
                    f"status: {w.get('status')}, session: {w.get('session_id')}",
                    "", "**Task:**", "", (w.get("task") or "").strip(), "",
                    "**Final result:**", "", (w.get("last_result") or "(none)").strip(), ""]
    out.append("## Transcript")
    for m in msgs:
        body = m["content"] or ""
        if m["attachments"]:
            body += "\n" + "\n".join(f"[attachment] {u}" for u in m["attachments"])
        if m["embeds"]:
            body += "\n" + "\n".join(f"[embed] {e.get('title') or ''} {e.get('description') or ''}".strip()
                                     for e in m["embeds"])
        out += [f"**{m['author']}** · {m['ts'][:16].replace('T', ' ')}", "", body.strip() or "(empty)", ""]
    return "\n".join(out)


def rebuild_index() -> None:
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    rows = []
    for f in ARCHIVE.glob("*.json"):
        try:
            d = json.loads(f.read_text())
            m = d["meta"]
            rows.append((m["archived_at"], m["project"], m["name"], m["thread_id"], len(d["messages"]),
                         ", ".join(w["id"] for w in d["workers"]), f.with_suffix(".md").name))
        except Exception:
            continue
    rows.sort(reverse=True)
    lines = ["# Archived Aetheris project threads", "",
             "| archived | project | thread | id | msgs | workers | file |", "|---|---|---|---|---|---|---|"]
    lines += [f"| {a[:16]} | {p} | {n} | {t} | {c} | {w} | [{fn}]({fn}) |" for a, p, n, t, c, w, fn in rows]
    (ARCHIVE / "index.md").write_text("\n".join(lines) + "\n")


async def archive_thread(thread, project: str | None = None, delete: bool = True, note: str = "") -> str:
    """Save the thread's transcript + worker records to the archive, then (optionally) delete it."""
    workers = _worker_rows(thread.id)
    project = canonical(project or (workers[-1]["project"] if workers else thread.name))
    msgs = await export(thread)
    meta = {"thread_id": thread.id, "name": thread.name, "project": project, "note": note,
            "archived_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "created_at": thread.created_at.isoformat() if getattr(thread, "created_at", None) else None}
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    base = ARCHIVE / f"{_slug(project)}-{thread.id}"
    base.with_suffix(".json").write_text(json.dumps({"meta": meta, "workers": workers, "messages": msgs},
                                                    indent=1, default=str))
    base.with_suffix(".md").write_text(_render_md(meta, workers, msgs))
    rebuild_index()
    db.audit("aetheris", "thread_archive", f"{thread.id} {thread.name} -> {base}.md ({len(msgs)} msgs)")
    if delete:
        await thread.delete()
        forget_thread(thread.id)
        for w in workers:
            if w["status"] != "stopped":
                db.ex("UPDATE workers SET status='stopped' WHERE id=?", w["id"])
        db.audit("aetheris", "thread_delete", f"{thread.id} {thread.name}")
    return f"{base}.md"


def _all_md() -> list[Path]:
    from . import transcripts
    fs = [f for f in ARCHIVE.glob("*.md") if f.name != "index.md"] if ARCHIVE.exists() else []
    fs += transcripts.files()
    return sorted(fs, key=lambda p: p.stat().st_mtime, reverse=True)


def search(query: str, limit: int = 20) -> str:
    """Case-insensitive search over archived thread transcripts and compaction transcripts (~/transcripts).
    Words are ANDed per line; returns file:line hits (with the char offset to pass to read)."""
    from . import transcripts
    words = [w.lower() for w in query.split() if w.strip()]
    if not words:
        idx = (ARCHIVE / "index.md").read_text()[:6000] if (ARCHIVE / "index.md").exists() else "(no thread index)"
        return idx + "\n\n" + transcripts.index()
    hits, files = [], set()
    for f in _all_md():
        pos = 0
        for i, ln in enumerate(f.read_text(errors="replace").splitlines(keepends=True), 1):
            low = ln.lower()
            if all(w in low for w in words):
                hits.append(f"{f.name}:{i} (offset {pos}): {ln.strip()[:240]}")
                files.add(f.name)
                if len(hits) >= limit:
                    break
            pos += len(ln)
        if len(hits) >= limit:
            break
    if not hits:
        return f"no matches for {query!r} in {ARCHIVE} or {transcripts.TRANSCRIPTS}"
    return f"{len(hits)} hit(s) in {len(files)} file(s) (read a file, with offset to jump to a hit):\n" \
           + "\n".join(hits)


def read(name: str, offset: int = 0, max_chars: int = 12000) -> str:
    """Read an archive or compaction-transcript file in pages; nothing is lost, page on with offset."""
    from . import transcripts
    f = ARCHIVE / Path(name).name
    if not f.exists():
        f = transcripts.find(name)
    if not f or not f.exists():
        from . import recall
        try:
            doc = recall.read(name, offset, max_chars)  # a doc id from a memory (archive ask) hit
        except Exception as e:
            doc = f"ERROR: memory index read failed: {e!r}"
        return doc or f"ERROR: no archive or transcript file or memory doc {name}"
    t = f.read_text(errors="replace")
    offset = max(0, int(offset or 0))
    chunk = t[offset:offset + max_chars]
    end = offset + len(chunk)
    if offset == 0 and end >= len(t):
        return chunk
    more = f"; read again with offset={end} for more" if end < len(t) else " (end)"
    return f"[{f.name}: chars {offset}-{end} of {len(t)}{more}]\n" + chunk


def due(last_msg_ts: float, worker_states: list[str], live: bool, pending_q: bool) -> bool:
    """Should a quiet project thread be archived now?"""
    if live or pending_q:
        return False
    silent_h = (time.time() - last_msg_ts) / 3600
    if worker_states and all(s == "stopped" for s in worker_states):
        return silent_h >= STOPPED_HOURS
    return silent_h >= IDLE_HOURS
