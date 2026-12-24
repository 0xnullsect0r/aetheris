# Plan: a proactive loop that leaves nothing hanging

Goal: every open project is, at every tick, in exactly one of these states, and the loop moves it there by itself:
**working** (a live agent), **next step sent** (an idle/suspended agent with unfinished work got its next step),
**waiting on the owner** (with the exact question asked once), **standby** (a pinned project whose work is done for
now), or **archived** (done and verified, the owner told once in the app). Nothing flip-flops between them.

## 1. Findings: why items were missed or flip-flopped (live audit log, 4 days)

| # | What happened | Cause in code |
|---|---|---|
| F1 | One project was archived by the limbo rule 30+ times in 4 days and reactivated each time (`project_mark` 285×) | The rule archives any idle project whose agent said DONE and whose repo checks out. The brain (following the owner) marked it active again; ten minutes later the rule archived it again. Nothing remembers that a project must stay open. |
| F2 | The resume cap fired 12× and raised a **new** question each time (same project, minutes apart) | Answering or reactivating didn't reset the resume counter, so the next idle tick hit the cap again; `create_question` never checked for an already-pending question. |
| F3 | Owner-only items were asked twice in 20 minutes (identical text, new question ids) | WAITING is tied to a signature of worker id + turn count. Any new turn (a status message to the agent) broke the match, so the project re-entered limbo and was asked again. |
| F4 | Agents sat idle/suspended/waiting without anything happening | (a) A project marked **waiting** without a question (the brain's `mark waiting`) is skipped forever, with nobody asked anything. (b) An **idle planner** is skipped forever ("waiting on the owner in its thread"), with no question raised. (c) A pending question is skipped forever even when it was never shown. (d) Orphans waited the full 45 minutes allowed even when their session log had been quiet for a while. |
| F5 | 61 "limbo invariant broken" alerts | The invariant raises an alert on every tick for the same project. |
| F6 | The audit kept saying "marked done but nobody told the owner" | Archiving only produced an audit line; the owner wasn't told unless a brain DM happened to mention the project. |
| F7 | Promise nags repeated | A promise whose project kept running was re-reviewed every hour; nags escalated but never ended. |

## 2. Changes

1. **Pins** (`limbo.pinned_projects` in config, plus runtime pins: `workers action=mark text=pin|unpin`):
   a pinned project is never archived by the rule. When its agent is done and the check passes it goes to **standby**
   (quiet, no resume, no question) until new work arrives. **Auto-pin:** a project the rule archived that anyone
   reactivates is pinned, which ends the flip-flop. An explicit archive by the owner, the app or the brain unpins it
   (config pins stay).
2. **Who set a state:** `project_state` records `by` (owner, app, brain, rule). The rule never overrides a state the
   owner set (an owner's "active" isn't archived by the rule; they archive it themselves).
3. **Waiting that holds:** the waiting signature is the agent's last *result* (a hash), not its turn count, so a status
   message doesn't break it. While a question for the project is pending, nothing re-asks. Answering it, the owner
   writing, or reactivating clears the waiting state **and resets the resume counter**.
4. **One question per project:** `create_question` reuses a pending question of the same project instead of creating a
   new one.
5. **Nothing silent:** a project marked waiting without a question gets one, once (from the note or the agent's last
   result). An idle planner with no question gets one, once ("the planner is waiting for you: ..."), and is marked
   waiting. Orphans whose session log has been quiet for `proactive.orphan_quiet_minutes` (10) are resumed at once.
6. **Tell the owner once, in the app**, when a project is archived by the rule or the brain: a message in the main
   thread (which also pushes to the phone) with the evidence. That counts as told, so the "nobody told the owner"
   complaint goes away. The owner's own archive from the app isn't echoed back.
7. **Promises settle themselves:** a promise whose project was archived is resolved with that evidence (and told
   once); a promise whose project is working is not nagged; after `promises.escalate_after_nags` nags with no change in
   its project it is dropped with an audit line and one alert, instead of nagging forever.
8. **Per-tick report:** every tick that changed something writes `proactive_fixed` to the audit log with each action;
   the invariant alerts once per project per day.

## 3. Tests

Unit tests for each finding: pin blocks archive and gives standby; auto-pin on reactivation after a rule archive;
waiting holds across a new turn with the same result; one question per project; cap counter reset on answer; waiting
without question gets one question once; idle planner gets one question; archive posts one app message and clears the
done-notice complaint; promise settles on archive and drops after the nag limit; tick writes `proactive_fixed`.

## 4. Rollout

Full suite, deploy with auto-rollback, then on the live brain: set the owner's pins in the private config, check the
next ticks (journal `limbo rule:` lines and `proactive_fixed` audit entries), confirm pinned projects stay active and no
duplicate questions appear.
