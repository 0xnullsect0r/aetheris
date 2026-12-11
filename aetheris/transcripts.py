"""Full, verbatim conversation transcripts saved before every history compaction.

save(key, msgs) writes the messages about to be compacted, untruncated, as two files on the Aetheris VM:
  <TRANSCRIPTS>/YYYY-MM-DD_HHMMSS_compaction_<key>.jsonl  one API message per line, exactly as stored
                                                          (text, tool_use, tool_result, thinking...)
  <TRANSCRIPTS>/YYYY-MM-DD_HHMMSS_compaction_<key>.md     the same, rendered for reading and grep
Writes are atomic (tmp + fsync + rename) and verified by reading back; any failure raises, so the caller
can refuse to compact rather than lose history. If the primary directory fails, a fallback directory
under AETHERIS_DATA is tried. The archive tool searches/reads these alongside archived threads.
"""
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

from . import config

log = logging.getLogger("aetheris.transcripts")

TRANSCRIPTS = Path(os.environ.get("AETHERIS_TRANSCRIPTS", str(config.HOME / "transcripts"))).expanduser()
FALLBACK = config.DATA / "transcripts"
MARK = "full transcript: "


def dirs() -> list[Path]:
    return [TRANSCRIPTS, FALLBACK] if FALLBACK != TRANSCRIPTS else [TRANSCRIPTS]


def _slug(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", s or "main").strip("-")[:40] or "main"


def _block_md(b) -> str:
    if isinstance(b, str):
        return b
    t = b.get("type")
    if t == "text":
        return b.get("text", "")
    if t == "tool_use":
        return (f"[tool_use {b.get('name')} id={b.get('id')}]\n```json\n"
                f"{json.dumps(b.get('input'), indent=1, ensure_ascii=False)}\n```")
    if t == "tool_result":
        c = b.get("content")
        body = c if isinstance(c, str) else "\n".join(_block_md(x) for x in (c or []))
        err = " ERROR" if b.get("is_error") else ""
        return f"[tool_result{err} for {b.get('tool_use_id')}]\n```\n{body}\n```"
    if t == "thinking":
        return f"[thinking]\n{b.get('thinking', '')}"
    if t == "redacted_thinking":
        return "[redacted_thinking]"
    if t == "image":
        return f"[image {((b.get('source') or {}).get('media_type')) or ''}]"
    return f"[{t}]\n```json\n{json.dumps(b, indent=1, ensure_ascii=False, default=str)}\n```"


def render_md(key: str, msgs: list, when: str) -> str:
    out = [f"# Aetheris conversation transcript: {key}", "",
           f"- saved: {when} (before compaction)", f"- messages: {len(msgs)}", ""]
    for n, m in enumerate(msgs, 1):
        c = m.get("content")
        blocks = [c] if isinstance(c, str) else (c or [])
        out += [f"## {n}. {m.get('role')}", ""] + [_block_md(b) + "\n" for b in blocks]
    return "\n".join(out) + "\n"


def encode(data: str) -> bytes:
    """UTF-8 bytes, exactly what lands on disk. Lone surrogates (seen in some tool output) become \\udXXX
    escapes instead of raising, which inside the JSONL is still a valid JSON escape (round-trips)."""
    return data.encode("utf-8", errors="backslashreplace")


def _write(path: Path, data: str) -> None:
    """Atomic write (tmp + fsync + rename + dir fsync), verified by comparing the bytes read back with the
    bytes written. Binary I/O on both sides: no newline translation (\r in tool output used to fail a
    text-mode read-back) and no codec round-trip that could differ from what was written."""
    raw = encode(data)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    try:
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass  # some filesystems refuse directory fsync; the file itself is synced
    with open(path, "rb") as f:
        back = f.read()
    if back != raw:
        n = next((i for i, (a, b) in enumerate(zip(back, raw)) if a != b), min(len(back), len(raw)))
        raise OSError(f"verify failed for {path}: wrote {len(raw)} bytes, read {len(back)}, first diff at {n}")


def save(key: str, msgs: list) -> Path:
    """Write the full transcript; return the .md path. Raises if no directory could take it."""
    now = datetime.now().astimezone()
    jsonl = "".join(json.dumps(m, ensure_ascii=False, default=str) + "\n" for m in msgs)
    md = render_md(key, msgs, now.isoformat(timespec="seconds"))
    errors = []
    for d in dirs():
        try:
            d.mkdir(parents=True, exist_ok=True)
            base = d / f"{now:%Y-%m-%d_%H%M%S}_compaction_{_slug(key)}"
            if base.with_suffix(".md").exists():
                base = d / f"{base.name}_{now:%f}"
            _write(base.with_suffix(".jsonl"), jsonl)
            _write(base.with_suffix(".md"), md)
            if d != TRANSCRIPTS:
                log.error("transcript saved to FALLBACK dir %s (primary failed: %s)", d, errors)
            return base.with_suffix(".md")
        except Exception as e:
            errors.append(f"{d}: {e!r}")
            log.exception("transcript write failed in %s", d)
    raise OSError("could not save transcript: " + "; ".join(errors))


def carried_refs(msgs: list) -> list[str]:
    """Transcript paths mentioned in an earlier compaction summary, so the chain stays findable."""
    refs = []
    for m in msgs[:1]:
        c = m.get("content")
        text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
        refs += re.findall(r"(\S+_compaction_\S*?\.md)", text)
    return list(dict.fromkeys(refs))


def files() -> list[Path]:
    fs = [f for d in dirs() if d.exists() for f in d.glob("*.md")]
    return sorted(fs, key=lambda p: p.stat().st_mtime, reverse=True)


def find(name: str) -> Path | None:
    for d in dirs():
        f = d / Path(name).name
        if f.exists():
            return f
    return None


def index(limit: int = 40) -> str:
    fs = files()
    if not fs:
        return "(no compaction transcripts yet)"
    lines = [f"# Compaction transcripts ({len(fs)}, newest first, under {TRANSCRIPTS})", ""]
    lines += [f"- {f.name} ({f.stat().st_size // 1024} KB)" for f in fs[:limit]]
    return "\n".join(lines)
