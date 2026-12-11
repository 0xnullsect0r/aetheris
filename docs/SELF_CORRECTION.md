# Self-correction audit

Aetheris looks for every time it (or one of its workers) admitted a failure ("I was wrong", "I hadn't checked",
"No, I didn't finish it", "that was my mistake"...). It works out the root cause, groups cases into patterns, and
enforces a fix **in code** for each pattern. A pattern that comes back after its fix went live gets a stricter
fix automatically.

- Code: `aetheris/selfcheck.py` (miner, classifier, escalation), with fixes in `brain.py`, `proactive.py` and
  `availability.py`.
- Runs: nightly from the proactive loop (`selfcheck.hour`, default 3), and on demand with
  `archive action=selfcheck since=YYYY-MM-DD` (an action on an existing tool, so the tool count stays under the
  20-tool cap).
- Tests: `tests/test_selfcheck.py`. Every fix is tested against a real past case.
- Full verbatim citations for this installation live in `private/SELF_CORRECTION.md` (gitignored: conversations
  are private). This public file cites cases by date, source and recall chunk id only.

## Method

1. **Search**: the full long-term index (`recall.db`) covers conversations, compaction transcripts, archived
   project threads, the audit log (every outgoing message), and worker/agent sessions.
   - *Keyword*: `ADMIT_RX` runs over every chunk.
   - *Semantic*: 11 paraphrase queries run through the hybrid search (BM25 + embeddings), e.g. "I said it was done
     but I had not checked" and "I took the worker's word that it was finished". A semantic hit counts only if it
     carries an admission cue, which keeps near-misses out.
2. **Separate honest hedges**: "I haven't confirmed X yet" and "I didn't test Y" disclose something unverified.
   That is the wanted behaviour, so these are counted as `honest_hedge` and never escalated.
3. **Classify** each admission into a root-cause pattern (`selfcheck.PATTERNS`).
4. **Escalate**: when a pattern recurs after its fix went live, its level is raised (`kv selfcheck_level`, max 3),
   the enforcement point reads the new level, and the owner is told.

## Findings (first run, 2026-12-10, whole archive 2026-11-29 .. 2026-12-10)

- **159 hits**: 113 honest hedges and 46 admissions.
- After deduplicating copies of the same text (a message appears in the DM, the audit log and a transcript),
  **31 distinct admissions** remain.

| pattern | distinct cases | root cause |
|---|---|---|
| harmful_action | 9 (one incident, quoted in 9 places) | a heavy one-off job (24-thread embedding backfill) on the shared worker host dropped workers; a worker's working copy was removed while it was still running |
| unchecked_claim | 8 | state stated as fact without a check; "a tool ran this turn" was treated as verification even when the tool checked something else |
| other | 6 | assumptions disclosed with the claim (which service a code was for, NPM routing), and slow catches (an expiring sign-in code missed several times) |
| stale_memory | 2 | a state read from a stale source (a hand-started test process, an old note) repeated as current |
| worker_done_trusted | 2 | a worker's status relayed as fact; builders not kept running while reported as working |
| wrong_route | 2 | replies went to a project thread instead of the DM |
| promise_dropped | 1 | "I'll do that now" with no record and no action ("I hadn't actually started") |
| unfinished_claimed_done | 1 | a result reported as settled ("ruled out") that a later check overturned |

Citations (date · source · recall chunk):

- unchecked_claim: 2026-12-10 19:51 transcript (claim); 2026-12-10 22:31 transcript #248888 (admission);
  2026-11-29 23:30 agent #3016; 2026-12-04 02:32 agent #4136; 2026-12-10 21:35 transcript #238626
- harmful_action: 2026-12-09 23:17 audit #32979 (owner DM); thread-archive #199021; agent #201526;
  2026-12-04 15:25 agent #4386
- stale_memory: 2026-12-09 23:46 thread-archive #198982 / #198997; 2026-12-10 11:13 transcript #126527
- wrong_route: 2026-12-09 22:52 conversation #27200; thread-archive #199012
- worker_done_trusted: 2026-12-10 22:24 transcript #248314; 2026-12-09 23:35 transcript #33536
- promise_dropped: 2026-12-10 22:31 transcript #248888
- unfinished_claimed_done: 2026-12-09 04:03 agent #76994

### The case that shaped the main fix

At 19:51 the brain sent a worker "The keyring is fixed and unlocked on the workstation. Verify Brave renders…".
The only check in that turn was `uptime; pgrep -c brave; tmux ls`, which says nothing about the keyring. The
existing fact-check passed it for two reasons: a tool had run, and claims inside tool inputs (messages to
workers) were never checked at all. At 22:31 the brain admitted the unlock had not happened.
`test_real_keyring_claim_is_caught_although_a_tool_ran` replays exactly that claim and evidence.

## Fixes (enforced in code)

| pattern | fix | where | level 2+ (on recurrence) |
|---|---|---|---|
| unchecked_claim | A state claim needs evidence about its **subject**: one of the claim's subject words must appear in a tool result from this turn. Final replies with an unsupported claim are sent back once. Messages to workers (`workers send`) and to the owner (`notify`) with an unsupported claim are refused once with "ERROR: not sent", and a deliberate resend goes through. Progress claims ("I'm unlocking X now") count as claims. | `brain.unsupported_claim`, `Brain._checked_tool`, `Brain._turn` | a claim still unsupported after the nudge is labelled "(not verified this turn: …)" in the reply |
| worker_done_trusted / unfinished_claimed_done | Before a worker's DONE reaches the brain for review, live git facts are attached: last commit, uncommitted files, ahead/behind the remote. Contradictions ("3 uncommitted files", "commits not pushed") are flagged as CONTRADICTS DONE and audited. | `proactive.done_evidence`, `proactive.done_contradicted` | — |
| stale_memory | Facts and notes in the brain's context show their age ("saved 3d ago; re-check before stating it as current"). | `availability._age` | — |
| promise_dropped | Commitments are auto-recorded as promises (`proactive.capture_promises`). "I'm doing X now" claims are now fact-checked like any other claim. | `brain.CLAIM_RX`, `proactive` | — |
| wrong_route | Already enforced before this audit: only the main conversation can write to the owner's DM (commit ffa98be). | `outgoing`, `bot` | — |
| harmful_action | Restarts and deploys can no longer cut work off: the brain restarts itself only when idle (commit 35f59df). There is one canonical worker per repo, and an active worker is never retired or duplicated (commit 275fb43). Batch indexing is capped at `recall.threads` threads at nice 19 (`recall.py`, rule added after the incident). | `bot.request_restart`, `workers.spawn_guard` | — |

## Recurring

`proactive.tick` calls `selfcheck.run()` once a day after `selfcheck.hour`, in a thread so the event loop never
blocks. A run covers only history since the last run. A new case of a pattern whose fix is already live raises
that pattern's level and alerts the owner. Each run writes an audit row (`selfcheck`, `selfcheck_escalate`), and
the per-run counts are kept in `kv selfcheck_state.history`.
