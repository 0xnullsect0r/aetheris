"""Turns as app events: a brain turn (BrainTurn, fed by brain.py and the streamed model call) and a worker's
stream-json output (WorkerStream, fed by workers.Worker._read_loop). Both only emit; neither changes what the turn
or the worker does. Event shapes: the aetheris-app repo's docs/protocol.md."""
from __future__ import annotations

import logging
import re
import secrets
import time
from collections import deque

from . import config
from .app_hub import cut, emit, hub, project_thread, take_origin, thread_for_key, threads_changed

log = logging.getLogger("aetheris.app")

# Claude Code's synthetic placeholder for a turn with nothing to say. It is not an answer: never relayed or
# stored as one (it looked like a reply to the owner's question). A turn that only produced it ends with no reply.
PLACEHOLDERS = ("no response requested.",)


TRIVIAL_RX = re.compile(r"^(?:done|ok|okay|k|noted|got it|will do|sure|yes|acknowledged|on it|all set|all good|fine|"
                        r"handled|understood|roger|thanks|thank you|no action needed|nothing needed|nothing new|"
                        r"nothing to report|nothing|no update|no updates|no change|no changes|confirmed)"
                        r"(?: (?:here|now|for now|then|thanks|from me))?$")


def stands_alone(text: str | None) -> bool:
    """A reply from a background turn (worker events, the proactive loop, a welcome-back) is worth posting only if
    it stands alone and says what it is about. "Done.", "OK", "Noted" or "Nothing new" after worker events just
    appears in the owner's feed with no context, so it is dropped."""
    t = re.sub(r"[*_`#>~]+", "", text or "")
    t = re.sub(r"[^\w\s']", " ", t.lower())
    t = " ".join(t.split())
    if not t:
        return False
    return not TRIVIAL_RX.match(t) and len(t.split()) > 2


def is_placeholder(text: str | None) -> bool:
    t = " ".join((text or "").split()).lower().rstrip(".")
    return bool(t) and t in {p.rstrip(".") for p in PLACEHOLDERS}


def _may_become_placeholder(acc: str) -> bool:
    a = " ".join(acc.split()).lower()
    return bool(a) and any(p.startswith(a) for p in PLACEHOLDERS)


class DeltaGate:
    """Streamed text deltas per block: held back while the text so far could still be a placeholder, released at
    once when it can't, dropped if the block turns out to be exactly one."""
    def __init__(self):
        self.held: dict[int, str] = {}
        self.free: set[int] = set()

    def feed(self, block: int, text: str) -> str:
        if block in self.free:
            return text
        acc = self.held.get(block, "") + text
        if _may_become_placeholder(acc):
            self.held[block] = acc
            return ""
        self.held.pop(block, None)
        self.free.add(block)
        return acc

    def stop(self, block: int) -> str:
        """End of a block: what is still held and is not a placeholder goes out now."""
        acc = self.held.pop(block, "")
        self.free.discard(block)
        return "" if is_placeholder(acc) else acc

BASH_TOOLS = {"run_shell", "ssh"}   # the brain's own shell tools count as bash calls


def new_turn() -> str:
    return "t" + secrets.token_hex(3)


def brain_kind(name: str, inp: dict | None) -> str:
    a = (inp or {}).get("action")
    if name in BASH_TOOLS or (name == "pass" and a == "run") or (name == "device" and a == "exec"):
        return "bash"
    return "tool"


def worker_kind(name: str) -> str:
    if name == "Bash":
        return "bash"
    if name.startswith("mcp__"):
        return "mcp"
    if name in ("Task", "Agent"):
        return "agent"
    return "tool"


def _attr(o, k, default=None):
    return o.get(k, default) if isinstance(o, dict) else getattr(o, k, default)


def flatten(content) -> str:
    """A tool_result's content (a string, or a list of blocks) as text; images are noted, not inlined."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    out = []
    for b in content if isinstance(content, list) else [content]:
        t = _attr(b, "type")
        if t == "text":
            out.append(_attr(b, "text") or "")
        elif t == "image":
            src = _attr(b, "source") or {}
            out.append(f"[image: {_attr(src, 'media_type') or 'image'}]")
        elif isinstance(b, str):
            out.append(b)
        else:
            out.append(f"[{t or 'block'}]")
    return "\n".join(out)


def _web_results(content) -> str:
    if isinstance(content, list):
        return "\n".join(f"{_attr(r, 'title') or ''} {_attr(r, 'url') or ''}".strip() for r in content)
    return str(_attr(content, "error_code") or content or "")


RESULT_IMAGES_MAX = 4   # images kept from one tool result (a worker that Read image files)


def result_images(content) -> list[dict]:
    """The base64 image blocks of a tool_result's content, stored as attachments (at most RESULT_IMAGES_MAX)."""
    if not isinstance(content, list):
        return []
    from . import attachments
    out = []
    for b in content:
        if len(out) >= RESULT_IMAGES_MAX:
            break
        if isinstance(b, dict) and b.get("type") == "image":
            a = attachments.from_block(b)
            if a and a["id"] not in {x["id"] for x in out}:
                out.append(a)
    return out


def tool_result(thread: str, turn: str | None, call_id: str, output: str, is_error: bool,
                images: list[dict] | None = None) -> None:
    out, truncated = cut(output or "")
    data = {"call_id": call_id, "output": out, "is_error": bool(is_error), "truncated": truncated}
    if images:
        data["attachments"] = images
    emit(thread, "tool_result", data, turn)


# ---------------------------------------------------------------- brain
class BrainTurn:
    """One brain turn in its app thread. background=True (event briefs, the proactive loop, welcome-back): nothing
    of the turn reaches the app thread (no turn row, tools or "Worked for"); what reaches the owner goes through
    deliver(), which emits it with its urgency."""

    def __init__(self, key: str, thread: str, background: bool):
        self.key, self.thread, self.background = key, thread, background
        self.turn = new_turn()
        self.t0 = time.time()
        self.base = 0                 # block numbering continues across the turn's model calls
        self._think_t0: dict[int, float] = {}
        self._think_s: dict[int, float] = {}
        self.thinking_s = 0.0
        self.tools = self.bash = 0
        self.cost = 0.0
        self.said: set[str] = set()
        self.ended = False
        self._gate = DeltaGate()
        self._emit(thread, "turn_start", {"actor": "aetheris", "label": config.NAME}, self.turn)

    def _emit(self, *a, **k) -> None:
        if not self.background:
            emit(*a, **k)

    def _tool_result(self, *a, **k) -> None:
        if not self.background:
            tool_result(*a, **k)

    # raw stream events (llm._call on_event)
    def on_stream(self, ev) -> None:
        t = getattr(ev, "type", "")
        if t == "content_block_start":
            if getattr(getattr(ev, "content_block", None), "type", "") == "thinking":
                self._think_t0[ev.index] = time.time()
        elif t == "content_block_delta":
            d = ev.delta
            if d.type == "thinking_delta":
                self._emit(self.thread, "thinking_delta", {"block": self.base + ev.index, "text": d.thinking}, self.turn)
            elif d.type == "text_delta":
                if self.background:   # a background draft never streams into the chat (aetheris.hygiene)
                    return
                out = self._gate.feed(self.base + ev.index, d.text)
                if out:
                    self._emit(self.thread, "text_delta", {"block": self.base + ev.index, "text": out}, self.turn)
        elif t == "content_block_stop":
            rest = self._gate.stop(self.base + getattr(ev, "index", 0))
            if rest and not self.background:
                self._emit(self.thread, "text_delta", {"block": self.base + getattr(ev, "index", 0), "text": rest},
                     self.turn)
            t0 = self._think_t0.pop(getattr(ev, "index", -1), None)
            if t0 is not None:
                self._think_s[ev.index] = time.time() - t0

    def on_response(self, resp, model: str) -> None:
        """A finished model call: its thinking and tool calls (texts become messages via message())."""
        from . import brain as _b, llm
        try:
            self.cost += llm._cost(model, resp.usage)
        except Exception:
            pass
        for i, b in enumerate(resp.content):
            bt = getattr(b, "type", "")
            if bt == "thinking":
                secs = round(self._think_s.get(i, 0.0), 2)
                self.thinking_s += secs
                if (b.thinking or "").strip():
                    self._emit(self.thread, "thinking", {"block": self.base + i, "text": b.thinking, "seconds": secs},
                         self.turn)
            elif bt in ("tool_use", "server_tool_use"):
                inp = dict(getattr(b, "input", None) or {})
                kind = brain_kind(b.name, inp)
                if kind == "bash":
                    self.bash += 1
                else:
                    self.tools += 1
                data, _ = cut(inp)
                self._emit(self.thread, "tool_call", {"call_id": b.id, "name": b.name, "input": data, "kind": kind,
                                                "summary": _b.describe_tool(b.name, inp), "parent": None}, self.turn)
            elif bt.endswith("_tool_result") and getattr(b, "tool_use_id", None):
                content = getattr(b, "content", None)
                self._tool_result(self.thread, self.turn, b.tool_use_id, _web_results(content),
                            not isinstance(content, list))
        self.base += len(resp.content)
        self._think_t0.clear()
        self._think_s.clear()

    def message(self, text: str) -> None:
        if self.background or not (text or "").strip() or text in self.said or is_placeholder(text):
            return
        self.said.add(text)
        self._emit(self.thread, "message", {"role": "assistant", "text": text, "source": "aetheris"}, self.turn)

    def results(self, uses, results) -> None:
        for u, r in zip(uses, results):
            self._tool_result(self.thread, self.turn, u.id, r, (r or "").startswith("ERROR"))

    def end(self, status: str, final: str | None = None) -> None:
        if self.ended:
            return
        self.ended = True
        if final:
            self.message(final)
        self._emit(self.thread, "turn_end", {"seconds": round(time.time() - self.t0, 2),
                                       "thinking_seconds": round(self.thinking_s, 2), "tool_calls": self.tools,
                                       "bash_calls": self.bash, "status": status, "cost_usd": round(self.cost, 6)},
             self.turn)


def brain_input(key: str, text: str, where: str) -> str | None:
    """At the start of Brain.handle: echo the turn's input into the key's app thread (unless the app handler did
    already) and clear the origin for the turn. -> the thread, or None when the app is off / no thread."""
    o = take_origin()
    if not hub.enabled():
        return None
    thread = thread_for_key(key)
    if not thread:
        return None
    if where.startswith("background") or (text or "").lstrip().startswith("(system:"):
        pass   # an injected input (worker events, proactive tick, job report): never shown in the app
    elif o not in ("app", "silent"):
        emit(thread, "message", {"role": "user", "text": text, "source": o or "discord"})
    return thread


# ---------------------------------------------------------------- workers
ACTIVE_S = 60    # output or a tool call this recent = running, whatever else the records say


def worker_state(w) -> str:
    """What the agent is really doing, for the app (never a stale DB status):
    running     a turn in flight here, output/tool activity in the last ACTIVE_S, or its session still running on
                the worker host (cut off by a restart, output re-attached): it is working
    background  process up between turns, genuinely waiting on background shells (a build, a CI watch)
    idle        process up, nothing in flight
    suspended   no process (resumes on the next message) · exited · stopped · new"""
    if getattr(w, "busy", False):
        return "running"
    from . import bgprobe
    now = time.time()
    recent = now - (getattr(w, "last_activity", 0) or 0) < ACTIVE_S
    waiting = bool(getattr(w, "bg_waiting", None))
    if w.proc_alive():
        if recent:
            return "running"
        return "background" if waiting else "idle"
    relaying = bool(getattr(w, "relaying", None) and w.relaying())
    if relaying or bgprobe.is_live(getattr(w, "session_id", "")):
        # cut off from us by a restart but still running on the worker host: a live orphan is mid-turn
        return "background" if waiting and not recent else "running"
    st = w.status
    if st in ("stopped", "gone"):
        return "stopped"
    if st in ("exited", "new"):
        return st
    if bgprobe.started_at and not bgprobe.live_at:
        # just after a brain restart nothing has been probed yet: the agents' sessions may well still run on
        # their hosts (they usually do). Never "suspended" before the first look (live 12-27: every agent flashed
        # stopped/suspended during a restart)
        return "running" if st == "running" else "idle"
    return "suspended"


class WorkerStream:
    """One worker's stream-json output as events in its project thread."""

    def __init__(self, w):
        self.w = w
        self.turn: str | None = None
        self.pending = 0             # messages sent while a turn was in flight: each gets its own turn
        self.interrupted = False
        self.state = None
        self._reset()

    def _reset(self):
        self.t0 = time.time()
        self.base = self.nblk = 0
        self._gate = DeltaGate()
        self._think_t0: dict[int, float] = {}
        self._think_done: deque = deque()
        self.thinking_s = 0.0
        self.tools = self.bash = 0

    @property
    def thread(self) -> str:
        return project_thread(self.w.project)

    def _start(self):
        self._reset()
        self.turn = new_turn()
        self.interrupted = False
        emit(self.thread, "turn_start", {"actor": self.w.id, "label": f"{self.w.kind} {self.w.id}"}, self.turn)

    def _ensure_turn(self):
        if self.turn is None:
            self._start()

    def _end(self, status: str, seconds: float | None = None, cost: float | None = None):
        if self.turn is None:
            return
        data = {"seconds": round(seconds if seconds is not None else time.time() - self.t0, 2),
                "thinking_seconds": round(self.thinking_s, 2), "tool_calls": self.tools, "bash_calls": self.bash,
                "status": status}
        if cost is not None:
            data["cost_usd"] = round(cost, 6)
        emit(self.thread, "turn_end", data, self.turn)
        self.turn = None

    def on_send(self, text: str, begin: bool = True) -> None:
        """The input goes to the app at once; begin=False: the turn_start waits for begin(), after the agent really
        started (a failed start then never leaves a turn open: 'working' with nothing running)."""
        o = take_origin()
        if o not in ("app", "silent"):
            emit(self.thread, "message", {"role": "user", "text": text, "source": o or "aetheris"})
        if begin:
            self.begin()

    def begin(self) -> None:
        if self.turn is None:
            self._start()
        else:
            self.pending += 1

    def fail_start(self, why: str = "") -> None:
        """The agent could not be started for this input (or was stopped while starting): close an open turn."""
        if self.turn is not None:
            self._end("error" if why != "stopped" else "interrupted")
        self.pending = 0

    def on_line(self, ev: dict) -> None:
        t = ev.get("type")
        parent = ev.get("parent_tool_use_id")
        if t == "stream_event":
            if parent:
                return   # sub-agent deltas: their tool calls and results show up, not their token stream
            e = ev.get("event") or {}
            et = e.get("type")
            if et == "message_start":
                self._ensure_turn()
                self.base += self.nblk
                self.nblk = 0
            elif et == "content_block_start":
                i = int(e.get("index") or 0)
                self.nblk = max(self.nblk, i + 1)
                if (e.get("content_block") or {}).get("type") == "thinking":
                    self._think_t0[i] = time.time()
            elif et == "content_block_delta":
                d = e.get("delta") or {}
                i = self.base + int(e.get("index") or 0)
                if d.get("type") == "thinking_delta":
                    emit(self.thread, "thinking_delta", {"block": i, "text": d.get("thinking", "")}, self.turn)
                elif d.get("type") == "text_delta":
                    out = self._gate.feed(i, d.get("text", ""))
                    if out:
                        emit(self.thread, "text_delta", {"block": i, "text": out}, self.turn)
            elif et == "content_block_stop":
                i = int(e.get("index") or 0)
                rest = self._gate.stop(self.base + i)
                if rest:
                    emit(self.thread, "text_delta", {"block": self.base + i, "text": rest}, self.turn)
                t0 = self._think_t0.pop(i, None)
                if t0 is not None:
                    self._think_done.append((self.base + i, round(time.time() - t0, 2)))
        elif t == "assistant":
            self._ensure_turn()
            for b in (ev.get("message") or {}).get("content") or []:
                bt = b.get("type")
                if bt == "thinking" and not parent:
                    block, secs = self._think_done.popleft() if self._think_done else (None, 0.0)
                    self.thinking_s += secs
                    if (b.get("thinking") or "").strip():
                        emit(self.thread, "thinking", {"block": block, "text": b["thinking"], "seconds": secs},
                             self.turn)
                elif bt == "text" and not parent and (b.get("text") or "").strip() and not is_placeholder(b["text"]):
                    emit(self.thread, "message", {"role": "assistant", "text": b["text"].strip(),
                                                  "source": "worker"}, self.turn)
                elif bt == "tool_use":
                    name, inp = b.get("name") or "?", b.get("input") or {}
                    kind = worker_kind(name)
                    if kind == "bash":
                        self.bash += 1
                    else:
                        self.tools += 1
                    from .workers import _tool_line
                    summary = (_tool_line(b) or name).replace("`", "")
                    data, _ = cut(inp)
                    emit(self.thread, "tool_call", {"call_id": b.get("id"), "name": name, "input": data,
                                                    "kind": kind, "summary": summary, "parent": parent}, self.turn)
        elif t == "user":
            content = (ev.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    self._ensure_turn()
                    try:
                        imgs = result_images(b.get("content"))
                    except Exception:
                        log.exception("tool-result images not stored")
                        imgs = []
                    tool_result(self.thread, self.turn, b.get("tool_use_id"), flatten(b.get("content")),
                                bool(b.get("is_error")), imgs)
        elif t == "result":
            self._ensure_turn()
            status = "interrupted" if self.interrupted else (
                "error" if ev.get("is_error") or (ev.get("subtype") not in (None, "success")) else "done")
            dur = ev.get("duration_ms")
            self._end(status, dur / 1000 if isinstance(dur, (int, float)) else None,
                      float(ev.get("total_cost_usd") or 0))
            if self.pending:
                self.pending -= 1
                self._start()

    def on_exit(self, rc) -> None:
        """The process ended: an open turn ends too (interrupted when we stopped it, else error)."""
        if self.turn is not None:
            self._end("interrupted" if self.interrupted or rc in (0, -15, None) else "error")
        self.pending = 0
        self.interrupted = False

    def state_changed(self) -> None:
        try:
            st = worker_state(self.w)
        except Exception:
            return
        key = (st, tuple(getattr(self.w, "bg_waiting", None) or []))   # waiting_on changes are news too
        if key == getattr(self, "_state_key", None):
            return
        self._state_key = key
        self.state = st
        emit(self.thread, "worker_state", {"worker_id": self.w.id, "project": self.w.project, "state": st,
                                           "activity": state_activity(self.w, st),
                                           "background": background_obj(self.w),
                                           "last_activity": getattr(self.w, "last_activity", 0) or 0})
        threads_changed()   # guests' streams turn worker_state into `working` (groups.stream_view)


def background_obj(w) -> dict:
    return {"jobs": len(getattr(w, "bg_waiting", None) or []), "waiting_on": _uniq(getattr(w, "bg_waiting", None) or [])[:3]}


def _uniq(xs: list[str]) -> list[str]:
    out: list[str] = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def state_activity(w, st: str) -> str:
    """The one-line 'what is it doing' for a state: the turn's activity while running; for background what it
    waits on (or how recently it was active)."""
    if st == "running":
        return w.activity()
    if st == "background":
        waits = _uniq(getattr(w, "bg_waiting", None) or [])
        if waits:
            return "Waiting on " + ", ".join(waits[:3])
        mins = int((time.time() - (getattr(w, "last_activity", 0) or time.time())) / 60)
        return "Active just now" if mins < 1 else f"Active {mins} min ago"
    return ""


def worker_stream(w) -> WorkerStream | None:
    """The worker's stream, created on first use; None while the app is off."""
    if not hub.enabled():
        return None
    s = getattr(w, "_app", None)
    if s is None:
        s = w._app = WorkerStream(w)
    return s
