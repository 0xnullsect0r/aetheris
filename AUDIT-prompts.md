# Audit: the brain's prompts and per-turn context (2026-12-26)

Scope: the main conversation's system prompt (`aetheris/prompts.py`), the per-turn `<context>` block
(`Brain.context_block`), the worker-event and proactive briefs, and what the stored history and the resumed
subscription session carry from turn to turn. Data: a read-only snapshot of the live database (active memories,
the main history, 7 days of `app_events` turns) and the live config, measured with `scripts/prompt_audit.py`.
Nothing was deployed or restarted; no live data was changed.

## Measurements

Tokens are estimated as chars/4 (within ~10% of the API count for this kind of text).

### Per turn, before -> after

| part | owner message | worker event | proactive tick |
|---|---|---|---|
| system prompt (cached) | 4.1K -> 3.8K | same | same |
| tool schemas (cached) | 4.7K (unchanged) | same | same |
| `<context>` memories section | **12.3K -> 5.5K** (145 -> 60 rows) | **12.3K -> 4.2K** (40 rows) | **12.3K -> 4.2K** (40 rows) |
| brief | 0 | 0.2K -> 0.3K | 0.5K |
| memories re-sent into a resumed subscription session | 12.3K every turn | 0 when unchanged (full again on change, after a fresh session or compaction, and every 10 turns) | same |
| old `<context>` snapshots in the stored history (API path / fallback) | 51.5K of 83.4K chars (61%) | stripped on save | stripped on save |

What that means in practice: the subscription path (which serves almost every turn) resumes one Claude Code session,
so each turn's prompt stays in it. Before, every turn appended ~12K tokens of memories that had not changed; ten
turns put ~120K tokens of identical memory copies into the session, which is why it compacted so often and why
old memories kept being "replayed". Now an unchanged memories section is one line.

### Latency (last 7 days, main conversation, from `app_events` turn_start/turn_end)

| turn type | turns | median | p90 | median tool calls |
|---|---|---|---|---|
| owner message | 700 | 22.0 s | 69.6 s | 1 |
| worker event | 707 | 10.4 s | 35.9 s | 0 |
| proactive tick | 154 | 9.9 s | 54.0 s | 1 |

Worker-event turns use no tools in the median case yet take 10 s: that is mostly reading the huge context to decide
on a short DM or NOTHING. After-numbers need the change deployed (not done here, per the task); re-run the query in
`scripts/prompt_audit.py`'s docstring plus the turn-type split described above after a day of traffic.

## Contradictions found (and what was done)

1. **"The first line of every reply is an acknowledgement" vs "reply exactly NOTHING"** (worker events, proactive
   ticks). The model sometimes wrote an ack line plus NOTHING, or NOTHING plus an explanation, which went out as a
   DM. Fixed: the prompt now names the turn types; reply rules apply to the owner's messages; a system input's own
   rules win ("no ack"); both briefs say "No acknowledgement line". Code: `tidy_reply` turns "NOTHING (...)" into
   NOTHING.
2. **Ack-first vs answer-first**: "always acknowledge first" vs "an acknowledgement is not an answer". Turns ended on
   the ack ("Checking the worker list now."). Fixed: the ack is only for when tools come first and is explicitly
   "not the answer"; code still sends unanswered turns back.
3. **Ack-first vs quiet DM** (config `discord.quiet_dm` and memories saying "no ack text, no status lines"): the
   quiet rule is now only about status lines; the ack is part of the reply.
4. **"Act, don't ask" vs "say only what you have checked"**: the act rule ended with "report what you did", which
   read as permission to report what was intended. Fixed: "Acting is not reporting: what you tell the owner follows
   the next rule (only what you checked)".
5. **"Never send a DM or act on anything not tied to the owner's newest message" vs "Proactive: never wait to be
   asked"** (and the config standing rule saying the same). Fixed: the restriction is scoped to old requests found
   only in a compaction summary; this turn's system input counts as a basis to act.
6. **"Every reply: do owed work" vs "answer the question before anything else"**: reordered ("after the owner's
   question is answered, and on every loop tick").
7. **Thread rules vs "ignore every rule about threads"**: in reply-only mode (the live setting) the prompt carried a
   long STANDING RULE about Discord threads and then a paragraph telling the model to ignore it. Fixed: the thread
   rules are only included when Discord threads exist.
8. **Events brief "ask each open question once" vs memory "agent questions I can answer myself must not appear"**:
   the brief now says to answer questions memory or a quick check settles.
9. **Briefs vs availability**: the proactive/event briefs said "tell the owner" with no mention of a quiet
   directive; they now point at the availability line.
10. **Memories contradicting each other**, all shown every turn: the ack/typing-indicator series (8 rows, each
    "supersedes" or "clarifies" the last), the thread series vs "Discord is retired", contact rules ("call anytime"
    vs "DM only" vs "mentions only"), autonomy grants vs "vital vault items need OK" (config standing rule) vs a
    full vault grant, two licences for one project, "tmux session X is not used" vs config standing rules about
    that same session's bridge. Fixed in code where the rows say so: a row another row supersedes / overrides /
    replaces is hidden (24 rows), and only the directive in effect is shown (1 of 21).

## Stale rules and duplicated memories

- 21 availability directives rode along every turn; 20 were open-ended one-offs long superseded by a later "back"
  or "going to bed". Now only the one in effect, scheduled ones and recurring rules are shown.
- 24 memories are explicitly superseded by a later one; hidden.
- Old project facts and notes (weeks old, per-project decisions) are now shown only when the turn mentions the
  project (two distinctive words in common, or one in a short message); the newest 3 days always.
- Rules now enforced in code, cut to one line in the prompt: auto-ack for slow tools, background job detach,
  promise capture, answer-first nudge, fact-check nudge, thread audit, vague-duration handling.
- **Not changed (live data / private config, needs the owner):**
  - Config standing rules 4 and 5 (a renamed project's tmux bridge) contradict a newer memory saying that session
    is no longer used; rule 6 (vital vault items need OK) contradicts a standing full vault grant. Suggest removing
    rules 4-5 and rewording 6 in `config.yaml`.
  - About 20 prefs from the Discord-thread era (receipt indicators, thread naming, thread audits, @mentions) are
    obsolete since the app became the main channel; they are prefs, so they are still always shown. Suggest
    `memory action=forget` on them (ids are in the audit's working notes, not in this public file).

## Context-free and unverified output (regression set)

`tests/test_prompt_regressions.py` holds real past outputs from the archive (genericized):

- replies opening with the owner's name (7 in the last 6000 replies, after two explicit requests): stripped by
  `tidy_reply`;
- bare worker ids ("w3d7d") and the code's own `"Done."` fallback when a turn said nothing (both `Brain._turn` and
  `sub_brain.turn` returned "Done." for an empty or echo-blocked reply): now nothing is sent;
- "NOTHING (explanation)" leaking as a DM;
- "The keyring is fixed and unlocked" after a check that did not look at the keyring (fact-check must catch it);
- an ack line as the whole answer to a question;
- stale directives, superseded memories and old project facts in context; `<context>` snapshots in stored
  history; memories re-sent to a resumed session; the prompt's own contradictions 1, 4, 5, 6, 7 above.

## Files

- `aetheris/ctxmem.py` (new): memory selection per turn and the resend-only-on-change rule.
- `aetheris/brain.py`: `turn_kind`, `context_block(where, text, session)`, `strip_context` on save, `tidy_reply`,
  no "Done." fallback.
- `aetheris/sub_brain.py`: passes the turn text and session, resets on fresh session / compaction, mirrors
  history without the snapshot, tidies the reply.
- `aetheris/prompts.py`: turn types, scoped ack, deduplicated and reconciled rules, thread rules only with threads.
- `scripts/prompt_audit.py`: the measurement.
