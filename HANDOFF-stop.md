# HANDOFF: Stop Aetheris / Stop all agents that work every time

Branch `fix/stop-control` here (backend) and `fix/stop-control` in the app repo (worktree
`~/Projects/aetheris-app-stop-control`, not pushed, not merged). Nothing deployed, the brain was not restarted.

## What really happened (Dec 26 audit + journals on the brain VM)

- **The brain is spinning a CPU and the watchdog keeps restarting it**: hard restarts at 01:10:23, 01:13:49,
  01:16:44 and 01:30:42 (each time "/health failed 2 times, the brain at ~100% CPU"). It comes back and spins again
  once the 120 s startup grace ends. That is the real wedge, and this branch does **not** fix it. Next step: find
  what spins (py-spy on the brain's MainPID while it is hot; the startup runner re-attach reads megabytes of
  transcripts, `runner_reattach ... from byte 3758211`, which is a suspect).
- **01:10:27 Stop** reached the control service and took the forced path. It reported "Couldn't set the hold in the
  database (TimeoutError)" but the hold row landed at 01:10:31: the brain held SQLite's write lock past the 4 s
  timeout. It also said "restarted hard" when the restart was really the watchdog's, 8 s earlier (the cooldown).
  Ari's next message (01:10:58) ended the hold, which is how it is meant to work ("your next message starts me
  fresh"), and the spinning brain carried on.
- **The app hid the Stop buttons** until the brain itself answered `GET /api/a/control`, because that route went to
  the brain, not the control service. A page loaded or reloaded while the brain was wedged never showed Stop.
  Desktop "Stop all agents" was also greyed out whenever the agent count read 0, which it does when the brain's
  data is stale.
- **The result vanished after 6 s**, failures included, and a POST that never came back left the button busy with
  no message (`sendJson` had no timeout). "Clicked Stop and nothing happened" fits these.
- Auth and the routing to port 8788 are fine: the control service gets the requests and answers with the same token.

## What changed

Backend (`aetheris/control_service.py`):
- The hold write gets up to 8 s. After that the flag is read back, so the answer says what is really in the DB. If
  the write is still queued, the answer says so too.
- The restart wording is honest when the restart was the watchdog's ("already restarted N s ago").
- New `GET /app/v1/control` on the control service. It returns the brain's answer, or after 2.5 s the hold and
  agent count from the DB with `brain_unreachable: true`.
- **Out-of-band CLI**: `python -m aetheris.control_service stop | stop-agents [--yes] | resume | status`. It runs the
  same stop code in its own process, so it needs neither the brain nor the control service.
- `scripts/stop-aetheris`: run it from the workstation. It sshes to the VM and runs the CLI (ssh target in
  `AETHERIS_BRAIN_SSH`, default `aetheris`), retrying every 5 s for about a minute. It says plainly when it never
  got through.
- `docs/deployment.md` documents both.

App (`apps/web`, branch `fix/stop-control` in the app repo):
- `GET control` goes to the control service first, so the buttons show while the brain is wedged. Any non-404
  answer keeps them.
- A stop that can't get through (unreachable, timed out, 502, 504) retries every 5 s up to 12 times and says so
  each time. After the last try it says nothing was stopped and points at `scripts/stop-aetheris`.
- Failure notes stay until the next action, and success notes stay 20 s. Control POSTs time out at 32 s.
- Stop all agents is never disabled by a stale count. `docs/protocol.md` is updated.
- Android talks through the web server, so it now gets the visible buttons, but it does **not** have the
  retry/plain-failure behaviour yet (`ControlViews.kt` / `core/Control.kt`).

## Tests

- `tests/test_stop_e2e.py`: a fake brain process is frozen with SIGSTOP (it accepts TCP connections and never
  answers). The real control service runs as its own process, with a fake `systemctl` that SIGKILLs the frozen brain
  and fakes only the agent-host sweeps. Checked:
  - GET control still answers;
  - Stop answers inside the app's budget, kills the sub-brain child, sets the hold and restarts the brain;
  - Stop all agents reports 0 left;
  - the CLI stops the frozen brain with the control service down.
- 6 new unit tests in `tests/test_control_service.py`. `test_control*.py` and e2e all pass.
- App: `vitest` (254 pass, 4 new) and `tsc` are clean.

## To ship (Ari's call, not done)

1. Merge the backend branch, restart only `aetheris-control` (`systemctl --user restart aetheris-control`). That does
   not touch the brain.
2. Merge the app branch and redeploy the web app.
3. Test it live: `scripts/stop-aetheris status` from the workstation.
