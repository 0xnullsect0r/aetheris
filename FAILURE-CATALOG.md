# Failure catalog: where Aetheris went wrong (2026-12-09 .. 2026-12-26)

Sources (read-only snapshot of the brain's `aetheris.db`, taken 2026-12-26 01:38 PST):
`app_events` thread `main` (12,055 events from 2026-12-12 23:53 on: 1,150 owner messages, 2,113 assistant messages,
2,047 system turns, 3,159 turn ends), the `audit` table (43,831 rows from 2026-12-09), `promises`, and the
archive index (1,164 compaction transcripts). Times are PST. Quotes are verbatim, trimmed; personal data left out.

Replays of the worst incidents live in `tests/regression/` (see the end). Every guard below is code, not prompt:
the owner's point on 2026-12-26 01:34 was that *"your only form of restriction mostly is saying your not going to do
something, but then you are still physically capable of doing it"*.

## Headline numbers

| measure | value |
|---|---|
| owner messages whose first reply took > 60 s / > 3 min / > 5 min | 166 / 40 / 23 (of 1,150) |
| main-brain turns > 60 s / > 5 min (longest) | 198 / 9 (768 s, 12-24 20:13) |
| turns the brain started itself (worker events 1,660, proactive tick 377) vs owner messages | 2,047 vs 1,150 |
| assistant messages that came out of those self-started turns | 935 of 2,113 (44 %) |
| 5-minute windows with >= 10 assistant messages (peak) | 81 (28, 12-24 21:45) |
| `restart_now` (brain restarts) / watchdog kills | 84 in 17 days (13 on 12-13, 12 on 12-24) / 5 |
| compactions | 1,152 (about 68 a day) |
| promises recorded / dropped | 575 / 203 (35 %) |
| worker questions / duplicates of an earlier one | 183 / 69 (in 18 groups; one asked 15 times) |
| owner messages complaining about crashes / suspended / exited agents | 40 |

## Patterns (most damaging first)

### F1. Context-free messages ("Done.", "Archived **x**", worker echoes)
- **Count:** 9 bare "Done." to the owner, 3 "Received.", 1 "OK."; 935 unsolicited messages in total; 11 owner complaints.
- **Quotes:**
  - 12-20 21:20 *"I'm very confused as to what the fuck you were talking about. You just said "done" with no context or anything."*
  - 12-24 13:01 *"There are a billion questions from different things, and then randomly, you just say "done." … Is that to me?"*
  - 12-12 23:53 *"I'm not sure what the context is for this. Why did you send this to me?"* (a worker's first-person git status, forwarded verbatim right after a compaction)
  - 12-26 01:10 *"what is TNT motorsports and the other 2 doing there, thats completely out of context."*
- **Root cause:** a system turn ("worker events, not a message from Ari") ends with model text, and that text is delivered to the owner by default. After the model has done its bookkeeping, its closing remark is "Done.", and it ships. Nothing checks that a message to the owner is about something the owner can place.
- **Guard:** one delivery choke point (`owner_delivery(text, origin, state)`) for DM, app and voice. System-origin turns deliver **nothing** unless the text names its subject (project/question) and is more than an acknowledgement; bare acks from system origin are dropped in code. The existing `worker_echo` check blocks instead of nudging.

### F2. Floods of messages
- **Count:** 81 windows with >= 10 messages in 5 minutes; 32 unsolicited messages in 9 minutes on 12-24 21:40-21:49 (mostly *"Archived **redwagon**. Write in its thread to reopen it."* one per project).
- **Quote:** 12-25 16:29 *"you probably sent 15 in the span of 5 minutes, meaning I didn't read them because it was overwhelming … You need to summarize every bit"*.
- **Root cause:** every worker event, archive and audit fix produces its own owner message; no rate limit, no digest.
- **Guard:** in `owner_delivery`, at most `UNSOLICITED_PER_5MIN` (3) system-origin messages per 5 minutes; the rest fold into one digest. Replies to the owner are not limited.

### F3. Quiet requests ignored
- **Count:** 7 owner messages set or re-asserted quiet; at least 2 complaints it was broken.
- **Quotes:** 12-23 10:14 *"don't DM me until I say I'm back."* then 12-24 13:01 *"I told you that I was going to be unavailable, so why did you send all these things?"*; 12-12 23:55 *"I said, 'No more messages until I come back, other than milestones'"*.
- **Root cause:** quiet lives in a memory directive the model reads; worker questions and system relays reach the app through paths that never consult it.
- **Guard:** `state.quiet` is checked inside `owner_delivery`; while quiet, only `urgent` (outage, security, money) passes; everything else is held for the "I'm back" digest.

### F4. Not responding: the owner waits behind the brain's own work
- **Count:** 166 owner messages > 60 s before any reply, 23 > 5 min; 14 owner "hello? / why aren't you responding" messages.
- **Quotes:**
  - 12-13 17:06 *"Why did you not respond for like 8 minutes?"*
  - 12-21 22:31 *"it's taking like 5 minutes before I'm getting a response."*
  - 12-24 21:27 *"hello?"*, *"why are you not resopnding"*, *"it says you're stalled"* (a turn started 21:23:25 ran on; three follow-ups unanswered)
  - 12-26 01:25 *"you just spend 20 minutes doing nothing with no response no acknowledgements and not even any tool calls."*
- **Root cause:** owner messages queue behind self-started turns (2,047 of them) and behind the current owner turn. On 12-26 01:10-01:17 the brain sat at 97-100 % CPU, the watchdog restarted it three times, each restart killed the turn in flight (`interrupted`), and the owner's messages from 01:13:21 and 01:16:10 were never answered after the restarts.
- **Guards:** (a) an owner message **preempts** any running system turn immediately and any owner turn too (`owner_preempts`); (b) a deterministic, code-generated acknowledgement within 10 s (`ack_deadline_s`) whatever the model is doing; (c) all unread owner messages are answered together in one turn (`batch_unread`); (d) after any restart, unanswered owner messages are replayed first (inbox), before any event backlog.

### F5. Long foreground tool calls
- **Count:** 198 turns over a minute, 9 over 5 minutes (768 s, 601 s, 573 s …); `workers start_builder` takes 77-87 s each.
- **Quotes:** 12-22 21:43 *"because you took so long to respond it timed out on my thing … i thought any long tool call was run in the background?"*; 12-24 20:15 *"if there's any tool call that's going to be more than 5 seconds, you need to run it in the background. You've forgotten this"*.
- **Root cause:** backgrounding is a model choice (`background` flag) with an auto-detach threshold; several tools (worker start, ssh, proxmox, archive) never detach, and a turn waits for them.
- **Guard:** `foreground_allowed(tool, input)` decides in code; sleep/waits/builds/ssh/worker starts are always jobs; any foreground call is detached at 5 s no matter what the model asked for.

### F6. Stop does not stop
- **Count:** 8 owner messages.
- **Quotes:** 12-24 21:35 *"the stop aetheris button doesnt work because you're still going"*; 12-25 00:06 *"neither of them worked … U didn't stop for another 5 minutes."*; 12-26 01:10 *"I tried to click the Stop Aetheris button, but it wouldn't work. Literally, you just kept going."*
- **Root cause:** Stop was a soft request checked between steps; a turn blocked in a tool call (or a queued event turn right after) carried on.
- **Guard:** Stop cancels the turn task and kills its tool process groups; measured bound `stop_kills_within_s` <= 5; the next owner message starts fresh.

### F7. Crashes, restarts and agents falling over
- **Count:** 84 brain restarts, 5 watchdog kills, 1,152 compactions; 40 owner messages about crashed/suspended/exited agents.
- **Quotes:** 12-24 19:59 *"all the ones that were running are exited now. What the fuck just happened?"*; 12-24 20:07 *"Everything crashed again … DO NOT START A SINGLE NOTHER AGENT UNTIL WE HANDLE THIS"*; 12-24 20:09 *"What the fuck could be going on to cause this to happen over and over and over"*; 12-24 21:12 *"six agents restarted themselves."*
- **Root cause:** dozens of agents started at once on AriPC (CPU/IO saturation took the desktop down), agent processes tied to brain restarts, the brain restarted itself for every deploy, and the audit resumed agents the owner had stopped.
- **Guards:** admission control by host load (refuse/queue a start above a CPU/IO/memory threshold); a restart budget (no self-restart if one ran in the last N minutes unless the owner asked); restarts never touch worker processes (reattach); an owner stop pins the agent stopped until the owner resumes it.

### F8. Asked and ignored / answered something else
- **Count:** 8 explicit complaints plus repeats of the same request.
- **Quotes:** 12-20 21:20 *"I've asked you like five times to send it … literally give it to me here in this chat, not in a file somewhere"* (the replies kept saying *"I checked the repo again, and the email is fine to send."*); 12-20 15:11 *"You didn't answer my question about the status."*; 12-24 18:38 *"You didn't say why."*; 12-24 19:35 *"You never actually responded to my question"*; 12-26 00:54 *"you never responded to my response about the glasses"*.
- **Root cause:** the answer guard only checks that the reply is more than an acknowledgement, not that it addresses the question; the model keeps working its own last thread.
- **Guard:** an open-question ledger: each owner question gets an id; a turn's reply must declare which ids it answers; ids left open for more than a few minutes are put back in front of the model and shown to the owner as "still open".

### F9. Unverified or wrong claims
- **Count:** 546 `fact_check` audits; at least 5 owner corrections.
- **Quotes:** 12-12 23:54 *"Check the archive. I don't think you actually checked."*; 12-25 15:29 *"Why did you say it wasn't installed if it doesn't exist?"*; 12-26 01:07 the brain itself: *"I got that wrong. SOC 2 is running, not idle"*.
- **Root cause:** the claim check is a nudge; "sending the same text again goes through".
- **Guard:** `unsupported_claim` blocks status claims in system-origin messages outright, and in owner replies until a tool result this turn mentions the subject.

### F10. Raw internal errors sent to the owner
- **Count:** 21 copies of *"My API budget is spent (monthly cap $70 reached). I'm in safe mode"*, plus *"subscription turn failed: error_max_turns Reached maximum number of turns (28)"* (12-19 14:54).
- **Guard:** `owner_delivery` rewrites internal error strings into one plain sentence, sent once per state change, never per message.

### F11. Saying the owner's name at the start of messages
- **Count:** 75 messages start with "Ari"; complaint 12-25 16:29 *"Why do you say my name at the beginning of every message?"*
- **Guard:** `owner_delivery` strips a leading vocative.

### F12. Duplicate worker questions and the "done for now" loop
- **Count:** 69 duplicates in 18 groups; *"sixinone-docker is done for now and stays open"* asked 15 times, auto-answered each time.
- **Root cause:** a finished worker is resumed by the audit, re-asks, gets the same answer, repeats every 10 minutes; each loop costs a brain turn and shows up in the app.
- **Guard:** dedupe questions by (worker, normalized text) and stop resuming a worker whose last answer was "nothing new is needed" (limbo repeat fix; keep its test).

### F13. Lost context after compaction, stale memory
- **Count:** compaction every ~20 minutes on busy days; 3+ complaints.
- **Quotes:** 12-13 00:09 *"you got noticeably stupider after compaction … You just have completely lost track of everything"*; 12-13 00:01 *"Why is that promise at 7 am still holding? … I told you that that doesn't apply anymore."*; 12-23 19:53 *"We're not using that terminal tmux session. We haven't been using that for weeks … that keeps being brought up"*.
- **Guard:** the post-compaction window blocks unsolicited messages (F1 choke point) until a fresh tool check; a memory the owner revokes is deleted, not shadowed.

### F14. Promises not kept
- **Count:** 203 of 575 dropped, many as *"auto: nagged 3x with no progress in its project; dropped"*.
- **Guard:** dropping or expiring a promise is reported to the owner in the next digest; a promise must name the worker or job that will keep it.

### F15. Agent state that doesn't match reality ("suspended", "waiting", archived while unfinished)
- **Count:** 12+ owner questions (Slate Rain x4, Aetheris agent suspended x4, "in background, waiting on X").
- **Quotes:** 12-13 19:10 *"If something is suspended then it is DONE … and it should be archived"*; 12-16 16:25 *"Is slate rain entirely done … Then why is the agent archived."*; 12-24 18:38 *"why so many things say "in background waiting on X."*
- **Guard:** a state invariant: archived only by the owner or by a verified "done" the owner accepted; every non-running state carries a one-line reason shown in the app.

## The replay test set (`tests/regression/`)

- `fixtures/*.json`: real event sequences from the main thread (scrubbed):
  `done_after_worker_events_2026-12-20`, `done_after_worker_events_2026-12-24` (F1),
  `burst_2026-12-24` (F2), `quiet_window_2026-12-23` (F3), `owner_waits_watchdog_2026-12-26` and
  `hello_not_responding_2026-12-24` (F4), and `bad_outputs.json` (bare acks, leaked errors, name vocatives, placeholder).
- `guards.py`: the contract, one function per guard: `owner_delivery`, `owner_preempts`, `ack_deadline_s`,
  `batch_unread`, `foreground_allowed`, `stop_kills_within_s` (plus the existing `is_placeholder`, `unsupported_claim`).
  A fixer branch implements its guard in `aetheris/` and points the adapter at it.
- `test_replay.py`: each test first checks the fixture shows the failure, then runs it through the guard. Missing
  guards are xfail; `AETHERIS_REGRESSION_STRICT=1 pytest tests/regression` makes them fail. On this branch: 3 pass,
  36 xfail (strict: 36 fail, every one only for "guard missing").

Patterns with no replay yet (need live or multi-process harnesses): F7 restarts/admission, F8 question ledger,
F12 dedupe (covered by the limbo tests), F13, F14, F15.
