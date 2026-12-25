# Workers on the Claude Agent SDK instead of the headless CLI: verdict

> **Update 2026-12-24: done, and the default.** The owner chose the SDK for a cleaner backend with the same behaviour,
> overriding the verdict below. `workers.backend: sdk` (default; `cli` stays as a fallback and is used automatically
> when the SDK can't start). `aetheris/worker_sdk.py` wraps the SDK in the process shape the worker code already
> uses, so events, the app's live view, group rooms and the proactive loop are unchanged. What it adds: interrupt
> ends a turn without killing the process; the same session resumes by id across restarts and across backends (a
> CLI session resumed by the SDK and the reverse were tested live). Remote hosts: the SDK runs the CLI through a
> per-worker ssh wrapper with the same reap, repo check and MCP config as the CLI path, using that host's own
> `claude` login; the wrapper removes ANTHROPIC_API_KEY, so workers stay on the subscription. Orphans of an
> orchestrator restart are still resumed by session id (the SDK can't re-attach to a running process either).
> Running workers keep their backend; the setting applies at each worker's next start.

**Verdict: not clearly better. Keep `claude -p --input-format stream-json` for workers; no `worker.backend` flag is added.**
Re-open this if one of the "what would change it" items below becomes true.

## What the SDK actually is

`claude_agent_sdk` (0.2.x, already a dependency for `brain.backend: subscription`) does not replace the CLI: it spawns the
same `claude` binary with the same flags `workers.py` builds by hand (`--output-format stream-json --verbose --input-format
stream-json --resume/--session-id --permission-mode --mcp-config --include-partial-messages`, from
`_internal/transport/subprocess_cli.py`) and wraps the stream in typed objects. Same engine, same login, same models. Anthropic
also treats `claude -p` and Agent SDK usage alike for plan limits (its help-centre article on using the SDK with a Claude plan;
a planned June split of headless usage into a separate credit was paused; check that page before relying on it).

## Per question

| Question | CLI today | SDK | Gain |
|---|---|---|---|
| Progress events | raw stream-json dicts, handled in `workers._handle`; the same dicts also come from the session-log relay of an orphaned worker | typed messages, converted back to dicts to keep that shared handler | none (a rewrite of the read loop for the same data) |
| Permission hooks | `bypassPermissions`: workers are unrestricted by design | `can_use_tool` / `PreToolUse` hooks | none wanted; the owner wants no restrictions |
| Resume / sessions | `--session-id` first, `--resume` after; a session is a jsonl under `~/.claude/projects/<cwd>/` | the same flags and the same files | none. A CLI session is resumable by the SDK and the reverse **by construction** (one file format, one flag); I did not run a live cross-resume, to save usage in RED |
| Tool parity (aetheris MCP, kwin/desktop, browser) | stdio MCP servers from `--mcp-config` | `mcp_servers` takes the same stdio configs | none. The SDK's extra, in-process MCP servers, only help code in the brain's own process, which workers are not |
| Subscription login on remote hosts | `ssh <host> claude ...`; the host's own login; `ANTHROPIC_API_KEY` removed | the SDK runs the CLI wherever `cli_path` points, so a generated ssh wrapper (as `brain.subscription_host` does) gives the same thing | none, plus a second moving part |
| Interrupt | `terminate()` the process, cold `--resume` on the next message | `client.interrupt()` ends the turn and keeps the process | **the one real gain**: saves a restart, small |
| Failure modes | restart leaves the remote `claude` orphaned; reaped by session id, output tailed from its session log (about 30 touch points in `workers.py`) | the SDK cannot re-attach to a running process either, so all that stays; SDK 0.x API churn and SDK/CLI version coupling on remote hosts are new risks | worse |

## Cost and risk of switching

`workers.py` (865 lines) just went through failover, limbo, live-worker and queue fixes. A backend switch means a second read
loop, a second spawn/reap path for remote hosts, a second set of mid-turn semantics ("in flight finishes on the CLI"), and
doubling the paths that archive/restore, failover and the governor already cross. Usage is RED. For one saved restart per interrupt
that is a bad trade.

## What would change it

- Anthropic bills or limits `claude -p` worse than the Agent SDK (the June split, if revived, would have hit both alike).
- A needed capability exists only in SDK control messages (mid-turn model switch, file checkpoints/rewind, a session store the
  brain can read directly).
- The CLI's stream-json input mode is dropped or stops being maintained.

## Un-archive and restore

Moot while there is one backend: a restored project's worker starts through `Worker.ensure_running` -> `_cmd`, the single spawn
point for every start, resume, restore and failover. If a `worker.backend` flag is ever added, that is the one place to switch,
and a test that `restore_project` (un-archive) spawns through the flag's backend belongs with it.
