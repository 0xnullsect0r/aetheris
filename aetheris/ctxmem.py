"""Which memories go into a turn's <context> block (prompt audit, AUDIT-prompts.md).

Before this, every turn carried every active memory (~150 rows, ~40 KB): directives that ended weeks ago but had
no end time ("no pings until he's back", followed by "he's back"), rows another row explicitly supersedes, and
old project notes, on every owner message, worker event and loop tick alike. The model read them as current and
replayed them (stale_memory). Now:

- directives: only the one in effect, scheduled future ones and recurring rules. An open-ended one-off is in
  effect only until a newer directive starts; the rest are history (the memory tool still lists them).
- a row that a newer row says it supersedes / overrides / replaces ("supersedes #26/#28") is hidden.
- grants and prefs: always (they are standing instructions), minus superseded ones.
- facts and notes: the newest `recent_days` days always; older ones only when they share distinctive words
  with this turn's input (the owner's message, or the events / audit text), so a project's decisions show up
  when that project comes up.
- worker-event and loop-tick turns get the same filter with a lower cap: they are about workers, not chat.
The model is told how many rows were left out and how to read them (memory action=list, archive).
"""
import re
import time

SUPERSEDE_RX = re.compile(r"\b(?:supersedes?|overrides?|replaces?)\b([^.;:]{0,80})", re.I)
REF_RX = re.compile(r"#(\d+)")
WORD_RX = re.compile(r"[a-z0-9][a-z0-9_.-]{3,}")
STOP = set("""about after again agent agents also always before being between could does doing done every from
have here into just keep like make more must never only other over said should some still such than that their
them then there these they this those through until very want were what when where which while will with would
your yours owner standing rule note fact pref grant today tomorrow message messages reply replies""".split())


def superseded_ids(rows) -> set[int]:
    out: set[int] = set()
    for r in rows:
        for m in SUPERSEDE_RX.finditer(r["text"] or ""):
            out |= {int(x) for x in REF_RX.findall(m.group(1)) if int(x) != r["id"]}
    return out


def words(text: str) -> set[str]:
    return {w.strip(".-_") for w in WORD_RX.findall((text or "").lower())} - STOP


def live_directives(rows, now: float) -> list:
    """Directives still worth showing: recurring ones, future one-offs, and the newest one-off that has started
    and not ended (an open-ended one is superseded by any later-starting directive)."""
    d = [r for r in rows if r["kind"] == "directive"]
    out = [r for r in d if r["rrule"] or (r["start_ts"] and r["start_ts"] > now)]
    started = [r for r in d if not r["rrule"] and (r["start_ts"] or r["created"] or 0) <= now
               and not (r["end_ts"] and r["end_ts"] < now)]
    if started:
        out.append(max(started, key=lambda r: ((r["start_ts"] or r["created"] or 0), r["id"])))
    return sorted(out, key=lambda r: r["id"])


def select(rows, text: str = "", kind: str = "owner", now: float | None = None, cap: int = 60,
           recent_days: float = 3.0) -> tuple[list, int]:
    """(rows to show, number left out). rows: active memory rows in id order (availability.active_memories)."""
    now = now or time.time()
    gone = superseded_ids(rows)
    keep_d = {r["id"] for r in live_directives(rows, now)}
    want = words(text)
    chosen, rel = [], []
    for r in rows:
        if r["id"] in gone:
            continue
        k = r["kind"]
        if k == "directive":
            if r["id"] in keep_d:
                chosen.append(r)
        elif k in ("grant", "pref"):
            chosen.append(r)
        elif (now - (r["created"] or 0)) < recent_days * 86400:
            chosen.append(r)
        else:
            hit = len(want & words(r["text"]))
            if hit >= 2 or (hit == 1 and len(want) <= 6):
                rel.append(r)
    if kind != "owner":
        cap = min(cap, 40)
    chosen = (chosen + rel)
    chosen.sort(key=lambda r: r["id"])
    if len(chosen) > cap:   # keep directives and grants, then the newest of the rest
        pinned = [r for r in chosen if r["kind"] in ("directive", "grant")]
        rest = [r for r in chosen if r["kind"] not in ("directive", "grant")][-max(cap - len(pinned), 0):]
        chosen = sorted(pinned + rest, key=lambda r: r["id"])
    return chosen, len(rows) - len(chosen)


# Resumed subscription sessions keep every earlier prompt, so an unchanged memories section is not resent.
# A session sees the full section again after FULL_EVERY turns, after a reset (fresh session, compaction) and
# whenever it changes. session -> (hash, turns since the full section was sent)
FULL_EVERY = 10
_seen: dict[str, tuple[int, int]] = {}


def unchanged(session: str, section: str) -> bool:
    h = hash(section)
    prev = _seen.get(session)
    if prev and prev[0] == h and prev[1] < FULL_EVERY:
        _seen[session] = (h, prev[1] + 1)
        return True
    _seen[session] = (h, 1)
    return False


def reset(session: str) -> None:
    _seen.pop(session, None)
