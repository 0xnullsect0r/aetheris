"""The brain: a capped Claude API tool loop. It routes, remembers and delegates; heavy thinking and building go
to Claude Code workers on the subscription. Tools for optional features are only offered when enabled in config."""
import asyncio
import contextvars
import json
import logging
import os
import re
import socket
import subprocess
import time
import types
from datetime import datetime
from pathlib import Path

from . import app_stream
from . import availability as av
from . import ctxmem
from . import share as share_mod
from . import config, db, devices, enforce, home, host, hygiene, jobs, llm, proactive, prompts, selfcheck, ssh_access, sunshine, transcripts
from .workers import manager

log = logging.getLogger("aetheris.brain")

SYSTEM = prompts.system_prompt()   # built once from config (stable, so the prompt cache holds)
OWNER, WS = config.OWNER, config.WORKSTATION


S = lambda *t: {"type": list(t) if len(t) > 1 else t[0]}  # noqa: E731  (schema shorthand)
STR, NSTR, NINT = S("string"), S("string", "null"), S("integer", "null")

# Fact-check enforcement: a reply that asserts live state (running, sent, done, deployed...) while no tool ran in
# the turn is sent back once to be verified or reworded (behaviour.fact_check).
CLAIM_RX = re.compile(
    r"\b(?:is|are|was|were|has been|have been|it's|they're|now)\s+(?:still\s+|now\s+|all\s+)?(?:running|working on|"
    r"restarted|resumed|deployed|live|fixed|done|complete|completed|finished|sent|delivered|unlocked|resolved|"
    r"healthy|up|stopped|merged|pushed|published|released)\b|\bI(?:'ve| have)\s+(?:sent|delivered|restarted|"
    r"resumed|deployed|fixed|unlocked|resolved|checked|verified|confirmed)\b|\bI'm (?:now )?(?:unlocking|restarting|"
    r"deploying|fixing|sending|resuming|rebooting|installing|merging|pushing)\b[^.!?\n]*\bnow\b", re.I)
VOICE_SESSION_SUFFIX = ":voice"
# Worker-event and proactive turns of main run in their own lane: their own lock and their own Claude Code side
# session (main:bg), so they can never hold up an owner message (brain.background_lane).
BG_SESSION_SUFFIX = ":bg"
TURN_KEY: contextvars.ContextVar = contextvars.ContextVar("aetheris_turn_key", default=None)   # lane of this turn


def turn_kind(text: str) -> str:
    """owner | events | proactive | system: what kind of input a turn answers (prompts and context differ)."""
    t = (text or "").lstrip()
    if t.startswith("(system: proactive"):
        return "proactive"
    if t.startswith("(system: worker events"):
        return "events"
    return "system" if t.startswith("(system") else "owner"


NAME_OPEN_RX = None


def tidy_reply(text: str) -> str:
    """Deterministic fixes for outputs the prompt kept asking against (prompt audit regressions): a reply that
    opens with the owner's name ("<Owner>, the agent...") loses it; a bare NOTHING with extra words around it is still
    NOTHING; a reply that is only a worker id or a one-word fragment is dropped (it says nothing on its own)."""
    global NAME_OPEN_RX
    t = (text or "").strip()
    if not t:
        return ""
    if NAME_OPEN_RX is None:
        NAME_OPEN_RX = re.compile(rf"^(?:hey |hi )?{re.escape(OWNER)}\s*[,:—-]\s*", re.I)
    m = NAME_OPEN_RX.match(t)
    if m and len(t) > m.end():
        t = t[m.end()].upper() + t[m.end() + 1:]
    if re.fullmatch(r"(?s)\W*NOTHING\W*(?:\(.{0,160}\))?\W*", t):
        return "NOTHING"
    if re.fullmatch(r"\W*(?:w[0-9a-f]{4}|done|noted|all set)\W*", t, re.I):
        return ""
    return t


def is_voice(where: str) -> bool:
    """A turn from the phone's voice assistant (its where: line names the voice-assistant surface)."""
    return "surface voice-assistant" in (where or "")


FACT_CHECK_NUDGE = ("(system fact-check, not from the owner) Your reply states as fact: \"{claim}\", but you ran no "
                    "tool this turn, so it is not checked. Verify it now with your tools (workers action=list, "
                    "job_status, run_shell, ssh...) and answer from what they return, or rewrite the reply to say "
                    "plainly what you have not verified. Never state unchecked status as fact. The owner has not "
                    "seen your draft: just give the reply, never call it a correction or mention this check.")


# In a background turn (worker events, the proactive loop) the owner asked nothing: a retry is silent. The model
# verifies and restates, or says NOTHING; a reply still unsupported afterwards is dropped (aetheris.hygiene).
FACT_CHECK_BG_NUDGE = ("(system fact-check, not from the owner) Your reply states as fact: \"{claim}\", but nothing "
                       "you checked this turn shows it. The owner is not watching and did not ask. Verify it with "
                       "your tools and write the reply again from what they return, or reply exactly NOTHING. Never "
                       "write a correction, never mention this check or a previous message: the owner has not seen "
                       "your draft.")


def fact_check_nudge(claim: str, background: bool) -> str:
    return (FACT_CHECK_BG_NUDGE if background else FACT_CHECK_NUDGE).format(claim=claim)


def after_fact_check(final: str, evidence: list[str], background: bool, key: str) -> str:
    """The reply after a fact-check retry. Never a visible correction about the check: meta sentences ("I've
    rewritten my last message...") are removed; in a background turn a reply that is still unsupported or reads
    as a correction is dropped (the owner never saw the draft, so there is nothing to correct)."""
    if not final:
        return final
    if background:
        left = unsupported_claim(final, evidence)
        if left or hygiene.is_correction(final):
            db.audit("aetheris", "fact_check_dropped",
                     f"{key}: background reply dropped ({'still unsupported: ' + left if left else 'a correction'}): "
                     f"{' '.join(final.split())[:250]}")
            return ""
    return hygiene.strip_meta(final) or ("" if background else final)


def unverified_claim(text: str) -> str | None:
    """The first sentence of text that asserts live state, or None."""
    for sent_ in re.split(r"(?<=[.!?\n])\s+", text or ""):
        if CLAIM_RX.search(sent_):
            return " ".join(sent_.split())[:200]
    return None


# Answer-first rule: a question from the owner is answered completely before the turn ends (behaviour.
# answer_questions). A reply that only acknowledges ("On it", "Checking that now") is sent back to answer.
QUESTION_RX = re.compile(
    r"\?|^\s*(?:who|what|when|where|why|how|which|whose|is|are|was|were|do|does|did|can|could|will|would|should|"
    r"shall|have|has|had|may|might)\b[^.!\n]{3,}", re.I | re.M)
ACK_LINE_RX = re.compile(
    r"^\s*(?:-#.*|on it\b.*|checking\b.*|looking\b.*|let me\b.*|one (?:moment|sec)\b.*|sure\b.{0,40}|ok(?:ay)?\b.{0,40}|"
    r"got it\b.{0,40}|working on\b.*|i'?(?:ll| will) (?:check|look|find out|get back|dig|see)\b.*|"
    r"(?:starting|running|trying|reading|searching)\b.{0,80})\s*$", re.I)
ANSWER_NUDGE = ("(system, not from the owner) {owner} asked: \"{question}\". Your reply does not answer it yet (only "
                "an acknowledgement or nothing). Standing rule: answer the owner's question completely before you "
                "move on or end the turn. Use your tools if needed, then answer it directly now.")


def asks_question(text: str) -> str | None:
    """The owner's question in this message (first matching sentence), or None. System/proactive input is not."""
    t = (text or "").strip()
    if not t or t.startswith("(system") or t.startswith("(Aetheris)") or t.startswith(f"({config.NAME})"):
        return None
    for sent_ in re.split(r"(?<=[.!?\n])\s+", t):
        if QUESTION_RX.search(sent_):
            return " ".join(sent_.split())[:200]
    return None


def answered(texts: list[str]) -> bool:
    """Did the turn's own text (progress lines included) say something beyond acknowledgements?"""
    lines = [ln for t in texts for ln in (t or "").splitlines() if ln.strip()]
    return any(not ACK_LINE_RX.match(ln) for ln in lines)   # "Yes." or a short fact is an answer; acks are not


# words that say nothing about WHAT a claim is about (state words, fillers): the rest must show up in evidence
_CLAIM_STOP = set("""the and that this those these with from into onto have been were they them their there then than
now still also just all its it's is are was any some your you our for not but yes running working restarted resumed
deployed live fixed done complete completed finished sent delivered unlocked resolved healthy stopped merged pushed
published released checked verified confirmed again already back down over after before when will would could should
here what which who whom been being has had does did doing about very really fully properly""".split())


def claim_subjects(claim: str) -> set[str]:
    words = (w.rstrip("._-") for w in re.findall(r"[a-z0-9][a-z0-9_.-]{3,}", (claim or "").lower()))
    return {w for w in words if len(w) >= 4 and w not in _CLAIM_STOP}   # "deployed." is "deployed"


def unsupported_claim(text: str, evidence: list[str]) -> str | None:
    """The first sentence asserting live state that nothing checked this turn supports, or None.
    Supported = a tool ran this turn AND its output mentions what the claim is about (a subject word). Root cause
    of a real case: "The keyring is fixed and unlocked" was sent while the turn's only check was `uptime; pgrep
    brave; tmux ls` (any tool used counted as verification). Self-correction pattern unchecked_claim."""
    ev = "\n".join(evidence).lower()
    for sent_ in re.split(r"(?<=[.!?\n])\s+", text or ""):
        if not CLAIM_RX.search(sent_):
            continue
        subj = claim_subjects(sent_)
        if not evidence or (subj and not any(w in ev for w in subj)):
            return " ".join(sent_.split())[:200]
    return None


CLAIM_TOOL_NUDGE = ("ERROR: not sent. (system fact-check, not from the owner) This message states as fact: \"{claim}\", "
                    "but nothing you checked this turn shows it. Check it first (run_shell, ssh, workers action=list, "
                    "job_status...) and send what the check returned, or reword it as unverified. Sending the same "
                    "text again goes through.")


# Grouped tools: one tool per area with an `action`, so the list stays far under the API's 20-strict-tool cap.
# _tool() translates (tool, action) back to the internal handlers via GROUPED.
TOOLS = [
    {"name": "memory", "description": (
        f"{config.possessive(OWNER)} memories and availability. action: remember (kind fact|pref|grant|note, text, expires ISO or null="
        "permanent) | list (kind or null=all) | forget (id) | directive (how {OWNER} may be contacted: mode "
        "dm (normal) | queue (hold everything) | silent; one-off: start/end ISO or null (start null="
        "now, end null=until revoked); recurring: rrule RFC5545 e.g. FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;"
        "BYMINUTE=0 + duration_minutes; break_through none|urgent|critical; text=description) | promise (record "
        f"something you told {OWNER} you'd do later: text, expires=due ISO or null; the proactive loop nags you until "
        "it is resolved) | promises (list open ones) | resolve (id=promise number, text=what was delivered; "
        "kind='dropped' if obsolete) | voice (speech settings: text null = status; text 'key=value' sets one, "
        "'key=' resets it to config: tts_provider kokoro|elevenlabs, stt_provider faster-whisper|deepgram|openai|elevenlabs, "
        "stt_cleanup true|false (Wispr Flow-style dictation polish), tts_voice, stt_model, elevenlabs.voice_id, "
        "elevenlabs.model, elevenlabs.stt_model, deepgram.model, openai.model, language, fallback_local) | speak (text: say it to "
        f"{OWNER} aloud: live if in the voice channel, else a voice note in the DM). Unused fields null."),
     "input_schema": {"type": "object", "additionalProperties": False,
        "properties": {"action": {"type": "string", "enum": ["remember", "list", "forget", "directive",
                                                             "promise", "promises", "resolve", "voice", "speak"]},
                       "kind": NSTR,
                       "text": NSTR, "expires": NSTR, "id": NINT,
                       "mode": NSTR,
                       "start": NSTR, "end": NSTR, "rrule": NSTR, "duration_minutes": NINT,
                       "break_through": NSTR},
        "required": ["action", "kind", "text", "expires", "id", "mode", "start", "end", "rrule",
                     "duration_minutes", "break_through"]}},
    {"name": "workers", "description": (
        f"Claude Code workers on {WS} (on {config.possessive(OWNER)} subscription). action: start_planner (opens/reuses "
        f"the project's thread; {OWNER} chats with the planner there; text=full brief) | start_builder (full autonomy; text=precise "
        "task incl. plan path, deliverable, cheapest check and a 'Time budget: N min' line; thread_id null = the "
        "project's own thread) | send (project = the project the message is for, worker_id = its agent or null; a "
        "worker_id of another project is refused; text; a new task gets its own 'Time budget: N min' line) | list | stop "
        "(worker_id; resumable later) | review_verdict (project, text = 'done: <evidence>' or 'not_done: <the "
        "concrete gap>': YOUR verdict after inspecting a project in Reviewing (repo, deliverables, CI, live checks); "
        "the ONLY way a project reaches awaiting approval; done evidence lists any items only the owner can do; "
        "not_done sends the gap to its agent) | view (EXACTLY what the owner's app list shows: per project its one status "
        "tag, RED alerts first with their count; use this, never raw process states, to judge projects) | sweep "
        "(text = a JSON list of {project, action: archive|send|kind|leave, "
        "text}: all applied in parallel in ONE call, one verified line per project back: use it for any sweep over "
        "many projects) | kind (project, text = one-time|product|watcher|standing: one-time jobs verified done are "
        "archived, products always get a next task) | approve_done (project, text = the final status: archive a project ONLY in "
        f"the turn where {OWNER}'s own message says yes to 'Do you approve this as done?'; mark done is refused "
        "without that approval) | projects (git repos on the worker host with last commit) | audit (run the proactive "
        "audit now: projects without a running worker, crashed/stopped workers, hosts, open promises; resumes "
        "interrupted workers and returns what needs judgement) | mark (project + text=done|waiting|active|pin|unpin|paused|"
        "'paused until <ISO time>' (resumes by itself then): done "
        "archives the project's thread; waiting = blocked on the owner, so the loop won't restart it; pin / unpin = "
        "the audit never archives it (projects that stay open; done work then waits in standby); paused = the "
        "owner paused it: workers stop, the thread stays (marked paused) and the owner writing there resumes it; "
        "active on a paused project resumes it) | answer (worker_id = "
        "a pending question id like q1a2b3c, text = the answer: unblocks that worker's ask_human; list shows open "
        f"questions) | watch / unwatch (project: show / stop showing that worker's output in its thread; worker text "
        f"is never relayed to {OWNER} otherwise, writing in a thread opens it) | verify_threads (the LIVE Discord "
        "thread list from the API plus a desktop screenshot: names, agents, duplicates, '(paused)' labels. Standing "
        "rule: never state a thread's state from memory or records, run this first) | rename (project + text=new "
        "name: renames the project and its thread) | budget (the weekly Claude usage governor; text = status | "
        "refresh | 'set N%' (the owner's own usage figure) | override [hours] (with project: never throttled) | "
        "clear-override | queue | clear-queue) | focus (the owner's 'only these agents' mode: text = comma-separated "
        "project keys, or 'off', or 'status'; while on, the proactive loop never resumes, nudges or reviews any other "
        "project) | resume_policy (text = status | 'key=value ...' with max_concurrent (live agents the loop may "
        "auto-resume up to), wave_size (auto-resumes per tick), backoff_minutes, backoff_max_minutes; 'key=default' "
        "drops an override; set them when the owner states a budget or limit) | restart_self (text = why: restart your own service to apply a fix; "
        "it happens once no turn is running, never mid-turn; do it yourself when a fix needs it, don't ask first) | "
        "hold (text = status | stop [reason] | clear: the owner's Stop switch. While on, nothing starts or resumes "
        "and nothing proactive is sent; clear it ONLY when the owner says go) | stop_all (stop every running agent: "
        "text null = see which would stop; text 'confirm' after warning the owner (never bulk-stop unasked)) | "
        "only (text = the agents the owner allows, comma-separated project names or worker ids, or 'clear': the owner's "
        "'only these agents' rule; only the owner's own message may set it, and nothing else can start while it is set) | "
        "hosts (the worker hosts with their live agents) | move (worker_id + host: hard-stops the agent, copies its "
        "session and repo to that host and resumes the same session there; refused when the repo has uncommitted, "
        "unpushed or stashed work unless text='sync' (copies the working tree as it is); undone if it fails) | "
        "ping (you yourself ping the owner's guests in an agent's own thread, signed as you; there are no group "
        "rooms: project = the agent (project key) the guest has access to, text = the message, worker_id = "
        "people's addresses like 'sam,sam-claude' (a person is notified, an AI address wakes that person's AI); "
        "never claims to be the owner or an agent). "
        "host: on start_planner/start_builder the worker host to start on, only when the owner names one (null = "
        "the repo's host, else workers.placement: in mode classify heavy work (GPU, display, Android SDK/"
        "emulators, Unreal/Blender, local hardware) starts on the workstation and the rest on the light host; "
        "the owner's own words like 'on <host>' in text count too). Running agents are never moved by it. cwd: project "
        "directory (created if missing). Unused fields null."),
     "strict": True, "input_schema": {"type": "object", "additionalProperties": False,
        "properties": {"action": {"type": "string", "enum": ["start_planner", "start_builder", "send", "list", "only",
                                                             "approve_done", "sweep", "kind", "view", "review_verdict",
                                                             "stop", "projects", "audit", "mark", "answer",
                                                             "watch", "unwatch", "verify_threads", "rename",
                                                             "budget", "focus", "resume_policy",
                                                             "restart_self", "hold", "stop_all",
                                                             "hosts", "move", "ping"]},
                       "project": NSTR, "cwd": NSTR, "text": NSTR, "worker_id": NSTR, "thread_id": NINT,
                       "host": NSTR},
        "required": ["action", "project", "cwd", "text", "worker_id", "thread_id", "host"]}},
    {'name': 'run_shell',
     'description': f'Run a bash command on {WS} as the worker user. For quick checks; delegate '
                    'long work. Output is truncated to 6000 chars. background: null=auto (timeout_seconds > 5 '
                    'detaches into a background job after ~5s and returns a job id), true=detach now, false=always '
                    'wait.',
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'command': {'type': 'string'},
                                     'timeout_seconds': {'type': 'integer'},
                                     'background': {'type': ['boolean', 'null']}},
                      'required': ['command', 'timeout_seconds', 'background']}},
    {"name": "pass", "description": (
        f"{config.possessive(OWNER)} Proton Pass (you never see values). action: search (query: item name/url/username) | "
        f"run (bash command on {WS} with secrets injected as env vars, e.g. env DB_PASS ref pass://Personal/My DB/"
        "password; masked output). Vital items (money, identity, Proton/email accounts) need a stored grant first. "
        "reason is logged in Pass's audit. background: null=auto (timeout_seconds > 5 detaches after ~5s), "
        "true=detach now, false=always wait. Unused fields null / []."),
     "strict": True, "input_schema": {"type": "object", "additionalProperties": False,
        "properties": {"action": {"type": "string", "enum": ["search", "run"]},
                       "query": NSTR, "command": NSTR, "reason": STR,
                       "secrets": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                           "properties": {"env": STR, "ref": STR}, "required": ["env", "ref"]}},
                       "timeout_seconds": NINT, "background": S("boolean", "null")},
        "required": ["action", "query", "command", "reason", "secrets", "timeout_seconds", "background"]}},
    {'name': 'ssh',
     'description': (f"Run a command over SSH on one of {config.possessive(OWNER)} machines. host: "
                     f"{' | '.join(sorted(ssh_access.hosts())) or '(none)'}. background: null=auto "
                     '(timeout_seconds > 5 detaches into a background job after ~5s and returns a job id), '
                     'true=detach now, false=always wait.'),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'host': {'type': 'string'},
                                     'command': {'type': 'string'},
                                     'timeout_seconds': {'type': 'integer'},
                                     'background': {'type': ['boolean', 'null']}},
                      'required': ['host', 'command', 'timeout_seconds', 'background']}},
    {'name': 'job_status',
     'description': 'Background jobs (long run_shell/ssh/pass_run calls). job_id null: list recent jobs. action '
                    "status: a job's state and output (output arrives when it finishes). action cancel: stop a "
                    'running job.',
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'job_id': {'type': ['string', 'null']},
                                     'action': {'type': 'string', 'enum': ['status', 'cancel']}},
                      'required': ['job_id', 'action']}},
    {"name": "archive", "description": (
        "Aetheris's long-term memory and archives. action: ask (BEST FIRST STEP to recall anything: hybrid semantic+"
        "keyword search over ALL history: DMs/voice, compaction transcripts, archived threads, every "
        "worker/builder/planner/agent session on the worker host, worker results, audit log, memories, community reports, repo "
        "HANDOFF/CLAUDE/LEDGER docs, git changelogs; query=natural language; optional filters source (conversation|"
        "transcript|thread-archive|agent|worker|audit|memory|community|discord|repo-doc|changelog, comma-separated; discord = "
        "other people's Discord messages), since/"
        "until (YYYY-MM-DD), agent (worker id or name), thread (project), limit (default 8); returns ranked "
        "snippets with doc, date, source and offset) | search (exact words ANDed per line over archived threads + "
        "~/transcripts; empty query = indexes) | read (file: a file name or a doc id from an ask hit; long files "
        "come in pages, pass offset from the hit or page footer) | thread (thread_id: save a project thread's "
        "transcript and delete it; quiet threads are archived automatically, use this when asked or a project "
        "is done) | selfcheck (self-correction audit: every time you admitted a failure since since=YYYY-MM-DD (null = "
        "since the last run), grouped by root-cause pattern, with escalations; runs nightly by itself) | discord_cleanup "
        "(one-time move off Discord: archives every Aetheris thread/channel transcript and deletes them; query=confirm "
        "to do it, otherwise a dry-run list; never the DM, other servers, the server or the bot). Compaction summaries name their verbatim history as 'full transcript: <file>'. Unused fields null."),
     "input_schema": {"type": "object", "additionalProperties": False,
        "properties": {"action": {"type": "string", "enum": ["ask", "search", "read", "thread", "selfcheck",
                                                             "discord_cleanup"]},
                       "query": NSTR, "file": NSTR, "offset": NINT, "thread_id": NINT,
                       "source": NSTR, "since": NSTR, "until": NSTR, "agent": NSTR, "thread": NSTR, "limit": NINT},
        "required": ["action"]}},
    {'name': 'notify',
     'description': (f'Proactively message {OWNER}, routed by availability. urgency: low|normal|urgent|critical. '
                     f'Only for things {OWNER} should hear outside the current conversation. image_path: a PNG/'
                     f'JPEG/WebP/GIF file on {WS} (e.g. a screenshot) to show with the message in the app, else '
                     f'null; never tell {OWNER} a file path instead.'),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'text': {'type': 'string'},
                                     'urgency': {'type': 'string', 'enum': ['low', 'normal', 'urgent', 'critical']},
                                     'image_path': {'type': ['string', 'null']}},
                      'required': ['text', 'urgency', 'image_path']}},
    {'name': 'proxmox',
     'description': ("Call the Proxmox VE API (/api2/json) with a scoped token. " + (config.get("proxmox.description") or "")
                     + " path like /cluster/resources or /nodes/<node>/lxc/<vmid>/status/current. params_json is a "
                     'JSON object string ({} for none). Returns JSON (truncated). Async actions return a UPID; poll '
                     '/nodes/<node>/tasks/{upid}/status.'),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'method': {'type': 'string', 'enum': ['GET', 'POST', 'PUT', 'DELETE']},
                                     'path': {'type': 'string'},
                                     'params_json': {'type': 'string'}},
                      'required': ['method', 'path', 'params_json']}},
    {'name': 'sunshine',
     'description': f"Control {config.possessive(WS)} Sunshine/Moonlight. action=api: raw Sunshine REST call (method+path, e.g. GET "
                    '/api/apps); action=status | restart | wake_display (recover a stuck stream / asleep display).',
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'action': {'type': 'string',
                                                'enum': ['api', 'status', 'restart', 'wake_display']},
                                     'method': {'type': 'string'},
                                     'path': {'type': 'string'},
                                     'body': {'type': 'string'}},
                      'required': ['action', 'method', 'path', 'body']}},
    {'name': 'self_evolve',
     'description': (f"Extend your own capabilities. Starts a builder in your own repo on {WS} that "
                     'implements the task, tests it, commits, pushes, deploys and restarts you (auto-rollback if '
                     f'unhealthy). Use when you need a tool/feature you lack, or {OWNER} asks for one. Describe the '
                     'capability concretely.'),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'task': {'type': 'string'}},
                      'required': ['task']}},
    {'name': 'community',
     'description': (f"The silent read-only watcher on {config.get('community_watch.name')}. It triages every message, "
                     "saves bug reports and dispatches builders. action: status (state, invite link if not joined, "
                     "recent reports) | pause | resume | drain (dispatch queued now). You can never post there; that "
                     "is enforced in code."),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'action': {'type': 'string', 'enum': ['status', 'pause', 'resume', 'drain']}},
                      'required': ['action']}},
    {'name': 'device',
     'description': (f"Act on {config.possessive(OWNER)} paired desktop devices (eDEX-DE sessions), listed in context "
                     "as 'desktop devices'. action: list (online devices and their capabilities) | exec (run command "
                     "in a shell on device, cwd optional) | open (target: a URL or an app name) | ui (command: an "
                     "eDEX-DE IPC command such as 'state' or 'toggle settings', answered with its JSON output; "
                     "program, power and quit commands are refused on the desktop) | screenshot (the image is shown "
                     "in the main thread) | phone (on a phone with the voice assistant: command = timer|alarm|call|text|"
                     "open_app|media|navigate|flashlight|volume|dnd|settings_panel|read_notifications|contacts, data = "
                     "a JSON object string of its arguments, e.g. timer {\"seconds\":600,\"label\":\"tea\"}, call "
                     "{\"contact\":\"Sam\"}, text {\"contact\":\"Sam\",\"body\":\"...\"}, media {\"do\":\"pause\"} or "
                     "{\"query\":\"...\"}, navigate {\"to\":\"home\"}; the phone confirms calls and texts by voice "
                     "itself) | voice (the running voice conversation: command end, ask_unlock, or open_thread with "
                     "target main|project:<name>). reason: one line for the approval card. Every desktop action shows a "
                     f"consent card on the device and waits for {OWNER}'s answer (or a timeout): if it was not "
                     "allowed, nothing ran."
                     + (" Home Assistant (the house): ha_summary (plain-text status of the house: use it for 'how's "
                        "the house' questions) | ha_list (filter '' = areas; 'area=kitchen domain=light name=lamp "
                        "state=on' = entities; 'devices [area=..]' = devices) | ha_state (entity) | ha_call (service "
                        "domain.service e.g. light.turn_on, climate.set_temperature, media_player.volume_set, "
                        "notify.<target>; entity and/or data as a JSON object string) | ha_history (entity; filter "
                        "'hours=N', default 24: state changes and logbook) | ha_scenes | ha_scene (entity scene.x) | "
                        "ha_assist (command: text for Home Assistant's Assist). Locks, alarm panels, garage/gate/door "
                        f"covers and anything that opens, unlocks or disarms are refused unless confirm=true, which you "
                        f"set only after {OWNER} agreed in chat to that exact action." if home.enabled() else "")
                     + " Unused fields '' (confirm false)."),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'action': {'type': 'string', 'enum': ['list', 'exec', 'open', 'ui', 'screenshot',
                                                                         'phone', 'voice']
                                                + (['ha_' + a for a in home.ACTIONS] if home.enabled() else [])},
                                     'device': {'type': 'string'},
                                     'command': {'type': 'string'},
                                     'cwd': {'type': 'string'},
                                     'target': {'type': 'string'},
                                     'reason': {'type': 'string'},
                                     'entity': {'type': 'string'},
                                     'service': {'type': 'string'},
                                     'data': {'type': 'string'},
                                     'filter': {'type': 'string'},
                                     'confirm': {'type': 'boolean'}},
                      'required': ['action', 'device', 'command', 'cwd', 'target', 'reason', 'entity', 'service',
                                   'data', 'filter', 'confirm']}},
    {'name': 'share',
     'description': (f"Publish files and documents online on {config.possessive(OWNER)} Share server and manage them. "
                     f"When {OWNER} asks to put something online, share, host, upload or 'send me a link': action "
                     "publish, then reply with the URL. publish: paths (files or a directory, comma/newline separated, "
                     "on the publishing host; a directory becomes a bundle) OR content + filename (inline text: "
                     "Markdown, HTML, code), optional title, slug, expires (30m|24h|7d|<ISO>), visibility public | "
                     "unlisted (default; random link, never listed: use it for anything personal) | password "
                     "(password '' = one is generated: send it to {OWNER} by DM only). Ask when unsure whether "
                     "something may be public. Never publish secrets (the client refuses key/token-looking files). "
                     "list (query) | get / delete / restore / stats (item: id or URL) | comments (item or '') | "
                     "check (token and quota). Unused fields ''."),
     'strict': True,
     'input_schema': {'type': 'object',
                      'additionalProperties': False,
                      'properties': {'action': {'type': 'string', 'enum': list(share_mod.ACTIONS)},
                                     'paths': {'type': 'string'}, 'content': {'type': 'string'},
                                     'filename': {'type': 'string'}, 'title': {'type': 'string'},
                                     'visibility': {'type': 'string'}, 'password': {'type': 'string'},
                                     'expires': {'type': 'string'}, 'slug': {'type': 'string'},
                                     'query': {'type': 'string'}, 'item': {'type': 'string'}},
                      'required': ['action', 'paths', 'content', 'filename', 'title', 'visibility', 'password',
                                   'expires', 'slug', 'query', 'item']}},
    {"name": "web", "description": (
        "Search the web or read a page. ALWAYS runs as a background job (the result is reported when it is ready; "
        "reply meanwhile). action: search (query = what to find) | fetch (query = the URL and what to read in it)."),
     "input_schema": {"type": "object", "additionalProperties": False,
                      "properties": {"action": {"type": "string", "enum": ["search", "fetch"]},
                                     "query": {"type": "string"}},
                      "required": ["action", "query"]}},
]


def _feature_on(name: str) -> bool:
    """Optional tools are offered only when their feature is configured."""
    from . import pass_vault
    return {"pass": pass_vault.enabled,
            "ssh": lambda: bool(ssh_access.hosts()),
            "proxmox": lambda: config.enabled("proxmox"),
            "sunshine": lambda: config.enabled("sunshine"),
            "self_evolve": lambda: config.enabled("self_evolve"),
            "community": lambda: config.enabled("community_watch"),
            "device": lambda: bool(config.get("devices.enabled", True)) or home.enabled(),
            "share": lambda: share_mod.enabled(),
            }.get(name, lambda: True)()


TOOLS = [t for t in TOOLS if _feature_on(t["name"])]

def _g_memory(i):
    a = i.get("action")
    if a == "promise":
        return "promise_add", {"text": i.get("text") or "", "due": i.get("expires")}
    if a == "promises":
        return "promise_list", {}
    if a == "voice":
        t = (i.get("text") or "").strip()
        if not t:
            return "voice_status", {}
        if "=" not in t:
            raise ValueError("voice: text must be 'key=value' (or null for status)")
        k, v = t.split("=", 1)
        return "voice_set", {"key": k.strip(), "value": v.strip()}
    if a == "speak":
        return "voice_speak", {"text": i.get("text") or ""}
    if a == "resolve":
        return "promise_resolve", {"id": i.get("id"), "note": i.get("text") or "",
                                   "status": "dropped" if i.get("kind") == "dropped" else "done"}
    if i.get("mode") == "voice":  # the voice/call mode was removed: it means a plain DM
        i = {**i, "mode": "dm"}
    for f, ok in (("kind", ("fact", "pref", "grant", "note")), ("mode", ("dm", "queue", "silent")),
                  ("break_through", ("none", "urgent", "critical"))):
        if i.get(f) is not None and i[f] not in ok:
            raise ValueError(f"{f} must be one of {'|'.join(ok)}")
    if a == "remember":
        return "remember", {"kind": i.get("kind") or "note", "text": i.get("text") or "", "expires": i.get("expires")}
    if a == "list":
        return "list_memories", {"kind": i.get("kind")}
    if a == "forget":
        return "forget", {"id": i.get("id")}
    return "set_directive", {"mode": i.get("mode") or "dm", "description": i.get("text") or "", "start": i.get("start"),
                             "end": i.get("end"), "rrule": i.get("rrule"), "duration_minutes": i.get("duration_minutes"),
                             "break_through": i.get("break_through") or "none"}


def send_target(project: str) -> str:
    """The newest not-retired worker of this project (canonical match) -> its id, or ''."""
    from . import threads
    key = threads.canonical(project)
    for r in db.q("SELECT id, project FROM workers WHERE status NOT IN ('gone') ORDER BY created DESC"):
        if threads.canonical(r["project"] or "") == key:
            return r["id"]
    return ""


def _g_workers(i):
    a = i.get("action")
    on = {"host": i["host"]} if i.get("host") else {}   # a worker host named for the start (placement)
    if a == "start_planner":
        return a, {"project": i.get("project") or "", "cwd": i.get("cwd") or "", "brief": i.get("text") or "", **on}
    if a == "start_builder":
        return a, {"project": i.get("project") or "", "cwd": i.get("cwd") or "", "task": i.get("text") or "",
                   "thread_id": i.get("thread_id"), **on}
    if a == "move":
        return "move_agent", {"worker_id": i.get("worker_id") or "", "host": i.get("host") or "",
                              "sync_tree": (i.get("text") or "").strip().lower() == "sync"}
    if a == "hosts":
        return "worker_hosts", {}
    if a == "only":
        return "agent_only", {"agents": i.get("text") or ""}
    if a == "ping":
        return "guest_ping", {"agent": i.get("project") or "", "text": i.get("text") or "",
                              "to": i.get("worker_id") or ""}
    if a == "send":
        return "send_to_worker", {"worker_id": i.get("worker_id") or "", "text": i.get("text") or "",
                                  "project": i.get("project") or ""}
    if a == "stop":
        if (i.get("worker_id") or "").strip().lower() == "all":
            return "stop_all", {"confirm": False}
        return "stop_worker", {"worker_id": i.get("worker_id") or ""}
    if a == "stop_all":
        return "stop_all", {"confirm": (i.get("text") or "").strip().lower() == "confirm"}
    if a == "hold":
        return "hold", {"text": i.get("text") or "status"}
    if a == "audit":
        return "proactive_audit", {}
    if a == "answer":
        return "answer_question", {"qid": (i.get("worker_id") or "").strip(), "text": i.get("text") or ""}
    if a in ("watch", "unwatch"):
        return "watch_thread", {"project": i.get("project") or "", "on": a == "watch",
                                "thread_id": i.get("thread_id")}
    if a == "verify_threads":
        return "verify_threads", {}
    if a == "restart_self":
        return "restart_self", {"reason": (i.get("text") or "").strip() or "the brain restarted itself"}
    if a == "budget":
        return "budget", {"text": i.get("text") or "status", "project": i.get("project")}
    if a in ("focus", "resume_policy"):
        return a, {"text": (i.get("text") or "status").strip()}
    if a == "rename":
        return "rename_project", {"project": i.get("project") or "", "title": i.get("text") or ""}
    if a == "approve_done":
        return "approve_done", {"project": i.get("project") or "", "status": i.get("text") or ""}
    if a == "sweep":
        return "sweep", {"table": i.get("text") or ""}
    if a == "view":
        return "app_view", {}
    if a == "review_verdict":
        txt = i.get("text") or ""
        m = re.match(r"\s*(done|not_done|not done)\b[\s:,-]*", txt, re.I)
        return "review_verdict", {"project": i.get("project") or "",
                                  "verdict": (m.group(1).lower().replace(" ", "_") if m else ""),
                                  "evidence": txt[m.end():] if m else txt}
    if a == "kind":
        return "project_kind", {"project": i.get("project") or "", "kind": (i.get("text") or "").strip().lower()}
    if a == "mark":
        st = (i.get("text") or "").strip()
        m = re.match(r"(?i)paused\s+until\s+(.+)$", st)
        return "mark_project", {"project": i.get("project") or "", "state": "paused" if m else st.lower(),
                                "until": m.group(1).strip() if m else None}
    return ("list_projects" if a == "projects" else "list_workers"), {}


def _g_pass(i):
    if i.get("action") == "search":
        return "pass_search", {"query": i.get("query") or "", "reason": i.get("reason") or ""}
    return "pass_run", {"command": i.get("command") or "", "secrets": i.get("secrets") or [],
                        "reason": i.get("reason") or "", "timeout_seconds": i.get("timeout_seconds") or 120,
                        "background": i.get("background")}


def _g_archive(i):
    if i.get("action") == "ask":
        return "recall_search", {"query": i.get("query") or "", "source": i.get("source"), "since": i.get("since"),
                                 "until": i.get("until"), "agent": i.get("agent"), "thread": i.get("thread"),
                                 "k": i.get("limit") or 8}
    if i.get("action") == "thread":
        return "archive_thread", {"thread_id": i.get("thread_id")}
    if i.get("action") == "selfcheck":
        return "selfcheck", {"since": i.get("since")}
    if i.get("action") == "discord_cleanup":
        return "discord_cleanup", {"confirm": (i.get("query") or "").strip().lower() == "confirm"}
    if i.get("action") == "read":
        return "archive_search", {"query": "", "file": i.get("file"), "offset": i.get("offset") or 0}
    return "archive_search", {"query": i.get("query") or "", "file": None}


STRICT_TOOL_MAX, STRICT_UNION_MAX = 20, 16  # API limits; exceeding either 400s every turn


def _is_union(sch) -> bool:
    return isinstance(sch, dict) and (isinstance(sch.get("type"), list) or "anyOf" in sch)


def _union_params(sch) -> int:
    """Count union-typed (type array / anyOf) parameters anywhere in a schema."""
    if not isinstance(sch, dict):
        return 0
    n = 0
    for v in (sch.get("properties") or {}).values():
        n += _is_union(v) + _union_params(v)
    n += _union_params(sch.get("items"))
    return n


def tool_limits(tools=None) -> tuple[int, int]:
    strict = [t for t in (tools or TOOLS) if t.get("strict")]
    return len(strict), sum(_union_params(t.get("input_schema")) for t in strict)


_names = [t["name"] for t in TOOLS]
assert len(_names) == len(set(_names)), f"duplicate tool names: {sorted({n for n in _names if _names.count(n) > 1})}"
_ns, _nu = tool_limits()
assert _ns <= STRICT_TOOL_MAX and _nu <= STRICT_UNION_MAX, \
    f"strict tools {_ns}/{STRICT_TOOL_MAX}, union params in strict tools {_nu}/{STRICT_UNION_MAX}: the API will 400"

# History limits; compaction starts at COMPACT_AT of either. Root cause of 'stupider after every compaction':
# it fired at 30 messages (constantly) and kept nothing verbatim. Now ~120 messages / ~150k chars, and the
# newest COMPACT_KEEP messages stay verbatim (configurable: brain.compact_messages / compact_chars / compact_keep).
COMPACT_MSGS = int(config.get("brain.compact_messages") or 200)
COMPACT_CHARS = int(config.get("brain.compact_chars") or 250_000)
COMPACT_AT = 0.6
COMPACT_KEEP = int(config.get("brain.compact_keep") or 16)
COMPACT_SUMMARY_WORDS = 1000
COMPACT_REFS_KEEP = 3      # earlier-transcript paths carried in the summary (older ones: archive search)
COMPACT_SAVE_TIMEOUT = 30  # seconds: transcript write+verify
COMPACT_SUMMARY_TIMEOUT = 120
COMPACT_TIMEOUT = 180      # whole background compaction
COMPACT_BACKOFF = 300      # after a failed compaction, don't retry this key for 5 minutes

def _g_device(i):
    a = i.get("action") or ""
    if a.startswith("ha_"):
        return "home_assistant", {"action": a[3:], "entity": i.get("entity") or "", "service": i.get("service") or "",
                                  "data": i.get("data") or "", "filter": i.get("filter") or "",
                                  "text": i.get("command") or "", "confirm": bool(i.get("confirm"))}
    if a == "list":
        return "device_list", {}
    if a not in ("exec", "open", "ui", "screenshot", "phone", "voice"):
        raise ValueError("action must be list|exec|open|ui|screenshot|phone|voice")
    if not (i.get("device") or "").strip():
        raise ValueError(f"device is required for {a} (see action=list)")
    if a == "phone" and (i.get("command") or "").strip() not in devices.PHONE_ACTIONS:
        raise ValueError("phone needs command one of " + "|".join(devices.PHONE_ACTIONS))
    if a == "voice" and (i.get("command") or "").strip() not in devices.VOICE_ACTIONS:
        raise ValueError("voice needs command one of " + "|".join(devices.VOICE_ACTIONS))
    if a == "voice" and i.get("command") == "open_thread" and not (i.get("target") or "").strip():
        raise ValueError("voice open_thread needs target: main or project:<name>")
    if a in ("exec", "ui") and not (i.get("command") or "").strip():
        raise ValueError(f"{a} needs a command")
    if a == "open" and not (i.get("target") or "").strip():
        raise ValueError("open needs a target (URL or app)")
    args = {"exec": {"command": i.get("command") or "", "cwd": i.get("cwd") or ""},
            "open": {"target": i.get("target") or ""}, "ui": {"command": i.get("command") or ""}, "screenshot": {},
            "phone": {"command": (i.get("command") or "").strip(), "data": i.get("data") or ""},
            "voice": {"command": (i.get("command") or "").strip(), "target": (i.get("target") or "").strip()}}[a]
    return f"device_{a}", {"device": i["device"].strip(), **args, "reason": (i.get("reason") or "")[:500]}


GROUPED = {"memory": _g_memory, "workers": _g_workers, "pass": _g_pass, "archive": _g_archive, "device": _g_device}


COMPACT_NOTICE = "-# Compacting my memory, back in a moment."
COMPACT_DONE = "-# Done compacting."


async def _safe(cb, text: str):
    try:
        await cb(text)
    except Exception:
        log.exception("notice send failed")


def describe_tool(name: str, inp: dict) -> str:
    """Short human label for a running tool call ('ssh web: systemctl status ...')."""
    inp = inp or {}
    arg = inp.get("host") or inp.get("action") or ""
    detail = inp.get("command") or inp.get("query") or inp.get("task") or inp.get("path") or inp.get("target") or ""
    s = name + (f" {arg}" if arg else "") + (f": {' '.join(str(detail).split())[:70]}" if detail else "")
    return s


def auto_ack_line(uses, enabled: bool) -> str:
    """'-# On it: ssh web: uptime' for the first slow tool in a tool-only response, or '' (behaviour.auto_ack_tools,
    behaviour.slow_tools). Quiet channels (the DM with discord.quiet_dm) pass enabled=False."""
    if not (enabled and config.get("behaviour.auto_ack_tools")):
        return ""
    slow = set(config.get("behaviour.slow_tools") or [])
    for u in uses:
        if u.name in slow:
            return "-# On it: " + describe_tool(u.name, u.input)
    return ""


ECHO_MIN_CHARS = 80          # a shared run this long (or half the DM) = the DM repeats a worker verbatim
ECHO_WINDOW_S = 12 * 3600


def recent_worker_texts(window_s: float = ECHO_WINDOW_S) -> list[tuple[str, str]]:
    """[(thread name, text)] that workers wrote recently: final results and status notes (never DM material)."""
    from . import threads as _th
    now = time.time()
    out = []
    for r in db.q("SELECT project, last_result, last_activity, created FROM workers WHERE last_result IS NOT NULL "
                  "AND last_result != ''"):
        if now - (r["last_activity"] or r["created"] or 0) <= window_s:
            out.append((_th.title(r["project"]), r["last_result"]))
    for r in db.q("SELECT detail FROM audit WHERE action LIKE 'event:%' AND ts > ? AND detail LIKE '%sent a %note: %'",
                  now - window_s):
        d = r["detail"] or ""
        who, _, txt = d.partition(" sent a ")
        out.append((who.replace("the ", "", 1)[:60], txt.split(": ", 1)[-1]))
    return out


def worker_echo(text: str) -> str | None:
    """Which worker's own words a DM repeats verbatim, or None. Root cause of the stray DM (23:52): right after a
    compaction the main brain copied a worker's first-person result into notify. Rule: every DM is in the main
    context's own voice; worker text is never forwarded verbatim."""
    import difflib
    t = " ".join((text or "").split())
    if len(t) < 40:
        return None
    for who, wt in recent_worker_texts():
        w = " ".join((wt or "").split())
        if len(w) < 40:
            continue
        m = difflib.SequenceMatcher(None, t, w, autojunk=False).find_longest_match(0, len(t), 0, len(w))
        if m.size >= ECHO_MIN_CHARS or m.size >= 0.5 * len(t):
            return who
    return None


ECHO_NUDGE = ("(system, not from the owner) This text repeats the {who} agent's own words verbatim. Every DM to "
              "the owner is in your own voice: say what it means for the owner in one or two of your own sentences "
              "(and only if it is tied to this event or a tool result you checked).")


POST_COMPACT_NOTE = (
    "(system: your older history was compacted into the summary below; the newest messages follow verbatim. "
    "Worker, thread, promise and job states in it are a SNAPSHOT from then and may be stale: re-check them with "
    "your tools before stating or acting on them. Do not send the owner any DM or take any action that is not "
    "tied to the owner's newest message or to a current tool result/event; when unsure what was said, read the "
    "transcript with the archive tool instead of guessing.)")


def _is_user_turn(m: dict) -> bool:
    """A user message the owner/system wrote (not a tool_result carrier): a safe place to cut the history."""
    if m.get("role") != "user":
        return False
    c = m.get("content")
    return isinstance(c, str) or not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c or [])


def compact_cut(msgs: list, keep: int, max_chars: int | None = None) -> int:
    """Index where the verbatim tail starts: about `keep` messages but at most `max_chars` of JSON (default: half
    the compaction trigger, so a few big tool results in the tail can't make compaction re-fire every turn),
    starting on a clean user turn (no tool_result separated from its tool_use). The owner's newest turn is always
    kept. 0 = keep everything (nothing to summarize)."""
    max_chars = max_chars or int(COMPACT_CHARS * COMPACT_AT / 2)
    start = max(0, len(msgs) - keep)
    size, too_big = 0, False
    for i in range(len(msgs) - 1, start - 1, -1):          # shrink the tail from the front while it is too big
        size += len(json.dumps(msgs[i], default=str))
        if size > max_chars:
            start, too_big = i + 1, True
            break
    if too_big:                                             # size-limited: forward to a clean boundary
        for i in range(start, len(msgs)):
            if _is_user_turn(msgs[i]):
                return i
    for i in range(min(start, len(msgs) - 1), 0, -1):        # else back, so at least `keep` messages stay
        if _is_user_turn(msgs[i]):
            return i
    return 0


def summary_input(msgs: list) -> str:
    """The summarized part as plain lines for the summarizer: text, tool calls (name + key input) and tool
    results (short), without the per-turn <context> snapshot blocks (they were copied into summaries as if
    current: old worker lists, old promises)."""
    out = []
    for m in msgs:
        c = m.get("content")
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else (c or [])
        for b in blocks:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                txt = b.get("text") or ""
                if txt.lstrip().startswith("<context>"):
                    continue
                if txt.lstrip().startswith("<earlier-conversation-summary>"):
                    out.append(f"[previous summary]: {txt[:6000]}")
                    continue
                out.append(f"{m['role']}: {txt[:3000]}")
            elif t == "tool_use":
                out.append(f"[tool {b.get('name')}] {json.dumps(b.get('input'), default=str)[:300]}")
            elif t == "tool_result":
                r = b.get("content")
                r = r if isinstance(r, str) else " ".join(x.get("text", "") for x in r or [] if isinstance(x, dict))
                out.append(f"[result] {(r or '')[:400]}")
    return "\n".join(out)


def compact_prompt(conversation: str) -> str:
    return (f"You are writing the continuity notes {config.NAME} (an AI orchestrator) will rely on after its "
            f"older conversation with its owner {OWNER} is dropped from context. Be specific and faithful; quote "
            f"exact wording for rules and requests. Use these sections, in this order (omit a section only if "
            f"empty):\n"
            f"1. Standing rules and preferences {OWNER} set (exact, with times; mark which superseded which).\n"
            f"2. Decisions made and corrections {OWNER} gave (what was wrong, what is right now).\n"
            f"3. Open asks from {OWNER} not yet done or not yet answered, with what is still missing.\n"
            f"4. The last thing {OWNER} said and what {config.NAME} last answered (quote both).\n"
            f"5. What was already sent to {OWNER} and must NEVER be sent again (announcements, apologies, reports).\n"
            f"6. Projects/workers/promises mentioned: name and last known status, each marked '(as of then; re-check)'.\n"
            f"Do not invent anything. Do not copy status snapshots as if current. Up to {COMPACT_SUMMARY_WORDS} words."
            f"\n\n<conversation>\n{conversation[-150000:]}\n</conversation>")


SELF_JOBBED = {"run_shell", "ssh", "pass_run", "pass", "job_status", "job", "hold", "stop_all", "stop_worker"}   # these detach through jobs.run themselves


def _governor_line() -> str:
    try:
        from . import governor
        return ("subscription usage: " + governor.status_line() + " (when not green: new starts queue, fewer agents "
                f"run; {OWNER}'s explicit asks always run, mention the budget state in one sentence)")
    except Exception:
        return "subscription usage: unknown"


AUTH_MARKERS = ("authentication_error", "oauth token has expired", "invalid x-api-key", "invalid api key",
                "error code: 401", "please run /login", "not logged in")


def failure_text(e: BaseException) -> str:
    """What the owner reads when a turn fails. An expired/invalid login says what to do instead of a stack-trace
    fragment (chaos test: an expired token showed "RuntimeError: Error code: 401 - ...")."""
    raw = f"{type(e).__name__}: {str(e)[:300]}"
    if any(m in str(e).lower() for m in AUTH_MARKERS):
        return (f"I can't think right now: my Claude login was refused (expired or invalid token). "
                f"Log the brain in again (`claude login` on the brain host, or a new API key). Detail: {raw}")
    return f"Something went wrong on my side: {raw}"


class Brain:
    def __init__(self):
        self.bot = None  # set by bot.py
        self.locks: dict[str, asyncio.Lock] = {}
        self.failed: dict[str, bool] = {}  # key -> last turn ended in an error/safe-mode reply (bot shows ❌)
        self._compacting: dict[str, asyncio.Task] = {}
        self._compact_backoff: dict[str, float] = {}
        self._splicing: set[str] = set()  # keys whose compaction is writing the result (holds the lock briefly)
        self.activity: dict[str, str] = {}  # key -> what the running turn is doing now (for 'still working')
        self._last_text: dict[str, str] = {}  # key -> all text the last turn said (promise capture)
        self.inflight: dict[str, float] = {}  # key -> start time of the turn being processed (deploy waits on it)
        self.app_turns: dict[str, object] = {}  # key -> app_stream.BrainTurn of the running turn (app on)
        self.turn_tasks: dict[str, dict] = {}   # key -> {"task", "owner": bool, "since"} of the turn running now
        self._preempted: dict[str, str] = {}    # key -> why its running turn was interrupted (inbox)
        self._killing: dict[str, float] = {}    # key -> when Stop hard-killed its running turn
        self.tool_tasks: dict[str, set] = {}    # key -> the orchestrator's tool calls in flight (background jobs too)

    # ---------- context ----------
    def context_stub(self, where: str) -> str:
        """What the mirrored history keeps of a turn's <context> (the full block is rebuilt every turn; keeping it
        in history made every load, save and compaction carry dozens of copies of the memories)."""
        return f"<context>\nnow: {av.now().strftime('%A %Y-%m-%d %H:%M %Z')}\nwhere: {where}\n</context>"

    def context_block(self, where: str, text: str = "", session: str | None = None) -> str:
        """The per-turn <context>. text: this turn's input (memories are picked for it, see ctxmem). session: a
        resumed subscription session key: its memories section is sent in full only when it changed since the
        last <context> that session saw (the session keeps every earlier prompt, so repeating ~40 KB of memories
        each turn only replayed them)."""
        now = av.now()
        a = av.current()
        mems = av.active_memories()
        kind = turn_kind(text)
        shown, left = ctxmem.select(mems, text, kind, cap=int(config.get("memory.max_in_context") or 60))
        mem_lines = [av.describe(m) for m in shown]
        if left:
            mem_lines.append(f"({left} older or superseded memories not shown; memory action=list or archive "
                             "action=ask when the topic needs them)")
        mem_text = "\n".join(mem_lines) or "(none)"
        if session and ctxmem.unchanged(session, mem_text):
            mem_text = "(unchanged since the previous <context> in this conversation)"
        workers = manager.view(proactive.recent_sessions())  # running / idle / suspended-to-resume only
        try:
            job_lines = jobs.context_lines()
        except Exception:
            job_lines = []
        try:
            prom = [proactive.promise_line(r) for r in proactive.open_promises()][-15:]
        except Exception:
            prom = []
        return ("<context>\n"
                f"now: {now.strftime('%A %Y-%m-%d %H:%M %Z')} ({now.isoformat(timespec='minutes')})\n"
                f"where: {where}\n"
                f"availability: {a.line()}\n"
                f"{llm.budget_line()}\n"
                f"{_governor_line()}\n"
                + (f"{devices.context_line()}\n" if config.get("devices.enabled", True) else "") +
                "memories:\n" + mem_text + "\n"
                "workers:\n" + ("\n".join(workers) or "(none)") + "\n"
                "background jobs:\n" + ("\n".join(job_lines) or "(none)") + "\n"
                f"open promises (owed to {OWNER}):\n" + ("\n".join(prom) or "(none)") + "\n</context>")

    # ---------- history ----------
    def _load(self, key: str) -> list:
        r = db.one("SELECT messages FROM history WHERE key=?", key)
        return json.loads(r["messages"]) if r else []

    def _save(self, key: str, msgs: list):
        msgs = [strip_images(m) for m in msgs]   # base64 images live for their turn only (cost, history size)
        msgs = [strip_context(m) for m in msgs]  # the <context> snapshot lives for its turn only (replayed as stale)
        db.ex("INSERT INTO history(key,messages,updated) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
              "messages=excluded.messages, updated=excluded.updated", key, json.dumps(msgs), time.time())

    # Compaction runs in the background after a turn, never on the reply path. It starts at 60% of the
    # limits below, and every step is time-capped so a slow disk or a slow summary can't wedge anything.
    def needs_compact(self, msgs: list) -> bool:
        return len(msgs) >= COMPACT_MSGS * COMPACT_AT or len(json.dumps(msgs)) >= COMPACT_CHARS * COMPACT_AT

    async def _maybe_compact(self, key: str, msgs: list) -> list:
        """Return the compacted history (or `msgs` itself if small, or if the transcript can't be saved).
        The full history is saved verbatim first; the older part becomes a structured summary; the newest
        messages (from a clean user-turn boundary, so tool_use/tool_result pairs stay intact) are kept VERBATIM,
        with the summary placed at the start of the first kept user turn (no synthetic assistant reply)."""
        if not self.needs_compact(msgs):
            return msgs
        size = len(json.dumps(msgs))
        # Save the FULL verbatim history before anything is dropped. If it can't be saved, don't compact:
        # keep the history (and retry later) rather than lose it.
        try:
            path = await asyncio.wait_for(asyncio.to_thread(transcripts.save, key, msgs), COMPACT_SAVE_TIMEOUT)
        except Exception as e:
            log.critical("COMPACTION ABORTED for %s: transcript save failed, keeping full history (%d msgs, "
                         "%d chars): %r", key, len(msgs), size, e)
            db.audit("aetheris", "compact_aborted", f"{key}: {e!r}"[:500])
            return msgs
        log.info("saved pre-compaction transcript for %s: %s (%d msgs, %d chars)", key, path, len(msgs), size)
        cut = compact_cut(msgs, COMPACT_KEEP)
        old, tail = msgs[:cut], msgs[cut:]
        earlier = transcripts.carried_refs(msgs)
        try:
            summary = await asyncio.wait_for(llm.quick(
                compact_prompt(summary_input(old)), model=config.get("brain.compact_model") or config.BRAIN_MODEL,
                max_tokens=4000), COMPACT_SUMMARY_TIMEOUT)
        except Exception as e:
            # the verbatim transcript is safe on disk, so compact anyway with a crude tail summary
            log.warning("compaction summary failed for %s (%r); using the recent lines instead", key, e)
            summary = "(automatic summary unavailable; most recent lines of the summarized part)\n" + \
                "\n".join(t[:300] for t in summary_input(old).splitlines()[-20:])
        db.audit("aetheris", "compact", f"{key} -> {path} (summarized {len(old)} msgs, kept {len(tail)} verbatim)")
        keep_refs = (earlier[-COMPACT_REFS_KEEP:] if earlier else [])
        refs = (f"\n{transcripts.MARK}{path}"
                + (f"\nearlier transcripts (newest): {' '.join(keep_refs)}" if keep_refs else "")
                + ("\n(older transcripts: archive action=search or ask)" if len(earlier) > COMPACT_REFS_KEEP else "")
                + "\n(read with the archive tool: action read, file <name>)")
        block = {"type": "text", "text": "<earlier-conversation-summary>\n" + POST_COMPACT_NOTE + "\n\n" + summary
                 + "\n" + refs + "\n</earlier-conversation-summary>"}
        if not tail:   # nothing safe to keep verbatim: the summary alone (no synthetic assistant turn)
            return [{"role": "user", "content": [block]}]
        first = dict(tail[0])
        c = first["content"]
        first["content"] = [block] + ([{"type": "text", "text": c}] if isinstance(c, str) else list(c))
        return [first] + tail[1:]

    def schedule_compact(self, key: str) -> asyncio.Task | None:
        """Start a background compaction of `key` unless one is running or one failed recently."""
        t = self._compacting.get(key)
        if t and not t.done():
            return None
        if time.time() < self._compact_backoff.get(key, 0):
            return None
        t = asyncio.create_task(self._compact_bg(key))
        self._compacting[key] = t
        return t

    async def _compact_bg(self, key: str) -> bool:
        """Compact a snapshot without holding the conversation lock, then splice: messages added by turns that
        ran meanwhile are kept after the summary. Whole thing capped at COMPACT_TIMEOUT."""
        t0 = time.time()
        try:
            snap = self._load(key)
            if not self.needs_compact(snap):
                return False
            out = await asyncio.wait_for(self._maybe_compact(key, snap), COMPACT_TIMEOUT)
            if out is snap:
                self._compact_backoff[key] = time.time() + COMPACT_BACKOFF
                return False
            lock = self.locks.setdefault(key, asyncio.Lock())
            async with lock:
                self._splicing.add(key)
                try:
                    cur = self._load(key)
                    if cur[:len(snap)] != snap:
                        log.warning("compaction of %s skipped: history changed underneath", key)
                        return False
                    self._save(key, out + cur[len(snap):])
                finally:
                    self._splicing.discard(key)
            log.info("compacted %s in background: %d -> %d msgs in %.1fs", key, len(snap),
                     len(out) + len(cur) - len(snap), time.time() - t0)
            return True
        except Exception as e:
            log.error("background compaction of %s failed after %.1fs: %r", key, time.time() - t0, e)
            self._compact_backoff[key] = time.time() + COMPACT_BACKOFF
            return False

    # ---------- main entry ----------
    def compacting(self, key: str) -> bool:
        t = self._compacting.get(key)
        return bool(t and not t.done())

    def preempt(self, key: str, why: str) -> bool:
        """Interrupt the turn running for key now (the owner's messages come first). A background turn runs again
        after the owner's reply; an owner turn is re-read together with the new messages. -> interrupted."""
        cur = self.turn_tasks.get(key)
        t = cur and cur.get("task")
        if not t or t.done():
            return False
        self._preempted[key] = why
        t.cancel()
        db.audit("aetheris", "turn_preempted", f"{key} ({'owner' if cur.get('owner') else 'background'} turn): {why}")
        # A cancelled subscription turn still has to close its Claude Code CLI; if that hangs (a tool call or a
        # model call in flight), the owner's turn would wait behind it. Kill the CLI if it isn't gone shortly.
        wait_s = float(config.get("inbox.preempt_kill_after_s") or 2)
        try:
            asyncio.get_running_loop().call_later(wait_s, self._kill_if_running, key, t)
        except RuntimeError:
            pass
        return True

    def _kill_if_running(self, key: str, t) -> None:
        if t.done():
            return
        from . import sub_brain
        if sub_brain.kill_cli(key):
            db.audit("aetheris", "preempt_cli_killed", f"{key}: the interrupted turn's CLI didn't stop in time")

    async def kill_turn(self, key: str = "main", by: str = "owner", wait: float = 5.0) -> dict:
        """The owner's Stop: a HARD kill of the orchestrator, not a request. The running turn of key (and its voice
        side turn) is cancelled, every tool call it has in flight is aborted (background jobs included; their
        processes are killed), the Claude Code CLI process is killed, and the owner's queued messages are dropped,
        so nothing more is sent from that turn. Worker agents are not touched. The next owner message starts a
        fresh turn. -> {killed, turns, tools, dropped}"""
        from . import inbox, sub_brain
        keys = [key, key + VOICE_SESSION_SUFFIX, key + BG_SESSION_SUFFIX]
        tasks = []
        for k in keys:
            cur = self.turn_tasks.get(k)
            t = cur and cur.get("task")
            if t and not t.done():
                self._killing[k] = time.time()
                self._preempted.pop(k, None)
                t.cancel()                   # first: the turn can't act on anything that follows (no API fallback)
                tasks.append(t)
        tools = [t for t in list(self.__dict__.get("tool_tasks", {}).get(key, ())) if not t.done()]
        for t in tools:
            t.cancel()
        tools += [t for t in jobs.cancel_conv(key) if t not in tools]   # shell/ssh jobs it detached itself
        clis = sum(1 for k in keys if sub_brain.kill_cli(k))
        dropped = inbox.drop(key)
        if tasks or tools:
            done, pending = await asyncio.wait(set(tasks) | set(tools), timeout=wait)
            if pending:
                log.error("Stop: %d task(s) of %s still running after %.0fs", len(pending), key, wait)
        for k in keys:
            if not (self.turn_tasks.get(k) or {}).get("task"):
                self._killing.pop(k, None)
        self.activity.pop(key, None)
        db.audit(by, "brain_killed", f"{key}: {len(tasks)} turn(s), {len(tools)} tool call(s), {clis} CLI process(es) "
                                     f"killed; {dropped} queued message(s) dropped")
        return {"killed": bool(tasks), "turns": len(tasks), "tools": len(tools), "dropped": dropped}

    def _was_killed(self, key: str, child) -> bool:
        me = asyncio.current_task()
        if not child.cancelled() or (me is not None and me.cancelling()):
            return False
        return self.__dict__.setdefault("_killing", {}).pop(key, None) is not None

    async def handle(self, key: str, text: str, where: str, on_progress=None, on_notice=None,
                     auto_ack: bool = False, images: list[str] | None = None, _app_thread=None,
                     _owner_batch: bool = False) -> str:
        """on_progress(text): awaited with the acknowledgement/what-I'm-doing text the model writes alongside
        tool calls, so the owner sees it before the tools run. If the final text was already sent that way, the
        return value is "" (nothing more to send). images: attachment ids the owner sent with text (image blocks
        of this turn's user message; history keeps a text stand-in).
        The owner's messages to main go through aetheris.inbox (instant ack, batched, preempting background turns);
        _owner_batch/_app_thread are inbox's own call."""
        from . import hold, inbox
        owner_msg = (key == "main" and not where.startswith("background") and not is_voice(where)
                     and not (text or "").lstrip().startswith("("))
        if key == "main" and not _owner_batch:
            if owner_msg or (is_voice(where) and not (text or "").lstrip().startswith("(")):
                hold.owner_wrote()            # after Stop: the owner's next message wakes a fresh orchestrator
            elif hold.brain_stopped():
                db.audit("aetheris", "turn_skipped_stopped", f"{key}: {where}: {(text or '')[:200]}")
                return ""                     # Stop: no background turn until the owner writes again
        if owner_msg and not _owner_batch and inbox.enabled():
            return await inbox.submit(self, key, text, where, on_progress, on_notice, auto_ack, images)
        app_thread = _app_thread if _owner_batch else app_stream.brain_input(key, text, where)
        # enforce: the owner's right to be messaged directly lives exactly as long as the owner's own turn
        with enforce.turn(key, enforce.owner_turn_of(text, where), text):
            return await self._handle_turn(key, text, where, on_progress, on_notice, auto_ack, images,
                                           app_thread, owner_msg, _owner_batch)

    async def _handle_turn(self, key, text, where, on_progress, on_notice, auto_ack, images, app_thread,
                           owner_msg, _owner_batch) -> str:
        from . import inbox
        if not where.startswith("background") and not (text or "").lstrip().startswith("("):
            av.owner_back(text)   # "I'm back": ends an open-ended unavailability before this turn reads <context>
        self.start_watchdog()
        if key == "main" and is_voice(where):
            return await self._handle_voice(key, text, where, app_thread, on_progress)
        if not owner_msg and not _owner_batch and self.background_lane_on(key):
            return await self._handle_background(key, text, where, app_thread, on_progress)
        return await self._main_lane(key, text, where, on_progress, on_notice, auto_ack, images, app_thread,
                                     owner_msg, _owner_batch)

    async def _main_lane(self, key, text, where, on_progress, on_notice, auto_ack, images, app_thread,
                         owner_msg: bool, _owner_batch: bool) -> str:
        from . import inbox
        lock = self.locks.setdefault(key, asyncio.Lock())
        reruns = 0
        while True:
            if not _owner_batch and inbox.owner_waiting(key):
                await inbox.wait_idle(key, 900)      # the owner's messages first
            self.activity[key] = "waiting for the previous message to finish" if lock.locked() else "thinking"
            # Compaction holds the lock only for its final splice (a DB read+write). If a reply would wait on it,
            # say so (on_notice) and say when it's done; otherwise the reply runs on the existing history.
            waited_on_compact = lock.locked() and key in self._splicing
            if waited_on_compact and on_notice:
                await _safe(on_notice, COMPACT_NOTICE)
            async with lock:
                if waited_on_compact and on_notice:
                    await _safe(on_notice, COMPACT_DONE)
                if not _owner_batch and inbox.owner_waiting(key) and reruns < 20:
                    reruns += 1
                    continue                          # an owner message came in while this waited: it goes first
                child = asyncio.get_running_loop().create_task(
                    self._locked_turn(key, text, where, on_progress, auto_ack, images, app_thread))
                self.turn_tasks[key] = {"task": child, "owner": owner_msg or _owner_batch, "since": time.time()}
                try:
                    r = await child
                    self._preempted.pop(key, None)
                    return r
                except asyncio.CancelledError:
                    if self._was_killed(key, child):
                        if _owner_batch:
                            raise inbox.Killed()
                        return ""                     # Stop: nothing more is sent from this turn
                    me = asyncio.current_task()
                    if not child.cancelled() or (me is not None and me.cancelling()) or key not in self._preempted:
                        raise
                    why = self._preempted.pop(key, "")
                    if _owner_batch:
                        raise inbox.Preempted(why)
                finally:
                    if self.turn_tasks.get(key, {}).get("task") is child:
                        self.turn_tasks.pop(key, None)
            # a background turn interrupted for the owner: it runs again once the owner has the reply
            reruns += 1
            if reruns > 20:
                return ""

    async def _locked_turn(self, key, text, where, on_progress, auto_ack, images, app_thread) -> str:
        from . import hold
        hold._override.set(False)   # the brain acts as itself: an owner override of the caller never leaks into it
        self.inflight[key] = time.time()
        self.__dict__.setdefault("_turn_tools", {})[key] = 0
        TURN_KEY.set(key)
        em = app_stream.BrainTurn(key, app_thread, where.startswith("background")) if app_thread else None
        self.__dict__.setdefault("app_turns", {})[key] = em
        try:
            try:
                reply = await self._dispatch_turn(key, text, where, on_progress, auto_ack, images)
                if not self.failed.get(key) and db.kv_get("safe_mode_notified"):
                    db.kv_set("safe_mode_notified", None)   # the brain thinks again: a new episode may notify
            except BaseException as e:
                if em:
                    if isinstance(e, Exception) and not em.background:
                        # an error that escaped the turn (not Stop/preemption): say so, never a silent "interrupted"
                        # after the "Got it" ack
                        log.exception("turn of %s failed", key)
                        em.end("error", failure_text(e) + " Your message wasn't answered: send it again.")
                    else:
                        em.end("interrupted")
                raise
            try:
                proactive.capture_promises(self._last_text.get(key, ""), key,
                                           self._turn_worker.pop(key, None))
            except Exception:
                log.debug("promise capture failed", exc_info=True)
            return reply
        finally:
            self.inflight.pop(key, None)
            self.activity.pop(key, None)
            self.__dict__.get("app_turns", {}).pop(key, None)
            self.__dict__.get("_turn_tools", {}).pop(key, None)
            self._status_clear(key)
            if self.needs_compact(self._load(key)):
                self.schedule_compact(key)  # background; never delays this or the next reply
            self.schedule_precompact(key)

    async def _handle_voice(self, key: str, text: str, where: str, app_thread, on_progress) -> str:
        """A spoken turn from the phone's voice assistant (surface voice-assistant) comes first: it doesn't wait for
        whatever main is doing (a long turn, a long tool call, a compaction). It runs at once in main's own side
        session: the same brain, tools and history (the exchange is mirrored into main's history, and main's session
        hears about it at its next turn), in a Claude Code session kept small so it starts fast and never compacts
        in the middle. Main's running turn carries on untouched, so nothing is cancelled half-done."""
        from . import sub_brain
        sk = key + VOICE_SESSION_SUFFIX
        lock = self.locks.setdefault(sk, asyncio.Lock())
        if not sub_brain.enabled():
            # The API path has no session to compact and no subscription CLI to start; it still waits for main.
            async with self.locks.setdefault(key, asyncio.Lock()):
                return await self._dispatch_turn(key, text, where, on_progress, False, None)
        t0 = time.time()
        async with lock:
            self.inflight[sk] = time.time()
            self.activity[sk] = "answering by voice"
            em = app_stream.BrainTurn(key, app_thread, False) if app_thread else None
            self.__dict__.setdefault("app_turns", {})[sk] = em
            busy = self.locks.get(key) is not None and self.locks[key].locked()
            try:
                from . import governor
                governor.OWNER.set(True)
                TURN_KEY.set(sk)
                child = asyncio.get_running_loop().create_task(
                    sub_brain.turn(self, key, text, where, on_progress, False, session_key=sk, voice=True))
                self.turn_tasks[sk] = {"task": child, "owner": True, "since": time.time()}
                try:
                    try:
                        reply = await child
                    finally:
                        if self.turn_tasks.get(sk, {}).get("task") is child:
                            self.turn_tasks.pop(sk, None)
                except asyncio.CancelledError:
                    if not self._was_killed(sk, child):
                        raise
                    if em:
                        em.end("interrupted")
                    return ""                         # Stop: nothing more is said from this turn
                except sub_brain.Unavailable as e:
                    db.audit("aetheris", "voice_fallback", f"{e}"[:300])
                    log.warning("voice side session unavailable (%s); the normal main turn takes it", e)
                    self.__dict__.get("app_turns", {}).pop(sk, None)
                    async with self.locks.setdefault(key, asyncio.Lock()):
                        self.__dict__.setdefault("app_turns", {})[key] = em
                        try:
                            return await self._dispatch_turn(key, text, where, on_progress, False, None)
                        finally:
                            self.__dict__.get("app_turns", {}).pop(key, None)
                except BaseException:
                    if em:
                        em.end("interrupted")
                    raise
                db.audit("aetheris", "voice_turn", f"{time.time() - t0:.1f} s{', main was busy' if busy else ''}")
                try:
                    proactive.capture_promises(self._last_text.get(sk, ""), key, None)
                except Exception:
                    log.debug("promise capture failed", exc_info=True)
                return reply
            finally:
                self.inflight.pop(sk, None)
                self.activity.pop(sk, None)
                self.__dict__.get("app_turns", {}).pop(sk, None)
                self._status_clear(sk)

    # ---------- background lane ----------
    def background_lane_on(self, key: str) -> bool:
        from . import sub_brain
        return key == "main" and bool(config.get("brain.background_lane", True)) and sub_brain.enabled()

    async def _handle_background(self, key: str, text: str, where: str, app_thread, on_progress) -> str:
        """A worker-event or proactive turn of main, in its own lane: its own lock and its own Claude Code side
        session (key + BG_SESSION_SUFFIX), never main's lock, so an owner message is never queued behind it. The
        exchange is mirrored into main's history, and main's session hears about it at its next turn (lane notes);
        this lane hears about main's chat the same way. If the subscription can't take it, the old path runs it
        (main's lock, preemptable by the owner)."""
        from . import sub_brain
        sk = key + BG_SESSION_SUFFIX
        lock = self.locks.setdefault(sk, asyncio.Lock())
        t0 = time.time()
        async with lock:
            self.inflight[sk] = time.time()
            self.activity[sk] = "thinking (background)"
            em = app_stream.BrainTurn(key, app_thread, True) if app_thread else None
            self.__dict__.setdefault("app_turns", {})[sk] = em
            self.__dict__.setdefault("_turn_tools", {})[sk] = 0
            try:
                from . import governor
                governor.OWNER.set(False)
                TURN_KEY.set(sk)
                child = asyncio.get_running_loop().create_task(
                    sub_brain.turn(self, key, text, where, on_progress, False, session_key=sk))
                self.turn_tasks[sk] = {"task": child, "owner": False, "since": time.time()}
                try:
                    try:
                        reply = await child
                    finally:
                        if self.turn_tasks.get(sk, {}).get("task") is child:
                            self.turn_tasks.pop(sk, None)
                except asyncio.CancelledError:
                    if not self._was_killed(sk, child):
                        raise
                    if em:
                        em.end("interrupted")
                    return ""                         # Stop: nothing more is said from this turn
                except sub_brain.Unavailable as e:
                    db.audit("aetheris", "bg_lane_fallback", f"{e}"[:300])
                    log.warning("background lane unavailable (%s); main's own lane takes it", e)
                    self.__dict__.get("app_turns", {}).pop(sk, None)
                    self.inflight.pop(sk, None)
                    self.activity.pop(sk, None)
                    return await self._main_lane(key, text, where, on_progress, None, False, None, app_thread,
                                                 False, False)
                except BaseException:
                    if em:
                        em.end("interrupted")
                    raise
                db.audit("aetheris", "bg_lane_turn", f"{time.time() - t0:.1f} s")
                try:
                    proactive.capture_promises(self._last_text.get(sk, ""), key, self._turn_worker.pop(key, None)
                                               if hasattr(self, "_turn_worker") else None)
                except Exception:
                    log.debug("promise capture failed", exc_info=True)
                return reply
            finally:
                self.inflight.pop(sk, None)
                self.activity.pop(sk, None)
                self.__dict__.get("app_turns", {}).pop(sk, None)
                self.__dict__.get("_turn_tools", {}).pop(sk, None)
                self._status_clear(sk)

    # ---------- turn watchdog (app status, never chat) ----------
    def start_watchdog(self) -> None:
        t = self.__dict__.get("_watchdog")
        if t is not None and not t.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._watchdog = loop.create_task(self._watchdog_loop())

    def status_lines(self, now: float | None = None) -> dict[str, dict]:
        """key -> {text, elapsed} for every turn running longer than brain.status_after_s: what it is doing now."""
        now = now or time.time()
        after = float(config.get("brain.status_after_s") or 10)
        out = {}
        for k, cur in list(self.turn_tasks.items()):
            t = cur.get("task")
            if t is None or t.done():
                continue
            el = now - float(cur.get("since") or now)
            if el < after:
                continue
            what = " ".join((self.activity.get(k) or "thinking").split())[:160]
            lane = " (background)" if k.endswith(BG_SESSION_SUFFIX) else " (voice)" if k.endswith(
                VOICE_SESSION_SUFFIX) else ""
            out[k] = {"text": f"Still working on: {what}{lane} ({int(el)} s)", "elapsed": int(el),
                      "activity": what, "background": not cur.get("owner")}
        return out

    def _status_emit(self, key: str, status: dict | None) -> None:
        try:
            from . import app_hub
            app_hub.emit("main", "control", {"status": {"key": key, **status} if status else {"key": key,
                                                                                               "clear": True}},
                         persist=False)
        except Exception:
            pass

    def _status_clear(self, key: str) -> None:
        shown = self.__dict__.setdefault("_status_shown", set())
        if key in shown:
            shown.discard(key)
            self._status_emit(key, None)

    async def _watchdog_loop(self) -> None:
        """Every brain.watchdog_s: a turn running longer than brain.status_after_s is shown in the app's status
        line as 'Still working on: <what it is doing>' (a control event, never a chat message); a turn longer
        than brain.slow_turn_s is logged and audited once, with what it was doing."""
        shown = self.__dict__.setdefault("_status_shown", set())
        warned: set = set()
        while True:
            try:
                await asyncio.sleep(float(config.get("brain.watchdog_s") or 5))
                lines = self.status_lines()
                for k, st in lines.items():
                    shown.add(k)
                    self._status_emit(k, st)
                    if st["elapsed"] >= float(config.get("brain.slow_turn_s") or 120) and \
                            (k, self.turn_tasks.get(k, {}).get("since")) not in warned:
                        warned.add((k, self.turn_tasks.get(k, {}).get("since")))
                        log.warning("slow turn %s: %s", k, st["text"])
                        db.audit("aetheris", "slow_turn", f"{k}: {st['text']}"[:300])
                for k in list(shown - set(lines)):
                    self._status_clear(k)
                if len(warned) > 200:
                    warned.clear()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("turn watchdog tick failed", exc_info=True)

    def schedule_precompact(self, key: str, idle_s: float = 20.0) -> None:
        """After a turn: if main's Claude Code session is near the size where Claude Code compacts it by itself
        (inside a turn: 60 s of waiting), compact it now in the background, once main has been idle a little."""
        from . import sub_brain
        if key != "main" or not sub_brain.needs_precompact(key) or key in self.__dict__.setdefault("_precompacting", set()):
            return
        self._precompacting.add(key)

        async def later():
            try:
                await asyncio.sleep(idle_s)
                lock = self.locks.setdefault(key, asyncio.Lock())
                if lock.locked() or not sub_brain.needs_precompact(key):
                    return
                async with lock:
                    self.activity[key] = "tidying up its memory (compacting)"
                    t = asyncio.get_running_loop().create_task(sub_brain.precompact(key))
                    self.__dict__.setdefault("_precompact_tasks", {})[key] = t
                    try:
                        await t
                        self.__dict__.get("_ctx_sent", {}).pop(key, None)   # memories in full next turn
                    except asyncio.CancelledError:
                        if not t.cancelled() or (asyncio.current_task() and asyncio.current_task().cancelling()):
                            raise
                        db.audit("aetheris", "precompact_yielded", f"{key}: the owner wrote; compaction later")
                    finally:
                        self._precompact_tasks.pop(key, None)
                        self.activity.pop(key, None)
            finally:
                self._precompacting.discard(key)
        asyncio.get_running_loop().create_task(later())

    def yield_precompact(self, key: str) -> bool:
        """The owner wrote: a compaction holding key's lock while idle gives way at once (it runs again after the
        next turn; Claude Code writes a compaction only when it completes, so a cut one leaves the session as it
        was). -> True when one was cancelled."""
        t = self.__dict__.get("_precompact_tasks", {}).get(key)
        if t is None or t.done():
            return False
        t.cancel()
        return True

    async def _dispatch_turn(self, key, text, where, on_progress, auto_ack, images):
        """brain.backend: subscription runs the turn on the owner's Claude subscription (sub_brain); if it can't
        (usage limit, auth, CLI) the API path takes over (brain.fallback_to_api), within the API spend cap."""
        from . import governor, sub_brain
        # a turn the owner started (not a system/worker event): what it asks for is the owner's explicit request
        governor.OWNER.set(not (text or "").lstrip().startswith("("))
        hygiene.BACKGROUND.set(hygiene.is_background(where))   # notify from it goes through hygiene.gate
        if sub_brain.enabled():
            self.failed[key] = False
            try:
                return await sub_brain.turn(self, key, text, where, on_progress, auto_ack, images=images)
            except sub_brain.Unavailable as e:
                if key in self.__dict__.get("_killing", {}):
                    raise asyncio.CancelledError()   # killed by Stop: never rerun on the API
                self.__dict__.setdefault("sub_unavailable", {})[key] = str(e)[:160]
                db.audit("aetheris", "sub_fallback", f"{key}: {e}"[:400])
                log.warning("subscription turn unavailable for %s (%s); %s", key, e,
                            "using the API" if config.get("brain.fallback_to_api", True) else "no fallback")
                if not config.get("brain.fallback_to_api", True):
                    self.failed[key] = True
                    msg = f"I can't think right now: my Claude subscription is unavailable ({str(e)[:160]})."
                    em = self.__dict__.get("app_turns", {}).get(key)
                    if em:
                        em.end("error", msg)
                    return msg
        if images:
            return await self._turn(key, text, where, on_progress, auto_ack, images)
        return await self._turn(key, text, where, on_progress, auto_ack)

    async def _checked_tool(self, u, key: str, evidence: list[str], checked: set[str]) -> str:
        """Run a tool, except that a message to a worker or the owner asserting state nothing checked this turn
        shows is sent back once (self-correction: claims relayed to workers were never fact-checked)."""
        inp = u.input or {}
        txt = None
        if u.name == "workers" and inp.get("action") == "send":
            txt = inp.get("text")
        elif u.name in ("notify",):
            txt = inp.get("text") or inp.get("message")
        if u.name == "notify" and txt:
            who = worker_echo(txt)
            if who:   # never a worker's words as a DM, not even on resend
                db.audit("aetheris", "dm_echo_blocked", f"{key}: notify repeats {who}: {txt[:200]!r}")
                return "ERROR: not sent. " + ECHO_NUDGE.format(who=who)
        if txt:
            # enforce.presend: fixed or dropped before it leaves, never sent back for a rewrite
            fixed = enforce.presend(txt, evidence, where=f"{key}:{u.name}",
                                    agents=None if u.name == "notify" else [])
            if not fixed:
                return "(not sent: nothing left after the pre-send check; say nothing more about it)"
            if fixed != txt:
                inp = dict(inp)
                inp["text" if "text" in inp or u.name == "workers" else "message"] = fixed
                u = types.SimpleNamespace(name=u.name, input=inp, id=getattr(u, "id", None))
        out = await self._run_tool(u.name, u.input, key)
        enforce.note_action(u.name, inp)
        if u.name in ("workers", "self_evolve"):   # the worker this turn dealt with: promises link to it
            m = re.search(r"\b(?:started \w+|resumed existing \w+|sent to|queued: ) ?(w[0-9a-f]{4})\b", out or "")
            wid = (m.group(1) if m else None) or (inp.get("worker_id") if inp.get("action") in ("send", "start_builder")
                                                  else None)
            if wid:
                self.__dict__.setdefault("_turn_worker", {})[key] = wid
        return out

    async def _turn(self, key: str, text: str, where: str, on_progress, auto_ack: bool = False,
                    images: list[str] | None = None) -> str:
        em = self.__dict__.get("app_turns", {}).get(key)   # the app's view of this turn (app_stream.BrainTurn) or None; it only observes
        msgs = self._load(key)
        content = [{"type": "text", "text": self.context_block(where, text)}]
        if (text or "").strip():
            content.append({"type": "text", "text": text})
        if images:
            from . import attachments
            metas = [m for m in (attachments.get(a) for a in images) if m]
            blocks = await asyncio.to_thread(attachments.model_blocks, [m["id"] for m in metas])
            if blocks:
                content.append({"type": "text", "text": attachments.note(metas, "; shown below")})
                content += blocks
        if len(content) == 1:
            content.append({"type": "text", "text": text or "(empty message)"})
        turn_msg = {"role": "user", "content": content}
        msgs.append(turn_msg)
        final = ""
        sent: set[str] = set()
        acked = False
        tools_used = 0
        self._turn_worker = getattr(self, "_turn_worker", {})
        self._turn_worker.pop(key, None)
        fact_checked = False
        evidence: list[str] = []          # this turn's tool results: what claims may rest on
        question = asks_question(text) if config.get("behaviour.answer_questions", True) else None
        owner_turn = not (text or "").lstrip().startswith("(")   # events/proactive input starts with '(system'
        background = hygiene.is_background(where) or hygiene.BACKGROUND.get()
        echo_nudges = 0
        said: list[str] = []              # every text the model wrote this turn (progress lines included)
        answer_nudges = 0
        tool_checked: set[str] = set()    # outgoing texts already sent back once
        t0 = time.time()
        deadline = float(config.get("brain.nudge_deadline_s") or 0)

        def no_resend() -> bool:          # the owner waits: no further guard round trips past the deadline
            return owner_turn and bool(deadline) and time.time() - t0 > deadline
        self.failed[key] = False
        try:
            for _ in range(int(config.get("models.max_tool_rounds") or 14)):
                kw = dict(model=config.BRAIN_MODEL, max_tokens=8000, system=SYSTEM, tools=TOOLS,
                          messages=msgs, cache_control={"type": "ephemeral"}, output_config={"effort": config.get("models.effort") or "low"},
                          # history survives prompt/tool changes: stale thinking blocks are dropped, not 400
                          thinking={"type": "adaptive",
                                    "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
                          betas=["thinking-binding-controls-2026-08-01"])
                if em:   # streamed for the app; summarized thinking is readable there
                    if config.get("app.stream_thinking", True):
                        kw["thinking"]["display"] = "summarized"
                    kw["on_event"] = em.on_stream
                self.activity[key] = "thinking"
                try:
                    resp = await llm.create(**kw)
                except Exception as e:
                    if "thinking" not in str(e).lower():
                        raise
                    log.warning("thinking-binding error, stripping thinking blocks from history: %s", str(e)[:200])
                    for m in msgs:
                        if m["role"] == "assistant" and isinstance(m["content"], list):
                            m["content"] = [b for b in m["content"] if b.get("type") not in ("thinking", "redacted_thinking")] \
                                or [{"type": "text", "text": "(ok)"}]
                    kw["messages"] = msgs
                    resp = await llm.create(**kw)
                if em:
                    em.on_response(resp, kw["model"])
                content = [b.model_dump(exclude_none=True) for b in resp.content]
                msgs.append({"role": "assistant", "content": content})
                texts = [b.text for b in resp.content if b.type == "text"]
                said += texts
                if texts:
                    final = "\n".join(t.strip() for t in texts if t.strip())
                if resp.stop_reason == "refusal":
                    final = final or "I can't help with that one."
                    break
                if resp.stop_reason == "pause_turn":
                    continue
                uses = [b for b in resp.content if b.type == "tool_use"]
                if not uses:
                    if key == "main" and not owner_turn and final:
                        who = worker_echo(final)
                        if who and echo_nudges < 1:
                            echo_nudges += 1
                            db.audit("aetheris", "dm_echo_nudge", f"{key}: reply repeats {who}")
                            msgs.append({"role": "user", "content": [{"type": "text", "text": ECHO_NUDGE.format(
                                who=who)}]})
                            continue
                        if who:   # still a verbatim echo: not sent at all
                            db.audit("aetheris", "dm_echo_blocked", f"{key}: reply repeats {who}: {final[:200]!r}")
                            final = ""
                            break
                    if question and answer_nudges < 2 and not answered(said) and not no_resend():
                        # answer-first, enforced: the owner's question gets a real answer before the turn ends
                        answer_nudges += 1
                        db.audit("aetheris", "answer_guard", f"{key}: unanswered {question!r}, sent back")
                        msgs.append({"role": "user", "content": [{"type": "text", "text": ANSWER_NUDGE.format(
                            owner=OWNER, question=question)}]})
                        continue
                    break
                tools_used += len(uses)
                if em and texts and final:
                    em.message(final)   # what the owner is told before the tools run
                shown = enforce.presend(final, evidence, where=f"{key}:progress") if texts and final else ""
                if on_progress and shown and final not in sent:
                    sent.add(final)
                    try:
                        await on_progress(shown)
                    except Exception:
                        log.exception("progress send failed")
                elif on_progress and not texts and not acked and auto_ack_line(uses, auto_ack):
                    # ack-first, enforced: the model went straight to a slow tool without saying so
                    acked = True
                    try:
                        await on_progress(auto_ack_line(uses, auto_ack))
                    except Exception:
                        log.exception("auto-ack send failed")
                self.activity[key] = "; ".join(describe_tool(u.name, u.input) for u in uses)[:200]
                results = await asyncio.gather(*(self._checked_tool(u, key, evidence, tool_checked) for u in uses))
                if em:
                    em.results(uses, results)
                evidence += [r for r in results if not r.startswith("ERROR: not sent. (system fact-check")]
                msgs.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": u.id, "content": r[:12000],
                     **({"is_error": True} if r.startswith("ERROR") else {})}
                    for u, r in zip(uses, results)]})
        except llm.BudgetExceeded as e:
            self.failed[key] = True
            why = self.__dict__.get("sub_unavailable", {}).pop(key, None)
            from . import sub_brain
            if sub_brain.enabled():   # only reached when the subscription could not take the turn: say that
                final = (f"My Claude subscription couldn't take this turn ({why or 'unavailable'}) and the API "
                         f"fallback is capped ({e}). Workers still run on your subscription.")
            else:
                final = (f"My API budget is spent ({e}). I'm in safe mode: I can still relay to workers "
                         "and they run on your subscription.")
        except Exception as e:
            log.exception("brain failure")
            self.failed[key] = True
            final = failure_text(e)
            msgs = msgs[:-1] if msgs and msgs[-1]["role"] == "user" else msgs
            # drop a dangling unanswered tool_use to keep history valid
            while msgs and msgs[-1]["role"] == "assistant" and any(
                    b.get("type") == "tool_use" for b in (msgs[-1]["content"] if isinstance(msgs[-1]["content"], list) else [])):
                msgs.pop()
            if msgs and msgs[-1]["role"] == "user":
                msgs.pop()
        # history keeps a short stub of this turn's <context> (the full block is rebuilt every turn; dozens of
        # stale copies of the memories made every later turn, load, save and compaction bigger)
        turn_msg["content"] = [{"type": "text", "text": self.context_stub(where)}] + list(turn_msg["content"][1:])
        self._save(key, msgs)
        if final and not self.failed.get(key) and final not in sent:
            final = enforce.presend(final, evidence, where=f"{key}:reply")   # fixed or dropped, never "Done."
        final = tidy_reply(final)
        if em:
            em.end("error" if self.failed.get(key) else "done", final)
        self._last_text[key] = "\n".join(sent | ({final} if final else set()))
        if final and final in sent:
            return ""
        return final   # nothing said = nothing sent (a bare "Done." stands for nothing: prompt audit)

    # ---------- tools ----------
    async def _run_tool(self, name: str, inp: dict, key: str) -> str:
        async def go() -> str:
            host.BRAIN_TOOL.set(True)   # its remote commands are the orchestrator's (a forced Stop kills them)
            try:
                return await self._tool(name, inp, key)
            except Exception as e:
                log.exception("tool %s failed", name)
                return f"ERROR: {type(e).__name__}: {e}"
        # enforce.fg_window: at most FG_MAX_S seconds in the foreground for EVERY tool (config can only lower it),
        # slow tools at most FG_MAX_CALLS times per turn; no never_background / SELF_JOBBED / action exemption
        after = enforce.fg_window(name, inp)
        # every call is its own task, tracked so the owner's Stop can abort it (kill_turn), wherever it runs
        task = asyncio.ensure_future(go())
        live = self.__dict__.setdefault("tool_tasks", {}).setdefault(key, set())
        live.add(task)
        task.add_done_callback(live.discard)
        # a call still running after `after` seconds goes on as a background job: the chat is never blocked for
        # minutes (the owner can be answered meanwhile; the result is reported when it finishes)
        try:
            done, _ = await asyncio.wait({task}, timeout=after) if after > 0 else (set(), None)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if done:
            return task.result()
        out = jobs.adopt(name, f"{name} {json.dumps(inp or {})[:200]}", task, key, after=after)
        return out

    async def _send_and_verify(self, w, text: str, key: str) -> None:
        from .workers import Archived
        try:
            await w.send(text)   # shown in the project's app thread as Aetheris's message
            ok, detail = await manager.verify_started(w, proactive.VERIFY_S)
        except Archived as e:
            ok, detail = False, str(e)
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {e}"
        db.audit("aetheris", "send_verified" if ok else "send_failed", f"{w.id} ({w.project}): {detail}"[:400])
        if not ok and self.bot is not None and hasattr(self.bot, "report_to_main"):
            await self.bot.report_to_main(f"(system) the message to {w.id} ({w.project}) did not start it: {detail}. "
                                          "Check and resend.", "normal")

    async def _sweep(self, table: str, key: str) -> str:
        """workers action=sweep: a decisions table applied in parallel; every row verified by reading the state back
        (archive: the project is archived; send: the agent got the message and runs; kind: stored). -> one line
        per project."""
        from . import verdict as _verdict
        try:
            rows = json.loads(table) if isinstance(table, str) else table
            assert isinstance(rows, list)
        except Exception:
            return 'ERROR: text must be a JSON list like [{"project": "x", "action": "archive", "text": "..."}]'
        base = {"cwd": None, "worker_id": None, "thread_id": None, "host": None}

        async def one(r: dict) -> str:
            name = str(r.get("project") or "")
            pk = _verdict.resolve(name)
            act = str(r.get("action") or "leave").lower()
            if pk is None:
                return f"{name}: ERROR no such project (or ambiguous)"
            try:
                if act == "archive":
                    out = await self._tool("workers", {**base, "action": "approve_done", "project": pk,
                                                       "text": r.get("text") or ""}, key)
                    ok = ((db.kv_get("project_state", {}) or {}).get(pk) or {}).get("state") == "done"
                elif act == "send":
                    wid = send_target(pk)
                    before = db.one("SELECT COUNT(*) n FROM audit WHERE action IN ('worker_send', 'send_queued') "
                                    "AND detail LIKE ?", f"{wid}%")["n"]
                    out = await self._tool("workers", {**base, "action": "send", "project": pk,
                                                       "text": r.get("text") or ""}, key)
                    after = db.one("SELECT COUNT(*) n FROM audit WHERE action IN ('worker_send', 'send_queued') "
                                   "AND detail LIKE ?", f"{wid}%")["n"]
                    ok = out.startswith("sent to") and after > before
                elif act == "kind":
                    out = f"{_verdict.set_kind(pk, str(r.get('text') or '').strip().lower())} kind set"
                    ok = _verdict.kind_of(pk) == str(r.get("text") or "").strip().lower()
                else:
                    return f"{pk}: left as it is"
            except Exception as e:
                return f"{pk}: ERROR {type(e).__name__}: {e}"[:300]
            return f"{pk}: {'OK' if ok else 'NOT VERIFIED'} {act}: {' '.join(str(out).split())[:220]}"
        res = await asyncio.gather(*(one(r) for r in rows if isinstance(r, dict)))
        n_ok = sum(1 for x in res if ": OK " in x)
        return f"sweep: {n_ok}/{len(res)} verified\n" + "\n".join(res)

    def _tool_turn_key(self, key: str) -> str:
        """The running turn a tool call belongs to: the background lane's or voice's side turn when only that one
        runs for key (their tool calls carry main's key)."""
        return TURN_KEY.get() or key

    async def _tool(self, name: str, inp: dict, key: str) -> str:
        db.audit("brain", f"tool:{name}", json.dumps(inp)[:1000])
        if name in GROUPED:
            name, inp = GROUPED[name](inp)
        if name == "remember":
            exp = av.parse_time(inp.get("expires"))
            ttl = float(config.get("memory.note_default_ttl_hours") or 0)
            if inp["kind"] == "note" and exp is None and ttl > 0:  # notes are short-lived by definition
                exp = time.time() + ttl * 3600
            mid = av.remember(inp["kind"], inp["text"], exp, source=key)
            return f"stored #{mid}" + (f" (expires {av.fmt_ts(exp)})" if exp else "")
        if name == "set_directive":
            mid = av.add_directive(inp["mode"], inp["description"], av.parse_time(inp.get("start")),
                                   av.parse_time(inp.get("end")), inp.get("rrule") or None,
                                   inp.get("duration_minutes"), inp.get("break_through") or "none", source=key)
            return f"directive #{mid} set. Current availability now: {av.current().line()}"
        if name in ("voice_status", "voice_set", "voice_speak"):
            from . import voice
            if name == "voice_status":
                return voice.status()
            if name == "voice_set":
                out = voice.set_setting(inp["key"], inp["value"])
                db.audit("brain", "voice_set", f"{inp['key']}={inp['value']}")
                return out
            if not inp["text"].strip():
                return "ERROR: speak needs text"
            if key != "main":  # only the main conversation speaks to the owner
                await self.bot.report_to_main(f"the {key} conversation wants {OWNER} told (by voice): {inp['text']}")
                return "handed to the main conversation"
            return await self.bot.voice_note(inp["text"])
        if name == "list_memories":
            rows = av.active_memories(inp.get("kind") or None)
            return "\n".join(av.describe(r) for r in rows) or "(none)"
        if name == "forget":
            return "forgotten" if av.forget(int(inp["id"])) else "no such active memory"
        if name == "list_projects":
            return await list_projects()
        if name == "list_workers":
            # live state from the worker host (orphaned sessions, suspended processes), never the DB status alone
            try:
                pc = await proactive.probe_worker_host()
            except Exception:
                pc = {}
            sessions = pc.get("sessions") if pc.get("ok") else None
            out = "\n".join(manager.view(sessions, limit=40)) or "(no open workers)"
            from . import verdict as _verdict
            runs = db.kv_get("project_run", {}) or {}
            if runs:
                out += "\n\nrun state per project (what the app shows; the loop's view, not the raw process):\n" + \
                    "\n".join(f"{k} [{_verdict.kind_of(k)}]: {v.get('state')} - {(v.get('reason') or '')[:90]}"
                              for k, v in sorted(runs.items()) if v.get("state") != "archived")
            out += ("\n(live state checked on the worker host just now: running = turn in flight, idle = process up "
                    "between turns, suspended = no process, resumes on the next message, orphaned = still running "
                    "but cut off by a restart, its output is lost; the proactive loop resumes it)" if sessions is not None
                    else "\n(WARNING: the worker host could not be checked, live state unverified)")
            qs = db.q("SELECT id, worker_id, question FROM questions WHERE status='pending' AND COALESCE(by_guest,0)=0 "
                      "ORDER BY created")   # guest approvals: only the owner, in the app
            if qs:
                out += "\n\nopen questions (answer with action=answer):\n" + "\n".join(
                    f"{q['id']} ({q['worker_id']}): {' '.join((q['question'] or '').split())[:300]}" for q in qs)
            return out
        if name == "answer_question":
            from . import api
            if (db.one("SELECT by_guest FROM questions WHERE id=?", inp["qid"]) or {"by_guest": 0})["by_guest"]:
                return (f"ERROR: {inp['qid']} is a guest's approval request: only {OWNER} answers it, from its "
                        "card in the app. Tell them it is waiting; never answer it for them.")
            if not api.answer_question(inp["qid"], inp["text"], by=config.NAME.lower()):
                return f"ERROR: no pending question {inp['qid']}"
            return f"answered {inp['qid']}"
        if name in ("focus", "resume_policy"):
            from . import resume_policy as rp
            return rp.command(name, inp.get("text") or "status")
        if name == "budget":
            from . import governor
            return await governor.command(inp.get("text") or "status", inp.get("project"))
        if name == "stop_worker":
            w = manager.get(inp["worker_id"])
            if not w:
                return "ERROR: no such worker"
            from . import control
            return await control.stop_agent(w, "aetheris")
        if name == "stop_all":
            from . import control
            # always through control.stop_all: it scans the hosts for the real agent processes (records go stale
            # after a restart; counting records said "No agent was running." while 30 processes ran)
            # the brain never bulk-stops unasked: without confirm it only previews (from the scan too)
            r = await control.stop_all(manager, bool(inp.get("confirm")), "aetheris",
                                       preview_only=not inp.get("confirm"))
            if not r["ok"] and not r["would_stop"]:
                return r["text"]
            return r["text"] if r["ok"] else ("NOT STOPPED (warn the owner first, then call stop_all text=confirm): "
                                              + r["text"])
        if name == "hold":
            from . import control
            return await control.command(inp.get("text") or "status", manager, "aetheris")
        if name == "send_to_worker":
            proj = (inp.get("project") or "").strip()
            if proj:
                from . import verdict as _verdict
                proj = _verdict.resolve(proj) or proj      # "Blue Moon" -> blue-moon (live 12-28: a send failed)
            wid = (inp.get("worker_id") or "").strip() or (send_target(proj) if proj else "")
            w = manager.get(wid) if wid else None
            if not w:
                return "ERROR: no such worker" + (f" for project {proj}" if proj else "")
            from . import threads as _thr
            if proj and _thr.canonical(w.project) != _thr.canonical(proj):
                # live 12-27: orders for two projects went to other projects' agents
                right = send_target(proj)
                db.audit("aetheris", "send_misrouted_refused", f"{w.id} is {w.project}, not {proj}: {inp['text'][:200]}")
                return (f"ERROR: not sent: {w.id} is the agent of {w.project}, not {proj}. "
                        + (f"{proj}'s agent is {right}: send it there (or pass only project={proj})." if right else
                           f"{proj} has no agent yet: start one (start_builder)."))
            from .workers import Archived
            from . import governor
            ok, why = governor.may_run(w, manager)
            if not ok:
                governor.enqueue({"kind": "message", "project": w.project, "worker_id": w.id, "text": inp["text"],
                                  "why": why})
                return (f"queued for {w.id} (not sent now): {why}. It is sent when an agent slot frees up or at the "
                        f"next day; if {OWNER} asked for it, use workers action=budget text=override with the project "
                        "and send again.")
            from .workers import is_archived
            if is_archived(w.project):
                ok_r, why_r = proactive.restore_for_owner(w.project, "work sent to its agent")
                if not ok_r:
                    return (f"ERROR: not sent: {w.project} is archived and {why_r}. Only {OWNER} restores an "
                            "archived project (their own message asking for it).")
            # the send (which may wait for a start wave) and its verification run in the background: the call
            # returns at once (live 12-28: 60-75 s per send, so a sweep never finished); a failure is reported back
            asyncio.get_running_loop().create_task(self._send_and_verify(w, inp["text"], key))
            db.audit("aetheris", "send_queued", f"{w.id} ({w.project}): {inp['text'][:200]}")
            return (f"sent to {w.id} ({w.project}): queued now; it starts within the start wave and is verified in "
                    "the background (a failure comes back to you)")
        if name == "start_planner":
            on = {"host_name": inp["host"]} if inp.get("host") else {}
            return await self.bot.open_worker("planner", inp["project"], inp["cwd"], inp["brief"], None, **on)
        if name == "start_builder":
            on = {"host_name": inp["host"]} if inp.get("host") else {}
            return await self.bot.open_worker("builder", inp["project"], inp["cwd"], inp["task"], inp.get("thread_id"),
                                              **on)
        if name == "guest_ping":
            from . import groups
            ev, why = groups.aetheris_ping(inp["agent"], inp["text"], inp["to"])
            return (f"posted in {inp['agent']}'s thread as {config.NAME} (event {ev.get('id')}, to "
                    f"{', '.join(ev['data'].get('to_names') or [inp['to']])})" if ev else f"ERROR: not posted: {why}")
        if name == "worker_hosts":
            from . import placement
            return "\n".join(placement.describe(manager)) + f"\n(placement mode: {placement.mode()})"
        if name == "move_agent":
            from . import placement
            w = manager.get_or_load(inp["worker_id"])
            if not w:
                return "ERROR: no such worker"
            if not inp.get("host"):
                return "ERROR: host is required (workers action=hosts lists them)"
            # a long copy goes on as a background job by itself (tools.background_after_s) and reports when done
            r = await placement.move_agent(w, inp["host"], sync_tree=bool(inp.get("sync_tree")), by="aetheris")
            return r.text if r.ok else f"ERROR: {r.text}"
        if name in ("run_shell", "ssh"):
            from . import safe_kill
            why = safe_kill.check(inp.get("command") or "")
            if why:
                db.audit("aetheris", "kill_refused", f"{name}: {why}: {(inp.get('command') or '')[:200]}")
                return safe_kill.refusal(why)
        if name == "run_shell":
            t = max(5, min(int(inp.get("timeout_seconds") or 60), 900))
            return await jobs.run("run_shell", inp["command"], run_shell(inp["command"], t), key, t,
                                  _bg(inp, key))
        if name == "job_status":
            return jobs.status_text(inp.get("job_id") or None, inp.get("action") or "status")
        if name == "pass_search":
            from . import pass_vault
            return await pass_vault.search(inp["query"], inp["reason"])
        if name == "pass_run":
            from . import pass_vault
            refs = {x["env"]: x["ref"] for x in inp["secrets"]}
            t = max(5, min(int(inp.get("timeout_seconds") or 120), 900))
            return await jobs.run("pass_run", inp["command"],
                                  pass_vault.run_with_secrets(inp["command"], refs, inp["reason"], t), key, t,
                                  _bg(inp, key))
        if name == "proxmox":
            return await proxmox_call(inp["method"], inp["path"], inp.get("params_json") or "{}")
        if name == "ssh":
            t = max(5, min(int(inp.get("timeout_seconds") or 120), 1800))
            return await jobs.run("ssh", f"{inp['host']}: {inp['command']}",
                                  ssh_access.run(inp["host"], inp["command"], t), key, t, _bg(inp, key))
        if name == "share":
            return await share_mod.call(inp["action"], inp)
        if name == "restart_self":
            if not hasattr(self.bot, "request_restart"):
                return "ERROR: this service can't restart itself here"
            r = self.bot.request_restart(f"self: {inp['reason']}"[:300])
            return ("restart already scheduled" if r.get("already") else "restart scheduled") + (
                ": it happens as soon as no turn is running (this one included). Tell the owner it is restarting to "
                "apply the fix; after the restart, check the fix with a tool before calling it working.")
        if name == "home_assistant":
            return await home.call(inp["action"], inp)
        if name == "device_list":
            return devices.describe()
        if name.startswith("device_"):
            args = {k: v for k, v in inp.items() if k != "device"}
            reason = args.pop("reason", "")
            return await devices.request(inp["device"], name.removeprefix("device_"), args, reason=reason,
                                         actor="aetheris")
        if name == "sunshine":
            a = inp["action"]
            if a == "api":
                return await sunshine.call(inp.get("method") or "GET", inp.get("path") or "/", inp.get("body") or "")
            if a == "status":
                return await sunshine.status()
            if a == "restart":
                return await sunshine.restart()
            if a == "wake_display":
                return await sunshine.wake_display()
            return "ERROR: bad action"
        if name == "self_evolve":
            task = prompts.self_evolve_brief() + "\n\nCapability to add:\n" + inp["task"]
            return await self.bot.open_worker("builder", config.NAME.lower(), config.get("self_evolve.repo"), task, None)
        if name == "community":
            h, a = self.bot.community, inp["action"]
            if a in ("pause", "resume"):
                db.kv_set("community_paused", a == "pause")
            elif a == "drain":
                await h.drain()
            return h.status()
        if name == "recall_search":
            from . import recall
            return await asyncio.to_thread(recall.search, inp.get("query") or "", inp.get("k") or 8, inp.get("source"),
                                           inp.get("since"), inp.get("until"), inp.get("agent"), inp.get("thread"))
        if name == "archive_search":
            from . import threads
            if inp.get("file"):
                return threads.read(inp["file"], inp.get("offset") or 0)
            q = inp.get("query") or ""
            out = threads.search(q)
            if q.strip():   # exact-word grep of the files, plus the ranked long-term index (all other sources)
                from . import recall
                try:
                    rec = await asyncio.to_thread(recall.search, q, 5)
                except Exception as e:
                    rec = f"(recall index unavailable: {e})"
                out += "\n\n--- long-term index (archive action=ask for more) ---\n" + rec
            return out
        if name == "archive_thread":
            t = await self.bot.get_thread(int(inp["thread_id"]))
            if not t:
                return "ERROR: no such thread"
            return "archived to " + await self.bot.archive_project_thread(t, "on request")
        if name == "promise_add":
            pid = proactive.promise_add(inp["text"], av.parse_time(inp.get("due")), source=key)
            return f"promise P{pid} recorded; the proactive loop checks it until you resolve it"
        if name == "promise_list":
            return "\n".join(proactive.promise_line(r) for r in proactive.open_promises()) or "(no open promises)"
        if name == "verify_threads":
            return (await self.bot.verify_threads())["text"]
        if name == "rename_project":
            if not inp.get("project") or not inp.get("title"):
                return "ERROR: project and text (the new name) are required"
            return await self.bot.rename_project(inp["project"], inp["title"])
        if name == "promise_resolve":
            if inp.get("id") is None:
                return "ERROR: id required"
            pr = db.one("SELECT text FROM promises WHERE id=?", int(inp["id"]))
            if pr and inp["status"] == "done" and re.search(r"\bthreads?\b", pr["text"] or "", re.I) and \
                    hasattr(self.bot, "verify_threads"):
                # standing rule: a thread-state promise is resolved only on the LIVE Discord state
                v = await self.bot.verify_threads()
                stale = [x for x in v["paused_labels"] if "STALE" in x]
                if v["duplicates"] or stale:
                    return ("ERROR: not resolved: the live Discord state contradicts it.\n" + v["text"])
                inp["note"] = (inp.get("note") or "") + " | verified live: " + "; ".join(
                    f"{r['name']}" for r in v["threads"] if not r["archived"])[:300]
            if inp["status"] == "done" and len((inp.get("note") or "").strip()) < 12:
                return ("ERROR: resolving as done needs evidence in text: what you checked and saw (worker result, "
                        "commit, Discord message id...). If you have not verified it, do not resolve it")
            ptext = (db.one("SELECT text FROM promises WHERE id=?", int(inp["id"])) or {"text": ""})["text"]
            if not proactive.promise_resolve(int(inp["id"]), inp.get("note") or "", inp["status"]):
                return "ERROR: no such open promise"
            rel = proactive.related_memories(ptext)
            if not rel:
                return "resolved"
            db.audit("aetheris", "promise_related_memories", f"P{inp['id']} {inp['status']}: "
                     + ", ".join(f"#{m['id']}" for m in rel))
            return ("resolved. These active memories carry the same commitment and may now be stale (e.g. a "
                    "time that no longer applies): update them now (memory action=remember a corrected one, then "
                    "forget the old id) or forget them, so they don't keep resurfacing:\n"
                    + "\n".join(f"#{m['id']} [{m['kind']}] {m['text'][:200]}" for m in rel))
        if name == "proactive_audit":
            a = await proactive.audit(manager, bookkeeping=False)  # restarts yes; the loop's review state untouched
            return a.report()
        if name == "mark_project":
            from . import threads as _th
            if inp["state"] == "paused":
                until = av.parse_time(inp["until"]) if inp.get("until") else None
                if inp.get("until") and not until:
                    return f"ERROR: can't read the end time {inp['until']!r}; use an ISO date/time"
                return await self.bot.pause_project(inp["project"], until=until)
            if inp["state"] in ("pin", "pinned", "unpin", "unpinned"):
                from . import limbo
                k = _th.canonical(inp["project"])
                if inp["state"].startswith("pin"):
                    new = limbo.pin(k, "pinned by the brain (the owner wants it kept open)", by="brain")
                    return f"{k} pinned: the audit never archives it" + ("" if new else " (it already was)")
                return f"{k} unpinned" if limbo.unpin(k) else f"{k} wasn't pinned at runtime (config pins stay)"
            was = ((db.kv_get("project_state", {}) or {}).get(_th.canonical(inp["project"])) or {}).get("state")
            if inp["state"] == "active" and was == "paused":
                return await self.bot.resume_project(inp["project"])
            from .approvals import NotApproved, RestoreRefused
            from . import verdict as _verdict
            inp = {**inp, "project": _verdict.resolve(inp["project"]) or inp["project"]}
            try:
                pkey = proactive.mark_project(inp["project"], inp["state"], by="brain")
            except NotApproved as e:
                return f"ERROR: not archived: {e}"
            except RestoreRefused as e:
                return f"ERROR: not restored: {e}"
            out = f"{pkey} marked {inp['state']}"
            if inp["state"] == "done":
                from . import threads
                tid = threads.thread_for(pkey)
                t = await self.bot.get_thread(tid) if tid else None
                if t:
                    out += "; thread archived to " + await self.bot.archive_project_thread(t, "project done", delete=False)
            return out
        if name == "review_verdict":
            from . import approvals, runstate as _rs, verdict as _verdict, threads as _thr
            pk = _verdict.resolve(inp["project"]) or inp["project"]
            row = None
            for r in db.q("SELECT * FROM workers WHERE status NOT IN ('gone') ORDER BY created DESC"):
                if _thr.canonical(r["project"] or "") == pk:
                    row = r
                    break
            sig = _rs.proactive_sig(row) if row is not None else ""
            try:
                v = approvals.record_verdict(pk, inp.get("verdict") or "", inp.get("evidence") or "", sig)
            except approvals.VerdictRefused as e:
                return f"ERROR: {e}"
            if v["verdict"] == "done":
                _rs.publish(pk, "approval", "review verdict done")
                approvals.request(pk, v["evidence"], sig or str(time.time()), self.bot)
                return f"{pk}: awaiting approval (your verdict is recorded; {OWNER} is asked once)"
            if row is not None:
                w = manager.get_or_load(row["id"]) if hasattr(manager, "get_or_load") else manager.get(row["id"])
                if w is not None:
                    asyncio.get_running_loop().create_task(self._send_and_verify(
                        w, f"({config.NAME}) Review of your DONE: not done yet. {v['evidence']}\nClose that, then "
                        "reply with one line starting DONE: and the evidence.", key))
            _rs.publish(pk, "starting", "review verdict not done: the gap went to its agent")
            return f"{pk}: not done; the gap went to its agent (working)"
        if name == "app_view":
            from . import app_api, appview
            tl = app_api.thread_list()
            red, lines = appview.view(tl)
            unapproved = sorted(t["project"] for t in tl if t.get("kind") == "project" and
                                t.get("archive") == "unapproved")
            out = f"RED alerts: {red} (the owner sees the same tags in the app)\n" + "\n".join(
                x for x in lines if "no approval on record" not in x)
            if unapproved:
                out += (f"\n\nArchived WITHOUT {OWNER}'s approval ({len(unapproved)}; restore with workers "
                        f"action=mark text=active, or ask {OWNER} to approve): " + ", ".join(unapproved))
            return out
        if name == "project_kind":
            from . import verdict as _verdict
            pk = _verdict.resolve(inp["project"]) or inp["project"]
            try:
                return f"{_verdict.set_kind(pk, inp['kind'])} is a {inp['kind']} project"
            except ValueError as e:
                return f"ERROR: {e}"
        if name == "sweep":
            return await self._sweep(inp.get("table") or "", key)
        if name == "approve_done":
            from . import approvals, verdict as _verdict
            inp = {**inp, "project": _verdict.resolve(inp["project"]) or inp["project"]}
            if ((db.kv_get("project_state", {}) or {}).get(_verdict.threads.canonical(inp["project"])) or {}).get(
                    "state") == "done":
                return f"{inp['project']} is already archived (nothing to do)"   # idempotent: a retried call is safe
            how = f"{config.OWNER}'s approval"
            try:
                try:
                    aid = approvals.approve_from_owner_turn(inp["project"], inp.get("status") or "")
                except approvals.NotApproved as first:
                    if approvals.delegation() is None:
                        raise first
                    # the owner's live delegation ("permission to archive any you find done"): only a project
                    # whose done checklist passes, recorded with the grant as the approval
                    aid = await approvals.approve_delegated(inp["project"], inp.get("status") or "")
                    how = f"{config.OWNER}'s delegation (checklist passed)"
                pkey = proactive.mark_project(inp["project"], "done", f"approved: {how}", by="owner")
            except approvals.NotApproved as e:
                return f"ERROR: not archived: {e}"
            return f"{pkey} archived with {how}, approval #{aid} (recorded)"
        if name == "watch_thread":
            from . import threads
            tid = inp.get("thread_id") or threads.thread_for(inp["project"])
            if not tid:
                return f"ERROR: no thread for project {inp['project']!r}"
            threads.open_thread(tid, inp["on"])
            return f"thread {tid} " + ("opened: worker output is shown there" if inp["on"] else
                                       "closed: worker output stays in the transcript")
        if name == "discord_cleanup":
            return await self.bot.discord_cleanup(bool(inp.get("confirm")))
        if name == "selfcheck":
            import datetime as _dt
            since = None
            if inp.get("since"):
                since = _dt.datetime.fromisoformat(inp["since"][:10]).timestamp()
            res = await asyncio.to_thread(selfcheck.run, since, True)
            return selfcheck.report(res)
        if name == "agent_only":
            return enforce.set_agent_only(inp.get("agents") or "")
        if name == "web":
            return await web_research(inp.get("action") or "search", inp.get("query") or "")
        if name == "notify":
            img = (inp.get("image_path") or "").strip()
            if key != "main":  # only the main conversation writes to the owner: hand it over as input
                await self.bot.report_to_main(f"the {key} conversation wants {OWNER} told: {inp['text']}"
                                              + (f" (with the image {img}: notify image_path)" if img else ""),
                                              inp["urgency"])
                return "handed to the main conversation (it tells the owner in its own words)"
            if not enforce.may_deliver():   # background turn: the one bundled channel, never a direct DM
                text = inp["text"]
                if hygiene.BACKGROUND.get() and not img:
                    # chat hygiene first: only a decision/question or a finished result, standalone, goes in
                    text = hygiene.gate(text, inp["urgency"], "notify (background turn)")
                    if not text:
                        return ("not sent: this carries no decision, question or finished result (or one summary "
                                "already went out this window; it is held and bundled). Do not retry; reply NOTHING "
                                "unless something needs the owner.")
                enforce.bundle(text, inp["urgency"], bot=self.bot, source=f"{key}:notify")
                return "queued for the owner's next bundled update (background turns never message directly)"
            atts = None
            if img:
                try:
                    atts = [await fetch_image(img)]
                except Exception as e:
                    return f"ERROR: not sent: image {img!r}: {e}"
            if atts:
                sent = await self.bot.deliver(inp["text"], inp["urgency"], attachments=atts)
            else:
                sent = await self.bot.deliver(inp["text"], inp["urgency"])
            if sent and all(getattr(m, "app_event", None) is not None or type(m).__name__ == "AppSent" for m in sent):
                return "delivered to the Aetheris app (Discord is reply-only)"
            ids = [str(m.id) for m in sent or [] if getattr(m, "id", None)]
            if ids:
                return f"delivered: Discord message id(s) {', '.join(ids)}"
            route = av.route(inp["urgency"])
            return ("held in the outbox (owner unavailable), NOT sent yet" if route == "queue" else
                    "posted to the project thread" if route == "post" else
                    "ERROR: NOT delivered (no Discord message id); do not tell anyone it was sent")
        return f"ERROR: unknown tool {name}"

    # ---------- worker questions ----------
    async def try_autoanswer(self, worker_line: str, question: str, options: list[str]) -> str | None:
        """Triage a worker's question before it reaches the owner (behaviour.question_triage). The assistant answers
        it itself when it is within its own knowledge and authority (memories, config defaults, the owner's
        earlier answers to similar questions, sensible engineering defaults); only owner-only decisions go to the
        owner. Code-enforced: OWNER_ONLY_RX questions always go to the owner. Audited either way. -> answer|None."""
        triage = config.get("behaviour.question_triage", True)
        if not triage and not config.get("behaviour.autoanswer_from_memory"):
            return None
        if OWNER_ONLY_RX.search(question or "") or any(OWNER_ONLY_RX.search(o or "") for o in options or []):
            db.audit("aetheris", "question_triage", f"owner-only: {question[:200]}")
            return None
        mems = "\n".join(av.describe(m) for m in av.active_memories() if m["kind"] != "directive")
        past = "\n".join(f"- Q: {' '.join((r['question'] or '').split())[:200]} -> A: {(r['answer'] or '')[:120]}"
                         for r in db.q("SELECT question, answer FROM questions WHERE status='answered' AND answer "
                                       "IS NOT NULL ORDER BY answered DESC LIMIT 25"))
        if not triage:
            if not mems:
                return None
            rule = ("If these memories clearly and specifically settle the question, reply exactly 'ANSWER: <answer>'. "
                    "If not clearly settled, reply exactly 'ASK'. Do not guess.")
        else:
            rule = (f"You are {config.NAME}, the orchestrator, triaging this before it reaches {OWNER}. Answer it "
                    f"yourself when it is within your knowledge and authority: settled by the memories or {OWNER}'s "
                    "earlier answers below, or a technical/engineering choice with a sensible default (tooling, "
                    "file layout, retries, test strategy, which approach to try first, whether to proceed with the "
                    f"agreed task). Escalate (ASK) only decisions only {OWNER} can make: money, accounts and "
                    "credentials, taste/creative direction, irreversible or outward-facing actions with real "
                    "consequences, or genuinely ambiguous requirements. Reply exactly 'ANSWER: <answer, with a "
                    "one-line reason>' or 'ASK: <why only the owner can decide>'.")
        prompt = (f"A Claude Code worker ({worker_line}) asks {OWNER}:\n{question}\nOptions: {options or 'free text'}\n\n"
                  f"{config.possessive(OWNER)} stored facts, preferences and grants:\n{mems or '(none)'}\n\n"
                  + (f"{config.possessive(OWNER)} earlier answers to worker questions:\n{past or '(none)'}\n\n"
                     if triage else "") + rule)
        try:
            out = (await llm.quick(prompt, model=config.BRAIN_MODEL, max_tokens=600)).strip()
        except Exception:
            return None
        ans = out[7:].strip() if out.startswith("ANSWER:") else None
        db.audit("aetheris", "question_triage", ("answered: " + (ans or "")[:150] if ans else
                                                 "to owner: " + out[:150]) + f" | {question[:150]}")
        return ans or None


# decisions that always go to the owner, whatever the triage model thinks (money, accounts, taste, going public)
OWNER_ONLY_RX = re.compile(
    r"\b(?:pay|paid|purchase|buy|price|pricing|cost|budget|invoice|subscription|billing|credit card|\$\d|"
    r"create (?:an? )?(?:new )?account|sign ?up|your password|2fa code|verification code|which (?:colou?r|style|"
    r"design|name|logo|font|look)|do you (?:prefer|like)|publish|go public|announce|release (?:it )?(?:publicly|to "
    r"(?:the )?(?:public|store|users))|delete (?:the )?(?:production|prod|live)|drop (?:the )?(?:production|prod) "
    r"database|send (?:an? )?email to)\b", re.I)


def _list_projects_cmd() -> str:
    roots = " ".join((r.rstrip("/") + "/*") for r in (config.get("workers.project_roots") or ["~"]))
    return (f"for d in {roots}; do [ -d \"$d/.git\" ] || continue\n"
            "echo \"$d — $(git -C \"$d\" log -1 --format='%cr: %s' 2>/dev/null | cut -c1-100)\"; done")


async def list_projects() -> str:
    _, out = await host.sh(_list_projects_cmd(), 30)
    lines = [config.tilde(l) for l in out.splitlines() if l.strip()]
    w = manager.view(proactive.recent_sessions())
    return "\n".join(lines) + ("\n\nworkers:\n" + "\n".join(w) if w else "")


SELF_VM_RX = re.compile(r"^/nodes/([^/]+)/qemu/(\d+)(?:/status/(?:reboot|shutdown|stop|reset|suspend|hibernate)|/?$)")


async def proxmox_call(method: str, path: str, params_json: str) -> str:
    import aiohttp
    url, tid, sec = (os.environ.get(k, "") for k in ("PROXMOX_URL", "PROXMOX_TOKEN_ID", "PROXMOX_TOKEN_SECRET"))
    if not (url and tid and sec):
        return "ERROR: Proxmox token not configured"
    try:
        params = json.loads(params_json) if params_json.strip() else {}
        assert isinstance(params, dict)
    except Exception:
        return "ERROR: params_json must be a JSON object"
    db.audit("brain", "proxmox", f"{method} {path} {json.dumps(params)[:300]}")
    path = "/" + path.lstrip("/")
    if path.startswith("/api2/json"):
        path = path[len("/api2/json"):]
    hdr = {"Authorization": f"PVEAPIToken={tid}={sec}"}
    m = SELF_VM_RX.match(path) if method in ("POST", "PUT", "DELETE") else None
    if m:   # never take down the VM this brain runs on (it rebooted itself mid-outage, 2026-12-25)
        node, vmid = m.group(1), m.group(2)
        mine = str(config.get("proxmox.self_vmid") or "") == vmid
        if not mine:
            try:
                async with aiohttp.ClientSession(headers=hdr) as s:
                    async with s.get(url.rstrip("/") + f"/api2/json/nodes/{node}/qemu/{vmid}/config",
                                     ssl=None if config.get("proxmox.verify_tls") else False,
                                     timeout=aiohttp.ClientTimeout(total=15)) as r:
                        name = ((await r.json()).get("data") or {}).get("name") or ""
                mine = bool(name) and name.split(".")[0].lower() == socket.gethostname().split(".")[0].lower()
            except Exception:
                mine = False
        if mine:
            db.audit("brain", "proxmox_self_refused", f"{method} {path}")
            return (f"ERROR: refused: VM {vmid} is the one I run on. Rebooting, stopping or deleting it takes me "
                    f"offline (it cut {OWNER} off once): ask {OWNER} to do it, or restart only my service "
                    "(workers action=restart_self).")
    kw = {"params": {k: str(v) for k, v in params.items()}} if method in ("GET", "DELETE") else {"data": params}
    try:
        async with aiohttp.ClientSession(headers=hdr) as s:
            async with s.request(method, url.rstrip("/") + "/api2/json" + path,
                                 ssl=None if config.get("proxmox.verify_tls") else False,
                                 timeout=aiohttp.ClientTimeout(total=60), **kw) as r:
                text = await r.text()
                status = r.status
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"
    if status in (401, 403):
        text = f"(permission denied; the token's scope doesn't cover this) {text}"
    if len(text) > 8000:
        text = text[:8000] + "…[truncated]"
    return f"HTTP {status}\n{text}"


IMAGE_STANDIN = {"type": "text", "text": "(an image was shown here; it is not kept in history)"}


def strip_context(m: dict) -> dict:
    """A stored user message without its per-turn <context> block (prompt audit: every past turn carried a full
    snapshot of memories, workers and promises, so each new turn re-read dozens of stale copies)."""
    c = m.get("content")
    if m.get("role") != "user" or not isinstance(c, list):
        return m
    rest = [b for b in c if not (isinstance(b, dict) and b.get("type") == "text"
                                 and (b.get("text") or "").lstrip().startswith("<context>"))]
    if len(rest) == len(c):
        return m
    return {**m, "content": rest or [{"type": "text", "text": "(context snapshot omitted)"}]}


def strip_images(m: dict) -> dict:
    """A history message without its top-level image blocks (an owner's attached images), each a text stand-in."""
    c = m.get("content")
    if m.get("role") != "user" or not isinstance(c, list) or not any(
            isinstance(b, dict) and b.get("type") == "image" for b in c):
        return m
    return {**m, "content": [IMAGE_STANDIN if isinstance(b, dict) and b.get("type") == "image" else b for b in c]}


async def fetch_image(path: str) -> dict:
    """An image file on the worker host (local when there is none), stored as an attachment. -> Attachment.
    Raises ValueError with a model-readable reason."""
    import shlex
    from . import attachments
    p = path.strip()
    arg = '"$HOME"/' + shlex.quote(p[2:]) if p.startswith("~/") else shlex.quote(p)
    cap = attachments.MAX_BYTES
    # the size first, so a huge file is refused without copying it; then the bytes as base64 (ssh-safe)
    cmd = (f"f={arg}; [ -f \"$f\" ] || {{ echo 'no such file' >&2; exit 2; }}; "
           f"s=$(stat -c %s \"$f\"); [ \"$s\" -le {cap} ] || {{ echo \"$s bytes; at most {cap}\" >&2; exit 3; }}; "
           "base64 -w0 \"$f\"")
    proc = await asyncio.create_subprocess_exec(*host.argv(cmd), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
                                                cwd=str(config.HOME))
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 60)
    except asyncio.TimeoutError:
        proc.kill()
        raise ValueError("timed out reading it")
    if proc.returncode != 0:
        raise ValueError((err.decode(errors="replace").strip().splitlines() or [f"exit {proc.returncode}"])[-1][:200])
    import base64
    try:
        data = base64.b64decode(out.strip(), validate=True)
    except Exception:
        raise ValueError("unreadable output from the worker host")
    try:
        return await asyncio.to_thread(attachments.save, data, os.path.basename(p))
    except attachments.AttachmentError as e:
        raise ValueError(str(e))


async def web_research(action: str, query: str) -> str:
    """The web tool's body (always a background job, enforce.ALWAYS_BACKGROUND): on the subscription a one-shot
    Claude Code call with WebSearch/WebFetch, else an API call with the server-side web search."""
    if not query.strip():
        return "ERROR: web needs a query"
    ask = (f"{'Search the web for' if action == 'search' else 'Fetch and read'}: {query}\n"
           "Answer in under 200 words with the source URLs. Only facts the pages state.")
    from . import sub_brain
    if sub_brain.enabled():
        return await sub_brain.quick(ask, model=config.SMALL_MODEL, timeout=180, web=True)
    resp = await llm.create(model=config.SMALL_MODEL, max_tokens=1500, messages=[{"role": "user", "content": ask}],
                            tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": 3}])
    return "\n".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip() or "(no result)"


def _bg(inp: dict, key: str):
    """background for a self-jobbed tool: in the orchestrator's own conversations 'false' (wait) is never honoured
    (the model filled it in on ~95% of calls, blocking the chat for minutes): it means auto, detaching after
    tools.background_after_s. Workers' conversations keep it."""
    b = (inp or {}).get("background")
    if b is False and not str(key).startswith("worker"):
        return None
    return b


async def run_shell(cmd: str, timeout: int) -> str:
    db.audit("brain", "shell", cmd)
    rc, text = await host.sh(cmd, timeout)
    if rc == 124 and text.startswith("(timed out"):
        return text
    if len(text) > 6000:
        text = text[:2500] + "\n…[truncated]…\n" + text[-3300:]
    return f"exit {rc}\n{text}"


brain = Brain()
