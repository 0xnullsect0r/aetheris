# Workers on the Claude Agent SDK instead of the headless CLI: verdict

> **Update 2026-12-24: an optional SDK backend exists; it is opt-in, off by default, and has never run live.**
> `workers.backend: sdk` starts a worker through `aetheris/worker_sdk.py`, which wraps the SDK in the process shape the
> worker code already uses (events, the app's live view, group rooms and the proactive loop read it unchanged). The
> default is `cli`, and `cli` is also used automatically when the SDK can't start (audit `worker_sdk_fallback`). What
> it adds is the one gain named below: interrupt ends a turn without killing the process. Where it stands:
>
> - **Not detached.** `Worker.detached()` is false on the sdk backend, so an SDK worker runs as a child of the
>   orchestrator and does not survive an orchestrator restart (it is resumed by session id afterwards, like the old
>   non-detached CLI path). CLI workers keep the detached runtime (`aetheris.agent_runner`).
> - **Missing standby repo check.** On a remote worker host the SDK runs the CLI through a per-worker ssh wrapper
>   with the same reap, MCP config and subscription-only login (`ANTHROPIC_API_KEY` removed) as the CLI path, but
>   `workers.py` `_start_sdk` does not yet do the CLI path's standby check (`failover.on_standby()` -> repo missing or
>   empty -> `RepoMissing`) and runs a bare `mkdir -p` where the CLI path refuses to create the directory on the
>   standby. The fix is written but not applied: `/tmp/sdk-repo-check.patch`, with two `xfail(strict)` tests in
>   `tests/test_worker_backend.py` that flip when it lands.
> - **Not live-tested.** Only offline tests cover it. Cross-backend resume (a CLI session resumed by the SDK and the
>   reverse) holds by construction (one session file format, one flag) but was never run live.
> - An unknown process exit (no exit status after the stream ends) now counts as a crash (rc -1) unless the stream
>   ended normally on a `result` event, so crash handling no longer takes a lost process for a clean exit.
>
> Remaining before it could be the default:
>
> 1. Detachment: run the SDK client inside `agent_runner` on the worker host (so the process outlives our link), or
>    explicitly accept that an orchestrator restart kills SDK workers and they resume cold.
> 2. Apply the `RepoMissing` / no-`mkdir`-on-standby fix to `_start_sdk` (`/tmp/sdk-repo-check.patch`).
> 3. CLI version compatibility on remote hosts: the local SDK drives each host's own `claude`; pin or check the
>    versions so an SDK upgrade can't break a host whose CLI lags.
> 4. One live canary: a single worker on `sdk`, through a turn, an interrupt, a restart/resume and a failover.
> 5. A `restore_project` (un-archive) test that the restored worker starts through the configured backend (see
>    "Un-archive and restore" below).
>
> The verdict below still describes the trade-off.

**Verdict: not clearly better. Keep `claude -p --input-format stream-json` as the workers' default** (the opt-in
`workers.backend: sdk` above came later, at the owner's request).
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

Written when there was one backend (now `workers.backend` exists, so the test below is due): a restored project's worker starts through `Worker.ensure_running` -> `_cmd`, the single spawn
point for every start, resume, restore and failover. If a `worker.backend` flag is ever added, that is the one place to switch,
and a test that `restore_project` (un-archive) spawns through the flag's backend belongs with it.
