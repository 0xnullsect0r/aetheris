# Handoff: chat hygiene (branch `fix/chat-hygiene`)

Not deployed, brain not restarted. Ship it with the normal deploy when Ari is OK with it.

## The problem (real, 2026-12-25 22:00 to 12-26 01:00, audit `delivered main`)
Background brain turns (worker events, the proactive loop, the fact-check retry, the audit) posted into Ari's
chat as if he had been following along:
- fact-check retry corrections: "I have to correct my last message…" (23:44), "I've rewritten my last message to
  say only what I've checked…" (23:30, 23:40), "Correction: I haven't verified that claim…" (00:58), "I missed one…"
- progress chatter: "Still no confirmation…" (23:29), "The two resume messages are sending now…" (00:51),
  "Checking just now, the SDK builder is running…" (00:45), "The send went through…" (00:01)
- system notices as chat messages: "Archived **usb-stick**…" (00:53), "Stuck agent: ironkey…" (00:54),
  "passive-income's agent (we121) exited…" (23:43)

## What changed
New `aetheris/hygiene.py` holds the rules; call sites use it.

1. **Background turns post only decisions/questions or finished results.** `hygiene.gate()` runs on every
   background reply: worker events (`bot._main_reports`), the proactive digest, the welcome-back brief, and the
   `notify` tool when called from a background turn (contextvar `hygiene.BACKGROUND`, set in
   `Brain._dispatch_turn` from the `where: background…` line). Kept only if it carries a decision/question
   (`ASK_RX`) or a finished result (`RESULT_RX` on the first sentence, not hedged by `NOT_DONE_RX`) and stands
   alone (`app_stream.stands_alone` + no context-leaning opening like "Still…", "That…", "The send…").
   Dropped ones are audited `chat_hygiene_dropped`. One entry point: `AetherisBot.deliver_background()`.
2. **Fact-check never produces a visible correction.** In a background turn the nudge is
   `FACT_CHECK_BG_NUDGE` ("verify and restate, or reply NOTHING; never write a correction"), and after the retry
   `brain.after_fact_check()` drops a reply that is still unsupported or reads as a correction (audit
   `fact_check_dropped`). Both the API path (`Brain._turn`) and the subscription path (`sub_brain._guarded`).
   In owner turns, meta sentences ("I've rewritten my last message…") are stripped, and the owner-turn nudge
   now says "never call it a correction". The "not verified" label escalation applies to owner turns only.
3. **NOTHING honoured in code.** `hygiene.is_nothing()`: empty, a first or last line that is just NOTHING (any
   markdown/punctuation), or a leading capital NOTHING. Used by the gate and the proactive loop.
4. **System notices go to the activity feed.** `hygiene.activity()` emits a `notice` in `main` with
   `source: "activity"` (plus `kind`, `urgency`, `push: true` when urgent) instead of a chat `message`:
   `events.flush()` (exits, re-attaches, failovers, stall reports), `proactive.tell_archived()`, the raw relay in
   `retry_undelivered()` (no app: the audit channel), the input of a background turn (`app_stream.brain_input`,
   was a `system` message), and welcome-back events that carried nothing for Ari. Background drafts no longer
   stream `text_delta` into the chat.
5. **Name and window.** `strip_name_opening()` removes a leading "Ari," / "Hey Ari," from every gated message and
   notice. At most one background summary per `behaviour.background_dm_window_minutes` (default 30): later ones
   are held (`kv hygiene_held`, audit `chat_hygiene_held`) and go out as ONE bundle, either with the next allowed
   message or from the tick (`flush_held_summaries`) once the window passes. Urgent/critical skip the window.
   Prompts (events + proactive briefs) say the same rules.

## Tests
`tests/test_chat_hygiene.py` (53 cases) uses the real messages above verbatim plus the two Ari quoted. Existing
tests updated where the old behaviour was asserted (events/archive were chat messages, background input was a
system message, the brainless relay went to the DM). Full suite passes except test_procscan::test_live_systemd_unit_is_scanned_and_killed_whole, which also fails on the previous commit (environment).

## App follow-up (not done here, other repo)
The app renders `notice` events inline in the timeline. To get a real separate activity feed, the clients
should route `notice` with `source: "activity"` into an activity panel instead of the chat (protocol: add the
`activity` source to `docs/protocol.md` in aetheris-app). Until then they show as small notices, not as
Aetheris messages, and urgent ones push.

## Knobs / rollback
- `behaviour.background_dm_window_minutes` (minutes; set high to be stricter).
- Rollback: revert the branch's commits; no data migration (two kv keys: `hygiene_held`, `hygiene_last_bg_dm`).
- Check after deploy: `SELECT * FROM audit WHERE action IN ('chat_hygiene_dropped','chat_hygiene_held',
  'fact_check_dropped','activity') ORDER BY id DESC` — if real decisions are being dropped, widen `ASK_RX` /
  `RESULT_RX` in `hygiene.py`.
