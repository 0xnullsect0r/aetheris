# Workers on the Claude Agent SDK instead of the headless CLI: verdict

> **Update 2026-12-26: the Agent SDK is the only worker backend.** `workers.backend` defaults to `sdk` and any other
> value is ignored with a warning; `workers.backend_overrides` is removed. `Worker._cmd()` (the `claude -p` argv) is
> deleted, there is no CLI fallback (a failed SDK start raises, audit `worker_sdk_start_failed`), and two guards refuse
> a worker in CLI print mode: `workers.assert_no_cli()` on every spawn and `agent_runner.start()` on the host.
> `tests/test_no_cli_workers.py` keeps it that way. Self-deploy syncs every worker checkout's `.venv` (the SDK lives
> there). The sections below are the history of how it got here.

> **Update 2026-12-24 (later): the SDK backend is detached and has a per-project canary switch; it has still not
> run live.** `workers.backend: sdk` (global) or `workers.backend_overrides: {<project>: sdk}` (per project, read at
> each start; default `{}`) starts a worker through the Claude Agent SDK. Where it stands:
>
> - **Detached, like CLI workers.** With `workers.detached` on (the default) the SDK session runs *inside* the
>   detached runtime on the worker host: `agent_runner attach ... --sdk <spec> -- claude` starts a service whose
>   `serve` process owns the `ClaudeSDKClient` (`worker_sdk.host_serve`). It writes every raw SDK message as one
>   stream-json line to the runner's output file and feeds the input FIFO's lines to the session, so the
>   orchestrator attaches exactly as to a CLI agent: same header/offset protocol, reattach after a dropped link or an
>   orchestrator restart, `stop`, hard `kill` (the service and its `claude` child, which is the pid recorded), and
>   resume by session id after a stop. The runner's header carries `"sdk": true`, so a reattached worker knows its
>   backend whatever the flag says now.
> - **Interrupt keeps the process.** The orchestrator writes `{"type": "aetheris_control", "op": "interrupt"}`
>   down the attach link; the runner calls `client.interrupt()` (the CLI ends the turn with a `result`, the process
>   and session stay). If that fails the runner ends the process (the CLI's interrupt behaviour).
> - **Subscription only.** The runner strips `ANTHROPIC_API_KEY` from the agent's environment and the SDK's
>   environment is made exactly that before it spawns `claude` (the host's own login).
> - **No secret on a command line.** The SDK gets the worker's MCP config as a file path (`--mcp-config <file>`),
>   the same file the CLI path uses; the session spec on the attach argv holds the model, the appended prompt, the
>   hook settings, the name and the session id.
> - **Fallback.** The orchestrator reads the runner's header at start. If the SDK can't start there
>   (claude-agent-sdk missing in the host checkout's `.venv`, or the session fails its initialize handshake; the
>   runner answers `{"alive": false, "sdk": true, "error": ...}`, exit 4), no header within 200 s (the runner is
>   stopped first), or the link fails, it audits `worker_sdk_fallback` and starts the CLI agent, still detached.
> - `workers.detached: false` keeps the older in-process path (`worker_sdk.SDKProcess`, dies with the orchestrator).
> - The standby repo check runs before any SDK start (detached or not). Fixed alongside: a stray local
>   `import shlex` in `Worker._start` made the *detached* standby check raise `UnboundLocalError` (it affected CLI
>   workers on the standby too); there was no test for that path, now there is.
> - **Host requirement.** The worker host's checkout needs claude-agent-sdk in its `.venv` (`uv sync` there):
>   self-deploy rsyncs the code to the worker copy but does not `uv sync` it.
> - **Version coupling.** The SDK drives each host's own `claude`. claude-agent-sdk 0.2.193 requires Claude Code
>   >= 2.0.0 (`MINIMUM_CLAUDE_CODE_VERSION`) and bundles 2.1.346 (it only warns on an older CLI). Checked
>   2026-12-24: the workstation runs Claude Code 2.1.346, and an initialize handshake through the runner against it worked
>   (no turn sent).
>
> Tests: `tests/test_worker_sdk.py` runs the real runner with the real SDK against a fake `claude` that speaks the
> stream-json + control protocol (a turn, interrupt keeps the pid, drop + reattach at the byte offset, stop, resume
> as a new generation, hard kill, crash rc, a session that fails to start, a missing SDK);
> `tests/test_worker_backend.py` covers the orchestrator side (argv/spec, fallbacks, overrides, reattach, interrupt,
> standby).
>
> Remaining before it could be the default: the live canary (a single `sdkcanary` project through a turn, an
> interrupt, a stop/kill, a resume, an orchestrator restart with reattach, and a failover), and a `restore_project`
> (un-archive) test that the restored worker starts through the configured backend.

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
