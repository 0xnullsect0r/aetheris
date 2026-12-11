"""Stdio MCP server loaded into every Claude Code worker. It talks to the Aetheris HTTP API.

Tools:
  ask_human(question, options, urgency)  - blocks until the owner (or the brain, from memory) answers
  tell_owner(message, urgency)           - a progress note / heads-up, does not block
  ssh / sunshine / job_status            - the owner's machines, the stream host, background ssh jobs
  aetheris_status                          - read-only proactive audit (projects, workers, hosts, promises)
  archive_search / memory_search         - the archive and long-term memory
Owner and assistant names come from AETHERIS_OWNER / AETHERIS_NAME (set by the brain in the MCP config), so this
process needs no config file on the worker host. ssh/sunshine are only listed when AETHERIS_MCP_FEATURES has them.
"""
import json
import os
import time
import urllib.request

from mcp.server.mcpserver import MCPServer

API = os.environ.get("AETHERIS_API_URL") or f"http://127.0.0.1:{os.environ.get('AETHERIS_API_PORT', '8787')}"
TOKEN = os.environ.get("AETHERIS_API_TOKEN", "")
HDRS = {"Content-Type": "application/json", **({"X-Aetheris-Token": TOKEN} if TOKEN else {})}
WORKER_ID = os.environ.get("AETHERIS_WORKER_ID", "unknown")
OWNER = os.environ.get("AETHERIS_OWNER", "the owner")
NAME = os.environ.get("AETHERIS_NAME", "Aetheris")
FEATURES = set(filter(None, os.environ.get("AETHERIS_MCP_FEATURES", "").split(",")))
_poss = OWNER + ("'" if OWNER.endswith("s") else "'s")

server = MCPServer(
    name="aetheris",
    instructions=(
        f"You are a worker run by {NAME}, {_poss} orchestrator. {OWNER} is usually not watching your terminal. "
        f"Use ask_human when you truly need a decision only {OWNER} can make (taste, money, accounts, irreversible "
        "or outward-facing choices, ambiguous requirements). Prefer sensible defaults otherwise and keep going. "
        "Use tell_owner for milestones and when you finish. Both go to "
        f"{NAME}, who relays them to {OWNER} in its own words: send one plain question (or a one-line update) with "
        "your recommendation in a sentence; no [project] tags, headers, links or Options/Recommendation templates."
        + (" You also have ssh to the owner's machines through the orchestrator." if "ssh" in FEATURES else "")
        + (" sunshine controls the game-stream host." if "sunshine" in FEATURES else "")
    ),
)


def _tool(feature: str | None = None):
    """Register a tool unless it belongs to a feature that isn't enabled."""
    if feature and feature not in FEATURES:
        return lambda f: f
    return server.tool()


def _post(path: str, payload: dict, timeout: float = 30) -> dict:
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode(), headers=HDRS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get(path: str, timeout: float = 70) -> dict:
    with urllib.request.urlopen(urllib.request.Request(API + path, headers=HDRS), timeout=timeout) as r:
        return json.loads(r.read())


@server.tool()
def ask_human(question: str, options: list[str] | None = None, urgency: str = "normal") -> str:
    """Ask the owner a question and wait for the answer (can take minutes to hours; they may be away or asleep).
    It goes to the orchestrator, which asks the owner in its own words.

    question: ONE plain, self-contained question (the owner has not seen your terminal), with what you recommend
      and why in a sentence. No "[project]" tag, "Question for ..." header, links or Options:/Recommendation: labels.
    options: 2-4 short choices if it is a pick-one decision (put your recommendation first), else omit.
    urgency: low | normal | urgent | critical. Use urgent only when you are blocked and nothing else can proceed.
    """
    qid = _post("/ask", {"worker_id": WORKER_ID, "question": question, "options": options or [],
                         "urgency": urgency})["id"]
    while True:
        try:
            r = _get(f"/answer/{qid}?wait=55")
        except Exception:
            time.sleep(5)
            continue
        if r.get("status") == "answered":
            return f"Answer: {r['answer']}"
        if r.get("status") == "cancelled":
            return "The question was cancelled. Use your best judgment and note the assumption."


@_tool("ssh")
def ssh(host: str, command: str, timeout_seconds: int = 120, background: bool = False) -> str:
    """Run a command over SSH on one of the owner's configured machines, via the orchestrator.

    host: an alias from the orchestrator's ssh.hosts config (aetheris_status lists them; unknown aliases return
    the list). Act carefully on production hosts. Returns combined stdout/stderr.
    background: true runs it as a Aetheris background job and returns a job id immediately; poll job_status.
    """
    payload = {"host": host, "command": command, "timeout": timeout_seconds, "background": background,
               "worker_id": WORKER_ID}
    return _post("/ssh", payload, timeout=30 if background else timeout_seconds + 20)["out"]


@server.tool()
def job_status(job_id: str = "", action: str = "status") -> str:
    """Aetheris background jobs. job_id empty: list recent jobs. action: status (state + output) | cancel."""
    return _post("/job", {"job_id": job_id, "action": action}, timeout=30)["out"]


@_tool("sunshine")
def sunshine(action: str = "status", method: str = "GET", path: str = "/api/apps", body: str = "") -> str:
    """Control the stream host's Sunshine/Moonlight. action: status | restart | wake_display | api (raw REST: method+path+body)."""
    return _post("/sunshine", {"action": action, "method": method, "path": path, "body": body}, timeout=60)["out"]


@server.tool()
def archive_search(query: str = "", file: str = "", offset: int = 0) -> str:
    """Search the orchestrator's archive of deleted project threads (transcripts + each worker's task and final result)
    and its compaction transcripts (the full verbatim brain conversation saved before each compaction).

    query: words ANDed per line; empty returns the indexes. file: a file name to read instead (long files
    are paged: pass offset from the search hit or the page footer).
    """
    return _post("/archive_search", {"query": query, "file": file, "offset": offset}, timeout=30)["out"]


@server.tool()
def memory_search(query: str, source: str = "", since: str = "", until: str = "", agent: str = "",
                  thread: str = "", limit: int = 8) -> str:
    """The orchestrator's long-term memory: hybrid semantic + keyword search over its whole history (DMs/
    voice, compaction transcripts, archived threads, every worker/builder/planner/agent Claude Code session,
    worker results, audit log, memories, community reports, repo HANDOFF/CLAUDE/LEDGER docs, git changelogs).

    query: natural language. Filters (optional): source = conversation|transcript|thread-archive|agent|worker|
    audit|memory|community|repo-doc|changelog (comma-separated), since/until = YYYY-MM-DD, agent = worker id or
    name, thread = project. Returns ranked snippets with doc id, date, source and char offset; read the full
    doc with archive_search(file=<doc id>, offset=<offset>).
    """
    return _post("/recall", {"query": query, "source": source or None, "since": since or None,
                             "until": until or None, "agent": agent or None, "thread": thread or None,
                             "k": limit}, timeout=60)["out"]


@server.tool()
def aetheris_status() -> str:
    """The orchestrator's proactive audit, read-only: every project and whether a worker is running, interrupted
    or idle, machine reachability, worker-host load, and the open promises owed to the owner."""
    return _post("/proactive", {}, timeout=90)["out"]


@server.tool()
def tell_owner(message: str, urgency: str = "low") -> str:
    """Send the owner a short note (milestone, finished, heads-up) via the orchestrator, which relays it in its own
    words. One plain sentence or two; no tags, headers or links. Does not wait. urgency: low | normal | urgent."""
    _post("/notify", {"worker_id": WORKER_ID, "text": message, "urgency": urgency})
    return "sent"


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
