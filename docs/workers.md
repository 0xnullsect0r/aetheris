# Workers: planners, builders and keeping them running

The brain doesn't write code itself. It hands work to **Claude Code workers**: long-lived sessions on the worker
host run through the **Claude Agent SDK** inside the detached runtime (`aetheris/agent_runner.py` owns the SDK
client, `aetheris/worker_sdk.py`), on your Claude subscription (the brain's API key is removed from their
environment). The Claude Code CLI backend (`claude -p`) is removed: a start that can't run on the SDK fails loudly
(audit `worker_sdk_start_failed`), and a guard refuses any worker spawn in CLI print mode. Each worker belongs to a project (a directory, usually a git repo) and keeps its session, so
it can be resumed at any time.

## Planner → builder

- **Planner** (`workers action=start_planner`): talks an idea through with you and writes `PLAN.md` in the project.
  It researches, asks one to three questions at a time and keeps the plan current.
- **Builder** (`workers action=start_builder`, or **Build it** on a plan): full autonomy (`bypassPermissions`). It
  builds, tests, commits and reports. It asks you only for decisions only you can make (`ask_human`, with answer
  buttons in the app and Discord) and posts milestones (`tell_owner`).
- **One agent per repository**, enforced in code: starting work in a repo resumes its existing worker (the
  *canonical* one, with the real work) instead of spawning a duplicate. A busy repo refuses a second agent. Work for
  Aetheris's own repo is queued for the builder already on it.
- Builders get the **worker MCP server** (`aetheris`): `ask_human`, `tell_owner`, `send_image`, `memory_search`,
  `archive_search`, `aetheris_status`, `job_status`, plus `ssh` and `sunshine` when those features are on. Optional:
  desktop control through a KWin MCP server (`workers.desktop_mcp`, wrapper in `deploy/kwin-mcp-aetheris`). Full list:
  [tools.md](tools.md#worker-mcp-tools).
- You can talk to any worker directly: in the app, open the project's thread and write (start with "Aetheris, ..." to
  reach the brain instead). Archived projects stay off until you write to them or restore them.

How the SDK backend works, and why it replaced the CLI: [worker-sdk-evaluation.md](worker-sdk-evaluation.md).

## Proactive loop

Every few minutes (`proactive.*`) a deterministic audit runs; the model is asked only when something needs judgement.
It finds projects without a running worker, resumes crashed or cut-off workers (and verifies that they really run),
checks host reachability and load, nags about open promises, and re-reports undelivered questions. The digest goes to
you only when something changed.

### The limbo rule

`limbo.*`: every open project must be **running**, **archived** (done, verified against evidence: clean tree, pushed,
CI green, optionally a live URL) or **waiting on you** (an explicit `OWNER-ONLY:` item). An unfinished, idle agent is
resumed with "continue" after `idle_minutes`, at most `resume_cap` times per window, then it waits on you. Messages to
workers never state unchecked facts.

## Usage governor

`governor.*` paces the weekly Claude subscription usage so it lasts the week. It reads the real weekly usage (Claude
Code's own usage data on the worker host) and compares it to a straight line from the weekly reset. Green → yellow →
orange → red tighten how many agents run at once, whether new projects start, which ones auto-resume, and the builder
model. Your own requests always run. Priority projects (`priority_projects`, or `workers action=budget text="priority a,
b"`, or the app's usage screen) keep running at orange/red.

## Restarts and deploys

A restart never cuts a turn off: the brain restarts itself only when no brain turn, owner message or compaction is in
flight, and waits up to `deploy.wait_for_workers_minutes` for worker turns (the builder running the deploy is never
waited for). Workers cut off by a restart are resumed afterwards; a message sent to an agent that is mid-turn is queued
for the end of its turn. `GET /busy` shows what holds a pending restart.

## Failover

With a standby host (any machine that can run Claude Code, e.g. the brain's VM), losing the worker host loses minutes
of work at most:

1. **Mirror** (`mirror.*`, runs on the worker host: `deploy/aetheris-mirror.service` + `.timer`, every 2 minutes):
   copies the repos (rebuildable artefacts excluded, huge repos as changed files plus a bundle of unpushed commits) and
   the Claude Code state (sessions, memory, skills, keys; not the rotating OAuth login) to the standby. Unchanged items
   are skipped; a full pass runs at least every 6 hours.
2. **Failover** (`workers.standby.*`, in the brain): when the worker host misses `fail_after` probes, the brain refreshes
   the standby's Aetheris copy, writes the takeover marker, points workers at the standby and resumes the cut-off
   sessions there. Projects whose repo isn't on the standby are parked, never started in an empty directory.
3. **Fence** (`deploy/aetheris-fence.service` + `.timer` on the worker host): if the worker host is cut off from the
   standby (or the marker names another host) for `fence_after_s`, it ends its own Aetheris workers so nothing runs
   twice.
4. **Failback**: when the worker host answers `failback_probes` probes in a row, turns in flight finish first (new ones
   queue), then the standby's work is copied back (`python -m aetheris.mirror pull`; older files it replaces are kept in
   a backup directory), the marker is handed back and the sessions resume on the worker host. A failed copy-back is
   retried after 1, 2, 5 and 10 minutes and reported once per distinct error.

The standby needs its own Claude login (`CLAUDE_CODE_OAUTH_TOKEN`), the same absolute paths (or `mirror.dest_root`), and
a checkout of Aetheris at `workers.standby.remote_dir`.

## Detached runtime and capacity

With `workers.detached: true` (default) every agent runs on its host under a transient `systemd-run --user`
service (or `setsid` without user systemd), started by `aetheris/agent_runner.py`: its stdin is a FIFO the service
holds open, its output a file. The orchestrator's ssh only attaches, reading from the byte offset it reached
(kept in kv `runner_pos`). A dropped ssh link, a host blip or an orchestrator restart no longer ends agents: the
link is re-attached (for `workers.reattach_minutes`) and, after a restart, every agent still running is attached
again at startup. Stopping, suspending or interrupting an agent ends it on the host (`agent_runner stop`).
Every worker is an Agent SDK session inside this detached runtime: it survives orchestrator restarts the same way.

New agent processes start only while there is room: at most `workers.max_agents` live (`max_agents_standby`
on the failover standby), in waves of `wave_size` per `wave_seconds`, and never while the host's load per CPU or
memory use is above `max_load_per_cpu` / `max_mem_percent`; a start waits up to `capacity_wait_minutes`.

Never `pkill -f claude` on a worker host: it ends every agent and the brain's own session. The brain refuses such
commands (`aetheris/safe_kill.py`); `python -m aetheris.safe_kill PATTERN` kills matches but never itself, the
orchestrator or an agent/brain session.

## Worker hosts

Agents can run on more than one machine (`workers.hosts`, `aetheris/placement.py`). To add one:

1. On the brain host: `bash scripts/provision-worker-host.sh <admin ssh target> [--user aetheris]`. It is idempotent:
   it creates the unprivileged user (lingering, with the brain host's ssh keys), installs uv and the `claude` binary
   the Agent SDK drives, copies the brain's checkout to `~/aetheris` with a `.venv` holding `claude-agent-sdk`, and
   writes `~/.config/aetheris/worker.env` (mode 600) with the long-lived `CLAUDE_CODE_OAUTH_TOKEN` from the brain's
   env file (`claude setup-token`; it needs one browser sign-in, once). The token goes over stdin, never on a
   command line. `agent_runner` loads it into every agent's environment.
2. Add the host to `workers.hosts` (`target`, `remote_dir`, `label`, `max_agents`, and `limits` such as
   `{memory_max: 4G}` for a server shared with VMs; they override `workers.limits` for agents there) and deploy.
   Self-deploy keeps its checkout and `.venv` current from then on.
3. With `workers.placement.mode: classify` and `light_host` set to it, light work (research, docs, web, servers)
   starts there and heavy work (Android, emulators, Unreal/blender, GPU, desktop) stays on the default host.

The proactive audit checks every worker host's Claude login (`claude auth status`, no usage) every
`workers.login_check_minutes`; a missing or expired login is an urgent event for the owner
(`aetheris/worker_hosts.py`).
