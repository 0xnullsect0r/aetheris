"""Owner intent for archive / restore / save-for-later, tolerant of how the owner actually says a project's name.

The owner dictates (speech-to-text mishears: "Sixmo Docker", "6-in-1 Docker", "SOC 2 tendency", "Cloud Trader
build", "Edexte"). Guards that need the owner's own word (approvals.approves, proactive's restore/later checks, a
send or start on an archived project) ask here instead of looking for the exact project key:

  resolve(text, keys)       -> [(key, score)] best first: the projects a phrase most plausibly names
  owner_intends(key, rx)    -> (ok, candidates, why): a recent owner message (this turn and the last few) has a
                               clause with the intent (rx) that names THIS project clearly; when the clause names
                               several near-equally, ok is False and the candidates come back to ask about
  note_discussed(key)       -> the project most recently discussed in a conversation, for "it", "that agent",
                               "that project", "this one"

The protection stays: without an owner message expressing the intent nothing is archived, restored or saved."""
from __future__ import annotations

import difflib
import re
import time

from . import config, db, threads

KV_DISCUSSED = "intent_last_discussed"    # conversation key -> {"key", "at"}
KV_RECENT = "intent_owner_recent"         # conversation key -> [{"text", "at"}] (newest last, a few)
ACCEPT = 0.78       # a name this close (0..1) counts as named
MARGIN = 0.06       # ... and must beat the runner-up by this much to be "clearly" that project
RECENT_N = 4
RECENT_S = 30 * 60

_NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
        "8": "eight", "9": "nine", "10": "ten"}
_DEICTIC_RX = re.compile(r"\b(that (?:agent|project|one|job|repo)|this (?:agent|project|one|job|repo)|it)\b", re.I)


def _words(text: str) -> list[str]:
    t = (text or "").lower().replace("&", " and ")
    t = re.sub(r"(\d+)", lambda m: " " + " ".join(_NUM.get(d, d) for d in [m.group(1)]) + " ", t)
    return [w for w in re.split(r"[^a-z0-9]+", t) if w]


def _joined(text: str) -> str:
    return "".join(_words(text))


def _names(key: str) -> set[str]:
    names = {key, threads.title(key)}
    for a, k in (threads.aliases() or {}).items():
        if k == key:
            names.add(a)
    return {_joined(n) for n in names if n} - {""}


def _score(phrase_words: list[str], name: str) -> float:
    """Best similarity of any window of the phrase (1..6 words, joined) to a joined project name."""
    best = 0.0
    n = len(phrase_words)
    for i in range(n):
        for j in range(i + 1, min(n, i + 6) + 1):
            win = "".join(phrase_words[i:j])
            if abs(len(win) - len(name)) > max(4, len(name) // 2):
                continue
            r = 1.0 if win == name else difflib.SequenceMatcher(None, win, name, autojunk=False).ratio()
            best = max(best, r)
    return best


STOP = {"it", "its", "the", "a", "an", "and", "or", "for", "now", "is", "are", "was", "to", "of", "this", "that",
        "can", "be", "on", "in", "at", "please", "just", "so", "then", "with", "my", "your", "our", "too", "also",
        "all", "do", "go", "ahead", "you", "i", "we", "me", "us"}


def resolve(text: str, keys) -> list[tuple[str, float]]:
    """Projects a phrase names, best first, each with its score (only those >= ACCEPT - 0.1). Filler words are
    dropped before matching, so "archive it" never reads as a project called archive-something; a project's own
    words ("in", "one" in six-in-one) are kept when they are part of a spoken name."""
    raw = _words(text)
    ws = [w for i, w in enumerate(raw) if w not in STOP or
          (w in ("in", "one", "and") and 0 < i < len(raw) - 1 and raw[i - 1] in set(_NUM.values()))]
    out = []
    for k in keys:
        s = max((_score(ws, n) for n in _names(k)), default=0.0)
        if s >= ACCEPT - 0.1:
            out.append((k, round(s, 3)))
    # a name contained in a longer one that also matches ("claude trader" inside "claude trader build"): the
    # speaker said the longer one
    js = {k: _joined(k) for k, _ in out}
    out = [(k, sc) for k, sc in out
           if not any(o != k and js[k] in js[o] and so >= ACCEPT and so >= sc - MARGIN for o, so in out)]
    return sorted(out, key=lambda x: -x[1])


def _clauses(text: str) -> list[str]:
    return [c for c in re.split(r"(?<=[.!?;])\s+|\n+", text or "") if c.strip()]


def known_keys() -> set[str]:
    keys = set((db.kv_get("project_state", {}) or {}).keys())
    keys |= {threads.canonical(r["project"]) for r in db.q("SELECT DISTINCT project FROM workers") if r["project"]}
    return {k for k in keys if k}


def note_discussed(key: str, conv: str = "main") -> None:
    if not key:
        return
    d = db.kv_get(KV_DISCUSSED, {}) or {}
    d[conv] = {"key": threads.canonical(key), "at": time.time()}
    db.kv_set(KV_DISCUSSED, d)


def last_discussed(conv: str = "main") -> str | None:
    e = (db.kv_get(KV_DISCUSSED, {}) or {}).get(conv) or {}
    return e.get("key") if e and time.time() - float(e.get("at") or 0) < RECENT_S else None


def note_owner_text(conv: str, text: str) -> None:
    """Keep the owner's last few messages per conversation (enforce.turn calls it after an owner turn)."""
    r = db.kv_get(KV_RECENT, {}) or {}
    lst = [x for x in r.get(conv, []) if time.time() - float(x.get("at") or 0) < RECENT_S][-(RECENT_N - 1):]
    lst.append({"text": (text or "")[:4000], "at": time.time()})
    r[conv] = lst
    db.kv_set(KV_RECENT, r)
    try:
        cands = resolve(text, known_keys())
        if cands and cands[0][1] >= ACCEPT and (len(cands) == 1 or cands[0][1] - cands[1][1] >= MARGIN):
            note_discussed(cands[0][0], conv)     # what the owner just talked about: "it" next time
    except Exception:
        pass


def recent_owner_texts(conv: str = "main") -> list[str]:
    """This turn's owner message first, then the last few of the same conversation (newest first)."""
    from . import enforce
    st = enforce.current()
    out = []
    if st is not None and st.owner and st.text:
        out.append(st.text)
        conv = st.key
    for x in reversed((db.kv_get(KV_RECENT, {}) or {}).get(conv, [])):
        if time.time() - float(x.get("at") or 0) < RECENT_S and x.get("text") and x["text"] not in out:
            out.append(x["text"])
    return out[:RECENT_N]


def clause_names(clause: str, key: str, keys=None, conv: str = "main") -> tuple[bool, list[tuple[str, float]]]:
    """Does this clause name `key` (fuzzily, or by "it"/"that agent" when key is the project last discussed)?
    -> (named clearly, candidates when it is ambiguous)."""
    keys = keys if keys is not None else known_keys() | {key}
    cands = resolve(clause, keys)
    if cands:
        best = cands[0]
        rivals = [c for c in cands[1:] if best[1] - c[1] < MARGIN and c[1] >= ACCEPT]
        mine = next((s for k, s in cands if k == key), 0.0)
        if mine >= ACCEPT and best[0] == key and not rivals:
            return True, []
        if mine >= ACCEPT and (best[0] == key or best[1] - mine < MARGIN):
            return False, [c for c in cands if c[1] >= ACCEPT][:5]     # several fit: ask which
    if _DEICTIC_RX.search(clause) and last_discussed(conv) == key:
        return True, []
    return False, []


def owner_intends(key: str, rx: re.Pattern, conv: str = "main", texts: list[str] | None = None,
                  negative: re.Pattern | None = None) -> tuple[bool, list[tuple[str, float]], str]:
    """(ok, candidates, the matching text): an owner message (this turn or the last few) has a clause with the
    intent rx that names this project (tolerantly) and no negation of its own."""
    key = threads.canonical(key)
    texts = texts if texts is not None else recent_owner_texts(conv)
    keys = known_keys() | {key}
    amb: list[tuple[str, float]] = []
    for t in texts:
        for c in _clauses(t):
            if not rx.search(c) or (negative is not None and negative.search(c)) or c.rstrip().endswith("?"):
                continue
            ok, cands = clause_names(c, key, keys, conv)
            if ok:
                return True, [], t
            amb = amb or cands
    return False, amb, ""


def ambiguity_text(cands: list[tuple[str, float]]) -> str:
    return ("the owner's words fit several projects: " + ", ".join(f"{threads.title(k)} ({k})" for k, _ in cands)
            + f"; ask {config.OWNER} which one")
