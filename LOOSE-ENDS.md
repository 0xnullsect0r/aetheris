# LOOSE-ENDS (2026-12-26)

What was closed before the other agents resume, what was not, and why.

## Done

1. **Full test suite on main** (`scripts/test.sh`, each file in its own process, regression replays strict):
   **104 test files, 1245 passed, 0 failed, 0 skipped, 0 xfailed** (this branch; 1244 passed + 1 known-bug xfail before the
   relink fix below).
   On plain main (c21086f) one test failed on the workstation: `test_procscan::test_live_systemd_unit_is_scanned_and_killed_whole`.
   Cause: run from inside an agent, the test's systemd unit inherited that agent's `AETHERIS_WORKER_ID`, so procscan
   counted its untagged processes as the outer agent's. It's test pollution, not a product bug (an agent's own units
   should carry its id). The test now starts the unit with `env -u AETHERIS_WORKER_ID` and passes. CI never saw it
   because CI isn't an agent. A `test_groups` failure on CI (empty JSON body) passed on rerun and passed 8 of 8
   local runs: a flake, still not explained (see "Not done").
2. **App-side Stop fix shipped.** `fix/stop-control` in the app repo was NOT merged (1 commit ahead of main). Its web
   tests passed (254/254, typecheck clean). I merged it into app main and released it as **v0.5.47** through the normal
   path (`v*` tag → `release` workflow: tests, signed APKs, Play bundles to the `alpha` track, `aetheris-web` image,
   GitHub release). Both workflows passed. The live web app runs `aetheris-web:latest` = v0.5.47 (watchtower pulled
   it). Android: the APK is on the GitHub release and the Play alpha track.
3. **Adversarial round on merged main:** the 16 chaos scenarios (floods, Stop with a hung tool, slow/dropped network,
   20 workers, slow reader, token rotation, expired login, SIGKILL/SIGTERM/SIGSTOP, memory cap) ran 3 times each:
   48/48 passed, no flakes. All 39 regression replays passed in strict mode. Failures found and fixed: the procscan
   test pollution above, and the one known bug the suite carried as a strict xfail
   (`test_detached_worker::test_relink_race_dead_header_keeps_offset_and_rc`). After a relink race, a detached
   agent's read position was only in memory (saved at most every 3 s), so a relink or restart re-read the stream from
   0. `_read_stream` now saves the position at every stream end; the test passes, and the xfail is removed.
4. **Reel** (Instagram, a short about four "vibe coding" GitHub repos). I installed yt-dlp with `pip --user`
   (`--break-system-packages` was needed for PEP 668; it only writes to `~/.local`), extracted the audio, and
   transcribed it with faster-whisper small.en.
   It recommends:
   - **gstack** (Garry Tan): Claude Code as an agentic engineering team: review, QA, PRs that carry their own evidence.
   - **pstack** (cursor/plugins): keep AI slop out; push only high-quality code.
   - **mattpocock/skills**: a library of engineering-habit skills.
   - **Karpathy's LLM Wiki**: the AI builds and maintains a persistent project wiki to keep context.

   Applied (safe: prompt text only, no third-party code), in the BUILDER prompt (`aetheris/prompts.py`):
   - from gstack: "Done means shown, not said": a done/fixed report names the check that was run and what it showed.
   - from pstack: before each commit, read your own diff once as a reviewer (no debug prints, dead code,
     speculative abstractions, unrelated edits).

## Not done, and why

- **Not deployed.** The relink fix and the builder-prompt rules are on main but not on the brain: a restart would
  cut off the agents the owner is about to resume. They ship with the next `deploy/self-deploy.sh` (it waits for idle and
  rolls back on its own).

- **Installing gstack / pstack / mattpocock/skills into the workers.** That is third-party code and prompts running
  with the owner's full authority in every agent session (a supply-chain decision). It needs a review of each repo and the owner's
  OK. Only the ideas were taken.
- **Karpathy-style LLM Wiki per project.** Aetheris already has long-term recall (recall.db) and memories. A
  per-project wiki that builders keep up to date (a `docs/WIKI.md` that every builder reads first and updates last)
  is a design change to the worker workflow and the briefs. It's worth a planner task, not a side edit.
- **The `test_groups` CI flake** (JSONDecodeError on an empty body in
  `test_without_the_token_nothing_is_sent_and_the_log_names_no_secret`). It passed on rerun and 8 of 8 local runs,
  so it couldn't be reproduced. Probably a wake task from an earlier test racing the patched `_post`. Left
  for a focused look if it recurs.
- **The v0.5.47 Play release** is on the closed `alpha` track only; promoting it beyond alpha is the owner's call in the
  Play Console.
