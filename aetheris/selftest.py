"""Capability self-test: exercises every brain tool and action through the brain's own dispatch (Brain._run_tool),
plus the worker MCP tools and the HTTP API, with safe, non-destructive, self-cleaning probes. Prints a table of
tool | action | status | latency | note.

    python -m aetheris.selftest [--live] [--json] [--only TOOL,...] [--slow TOOL=SECONDS ...]

Without --live only local probes run (DB, files, fakes); anything that reaches a machine, the Proxmox/Sunshine
APIs, Proton Pass or the running service's HTTP API is reported as 'skip'. With --live those run too, read-only:
ssh `true`, Proxmox GET, Sunshine GET, a Pass search for a term that does not exist, the API's read routes.

Safety rules (enforced here, not by convention):
- Nothing is ever sent to the owner. Every probe that would deliver (notify, speak, delivery/re-delivery, typing)
  runs against a fake owner/channel inside a SANDBOX: a throwaway in-memory SQLite swapped in for the real one,
  so even outbox/directive/kv writes never touch the live database.
- No worker is started, sent to, stopped, resumed or retired: start_* go to a recording dry-run open_worker,
  send/stop/answer are probed with ids that do not exist, the proactive audit runs with act=False.
- The live DB is written only by: the throwaway memory and promise probes (rows hard-deleted afterwards) and the
  audit rows every brain tool call writes (that is the tool's own behaviour).
- Sunshine restart/wake_display, community drain, self_evolve launch, archiving a real thread and any real device
  request (it would ask the owner for consent on the desktop) are never run.

Statuses: ok | slow (over its threshold) | error | partial (worked but incomplete) | inconsistent (two views of
the same state disagree) | warn (expected-flaky, e.g. a quiet host is off) | skip.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import secrets
import sqlite3
import sys
import time
import types
from dataclasses import asdict, dataclass

from . import config, db

# Per-tool slow thresholds in seconds (config selftest.slow: {tool: seconds} and --slow override them).
SLOW_DEFAULT = 2.0
SLOW = {"ssh": 8.0, "run_shell": 5.0, "pass": 10.0, "archive": 6.0, "proxmox": 5.0, "sunshine": 8.0,
        "workers": 15.0, "proactive": 30.0, "api": 30.0, "mcp": 30.0, "job_status": 8.0, "self_evolve": 8.0,
        "typing": 3.0, "delivery": 15.0}
HARD_TIMEOUT = 120.0  # a probe still running after this is an error (the tool hangs)
KEY = "selftest"      # conversation key the probes run under (not the main conversation)
TAG = "[selftest throwaway, ignore]"


@dataclass
class Result:
    tool: str
    action: str
    status: str
    ms: int
    note: str = ""


class Skip(Exception):
    """Raised by a probe that cannot run in this mode."""


class Fail(Exception):
    """Raised by a probe check: (status, note)."""

    def __init__(self, status: str, note: str):
        super().__init__(note)
        self.status, self.note = status, note


def _short(s, n: int = 110) -> str:
    return " ".join(str(s or "").split())[:n]


# ---------------------------------------------------------------- sandbox DB
@contextlib.contextmanager
def sandbox():
    """Swap the process's SQLite connection for a throwaway in-memory one with the full schema."""
    real = db._conn
    c = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.executescript(db.SCHEMA)
    db._conn = c
    try:
        yield c
    finally:
        db._conn = real
        c.close()


# ---------------------------------------------------------------- fakes
class FakeMsg:
    _n = 0

    def __init__(self, text):
        FakeMsg._n += 1
        self.id, self.content = 900_000_000 + FakeMsg._n, text


class FakeOwner:
    """The owner as seen by the bot: records sends; fail_first makes the first N sends raise (retry path)."""

    def __init__(self, fail_first: int = 0):
        self.sent: list[str] = []
        self.fail_first = fail_first
        self.dm_channel = None

    async def send(self, text=None, **kw):
        if self.fail_first > 0:
            self.fail_first -= 1
            raise ConnectionError("simulated Discord hiccup")
        self.sent.append(text or "")
        return FakeMsg(text)


class FakeChannel:
    """A channel whose typing() trigger is counted."""

    def __init__(self, cid: int = 1):
        self.id = cid
        self.triggers = 0
        self.sent: list[str] = []

    async def typing(self):
        self.triggers += 1

    async def send(self, text=None, **kw):
        self.sent.append(text or "")
        return FakeMsg(text)


def make_bot(owner: FakeOwner | None = None):
    """A real AetherisBot (its deliver/dm_send/dedupe/typing code) with no Discord connection: the owner is a
    FakeOwner, the audit channel a recorder, worker starts a dry run, report_to_main a recorder."""
    from . import bot as bot_mod
    from .community import CommunityWatcher
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.ch, b._typers, b._seen_msgs, b._events = {}, {}, {}, []
    b._recent_dms = []
    b.vc = None
    owner = owner or FakeOwner()
    b.fake_owner = owner
    b.audit_posts, b.reports, b.opened = [], [], []

    async def _owner():
        return owner

    async def _audit_post(text):
        b.audit_posts.append(text)

    async def _report_to_main(event, urgency="normal", **kw):
        b.reports.append((event, urgency))
        return "dm"

    async def _open_worker(kind, project, cwd, brief, thread_id):
        b.opened.append((kind, project, cwd, brief, thread_id))
        return f"(dry run) would start {kind} for {project} in {cwd}"

    async def _get_thread(tid):
        return None

    async def _voice_note(text):
        return "(dry run) voice note not sent"

    b.owner, b.audit_post, b.report_to_main = _owner, _audit_post, _report_to_main
    b.open_worker, b.get_thread, b.voice_note = _open_worker, _get_thread, _voice_note
    b.get_channel = lambda cid: None
    b.get_guild = lambda gid: None
    b.community = CommunityWatcher(b)
    return b


# ---------------------------------------------------------------- the runner
class SelfTest:
    def __init__(self, live: bool = False, slow: dict | None = None, only: set | None = None,
                 api_url: str | None = None):
        self.live = live
        self.slow = {**SLOW, **(config.get("selftest.slow") or {}), **(slow or {})}
        self.only = only
        self.api_url = api_url
        self.results: list[Result] = []
        from .brain import Brain
        self.brain = Brain()
        self.bot = make_bot()
        self.brain.bot = self.bot

    def threshold(self, tool: str) -> float:
        return float(self.slow.get(tool, SLOW_DEFAULT))

    async def probe(self, tool: str, action: str, fn, check=None, expect_error: bool = False,
                    needs_live: bool = False):
        """Run fn() (async, returns text), time it and classify it. check(out) may raise Fail or return a note."""
        if self.only and tool not in self.only:
            return None
        if needs_live and not self.live:
            self.results.append(Result(tool, action, "skip", 0, "needs --live"))
            return None
        t0 = time.monotonic()
        out, status, note = None, "ok", ""
        try:
            out = await asyncio.wait_for(fn(), HARD_TIMEOUT)
            text = out if isinstance(out, str) else json.dumps(out, default=str)
            if text.startswith("ERROR") and not expect_error:
                status, note = "error", text
            elif expect_error and not text.startswith("ERROR"):
                status, note = "inconsistent", "expected an ERROR, got: " + text
            else:
                note = (check(out) if check else None) or text
        except Skip as e:
            status, note = "skip", str(e)
        except Fail as e:
            status, note = e.status, e.note
        except asyncio.TimeoutError:
            status, note = "error", f"hung: no result after {HARD_TIMEOUT:.0f}s"
        except Exception as e:
            status, note = "error", f"{type(e).__name__}: {e}"
        ms = int((time.monotonic() - t0) * 1000)
        if status == "ok" and ms > self.threshold(tool) * 1000:
            status, note = "slow", f"> {self.threshold(tool):g}s; " + str(note)
        self.results.append(Result(tool, action, status, ms, _short(note)))
        return out

    def tool(self, name: str, **inp):
        """The brain's own path: Brain._run_tool (GROUPED translation, audit row, exceptions -> 'ERROR: ...')."""
        async def go():
            from . import enforce
            with enforce.turn(KEY, False):   # each probe is its own turn (enforce: per-turn foreground budget)
                return await self.brain._run_tool(name, inp, KEY)
        return go

    # ------------------------------------------------------------ groups
    async def run(self) -> list[Result]:
        for group in (self.memory, self.workers, self.shell_jobs, self.pass_, self.ssh, self.archive,
                      self.transcripts, self.notify_delivery, self.typing, self.proxmox, self.sunshine,
                      self.community, self.device, self.self_evolve, self.voice, self.proactive, self.promises, self.api_mcp,
                      self.service, self.unknown):
            try:
                await group()
            except Exception as e:  # a broken group must not hide the others
                self.results.append(Result(group.__name__.rstrip("_"), "(group)", "error", 0,
                                           _short(f"{type(e).__name__}: {e}")))
        return self.results

    async def service(self):
        """The brain's systemd unit (a --user unit on the brain host: plain `systemctl is-active` looks at the
        system scope and says 'inactive' even while it runs)."""
        unit = config.get("deploy.unit") or "aetheris"

        async def active():
            p = await asyncio.create_subprocess_exec("systemctl", "--user", "is-active", unit,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out = (await p.communicate())[0].decode().strip()
            if out != "active":
                raise Fail("error", f"systemctl --user is-active {unit}: {out}")
            return f"systemctl --user is-active {unit}: active"
        await self.probe("service", f"{unit} (--user)", active, needs_live=True)

    async def memory(self):
        m = lambda **k: self.tool("memory", **{"kind": None, "text": None, "expires": None, "id": None,  # noqa: E731
                                                "mode": None, "start": None, "end": None, "rrule": None,
                                                "duration_minutes": None, "break_through": None, **k})
        token = secrets.token_hex(4)
        text = f"{TAG} memory probe {token}"
        mid = None
        try:
            def stored(out):
                nonlocal mid
                g = re.search(r"stored #(\d+)", out)
                if not g:
                    raise Fail("error", "no id in: " + out)
                mid = int(g.group(1))
            await self.probe("memory", "remember", m(action="remember", kind="note", text=text,
                                                     expires=None), stored)

            def listed(out):
                if token not in out:
                    raise Fail("inconsistent", "just-stored memory missing from list")
                return f"{len(out.splitlines())} active memories; probe present"
            await self.probe("memory", "list", m(action="list"), listed)
            if mid:
                await self.probe("memory", "forget", m(action="forget", id=mid),
                                 lambda o: None if o == "forgotten" else (_ for _ in ()).throw(Fail("error", o)))

                def gone(out):
                    if token in out:
                        raise Fail("inconsistent", "forgotten memory still listed")
                await self.probe("memory", "list(after forget)", m(action="list", kind="note"), gone)
            await self.probe("memory", "validation", m(action="remember", kind="bogus", text="x"), expect_error=True)
        finally:
            db.ex("DELETE FROM memories WHERE text LIKE ?", f"{TAG}%{token}%")
        # directive changes the owner's availability: sandbox only
        with sandbox():
            def directive(out):
                if "directive #" not in out or "queue" not in out.lower():
                    raise Fail("inconsistent", "directive set but availability does not show it: " + out)
            await self.probe("memory", "directive(sandbox)", m(action="directive", mode="queue", text=TAG), directive)
            await self.probe("memory", "speak(dry run)", m(action="speak", text="hello"),
                             lambda o: None if "handed to the main" in o and self.bot.reports else
                             (_ for _ in ()).throw(Fail("error", "speak from a non-main key was not handed over")))
        # promise / promises / resolve via the memory tool (throwaway on the real DB, deleted after)
        ptext = f"{TAG} promise probe {token}"
        pid = None
        try:
            def recorded(out):
                nonlocal pid
                g = re.search(r"P(\d+)", out)
                if not g:
                    raise Fail("error", out)
                pid = int(g.group(1))
            await self.probe("memory", "promise", m(action="promise", text=ptext, expires="2099-01-01T00:00"),
                             recorded)
            await self.probe("memory", "promises", m(action="promises"),
                             lambda o: None if token in o else (_ for _ in ()).throw(
                                 Fail("inconsistent", "new promise missing from the open list")))
            if pid:
                await self.probe("memory", "resolve(no evidence)", m(action="resolve", id=pid, text="ok"),
                                 expect_error=True)
                await self.probe("memory", "resolve", m(action="resolve", id=pid, kind="dropped",
                                                         text="selftest cleanup"),
                                 lambda o: None if o == "resolved" else (_ for _ in ()).throw(Fail("error", o)))
        finally:
            db.ex("DELETE FROM promises WHERE text LIKE ?", f"{TAG}%{token}%")

    async def workers(self):
        w = lambda **k: self.tool("workers", **{"project": None, "cwd": None, "text": None,  # noqa: E731
                                                 "worker_id": None, "thread_id": None, "host": None, **k})
        await self.probe("workers", "list", w(action="list"),
                         lambda o: (_ for _ in ()).throw(Fail("partial", o)) if "could not be checked" in o else
                         f"{sum(1 for l in o.splitlines() if l[:1] == 'w')} open worker(s); live state verified",
                         needs_live=True)
        await self.probe("workers", "projects", w(action="projects"),
                         lambda o: f"{sum(1 for l in o.splitlines() if ' — ' in l)} repos", needs_live=True)
        bogus = "wselftest0"
        await self.probe("workers", "send(no such)", w(action="send", worker_id=bogus, text="x"), expect_error=True)
        await self.probe("workers", "stop(no such)", w(action="stop", worker_id=bogus), expect_error=True)
        await self.probe("workers", "move(no such)", w(action="move", worker_id=bogus, host="main"), expect_error=True)
        await self.probe("workers", "hosts", w(action="hosts"),
                         lambda o: f"{sum(1 for l in o.splitlines() if l.startswith('host '))} worker host(s)")
        await self.probe("workers", "answer(no such)", w(action="answer", worker_id="qselftest", text="x"),
                         expect_error=True)
        await self.probe("workers", "watch(no thread)", w(action="watch", project=f"selftest-{bogus}"),
                         expect_error=True)
        await self.probe("workers", "unwatch(no thread)", w(action="unwatch", project=f"selftest-{bogus}"),
                         expect_error=True)
        with sandbox():
            await self.probe("workers", "mark(sandbox)", w(action="mark", project="selftest-proj", text="waiting"),
                             lambda o: None if "marked waiting" in o else (_ for _ in ()).throw(Fail("error", o)))
            n = len(self.bot.opened)
            for a in ("start_planner", "start_builder"):
                await self.probe("workers", f"{a}(dry run)", w(action=a, project="selftest-proj", cwd="/tmp/x",
                                                               text="brief"),
                                 lambda o: None if len(self.bot.opened) > n else
                                 (_ for _ in ()).throw(Fail("error", "open_worker not reached")))
                n = len(self.bot.opened)
        # audit is the proactive group (act=False); action=audit itself resumes workers, so it is not run here
        self.results.append(Result("workers", "audit", "skip", 0, "acts (resumes workers); covered by proactive "
                                                                   "audit act=False"))

    async def shell_jobs(self):
        def echoed(out):
            if not out.startswith("exit 0") or "selftest-ok" not in out:
                raise Fail("error", out)
        await self.probe("run_shell", "echo", self.tool("run_shell", command="echo selftest-ok", timeout_seconds=20,
                                                        background=None), echoed, needs_live=True)
        await self.probe("job_status", "list", self.tool("job_status", job_id=None, action="status"))
        await self.probe("job_status", "status(no such)", self.tool("job_status", job_id="jselftest", action="status"),
                         expect_error=True)
        await self.probe("job_status", "cancel(no such)", self.tool("job_status", job_id="jselftest", action="cancel"),
                         expect_error=True)
        # a background job end to end (sandbox: the job row never reaches the live brain's context)
        if self.only and "job_status" not in self.only:
            return
        with sandbox():
            from . import jobs
            jid = None

            async def bg():
                nonlocal jid
                out = await self.brain._run_tool("run_shell", {"command": "echo selftest-bg", "timeout_seconds": 20,
                                                               "background": True}, KEY)
                g = re.search(r"BACKGROUND JOB (j\w+)", out)
                if not g:
                    raise Fail("error", "no job id: " + out)
                jid = g.group(1)
                for _ in range(200):
                    r = jobs.get(jid)
                    if r and r["status"] != "running":
                        break
                    await asyncio.sleep(0.05)
                return await self.brain._run_tool("job_status", {"job_id": jid, "action": "status"}, KEY)

            def finished(out):
                if "[done]" not in out or "selftest-bg" not in out:
                    raise Fail("error", out)
            await self.probe("job_status", "background run+status(sandbox)", bg, finished, needs_live=True)
            jobs._tasks.clear()

    async def pass_(self):
        from . import pass_vault
        on = pass_vault.enabled()
        if not on:
            self.results.append(Result("pass", "*", "skip", 0, "pass not enabled"))
            return
        p = lambda **k: self.tool("pass", **{"query": None, "command": None, "reason": "aetheris selftest",  # noqa
                                             "secrets": [], "timeout_seconds": 30, "background": False, **k})
        term = "zz-selftest-" + secrets.token_hex(3)
        await self.probe("pass", "search(nonexistent)", p(action="search", query=term),
                         lambda o: None if term not in o or "no " in o.lower() else
                         (_ for _ in ()).throw(Fail("inconsistent", "a random term matched: " + o)), needs_live=True)
        await self.probe("pass", "run(true, no secrets)", p(action="run", command="true"),
                         lambda o: None if "exit 0" in o else (_ for _ in ()).throw(Fail("error", o)),
                         needs_live=True)

    async def ssh(self):
        from . import proactive, ssh_access
        hosts = sorted(ssh_access.hosts())
        if not hosts:
            self.results.append(Result("ssh", "*", "skip", 0, "no ssh hosts configured"))
            return
        await self.probe("ssh", "unknown host", self.tool("ssh", host="nonexistent-selftest", command="true",
                                                          timeout_seconds=10, background=False), expect_error=True)
        if not self.live:
            self.results.append(Result("ssh", f"{len(hosts)} hosts", "skip", 0, "needs --live"))
            return

        async def one(h):
            r = Result("ssh", h, "ok", 0)
            t0 = time.monotonic()
            out = await self.brain._run_tool("ssh", {"host": h, "command": "true", "timeout_seconds": 20,
                                                     "background": False}, KEY)
            r.ms = int((time.monotonic() - t0) * 1000)
            r.note = _short(out)
            if not out.startswith("exit 0"):
                r.status = "warn" if h in proactive.QUIET_HOSTS else "error"
                r.note = ("quiet host (may be off): " if h in proactive.QUIET_HOSTS else "") + r.note
            elif r.ms > self.threshold("ssh") * 1000:
                r.status = "slow"
            return r
        if self.only and "ssh" not in self.only:
            return
        self.results += await asyncio.gather(*(one(h) for h in hosts))

    async def archive(self):
        a = lambda **k: self.tool("archive", **k)  # noqa: E731
        await self.probe("archive", "search(index)", a(action="search", query=""))
        term = "zzselftest" + secrets.token_hex(3)
        await self.probe("archive", "search(nonexistent)", a(action="search", query=term),
                         lambda o: None if o.startswith("no matches") else
                         (_ for _ in ()).throw(Fail("inconsistent", "random term matched: " + o)))
        await self.probe("archive", "read(no such)", a(action="read", file=term + ".md"), expect_error=True)
        await self.probe("archive", "read(traversal)", a(action="read", file="../../../../etc/passwd"),
                         lambda o: (_ for _ in ()).throw(Fail("error", "path traversal read a system file"))
                         if "root:" in o else None, expect_error=True)
        from . import recall
        hits = []

        async def ask():
            return await self.brain._run_tool("archive", {"action": "ask", "query": "deploy the orchestrator",
                                                          "limit": 3}, KEY)

        def asked(out):
            if out.startswith("no memory hits"):
                raise Fail("partial", "index empty or no hits: " + out)
            return out.splitlines()[0]
        await self.probe("archive", "ask", ask, asked)
        try:
            hits = await asyncio.to_thread(recall.search_hits, "deploy the orchestrator", 3)
        except Exception:
            hits = []
        if hits:
            h = hits[0]

            def readable(out):
                if out.startswith("ERROR"):
                    raise Fail("inconsistent", f"recall hit doc {h['doc_id']} cannot be read: {out}")
            await self.probe("archive", "read(recall doc)", a(action="read", file=h["doc_id"], offset=h["start"]),
                             readable)
        else:
            self.results.append(Result("archive", "read(recall doc)", "skip", 0, "no recall hits to read"))
        await self.probe("archive", "ask(bad filter)", lambda: self.brain._run_tool(
            "archive", {"action": "ask", "query": "x", "since": "not-a-date"}, KEY),
            lambda o: None, expect_error=True)
        await self.probe("archive", "thread(no such)", a(action="thread", thread_id=1), expect_error=True)

    async def transcripts(self):
        from . import transcripts, threads

        async def idx():
            return transcripts.index(5)
        await self.probe("transcripts", "index", idx)
        fs = transcripts.files()
        if fs:
            async def rd():
                return threads.read(fs[0].name, 0, 2000)
            await self.probe("transcripts", "read newest", rd,
                             lambda o: None if not o.startswith("ERROR") else (_ for _ in ()).throw(Fail("error", o)))

        async def refs():
            """Every transcript a stored history points at must exist (else compaction lost its verbatim trail)."""
            missing, n = [], 0
            for r in db.q("SELECT key, messages FROM history"):
                for ref in set(re.findall(r"(\S+_compaction_\S*?\.md)", r["messages"])):
                    n += 1
                    if not transcripts.find(ref.strip("\"'\\")):
                        missing.append(ref)
            if missing:
                raise Fail("inconsistent", f"{len(missing)}/{n} referenced transcripts missing: {missing[:3]}")
            return f"{n} transcript reference(s) in history, all present"
        await self.probe("transcripts", "history refs exist", refs)

        async def writable():
            d = next((x for x in transcripts.dirs() if x.exists()), None)
            if not d:
                raise Fail("partial", "no transcripts directory exists yet")
            p = d / f".selftest-{secrets.token_hex(3)}"
            p.write_text("x")
            p.unlink()
            return f"{d} writable"
        await self.probe("transcripts", "dir writable", writable)

    async def notify_delivery(self):
        """notify + DM delivery / dedupe / retry / queue re-delivery, all against a fake owner in a sandbox."""
        from . import availability as av
        from . import bot as bot_mod
        with sandbox():
            await self.probe("notify", "non-main -> main conversation", self.tool("notify", text="probe",
                                                                                  urgency="low"),
                             lambda o: None if "handed to the main" in o else (_ for _ in ()).throw(Fail("error", o)))
            owner = FakeOwner()
            b = make_bot(owner)
            br = type(self.brain)()
            br.bot = b
            route_was = av.route
            retries_was = bot_mod.DM_RETRIES
            try:
                av.route = lambda urgency, a=None: "dm"
                bot_mod.DM_RETRIES = (0, 0, 0)

                def delivered(out):
                    if "delivered: Discord message id" not in out or not owner.sent:
                        raise Fail("error", out)
                    if not db.one("SELECT 1 FROM audit WHERE action='deliver:dm' AND detail LIKE 'ids=%'"):
                        raise Fail("inconsistent", "delivered but no deliver:dm audit row with ids")
                await self.probe("notify", "main -> DM (fake owner)",
                                 lambda: br._run_tool("notify", {"text": f"{TAG} hello", "urgency": "normal"}, "main"),
                                 delivered)

                async def dedupe():
                    n = len(owner.sent)
                    out = await br._run_tool("notify", {"text": f"{TAG} hello", "urgency": "normal"}, "main")
                    if len(owner.sent) != n:
                        raise Fail("error", "duplicate text was sent twice")
                    return out
                await self.probe("delivery", "dedupe repeat", dedupe,
                                 lambda o: None if bot_mod.DM_DEDUPE_SECONDS <= 0 or o.startswith("ERROR") or
                                 "NOT delivered" in o else None, expect_error=bot_mod.DM_DEDUPE_SECONDS > 0)

                async def retry():
                    owner.fail_first = 2
                    sent = await b.dm_send(["retry probe"], source="main:selftest", what="probe")
                    if not sent:
                        raise Fail("error", "not delivered after transient failures")
                    return f"delivered after 2 simulated failures ({len(sent)} msg)"
                await self.probe("delivery", "retry transient failure", retry)

                async def refused():
                    n = len(owner.sent)
                    sent = await b.dm_send(["not main"], source="auto:selftest", what="probe")
                    if sent or len(owner.sent) != n:
                        raise Fail("error", "a non-main source wrote to the owner DM")
                    return "non-main source refused"
                await self.probe("delivery", "guard non-main", refused)

                async def undeliverable():
                    owner.fail_first = 99
                    out = await br._run_tool("notify", {"text": f"{TAG} undeliverable {secrets.token_hex(2)}",
                                                        "urgency": "normal"}, "main")
                    owner.fail_first = 0
                    if not out.startswith("ERROR"):
                        raise Fail("error", "undeliverable DM reported as sent: " + out)
                    return out
                await self.probe("delivery", "failure reported", undeliverable, expect_error=True)

                async def redeliver():
                    # a failed send must not poison the dedupe window: the same text again goes out
                    txt = f"{TAG} redeliver {secrets.token_hex(2)}"
                    owner.fail_first = 99
                    await b.deliver(txt, "normal")
                    owner.fail_first = 0
                    sent = await b.deliver(txt, "normal")
                    if not sent:
                        raise Fail("error", "re-delivery after a failed send was suppressed as a duplicate")
                    return "re-delivered after a failed send"
                await self.probe("delivery", "re-deliver after failure", redeliver)

                async def queue():
                    av.route = lambda urgency, a=None: "queue"
                    out = await br._run_tool("notify", {"text": f"{TAG} queued", "urgency": "normal"}, "main")
                    rows = db.q("SELECT * FROM outbox WHERE delivered=0")
                    if not rows or "held in the outbox" not in out:
                        raise Fail("error", f"queue route: {out}; outbox rows {len(rows)}")
                    return out
                await self.probe("delivery", "queue -> outbox", queue)
            finally:
                av.route = route_was
                bot_mod.DM_RETRIES = retries_was
        if self.live:
            async def stuck():
                """Outbox rows still undelivered while the owner is reachable = re-delivery is stuck."""
                rows = db.q("SELECT id, created FROM outbox WHERE delivered=0")
                if rows and av.route("normal") != "queue":
                    old = [r for r in rows if time.time() - (r["created"] or 0) > 600]
                    if old:
                        raise Fail("inconsistent", f"{len(old)} outbox row(s) held >10 min while the owner is "
                                                   "reachable")
                return f"{len(rows)} held, route now {av.route('normal')}"
            await self.probe("delivery", "live outbox not stuck", stuck)

    async def typing(self):
        from . import bot as bot_mod
        ch = FakeChannel()

        async def keep():
            k = bot_mod.TypingKeeper(ch, every=0.05, cap=5)
            k.hold()
            await asyncio.sleep(0.18)
            k.poke()
            await asyncio.sleep(0.05)
            k.hold()
            k.release()
            if not k.active:
                raise Fail("error", "released one of two holders and the indicator stopped")
            k.release()
            await asyncio.sleep(0.02)
            if k.active:
                raise Fail("error", "indicator still running after the last holder released")
            if ch.triggers < 3:
                raise Fail("error", f"only {ch.triggers} triggers in ~0.25s at every=0.05")
            return f"{ch.triggers} triggers, stopped on last release"
        await self.probe("typing", "keepalive hold/poke/release", keep)

        async def failing():
            class Bad(FakeChannel):
                async def typing(self):
                    self.triggers += 1
                    raise RuntimeError("429")
            c = Bad()
            k = bot_mod.TypingKeeper(c, every=0.05, cap=5)
            k.hold()
            await asyncio.sleep(0.2)
            alive = k.active
            k.release()
            if not alive or c.triggers < 2:
                raise Fail("error", "a failing trigger ended the keepalive")
            return f"survived {c.triggers} failed triggers"
        await self.probe("typing", "survives failing trigger", failing)

        async def bot_level():
            b = make_bot()
            dm = FakeChannel(77)
            b.typing_hold(dm)
            b.typing_hold(dm)
            b.typing_release(dm)
            still = 77 in b._typers
            b.typing_release(dm)
            await asyncio.sleep(0.01)
            if not still or 77 in b._typers:
                raise Fail("error", f"bot typing registry wrong (after 1 release present={still}, after 2 "
                                    f"present={77 in b._typers})")
            return "bot typing_hold/release ref-counted"
        await self.probe("typing", "bot hold/release", bot_level)

    async def proxmox(self):
        if not config.enabled("proxmox"):
            self.results.append(Result("proxmox", "*", "skip", 0, "proxmox not enabled"))
            return
        await self.probe("proxmox", "GET /version", self.tool("proxmox", method="GET", path="/version",
                                                              params_json="{}"),
                         lambda o: None if o.startswith("HTTP 200") else (_ for _ in ()).throw(Fail("error", o)),
                         needs_live=True)
        await self.probe("proxmox", "bad params", self.tool("proxmox", method="GET", path="/version",
                                                            params_json="[1]"), expect_error=True)

    async def sunshine(self):
        if not config.enabled("sunshine"):
            self.results.append(Result("sunshine", "*", "skip", 0, "sunshine not enabled"))
            return
        s = lambda a, p="/api/apps": self.tool("sunshine", action=a, method="GET", path=p, body="")  # noqa
        ok = lambda o: None if o.lstrip().startswith(("{", "[")) else (_ for _ in ()).throw(  # noqa: E731
            Fail("error", o))
        await self.probe("sunshine", "status", s("status"), ok, needs_live=True)
        await self.probe("sunshine", "api GET /api/config", s("api", "/api/config"), ok, needs_live=True)
        for a in ("restart", "wake_display"):
            self.results.append(Result("sunshine", a, "skip", 0, "disruptive (restarts the stream)"))

    async def community(self):
        if not config.enabled("community_watch"):
            self.results.append(Result("community", "*", "skip", 0, "community_watch not enabled"))
            return
        await self.probe("community", "status", self.tool("community", action="status"),
                         lambda o: o.splitlines()[0])
        with sandbox():
            from . import community as cm
            await self.probe("community", "pause(sandbox)", self.tool("community", action="pause"),
                             lambda o: None if "PAUSED" in o else (_ for _ in ()).throw(Fail("inconsistent", o)))
            await self.probe("community", "resume(sandbox)", self.tool("community", action="resume"),
                             lambda o: None if "watching" in o else (_ for _ in ()).throw(Fail("inconsistent", o)))
            assert not db.q("SELECT 1 FROM community_reports WHERE status='queued'")
            await self.probe("community", "drain(sandbox, empty)", self.tool("community", action="drain"))
            del cm

    async def device(self):
        if not config.get("devices.enabled", True):
            self.results.append(Result("device", "*", "skip", 0, "devices not enabled"))
            return
        d = lambda a, dev="": self.tool("device", action=a, device=dev, command="true" if a == "exec" else "",  # noqa
                                        cwd="", target="")
        await self.probe("device", "list", d("list"), lambda o: o.splitlines()[0][:80])
        # never a real request: it would put a consent card on the owner's desktop
        await self.probe("device", "exec(unknown device)", d("exec", "selftest-no-such-device"), expect_error=True)

    async def self_evolve(self):
        if not config.enabled("self_evolve"):
            self.results.append(Result("self_evolve", "*", "skip", 0, "self_evolve not enabled"))
            return
        from . import host
        repo = config.get("self_evolve.repo") or ""

        async def path():
            if not repo:
                raise Fail("error", "self_evolve.repo is not set")
            rc, out = await host.sh(f"test -d {repo}/.git && git -C {repo} rev-parse --abbrev-ref HEAD", 20)
            if rc != 0:
                raise Fail("error", f"self_evolve.repo is not a git checkout on the worker host: {_short(out)}")
            return f"repo present on the worker host, branch {out.strip()}"
        await self.probe("self_evolve", "repo path", path, needs_live=True)
        n = len(self.bot.opened)
        await self.probe("self_evolve", "launch(dry run)", self.tool("self_evolve", task="selftest"),
                         lambda o: None if len(self.bot.opened) > n and self.bot.opened[-1][0] == "builder" else
                         (_ for _ in ()).throw(Fail("error", "open_worker not reached")))

    async def voice(self):
        m = lambda **k: self.tool("memory", **{"action": "voice", "kind": None, "expires": None, "id": None,  # noqa
                                               "mode": None, "start": None, "end": None, "rrule": None,
                                               "duration_minutes": None, "break_through": None, **k})
        await self.probe("voice", "status", m(text=None), lambda o: None if o.startswith("voice ") else
                         (_ for _ in ()).throw(Fail("error", o)))
        with sandbox():
            await self.probe("voice", "set(sandbox)", m(text="stt_cleanup=true"),
                             lambda o: None if "cleanup on" in o else (_ for _ in ()).throw(Fail("inconsistent", o)))
            await self.probe("voice", "reset(sandbox)", m(text="stt_cleanup="))
            await self.probe("voice", "set bad key", m(text="nonsense=1"), expect_error=True)
            await self.probe("voice", "set no '='", m(text="nonsense"), expect_error=True)

    async def proactive(self):
        from . import proactive
        from .workers import Worker, manager

        def load_readonly():
            """Workers from the DB WITHOUT Manager.load() (which rewrites statuses for the live service)."""
            for r in db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone')"):
                manager.workers.setdefault(r["id"], Worker(r))

        async def audit():
            load_readonly()
            a = await proactive.audit(manager, act=False)
            rep = a.report()
            return f"{len(rep.splitlines())} report lines" if rep else "(empty report)"
        await self.probe("proactive", "audit(act=False)", audit, needs_live=True)

    async def promises(self):
        from . import proactive
        token = secrets.token_hex(4)
        reply = f"I'll let you know when the {TAG} capture probe {token} is done."
        ids: list[int] = []
        try:
            async def capture():
                ids.extend(proactive.capture_promises(reply, KEY))
                if not config.get("promises.capture"):
                    raise Skip("promises.capture is off")
                if not ids:
                    raise Fail("error", "a clear 'I'll let you know when ... done' was not captured")
                return f"captured P{ids[0]}"
            await self.probe("promises", "capture", capture)

            async def resolve():
                if not ids:
                    raise Skip("nothing captured")
                if not proactive.promise_resolve(ids[0], "selftest cleanup", "dropped"):
                    raise Fail("error", "resolve returned False")
                if any(r["id"] == ids[0] for r in proactive.open_promises()):
                    raise Fail("inconsistent", "resolved promise still open")
                return "resolved and gone from the open list"
            await self.probe("promises", "resolve", resolve)
        finally:
            for i in ids:
                db.ex("DELETE FROM promises WHERE id=?", i)
            db.ex("DELETE FROM promises WHERE text LIKE ?", f"%{token}%")

    async def api_mcp(self):
        """The running service's HTTP API and the worker MCP tools on top of it (read-only routes only:
        never /ask (questions reach the owner) or /notify)."""
        if not self.live:
            self.results.append(Result("api", "*", "skip", 0, "needs --live"))
            self.results.append(Result("mcp", "*", "skip", 0, "needs --live"))
            return
        import urllib.request
        host = config.API_HOST if config.API_HOST not in ("0.0.0.0", "::", "") else "127.0.0.1"
        url = (self.api_url or f"http://{host}:{config.API_PORT}").rstrip("/")
        hdrs = {"Content-Type": "application/json", **({"X-Aetheris-Token": config.API_TOKEN}
                                                       if config.API_TOKEN else {})}

        def http(path, payload=None, timeout=90):
            data = json.dumps(payload).encode() if payload is not None else None
            req = urllib.request.Request(url + path, data=data, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())

        def call(path, payload=None, check=None):
            return lambda: asyncio.to_thread(http, path, payload)

        await self.probe("api", "GET /health", call("/health"),
                         lambda o: None if o.get("ok") else (_ for _ in ()).throw(Fail("error", str(o))))
        await self.probe("api", "GET /busy", call("/busy"), lambda o: f"idle={o.get('idle')}")
        await self.probe("api", "GET /answer/<none>", call("/answer/qselftest0"),
                         lambda o: None if o.get("status") == "cancelled" else
                         (_ for _ in ()).throw(Fail("inconsistent", str(o))))
        from . import worker_mcp as wm
        wm.API, wm.HDRS = url, {"Content-Type": "application/json", **({"X-Aetheris-Token": config.API_TOKEN}
                                                                       if config.API_TOKEN else {})}
        wm.WORKER_ID = "selftest"
        mc = lambda f, *a, **k: (lambda: asyncio.to_thread(f, *a, **k))  # noqa: E731
        txt = lambda o: None if not str(o).startswith("ERROR") else (_ for _ in ()).throw(  # noqa: E731
            Fail("error", str(o)))
        await self.probe("mcp", "job_status", mc(wm.job_status), txt)
        await self.probe("mcp", "archive_search(index)", mc(wm.archive_search, ""), txt)
        await self.probe("mcp", "memory_search", mc(wm.memory_search, "deploy the orchestrator", limit=2), txt)
        await self.probe("mcp", "aetheris_status", mc(wm.aetheris_status), txt)
        from . import ssh_access
        hosts = sorted(ssh_access.hosts())
        if hosts:
            await self.probe("mcp", f"ssh {hosts[0]} true", mc(wm.ssh, hosts[0], "true", 20),
                             lambda o: None if str(o).startswith("exit 0") else (_ for _ in ()).throw(
                                 Fail("warn" if hosts[0] in __import__("aetheris.proactive").proactive.QUIET_HOSTS
                                      else "error", str(o))))
            await self.probe("mcp", "ssh unknown host", mc(wm.ssh, "nonexistent-selftest", "true", 10),
                             expect_error=True)
        if config.enabled("sunshine"):
            await self.probe("mcp", "sunshine status", mc(wm.sunshine, "status"),
                             lambda o: None if str(o).lstrip().startswith(("{", "[")) else
                             (_ for _ in ()).throw(Fail("error", str(o))))
        for t in ("ask_human", "tell_owner"):
            self.results.append(Result("mcp", t, "skip", 0, "reaches the owner; covered offline by tests"))

    async def unknown(self):
        await self.probe("brain", "unknown tool", self.tool("nonexistent_tool"), expect_error=True)
        # web is always a background job (enforce): the probe checks it detaches (empty query: no network call)
        await self.probe("web", "search(always background)", self.tool("web", action="search", query=""))
        if self.only:
            return  # a filtered run (--only) is not meant to cover every tool
        from . import brain as brain_mod
        offered = {t["name"] for t in brain_mod.TOOLS}
        tested = {r.tool for r in self.results}
        missing = sorted(offered - tested)
        self.results.append(Result("brain", "coverage", "inconsistent" if missing else "ok", 0,
                                   f"untested offered tools: {missing}" if missing else
                                   f"all {len(offered)} offered tools probed"))


# ---------------------------------------------------------------- output
def table(results: list[Result]) -> str:
    rows = [("tool", "action", "status", "latency", "note")] + [
        (r.tool, r.action, r.status, f"{r.ms} ms" if r.status != "skip" else "-", r.note) for r in results]
    w = [max(len(str(r[i])) for r in rows) for i in range(4)]
    out = [" | ".join(str(c).ljust(w[i]) if i < 4 else str(c) for i, c in enumerate(r)) for r in rows]
    out.insert(1, "-+-".join("-" * x for x in w) + "-+-" + "-" * 20)
    bad = [r for r in results if r.status not in ("ok", "skip", "warn")]
    out.append(f"\n{len(results)} probes: " + ", ".join(
        f"{s} {sum(1 for r in results if r.status == s)}" for s in
        ("ok", "slow", "error", "partial", "inconsistent", "warn", "skip")
        if any(r.status == s for r in results)) + (" -- FAILURES" if bad else ""))
    return "\n".join(out)


async def main_async(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m aetheris.selftest", description=__doc__.split("\n\n")[0])
    ap.add_argument("--live", action="store_true", help="also probe machines, external APIs and the service's API")
    ap.add_argument("--json", action="store_true", help="JSON output")
    ap.add_argument("--only", default="", help="comma-separated tool names")
    ap.add_argument("--slow", action="append", default=[], metavar="TOOL=SECONDS", help="slow threshold override")
    ap.add_argument("--api-url", default=None, help="the service's HTTP API (default from config api.host/port)")
    a = ap.parse_args(argv)
    slow = {}
    for s in a.slow:
        k, _, v = s.partition("=")
        slow[k.strip()] = float(v)
    st = SelfTest(live=a.live, slow=slow, only={x.strip() for x in a.only.split(",") if x.strip()} or None,
                  api_url=a.api_url)
    res = await st.run()
    print(json.dumps([asdict(r) for r in res], indent=1) if a.json else table(res))
    return 1 if any(r.status in ("error", "inconsistent") for r in res) else 0


def main(argv=None) -> int:
    import logging
    logging.basicConfig(level=logging.CRITICAL)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())
