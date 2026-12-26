"""Long-term searchable memory over the assistant's whole history (hybrid retrieval: BM25 + dense vectors + RRF).

Source's librarian (Web LXC /opt/sites/source) does: chunks in SQLite, FTS5 (porter, BM25) + dense vectors from
snowflake-arctic-embed-m-v1.5 (ONNX, CPU, CLS pooling, query prefix), fused with reciprocal-rank fusion (k=60),
at most 2 hits per document, each hit cited with its source and location. This is the same design, here:

  corpus   DMs/voice/thread histories (aetheris.db), compaction transcripts (~/transcripts), archived
           threads (~/archive/threads), audit log, workers (task + final result), memories, community reports,
           and, pulled from the worker host over ssh: every Claude Code session (all workers/builders/planners and
           any other agent), HANDOFF/CLAUDE/AGENTS/LEDGER/PLAN/README of every repo under workers.project_roots,
           each repo's git log (changelog), community report files and an older aetheris.db if one is there.
  index    <DATA>/recall.db: docs (full scrubbed text, readable by offset), chunks (~1.6 KB, packed on message
           boundaries so appends only touch the tail; tagged source/agent/thread/date), chunks_fts (FTS5),
           vecs (embedding per chunk-text hash: dedupes identical text and survives reindexing).
  updates  incremental: a doc is re-chunked only when its signature (mtime/size/row max) changes; only new
           chunk texts are embedded. `aetheris-recall index` runs from a systemd timer; `rebuild` starts over.
  privacy  every text passes scrub() before it is stored: key/token/password patterns, PEM keys, env-style
           secret assignments, high-entropy blobs and the exact values of secrets in aetheris.env are replaced
           by [REDACTED]; .env/credential/key files are never read.

The export half (`python3 -m aetheris.recall export`) runs on the worker host with the stdlib only.
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config

DB = Path(os.environ.get("AETHERIS_RECALL_DB", str(config.DATA / "recall.db")))
MODEL_DIR = Path(os.environ.get("AETHERIS_RECALL_MODEL", str(config.MODELS / "arctic-embed-m-v1.5")))
MODEL_REPO = "Snowflake/snowflake-arctic-embed-m-v1.5"
MODEL_FILES = ("onnx/model.onnx", "tokenizer.json", "config.json")
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
DIM = 768
TARGET, MAX_CHUNK, OVERLAP = 1600, 2000, 200
TOOL_RESULT_CAP = 3000  # per tool result inside agent transcripts (user text and pastes are never cut)
REDACTED = "[REDACTED]"

# ----------------------------------------------------------------------------------------------- scrub
_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{16,}"),                     # Anthropic / OpenAI keys
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),           # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}\b"),                          # GitLab
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"),                     # Slack
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                                   # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),                            # Google API key
    re.compile(r"\b[MNO][A-Za-z0-9_\-]{23,27}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,40}\b"),  # Discord bot token
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"),         # JWT
    re.compile(r"\bPVEAPIToken=\S+"),
    re.compile(r"\btskey-[A-Za-z0-9\-]{10,}\b"),                           # Tailscale
]
# KEY=value / "key": "value" / key: value where the key names a secret (checked by _secret_key below)
_ASSIGN = re.compile(r"(\b[A-Za-z][\w.\-]{0,60}?[\"']?\s*(?:=|:)\s*[\"']?)([^\s\"'`,;}{]{6,})")
_AUTH_HDR = re.compile(r"(?i)\b(authorization:\s*(?:bearer|basic|token)\s+|bearer\s+|x-[\w\-]*token:\s*)([A-Za-z0-9._~+/=\-]{12,})")
_URL_CRED = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]{3,})(@)")
_ENTROPY = re.compile(r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{32,}={0,2}(?![A-Za-z0-9_\-])")
_SECRET_WORDS = {"password", "passwd", "passphrase", "pass", "pwd", "secret", "secrets", "token", "apikey",
                 "authorization", "cookie", "credential", "credentials", "bearer", "totp", "sessionid", "privkey"}
_KEY_PRE = {"api", "access", "private", "secret", "client", "signing", "encryption", "auth", "master", "license",
            "ssh", "app", "webhook", "account"}
_SAFE_VALUE = ("pass://", "$", "<", "{", "%", "os.environ", "env", "none", "null", "true", "false", "redacted",
               "[redacted]", "bearer", "basic", "include", "same-origin", "omit", "required", "optional", "string", "str", "int", "bool")


def _secret_key(key: str) -> bool:
    toks = [t.lower() for t in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", key)]
    for i, t in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        prev = toks[i - 1] if i else ""
        if t in _SECRET_WORDS or (t == "key" and prev in _KEY_PRE) or (t == "auth" and nxt in ("token", "key", "header")) \
                or (t == "session" and nxt == "id") or (t == "otp" and nxt == "seed"):
            return True
    return False


def _assign(m):
    key, val = m.group(1), m.group(2)
    name = re.sub(r"[\"'\s:=]+$", "", key)
    if not _secret_key(name) or val.lower().startswith(_SAFE_VALUE) or val.startswith("//"):  # pass://, https://
        return key + (_ASSIGN.sub(_assign, val) if re.search(r"[=:]", val) else val)  # "x: KEY=secret"
    return key + REDACTED


_exact: list[str] | None = None


def _exact_secrets() -> list[str]:
    """Values of secret-named keys in the .env file (on the brain host and the worker host): never indexed verbatim."""
    global _exact
    if _exact is None:
        vals = set()
        for f in (config.ENV_FILE, *[Path(p) for p in os.environ.get("AETHERIS_RECALL_SECRET_FILES", "").split(":") if p]):
            try:
                for line in Path(f).read_text().splitlines():
                    k, _, v = line.partition("=")
                    v = v.strip().strip("\"'")
                    if v and len(v) >= 8 and _secret_key(k):
                        vals.add(v)
            except OSError:
                pass
        _exact = sorted(vals, key=len, reverse=True)
    return _exact


def _entropic(s: str) -> bool:
    """Random-looking tokens (keys): mixed case + digits and high per-char entropy. Git hashes (lower hex),
    identifiers, paths and words stay."""
    import math
    if not (re.search(r"[A-Z]", s) and re.search(r"[a-z]", s) and sum(ch.isdigit() for ch in s) >= 3):
        return False
    if re.search(r"[a-z]{6,}", s) and len(re.findall(r"[A-Z][a-z]{2,}", s)) >= 3:  # CamelCaseIdentifierName2
        return False
    freq = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    ent = -sum(n / len(s) * math.log2(n / len(s)) for n in freq.values())
    return ent >= 4.3


def scrub_outbound(text: str) -> str:
    """Light redaction for messages sent to chat: exact .env secret values, known token formats, auth headers and
    URL passwords. (No entropy or KEY=value heuristics, which would mangle ordinary replies.)"""
    if not text:
        return text
    for v in _exact_secrets():
        if v in text:
            text = text.replace(v, REDACTED)
    for p in _PATTERNS:
        text = p.sub(REDACTED, text)
    text = _AUTH_HDR.sub(lambda m: m.group(1) + REDACTED, text)
    return _URL_CRED.sub(lambda m: m.group(1) + REDACTED + m.group(3), text)


def scrub(text: str) -> str:
    """Redact secrets before anything is stored or embedded."""
    if not text:
        return text
    for v in _exact_secrets():
        if v in text:
            text = text.replace(v, REDACTED)
    for p in _PATTERNS:
        text = p.sub(REDACTED, text)
    text = _AUTH_HDR.sub(lambda m: m.group(1) + REDACTED, text)
    text = _URL_CRED.sub(lambda m: m.group(1) + REDACTED + m.group(3), text)
    text = _ASSIGN.sub(_assign, text)
    text = _ENTROPY.sub(lambda m: REDACTED if _entropic(m.group(0)) else m.group(0), text)
    return text


_SKIP_FILE = re.compile(r"(^|/)(\.env[^/]*|[^/]*\.(pem|key|p12|pfx|kdbx)|id_(rsa|ed25519|ecdsa)[^/]*|"
                        r"[^/]*(secret|credential|password)[^/]*)$", re.I)


def skip_path(p: str) -> bool:
    return bool(_SKIP_FILE.search(str(p)))


# ----------------------------------------------------------------------------------------------- render
def _iso(ts) -> str:
    return datetime.fromtimestamp(ts, config.TZ).strftime("%Y-%m-%d %H:%M") if ts else ""


def _parse_ts(s) -> float | None:
    if isinstance(s, (int, float)):
        return float(s)
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _block_text(b, cap_results: bool = True) -> str:
    if isinstance(b, str):
        return b
    if not isinstance(b, dict):
        return ""
    t = b.get("type")
    if t == "text":
        return b.get("text", "")
    if t == "tool_use":
        inp = b.get("input")
        return f"[tool {b.get('name')}] " + (json.dumps(inp, ensure_ascii=False) if not isinstance(inp, str) else inp)
    if t == "tool_result":
        c = b.get("content")
        body = c if isinstance(c, str) else "\n".join(_block_text(x) for x in (c or []))
        if cap_results and len(body) > TOOL_RESULT_CAP:
            body = body[:TOOL_RESULT_CAP] + f"\n[... {len(body) - TOOL_RESULT_CAP} more chars of tool output not indexed]"
        return "[tool result" + (" ERROR" if b.get("is_error") else "") + "]\n" + body
    if t in ("thinking", "redacted_thinking", "image", "document"):
        return ""
    return ""


def segs_from_messages(msgs: list, ts=None) -> list:
    """API-style messages ({role, content}) -> segments (ts, label, body)."""
    out = []
    for m in msgs or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        blocks = [c] if isinstance(c, str) else (c or [])
        body = "\n".join(x for x in (_block_text(b) for b in blocks) if x.strip())
        if body.strip():
            out.append((_parse_ts(m.get("ts")) or ts, m.get("role") or "?", body))
    return out


def segs_from_claude_jsonl(path: Path) -> tuple[list, dict]:
    """A Claude Code session file -> segments + meta (title, session, cwd)."""
    segs, meta = [], {}
    with open(path, errors="replace") as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get("type")
            if t == "custom-title":
                meta["title"] = o.get("customTitle")
            elif t == "agent-name":
                meta.setdefault("title", o.get("agentName"))
            elif t == "ai-title":
                meta.setdefault("ai_title", o.get("aiTitle") or o.get("title"))
            if t not in ("user", "assistant"):
                continue
            meta.setdefault("session", o.get("sessionId"))
            meta.setdefault("cwd", o.get("cwd"))
            m = o.get("message") or {}
            c = m.get("content")
            blocks = [c] if isinstance(c, str) else (c or [])
            body = "\n".join(x for x in (_block_text(b) for b in blocks) if x.strip())
            if not body.strip():
                continue
            role = m.get("role") or t
            if role == "user" and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                role = "tool"
            ts = _parse_ts(o.get("timestamp"))
            if segs and segs[-1][1] == role and role != "user" and ts and segs[-1][0] and ts - segs[-1][0] < 120:
                segs[-1] = (segs[-1][0], role, segs[-1][2] + "\n" + body)   # merge streamed assistant blocks
            else:
                segs.append((ts, role, body))
    return segs, meta


def segs_from_markdown(text: str, ts=None) -> list:
    parts = re.split(r"(?m)^(?=#{1,3} )", text)
    out = []
    for p in parts:
        if not p.strip():
            continue
        head, _, rest = p.partition("\n")
        if head.startswith("#"):
            out.append((ts, head.lstrip("# ").strip()[:120], rest))
        else:
            out.append((ts, "", p))
    return out


def build_doc(segs: list) -> tuple[str, list]:
    """Join segments into the doc text; return text and [(offset, ts, piece)] per segment."""
    text, spans = [], []
    pos = 0
    for ts, label, body in segs:
        head = f"### {label}" + (f" ({_iso(ts)})" if ts else "") + "\n" if (label or ts) else ""
        piece = head + body.rstrip() + "\n\n"
        spans.append((pos, ts, piece))
        text.append(piece)
        pos += len(piece)
    return "".join(text), spans


def _split_long(piece: str) -> list[tuple[int, str]]:
    """Windows of ~TARGET chars with OVERLAP, cut at paragraph/line/sentence/space boundaries."""
    out, start = [], 0
    n = len(piece)
    while start < n:
        end = min(n, start + TARGET)
        if end < n:
            window = piece[start:min(n, start + MAX_CHUNK)]
            cut = -1
            for sep in ("\n\n", "\n", ". ", " "):
                k = window.rfind(sep, TARGET // 2)
                if k > 0:
                    cut = k + len(sep)
                    break
            end = start + (cut if cut > 0 else TARGET)
        out.append((start, piece[start:end]))
        if end >= n:
            break
        start = max(end - OVERLAP, start + 1)
    return out


def chunk_spans(spans: list) -> list[tuple[int, float | None, str]]:
    """Pack consecutive segments into chunks of about TARGET chars (greedy from the start, so appending to a
    doc only changes its last chunk). Segments longer than MAX_CHUNK are windowed with overlap; nothing is cut."""
    chunks, cur, cur_off, cur_ts = [], "", 0, None
    for off, ts, piece in spans:
        if len(piece) > MAX_CHUNK:
            if cur.strip():
                chunks.append((cur_off, cur_ts, cur))
            cur = ""
            for o, w in _split_long(piece):
                chunks.append((off + o, ts, w))
            continue
        if cur and len(cur) + len(piece) > TARGET:
            chunks.append((cur_off, cur_ts, cur))
            cur = ""
        if not cur:
            cur_off, cur_ts = off, ts
        cur += piece
        cur_ts = cur_ts or ts
    if cur.strip():
        chunks.append((cur_off, cur_ts, cur))
    return chunks


# ----------------------------------------------------------------------------------------------- sources
def _doc(doc_id, source, title, segs, sig, agent="", thread="", ts=None) -> dict:
    return {"id": doc_id, "source": source, "title": title or doc_id, "agent": agent or "", "thread": thread or "",
            "sig": str(sig), "ts": ts, "segs": segs}


def _project_from_dir(name: str) -> str:
    n = re.sub(r"^-home-[^-]+-?", "", name)
    n = re.sub(r"^Projects-", "", n)
    return n or "home"


def db_docs(db_path: Path, prefix: str = "") -> list[dict]:
    """Docs from a aetheris.db (the live one, or an older one found on the worker host)."""
    if not Path(db_path).exists():
        return []
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    out = []
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    tmap = {}
    if "workers" in tables:
        for r in c.execute("SELECT * FROM workers"):
            if r["thread_id"]:
                tmap[str(r["thread_id"])] = r["project"] or ""
    if "history" in tables:
        for r in c.execute("SELECT key, messages, updated FROM history"):
            key = r["key"]
            try:
                msgs = json.loads(r["messages"])
            except ValueError:
                continue
            kind = "dm" if key == "main" else key.split(":")[0]
            thread = tmap.get(key.split(":", 1)[-1], "") if ":" in key else ""
            title = {"main": f"{config.OWNER} <-> {config.NAME} main conversation (DM, voice)"}.get(
                key, f"conversation {key}")
            out.append(_doc(f"{prefix}conv:{key}", "conversation", title, segs_from_messages(msgs, r["updated"]),
                            f"{r['updated']}:{len(r['messages'])}", agent="aetheris", thread=thread or kind,
                            ts=r["updated"]))
    if "audit" in tables:
        days = {}
        for r in c.execute("SELECT ts, actor, action, detail FROM audit ORDER BY id"):
            d = datetime.fromtimestamp(r["ts"], config.TZ).strftime("%Y-%m-%d")
            days.setdefault(d, []).append((r["ts"], f"{r['actor']} {r['action']}", r["detail"] or ""))
        for d, segs in days.items():
            out.append(_doc(f"{prefix}audit:{d}", "audit", f"audit log {d}", segs, f"{len(segs)}:{segs[-1][0]}",
                            agent="aetheris", ts=segs[-1][0]))
    if "workers" in tables:
        for r in c.execute("SELECT * FROM workers"):
            segs = [(r["created"], "task", r["task"] or "")]
            if r["last_result"]:
                segs.append((None, "final result", r["last_result"]))
            out.append(_doc(f"{prefix}worker:{r['id']}", "worker", f"{r['kind']} {r['id']} on {r['project']} ({r['cwd']})",
                            segs, hashlib.sha1(json.dumps(dict(r), default=str).encode()).hexdigest()[:16],
                            agent=r["id"], thread=r["project"] or "", ts=r["created"]))
    if "memories" in tables:
        for r in c.execute("SELECT * FROM memories"):
            ts = r["created"] if "created" in r.keys() else None
            label = r["kind"] + (f" mode={r['mode']}" if r["mode"] else "") + (" (inactive)" if "active" in r.keys() and not r["active"] else "")
            out.append(_doc(f"{prefix}memory:{r['id']}", "memory", f"memory #{r['id']} ({r['kind']})",
                            [(ts, label, r["text"])], hashlib.sha1(json.dumps(dict(r), default=str).encode()).hexdigest()[:16],
                            agent="aetheris", ts=ts))
    if "messages" in tables:  # other people's Discord messages: one doc per channel per day
        days = {}
        for r in c.execute("SELECT ts, guild, channel, author, bot, content, attachments FROM messages ORDER BY id"):
            d = datetime.fromtimestamp(r["ts"], config.TZ).strftime("%Y-%m-%d")
            where = f"{r['guild'] or 'DM'} #{r['channel'] or '?'}"
            body = (r["content"] or "") + (f"\n[attachments: {r['attachments']}]" if r["attachments"] else "")
            days.setdefault((d, where), []).append((r["ts"], f"{r['author']}{' (bot)' if r['bot'] else ''}", body))
        for (d, where), segs in days.items():
            out.append(_doc(f"{prefix}discord:{where}:{d}", "discord", f"Discord {where} {d}", segs,
                            f"{len(segs)}:{segs[-1][0]}", agent="discord", thread=where, ts=segs[-1][0]))
    rt = "community_reports"
    if rt in tables:
        for r in c.execute(f"SELECT * FROM {rt}"):
            body = f"{r['author']} in #{r['channel']} ({r['link']})\n{r['text']}\n\nsummary: {r['summary']}\n" \
                   f"severity {r['severity']}, status {r['status']}, worker {r['worker_id'] or '-'}, folder {r['folder'] or '-'}"
            out.append(_doc(f"{prefix}community:{r['id']}", "community", f"community report #{r['id']}: {(r['summary'] or '')[:80]}",
                            [(r["created"], "report", body)], f"{r['status']}:{r['acted']}:{r['worker_id']}",
                            agent="community-watcher", thread="community", ts=r["created"]))
    c.close()
    return out


def _sig(p: Path) -> str:
    st = p.stat()
    return f"{st.st_mtime_ns}:{st.st_size}"


def local_file_docs() -> list[tuple[str, Path, callable]]:
    """(doc_id, path, loader) for files on this host (the VM)."""
    from . import threads, transcripts
    items = []
    for d in transcripts.dirs():
        if not d.exists():
            continue
        for f in d.glob("*.jsonl"):
            items.append((f"transcript:{f.stem}", f, _load_transcript))
        for f in d.glob("*.md"):
            if not f.with_suffix(".jsonl").exists():
                items.append((f"transcript:{f.stem}", f, _load_md("transcript", "aetheris")))
    if threads.ARCHIVE.exists():
        for f in threads.ARCHIVE.glob("*.md"):
            if f.name != "index.md":
                items.append((f"thread:{f.stem}", f, _load_md("thread-archive", "")))
    return items


def _load_transcript(doc_id, f: Path) -> dict:
    msgs = [json.loads(l) for l in f.read_text(errors="replace").splitlines() if l.strip()]
    m = re.match(r"(\d{4}-\d{2}-\d{2})_(\d{6})_compaction_(.*)", f.stem)
    ts = f.stat().st_mtime
    key = m.group(3) if m else f.stem
    return _doc(doc_id, "transcript", f"compaction transcript {key} ({f.name})", segs_from_messages(msgs, ts),
                _sig(f), agent="aetheris", thread="dm" if key == "main" else key, ts=ts)


def _load_md(source, agent):
    def load(doc_id, f: Path) -> dict:
        ts = f.stat().st_mtime
        thread = re.sub(r"-\d{15,}$", "", f.stem) if source == "thread-archive" else ""
        return _doc(doc_id, source, f.name, segs_from_markdown(f.read_text(errors="replace"), ts), _sig(f),
                    agent=agent, thread=thread, ts=ts)
    return load


# --- worker host (export side: stdlib only)
REPO_DOCS = ("HANDOFF.md", "CLAUDE.md", "AGENTS.md", "LEDGER.md", "PLAN.md", "README.md", "CHANGELOG.md",
             "docs/LEDGER.md", "docs/HANDOFF.md", "docs/PLAN.md")


EXPORT_ROOTS = ["~", "~/Projects"]           # set from --roots by the brain (config workers.project_roots)
EXPORT_REPORTS = "~/Projects/community-reports"  # set from --reports (config community_watch.reports_dir)


def _home_path(home: Path, p: str) -> Path:
    return home / p[2:] if p.startswith("~/") else (home if p == "~" else Path(p))


def _repos(home: Path) -> list[Path]:
    seen, out = set(), []
    for base in [_home_path(home, r) for r in EXPORT_ROOTS]:
        if not base.exists():
            continue
        for d in sorted(base.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and (d / ".git").exists() and d.resolve() not in seen:
                seen.add(d.resolve())
                out.append(d)
    return out


def remote_items(home: Path) -> list[tuple[str, str, str]]:
    """(doc_id, kind, path) for everything worth indexing on the worker host."""
    items = []
    proj = home / ".claude/projects"
    if proj.exists():
        for f in proj.rglob("*.jsonl"):
            rel = f.relative_to(proj)
            items.append((f"cc:{rel.with_suffix('')}", "claude", str(f)))
    for r in _repos(home):
        for name in REPO_DOCS:
            f = r / name
            if f.is_file() and not skip_path(f):
                items.append((f"repo:{r.name}/{name}", "repodoc", str(f)))
        items.append((f"git:{r.name}", "git", str(r)))
    hr = _home_path(home, EXPORT_REPORTS)
    if hr.exists():
        for f in hr.rglob("*"):
            if f.is_file() and f.suffix in (".md", ".txt", ".json") and not skip_path(f) and f.stat().st_size < 2_000_000:
                items.append((f"community-file:{f.relative_to(hr)}", "communityfile", str(f)))
    old = home / ".local/share/aetheris/aetheris.db"
    if old.exists():
        items.append(("remote-db", "db", str(old)))
    return items


def _git_sig(repo: str) -> str:
    r = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20)
    return r.stdout.strip() or "none"


def remote_sig(kind: str, path: str) -> str:
    if kind == "git":
        return _git_sig(path)
    if kind == "db":
        p = Path(path)
        return ":".join(_sig(x) for x in (p, Path(path + "-wal")) if x.exists())
    return _sig(Path(path))


def remote_load(doc_id: str, kind: str, path: str, sig: str) -> list[dict]:
    p = Path(path)
    if kind == "claude":
        segs, meta = segs_from_claude_jsonl(p)
        proj = _project_from_dir(Path(doc_id[3:]).parts[0])
        title = meta.get("title") or meta.get("ai_title") or "Claude Code session"
        ts = segs[-1][0] if segs else p.stat().st_mtime
        return [_doc(doc_id, "agent", f"{title} [{proj}] session {meta.get('session') or p.stem}", segs, sig,
                     agent=meta.get("title") or "claude-code", thread=proj, ts=ts) | {"session": meta.get("session") or p.stem}]
    if kind == "repodoc":
        ts = p.stat().st_mtime
        repo = doc_id[5:].split("/")[0]
        return [_doc(doc_id, "repo-doc", f"{repo}/{p.name}", segs_from_markdown(p.read_text(errors="replace"), ts),
                     sig, agent="", thread=repo, ts=ts)]
    if kind == "git":
        r = subprocess.run(["git", "-C", path, "log", "-n", "600", "--date=unix",
                            "--format=%x1e%H%x1f%at%x1f%an%x1f%s%x1f%b"], capture_output=True, text=True, timeout=60)
        segs = []
        for rec in r.stdout.split("\x1e"):
            f = rec.split("\x1f")
            if len(f) >= 5:
                segs.append((float(f[1]), f"commit {f[0][:9]} by {f[2]}", f"{f[3]}\n{f[4].strip()}"))
        segs.reverse()
        return [_doc(doc_id, "changelog", f"git log of {Path(path).name}", segs, sig, thread=Path(path).name,
                     ts=segs[-1][0] if segs else None)]
    if kind == "communityfile":
        ts = p.stat().st_mtime
        return [_doc(doc_id, "community", f"community-reports/{doc_id.split(':', 1)[1]}",
                     segs_from_markdown(p.read_text(errors="replace"), ts),
                     sig, agent="community-watcher", thread="community", ts=ts)]
    if kind == "db":
        return db_docs(p, prefix="remote-")
    return []


def export(known: dict, home: Path | None = None, out=sys.stdout) -> None:
    """Worker-host side: stream changed docs as JSONL. Last line: {"present": [...ids...]} so deletions propagate."""
    home = home or Path.home()
    present = []
    for doc_id, kind, path in remote_items(home):
        try:
            sig = remote_sig(kind, path)
        except Exception:
            continue
        present.append(doc_id)
        if known.get(doc_id) == sig:
            if kind == "db":  # unchanged db: keep all its sub-docs
                present.extend(k for k in known if k.startswith("remote-"))
            continue
        try:
            docs = remote_load(doc_id, kind, path, sig)
            if kind == "db":  # a marker doc carries the db's own signature
                docs.append(_doc(doc_id, "meta", "worker-host aetheris.db (older install)", [], sig))
            for d in docs:
                present.append(d["id"])
                if known.get(d["id"]) == d["sig"]:
                    continue
                d["segs"] = [(ts, scrub(label), scrub(body)) for ts, label, body in d["segs"]]
                out.write(json.dumps(d, ensure_ascii=False) + "\n")
        except Exception as e:
            out.write(json.dumps({"error": f"{doc_id}: {e!r}"}) + "\n")
    out.write(json.dumps({"present": present}) + "\n")
    out.flush()


# ----------------------------------------------------------------------------------------------- embedder
# Rule: embedding/indexing/batch jobs use at most recall.threads threads, run at nice 19 + idle IO, and never
# starve interactive work (an unbounded backfill once pegged a 24-thread worker host at load 40 and dropped workers).
MAX_THREADS = 4


def clamp_threads(n) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 2
    return max(1, min(n, MAX_THREADS))


def batch_priority() -> None:
    """Drop this process to nice 19 and the idle IO class (best effort; only ever lowers priority)."""
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except Exception:
        pass
    try:
        import subprocess
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], capture_output=True, timeout=5)
    except Exception:
        pass


class Embedder:
    """snowflake-arctic-embed-m-v1.5 via onnxruntime on CPU (identical to Source's librarian)."""

    def __init__(self, model_dir: Path = MODEL_DIR, threads: int | None = None):
        threads = clamp_threads(threads if threads is not None else os.environ.get("AETHERIS_RECALL_THREADS", "2"))
        self.threads = threads
        import onnxruntime as ort
        from tokenizers import Tokenizer
        self.tok = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tok.enable_truncation(max_length=512)
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        self.sess = ort.InferenceSession(str(model_dir / "onnx" / "model.onnx"), so, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def encode(self, texts: list[str], query: bool = False):
        import numpy as np
        if query:
            texts = [QUERY_PREFIX + t for t in texts]
        encs = self.tok.encode_batch(texts)
        L = max(len(e.ids) for e in encs)
        ids = np.zeros((len(encs), L), np.int64)
        mask = np.zeros_like(ids)
        for i, e in enumerate(encs):
            ids[i, :len(e.ids)] = e.ids
            mask[i, :len(e.ids)] = 1
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        out = self.sess.run(None, feed)[0]
        v = out[:, 0, :] if out.ndim == 3 else out  # CLS pooling
        v = v / np.linalg.norm(v, axis=1, keepdims=True)
        return v.astype(np.float32)


def download_model(model_dir: Path = MODEL_DIR) -> None:
    import urllib.request
    for rel in MODEL_FILES:
        dst = model_dir / rel
        if dst.exists() and dst.stat().st_size > 0:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/{MODEL_REPO}/resolve/main/{rel}"
        print(f"[recall] downloading {url}", flush=True)
        tmp = dst.with_name(dst.name + ".part")
        with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
            while b := r.read(1 << 20):
                f.write(b)
        os.replace(tmp, dst)


_emb = None
_emb_failed = 0.0
_emb_lock = threading.Lock()


def embedder() -> Embedder | None:
    """The shared embedder, or None (keyword search still works). A failed load is retried after 5 minutes."""
    global _emb, _emb_failed
    with _emb_lock:
        if _emb is None and time.time() - _emb_failed > 300 and (MODEL_DIR / "onnx" / "model.onnx").exists():
            try:
                _emb = Embedder()
            except Exception as e:
                print(f"[recall] embedder unavailable: {e!r}", file=sys.stderr)
                _emb_failed = time.time()
        return _emb


# ----------------------------------------------------------------------------------------------- store
SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (id TEXT PRIMARY KEY, source TEXT, title TEXT, agent TEXT, thread TEXT, ts REAL,
  sig TEXT, text TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS chunks (id INTEGER PRIMARY KEY, doc_id TEXT, ord INTEGER, start INTEGER, ts REAL,
  source TEXT, agent TEXT, thread TEXT, hash TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS ix_chunks_doc ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS ix_chunks_hash ON chunks(hash);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(title, text, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS vecs (hash TEXT PRIMARY KEY, emb BLOB);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def connect(path: Path | None = None, ro: bool = False) -> sqlite3.Connection:
    path = Path(path or DB)
    if ro:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False, timeout=30)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(path, check_same_thread=False, timeout=60)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")  # a rebuildable index: don't saturate the disk with fsyncs
        c.executescript(SCHEMA)
    c.row_factory = sqlite3.Row
    return c


def _bump(c):
    c.execute("INSERT INTO meta(k,v) VALUES('gen','1') ON CONFLICT(k) DO UPDATE SET v=CAST(v AS INTEGER)+1")


def upsert(c: sqlite3.Connection, d: dict) -> int:
    """Store one doc (scrubbing every segment), re-chunk it, return the number of chunks."""
    segs = [(ts, scrub(label or ""), scrub(body or "")) for ts, label, body in d["segs"]]
    text, spans = build_doc(segs)
    chunks = chunk_spans(spans)
    title = scrub(d.get("title") or d["id"])
    hashes = [hashlib.sha1(body.strip().encode()).hexdigest() for _, _, body in chunks]
    old = c.execute("SELECT id, ord, hash, start FROM chunks WHERE doc_id=? ORDER BY ord", (d["id"],)).fetchall()
    old_title = c.execute("SELECT title FROM docs WHERE id=?", (d["id"],)).fetchone()
    # growing docs (agent sessions, the day's audit) mostly append: keep the unchanged leading chunks and rewrite
    # only from the first changed one (was: every chunk of the doc deleted and re-inserted on each change, which
    # is what bloated the WAL and the CPU time of incremental runs)
    keep = 0
    if old_title and old_title[0] == title:
        while keep < len(old) and keep < len(chunks) and old[keep][2] == hashes[keep] \
                and old[keep][1] == keep and old[keep][3] == chunks[keep][0]:
            keep += 1
    drop = [r[0] for r in old[keep:]]
    if drop:
        c.executemany("DELETE FROM chunks_fts WHERE rowid=?", [(i,) for i in drop])
        c.executemany("DELETE FROM chunks WHERE id=?", [(i,) for i in drop])
    c.execute("INSERT OR REPLACE INTO docs(id,source,title,agent,thread,ts,sig,text,updated) VALUES(?,?,?,?,?,?,?,?,?)",
              (d["id"], d["source"], title, d.get("agent") or "", d.get("thread") or "", d.get("ts"), d["sig"], text,
               time.time()))
    if keep:
        c.execute("UPDATE chunks SET source=?, agent=?, thread=? WHERE doc_id=? AND ord<?",
                  (d["source"], d.get("agent") or "", d.get("thread") or "", d["id"], keep))
    for n, (off, ts, body) in enumerate(chunks):
        if n < keep:
            continue
        h = hashes[n]
        cur = c.execute("INSERT INTO chunks(doc_id,ord,start,ts,source,agent,thread,hash,text) VALUES(?,?,?,?,?,?,?,?,?)",
                        (d["id"], n, off, ts or d.get("ts"), d["source"], d.get("agent") or "", d.get("thread") or "", h, body))
        c.execute("INSERT INTO chunks_fts(rowid,title,text) VALUES(?,?,?)", (cur.lastrowid, title, body))
    return len(chunks) - keep


def delete_doc(c, doc_id: str) -> None:
    ids = [r[0] for r in c.execute("SELECT id FROM chunks WHERE doc_id=?", (doc_id,))]
    c.executemany("DELETE FROM chunks_fts WHERE rowid=?", [(i,) for i in ids])
    c.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
    c.execute("DELETE FROM docs WHERE id=?", (doc_id,))


def embed_missing(c, emb: Embedder, batch: int = 16, log=print) -> int:
    batch_priority()  # batch work only (never runs in the brain process)
    rows = c.execute("SELECT c.hash, min(c.text) AS text, min(d.title) AS title FROM chunks c JOIN docs d ON d.id=c.doc_id "
                     "LEFT JOIN vecs v ON v.hash=c.hash WHERE v.hash IS NULL GROUP BY c.hash").fetchall()
    rows = sorted(rows, key=lambda r: len(r["text"]))
    t0, done = time.time(), 0
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        vecs = emb.encode([f"{r['title']}\n{r['text']}" for r in part])
        c.executemany("INSERT OR REPLACE INTO vecs(hash,emb) VALUES(?,?)", [(r["hash"], v.tobytes()) for r, v in zip(part, vecs)])
        done += len(part)
        if done % (batch * 20) == 0:
            c.commit()
            log(f"[recall] embedded {done}/{len(rows)} ({done / max(1e-6, time.time() - t0):.1f}/s)")
    c.commit()
    return done


def _gc(c) -> None:
    c.execute("DELETE FROM vecs WHERE hash NOT IN (SELECT DISTINCT hash FROM chunks)")


# ----------------------------------------------------------------------------------------------- indexing
def _remote_cmd() -> list[str] | None:
    host = os.environ.get("AETHERIS_RECALL_REMOTE", config.WORKER_HOST)
    if not host or not config.get("recall.remote_export", True):
        return None
    import shlex
    rd = config.REMOTE_AETHERIS_DIR
    roots = ",".join(config.get("workers.project_roots") or ["~"])
    reports = config.get("community_watch.reports_dir") or "~/Projects/community-reports"
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host,
            f"cd {shlex.quote(rd)} && AETHERIS_CONFIG=/nonexistent PYTHONPATH={shlex.quote(rd)} nice -n 19 ionice -c3 "
            f"python3 -m aetheris.recall export --roots {shlex.quote(roots)} --reports {shlex.quote(reports)}"]


def index(rebuild: bool = False, remote: bool = True, embed: bool = True, log=print) -> dict:
    """Incremental (re)index of every source. Safe to run while the brain queries (WAL)."""
    import fcntl
    lock = open(config.WORK / "recall.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("[recall] another index run holds the lock; skipping")
        return {"skipped": True}
    t0 = time.time()
    c = connect()
    if rebuild:
        c.executescript("DELETE FROM chunks; DELETE FROM chunks_fts; DELETE FROM docs;")
        c.commit()
    known = {r["id"]: r["sig"] for r in c.execute("SELECT id, sig FROM docs")}
    stats = {"changed": 0, "chunks": 0, "deleted": 0, "errors": []}
    seen = set()

    def put(d):
        seen.add(d["id"])
        if known.get(d["id"]) == d["sig"]:
            return
        stats["chunks"] += upsert(c, d)
        stats["changed"] += 1
        if stats["changed"] % 50 == 0:
            c.commit()

    # local: live aetheris.db + transcripts + archived threads
    for d in db_docs(config.DB_PATH):
        put(d)
    for doc_id, f, loader in local_file_docs():
        seen.add(doc_id)
        try:
            if skip_path(f) or known.get(doc_id) == _sig(f):
                continue
            put(loader(doc_id, f))
        except Exception as e:
            stats["errors"].append(f"{doc_id}: {e!r}")
    c.commit()
    local_prefixes = ("conv:", "audit:", "worker:", "memory:", "community:", "transcript:", "thread:", "discord:")
    # remote: the worker host (Claude Code sessions of every agent, repo docs, changelogs, report files, old db)
    remote_ok = False
    cmd = _remote_cmd() if remote else None
    if cmd:
        rknown = {k: v for k, v in known.items() if not k.startswith(local_prefixes)}
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            p.stdin.write(json.dumps(rknown))
            p.stdin.close()
            for line in p.stdout:
                o = json.loads(line)
                if "present" in o:
                    seen.update(o["present"])
                    remote_ok = True
                elif "error" in o:
                    stats["errors"].append(o["error"])
                else:
                    put(o)
            p.wait(timeout=600)
            if p.returncode:
                stats["errors"].append(f"remote export rc={p.returncode}: {p.stderr.read()[-500:]}")
                remote_ok = False
        except Exception as e:
            stats["errors"].append(f"remote export failed: {e!r}")
    c.commit()
    # deletions: only for sources we actually enumerated this run
    for doc_id in known:
        if doc_id in seen:
            continue
        if doc_id.startswith(local_prefixes) or remote_ok:
            delete_doc(c, doc_id)
            stats["deleted"] += 1
    _tag_workers(c)  # agent tagging: Claude Code session ids -> Aetheris worker ids
    _gc(c)
    _bump(c)
    c.commit()
    if embed:
        emb = embedder()
        if emb:
            stats["embedded"] = embed_missing(c, emb, log=log)
        else:
            stats["errors"].append(f"no embedding model at {MODEL_DIR} (run: aetheris-recall setup); keyword search only")
    _bump(c)
    c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('last_index',?)", (json.dumps({"at": time.time(), **stats}),))
    c.commit()
    try:  # fold the WAL back into the db and shrink it (it grew unbounded: 47-62 MB between runs)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass
    stats["seconds"] = round(time.time() - t0, 1)
    stats.update(corpus_stats(c))
    c.close()
    lock.close()
    return stats


def _tag_workers(c) -> None:
    """Claude Code sessions started by Aetheris get the worker id (and kind) as their agent tag."""
    if not config.DB_PATH.exists():
        return
    j = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=30)
    try:
        rows = j.execute("SELECT id, kind, project, session_id FROM workers WHERE session_id IS NOT NULL").fetchall()
    finally:
        j.close()
    for wid, kind, project, sid in rows:
        like = f"cc:%/{sid}"
        tag = f"{wid} ({kind})"
        c.execute("UPDATE docs SET agent=? WHERE id LIKE ? AND agent!=?", (tag, like, tag))
        c.execute("UPDATE chunks SET agent=? WHERE doc_id LIKE ? AND agent!=?", (tag, like, tag))


def corpus_stats(c=None) -> dict:
    own = c is None
    c = c or connect(ro=True)
    try:
        r = c.execute("SELECT (SELECT count(*) FROM docs) d, (SELECT count(*) FROM chunks) n, "
                      "(SELECT coalesce(sum(length(text)),0) FROM docs) b, (SELECT count(*) FROM vecs) v").fetchone()
        by = {s: n for s, n in c.execute("SELECT source, count(*) FROM docs GROUP BY source")}
        return {"docs": r["d"], "chunks": r["n"], "chars": r["b"], "vectors": r["v"], "by_source": by}
    finally:
        if own:
            c.close()


# ----------------------------------------------------------------------------------------------- search
_cache = {"gen": None, "ids": None, "mat": None}
_cache_lock = threading.Lock()
_ro = threading.local()


def _con() -> sqlite3.Connection:
    c = getattr(_ro, "c", None)
    if c is None:
        c = _ro.c = connect(ro=True)
    return c


def _trim_heap() -> None:
    """Give freed heap pages back to the OS (glibc only; a no-op elsewhere)."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def _matrix(c):
    import numpy as np
    gen = (c.execute("SELECT v FROM meta WHERE k='gen'").fetchone() or [None])[0]
    with _cache_lock:
        if _cache["gen"] != gen or _cache["mat"] is None:
            # Streamed into one preallocated array: fetchall() + b"".join() held three copies of the matrix at once
            # (~2.7 GB for 290k chunks) and left the brain's heap fragmented at ~4 GB RSS after every reindex. The
            # old matrix is dropped first, so a rebuild never holds two.
            _cache.update(ids=None, mat=None)
            n = c.execute("SELECT count(*) FROM chunks c JOIN vecs v ON v.hash=c.hash").fetchone()[0]
            ids = np.empty(n, np.int64)
            mat = np.empty((n, DIM), np.float32)
            i = 0
            cur = c.execute("SELECT c.id, v.emb FROM chunks c JOIN vecs v ON v.hash=c.hash")
            while i < n:
                batch = cur.fetchmany(4096)
                if not batch:
                    break
                for cid, emb in batch:
                    if i >= n:
                        break
                    if len(emb) != DIM * 4:
                        continue            # a malformed vector is skipped, not fatal
                    ids[i] = cid
                    mat[i] = np.frombuffer(emb, np.float32)
                    i += 1
            ids, mat = ids[:i], mat[:i]     # rows added between the count and the scan are picked up next gen
            _cache.update(gen=gen, ids=ids, mat=mat)
            _trim_heap()
        return _cache["ids"], _cache["mat"]


def _fts_query(q: str) -> str:
    toks = [t.replace("'", "") for t in re.findall(r"[A-Za-z0-9']+", q)]
    toks = [t for t in toks if len(t) > 1 or t.isdigit()]
    return " OR ".join(f'"{t}"' for t in toks[:24]) or '""'


def _date_bound(s, end=False):
    if not s:
        return None
    s = str(s).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            d = datetime.fromisoformat(s).replace(tzinfo=config.TZ)
            return d.timestamp() + (86400 if end else 0)
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=config.TZ)).timestamp()
    except ValueError:
        raise ValueError(f"bad date {s!r}: use YYYY-MM-DD or ISO datetime")


SOURCES = ("conversation", "transcript", "thread-archive", "agent", "worker", "audit", "memory", "community",
           "repo-doc", "changelog")


def _filters(source=None, since=None, until=None, agent=None, thread=None):
    w, a = [], []
    if source:
        srcs = [s.strip() for s in re.split(r"[,|]", source) if s.strip()]
        w.append("(" + " OR ".join("c.source LIKE ?" for _ in srcs) + ")")
        a += [f"{s}%" for s in srcs]
    if since:
        w.append("c.ts >= ?")
        a.append(_date_bound(since))
    if until:
        w.append("c.ts < ?")
        a.append(_date_bound(until, end=True))
    if agent:
        w.append("c.agent LIKE ?")
        a.append(f"%{agent}%")
    if thread:
        w.append("(c.thread LIKE ? OR c.doc_id LIKE ?)")
        a += [f"%{thread}%", f"%{thread}%"]
    return w, a


def search_hits(query: str, k: int = 8, source=None, since=None, until=None, agent=None, thread=None,
                mode: str = "hybrid") -> list[dict]:
    import numpy as np
    if not DB.exists():
        return []
    c = _con()
    k = max(1, min(int(k or 8), 25))
    where, args = _filters(source, since, until, agent, thread)
    wsql = (" AND " + " AND ".join(where)) if where else ""
    lex = []
    if mode in ("hybrid", "keyword"):
        try:
            lex = [r[0] for r in c.execute(
                f"SELECT f.rowid FROM chunks_fts f JOIN chunks c ON c.id=f.rowid WHERE chunks_fts MATCH ? {wsql} "
                "ORDER BY bm25(chunks_fts, 2.0, 1.0) LIMIT 80", [_fts_query(query)] + args)]
        except sqlite3.OperationalError:
            lex = []
    sem = []
    emb = embedder() if mode in ("hybrid", "semantic") else None
    if emb:
        ids, mat = _matrix(c)
        if len(ids):
            qv = emb.encode([query], query=True)[0]
            sims = mat @ qv
            if where:
                ok = {r[0] for r in c.execute(f"SELECT c.id FROM chunks c WHERE 1=1 {wsql}", args)}
                mask = np.fromiter((i in ok for i in ids), bool, len(ids))
                sims = np.where(mask, sims, -2)
            top = np.argsort(-sims)[:80]
            sem = [int(ids[i]) for i in top if sims[i] > 0.15]
    scores = {}
    for rank, cid in enumerate(lex):
        scores[cid] = scores.get(cid, 0) + 1 / (60 + rank)
    for rank, cid in enumerate(sem):
        scores[cid] = scores.get(cid, 0) + 1 / (60 + rank)
    order = [cid for cid, _ in sorted(scores.items(), key=lambda x: -x[1])][: k * 6]
    if not order:
        return []
    rows = {r["id"]: r for r in c.execute(
        "SELECT c.id, c.doc_id, c.start, c.ts, c.source, c.agent, c.thread, c.hash, c.text, d.title, length(d.text) AS dlen "
        f"FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE c.id IN ({','.join('?' * len(order))})", order)}
    out, per, hashes = [], {}, set()
    for cid in order:
        r = rows.get(cid)
        if not r or r["hash"] in hashes or per.get(r["doc_id"], 0) >= 2:   # dedupe identical text; 2 per doc
            continue
        hashes.add(r["hash"])
        per[r["doc_id"]] = per.get(r["doc_id"], 0) + 1
        out.append(dict(r) | {"score": round(scores[cid], 5), "lex": cid in lex, "sem": cid in sem})
        if len(out) >= k:
            break
    return out


def _snippet(text: str, query: str, n: int = 700) -> str:
    text = text.strip()
    if len(text) <= n:
        return text
    low = text.lower()
    pos = [low.find(w.lower()) for w in re.findall(r"[A-Za-z0-9]{3,}", query)]
    pos = [p for p in pos if p >= 0]
    start = max(0, min(pos) - n // 4) if pos else 0
    start = min(start, len(text) - n)
    return ("…" if start else "") + text[start:start + n].strip() + ("…" if start + n < len(text) else "")


def search(query: str, k: int = 8, source=None, since=None, until=None, agent=None, thread=None) -> str:
    """Formatted ranked hits for the brain/workers."""
    if not query or not query.strip():
        return stats_text()
    t0 = time.time()
    try:
        _date_bound(since), _date_bound(until, end=True)   # validate filters even when the index is empty
        hits = search_hits(query, k, source, since, until, agent, thread)
    except ValueError as e:
        return f"ERROR: {e}"
    ms = int((time.time() - t0) * 1000)
    if not hits:
        return f"no memory hits for {query!r}" + (f" (filters: source={source} since={since} until={until} agent={agent} thread={thread})"
                                                  if any((source, since, until, agent, thread)) else "") + f" [{ms} ms]"
    lines = [f"{len(hits)} memory hit(s) for {query!r} [{ms} ms, hybrid BM25+semantic]. Read more: archive action=read "
             "file=<doc> offset=<n>."]
    for n, h in enumerate(hits, 1):
        tag = " · ".join(x for x in (h["source"], h["agent"], h["thread"]) if x)
        lines.append(f"\n{n}. {h['title']} — {_iso(h['ts']) or 'undated'} [{tag}]\n   doc={h['doc_id']} offset={h['start']} "
                     f"(of {h['dlen']})\n   " + _snippet(h["text"], query).replace("\n", "\n   "))
    return "\n".join(lines)


def read(doc_id: str, offset: int = 0, max_chars: int = 12000) -> str | None:
    """Page through an indexed doc's full (scrubbed) text. None if no such doc."""
    if not DB.exists():
        return None
    r = _con().execute("SELECT title, source, text FROM docs WHERE id=?", (doc_id,)).fetchone()
    if not r:
        return None
    t = r["text"]
    offset = max(0, int(offset or 0))
    chunk = t[offset:offset + max_chars]
    end = offset + len(chunk)
    more = f"; read again with offset={end} for more" if end < len(t) else " (end)"
    return f"[{doc_id} ({r['source']}: {r['title']}): chars {offset}-{end} of {len(t)}{more}]\n" + chunk


def stats_text() -> str:
    if not DB.exists():
        return "memory index not built yet (aetheris-recall index)"
    c = _con()
    s = corpus_stats(c)
    last = c.execute("SELECT v FROM meta WHERE k='last_index'").fetchone()
    li = json.loads(last[0]) if last else {}
    return (f"Long-term memory index: {s['docs']} docs, {s['chunks']} chunks, {s['chars'] / 1e6:.1f} M chars, "
            f"{s['vectors']} vectors. By source: {s['by_source']}. Last index: {_iso(li.get('at'))} "
            f"({li.get('changed', '?')} docs changed). Sources: {', '.join(SOURCES)}.")


def warm() -> None:
    """Load the model and vector matrix so the first query is fast."""
    try:
        if embedder() and DB.exists():
            _matrix(_con())
            embedder().encode(["warm up"], query=True)
    except Exception as e:
        print(f"[recall] warm failed: {e!r}", file=sys.stderr)


# ----------------------------------------------------------------------------------------------- CLI
def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="aetheris-recall", description="Aetheris long-term memory index")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", help="download the embedding model")
    p = sub.add_parser("index", help="incremental index of all sources")
    p.add_argument("--no-remote", action="store_true")
    p.add_argument("--no-embed", action="store_true")
    p = sub.add_parser("rebuild", help="drop the index and rebuild it from scratch (embeddings are reused)")
    p.add_argument("--no-remote", action="store_true")
    p = sub.add_parser("search", help="query the index")
    p.add_argument("query")
    p.add_argument("-k", type=int, default=8)
    for f in ("source", "since", "until", "agent", "thread"):
        p.add_argument(f"--{f}")
    p = sub.add_parser("read")
    p.add_argument("doc")
    p.add_argument("--offset", type=int, default=0)
    sub.add_parser("stats")
    ex = sub.add_parser("export", help="(worker-host side) stream changed docs; known sigs as JSON on stdin")
    ex.add_argument("--roots", default="~,~/Projects", help="comma-separated project roots")
    ex.add_argument("--reports", default="~/Projects/community-reports")
    a = ap.parse_args(argv)
    if a.cmd != "search":
        batch_priority()
    if a.cmd == "setup":
        download_model()
        print("model ready:", MODEL_DIR)
    elif a.cmd in ("index", "rebuild"):
        if a.cmd == "rebuild" or not (MODEL_DIR / "onnx" / "model.onnx").exists():
            try:
                download_model()
            except Exception as e:
                print(f"[recall] model download failed: {e!r}", file=sys.stderr)
        s = index(rebuild=a.cmd == "rebuild", remote=not a.no_remote, embed=not getattr(a, "no_embed", False))
        print(json.dumps(s, indent=1, default=str))
    elif a.cmd == "search":
        print(search(a.query, a.k, a.source, a.since, a.until, a.agent, a.thread))
    elif a.cmd == "read":
        print(read(a.doc, a.offset) or f"no doc {a.doc}")
    elif a.cmd == "stats":
        print(stats_text())
    elif a.cmd == "export":
        global EXPORT_ROOTS, EXPORT_REPORTS
        EXPORT_ROOTS = [r for r in a.roots.split(",") if r]
        EXPORT_REPORTS = a.reports
        raw = sys.stdin.read()
        export(json.loads(raw) if raw.strip() else {})


if __name__ == "__main__":
    main()
