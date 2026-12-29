"""Settings.

Two files, both outside the code:
- config.yaml: who the owner is, the persona, machines, features. Nothing secret.
  Looked up at $AETHERIS_CONFIG, then ~/.config/aetheris/config.yaml, then ./config.yaml.
- .env: secrets only (API keys, tokens, Discord IDs), as KEY=VALUE lines, chmod 600.
  Looked up at $AETHERIS_ENV, then ~/.config/aetheris/aetheris.env, then ./.env.

Precedence: built-in DEFAULTS < config.yaml < environment variables (see ENV_OVERRIDES).
Nothing owner-specific lives in the code: a fresh clone runs with only these two files.
CLI for shell scripts: `python -m aetheris.config get deploy.target` prints one value.
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

HOME = Path.home()

DEFAULT_VITAL = (r"\b(bank|credit|card|paypal|venmo|stripe|coinbase|crypto|wallet|monero|ssn|passport|license|"
                 r"tax|irs|proton|gmail|google|apple|microsoft|outlook|icloud|recovery|seed|mnemonic|"
                 r"private key)\b")

DEFAULTS: dict = {
    "assistant": {
        "name": "Aetheris",
        "full_name": "Aetheris Orchestrator",
        "persona": ("a calm, dry, capable British butler-engineer: brief, warm, a little wry, never fawning"),
        "wake_word": "aetheris",
    },
    "owner": {
        "name": "the owner",
        "full_name": "",
        "timezone": "America/Los_Angeles",
        "about": "",
    },
    # Free text about the owner's machines and services, and extra standing rules. Both go into the
    # system prompt verbatim ({owner}, {name}, {workstation} are substituted).
    "environment": {"description": "", "standing_rules": []},
    "discord": {
        "enabled": True,               # false = headless: no Discord at all, the app is the only surface
        "mode": "full",                # reply_only = the app is the main channel: Discord DMs only answer the owner's
                                       # own DMs; no proactive DM, no project threads, no Aetheris channels
        "cleanup_extra_channels": [],  # archive action=discord_cleanup also removes these channel names (bridges)
        "category": "Aetheris",
        "channels": {"projects": "projects", "audit": "audit"},  # the owner DM is the main chat surface
        "voice_channel": "Aetheris Voice",
        "bridged_channels": [],        # channel ids owned by another bridge: only wake-word messages reach the brain
        "quiet_dm": True,              # DM: typing indicator only, no status lines or reactions
        "typing_every": 8,             # DM: re-trigger the typing indicator this often (seconds, < 10)
        "typing_cap_seconds": 10800,   # safety cap on one typing keepalive
        "dm_dedupe_seconds": 120,      # safety net: a (near-)identical delivery to the owner this soon is dropped
        # Worker output (text, tool lines, notes, questions) goes to a project thread only once the owner opened it
        # (wrote there, a planner thread, or workers action=watch). true = always post it in the thread.
        "relay_worker_text": False,
    },
    # Discord identity, applied on startup when changed: username / nickname text, avatar / server_icon = image
    # path or https URL. Empty = leave as is.
    "branding": {"username": "", "nickname": None, "avatar": "", "server_icon": ""},
    "models": {"brain": "claude-sonnet-5-5", "small": "claude-haiku-5-5", "effort": "low", "max_tool_rounds": 14},
    "brain": {"compact_messages": 200, "compact_chars": 250_000, "compact_keep": 16, "compact_model": "",
              "backend": "api",          # subscription = brain turns on the owner's Claude subscription (Agent SDK)
              "fallback_to_api": True,   # subscription unavailable (usage limit, auth) -> the API, within its cap
              "subscription_model": "", "claude_cli": "",
              "subscription_host": "",   # run the brain's Claude Code on this ssh host (its subscription login)
              "voice_model": "", "voice_session_tokens": 50000, "precompact_tokens": 120000,
              # worker-event/proactive turns in their own lane + side session (never queue an owner message)
              "background_lane": True,
              # turn watchdog: app status 'Still working on: X' after status_after_s (checked every watchdog_s);
              # a turn longer than slow_turn_s is logged/audited once
              "status_after_s": 10, "watchdog_s": 5, "slow_turn_s": 120,
              # the full memories block goes into a Claude Code session only when it changed, on a fresh session,
              # and at least every context_full_every turns (otherwise a one-line 'unchanged' stub)
              "context_full_every": 10,
              # owner turns: no guard resend (fact-check/answer nudge) once the turn has run this long; the
              # fact-check labels the claim instead of resending owner turns (fact_check_resend_owner)
              "nudge_deadline_s": 45, "fact_check_resend_owner": False},
    "budget": {"daily_usd": 5.0, "monthly_usd": 50.0},
    # Worker briefs: every task given to a worker carries a "Time budget: N min" line (aetheris/prompts.py). The
    # orchestrator picks N by size (small file/doc/fix 10-20, feature 30-60, big build up to max_minutes);
    # default_minutes when it can't tell or a task has none.
    "briefs": {"default_minutes": 20, "max_minutes": 90},
    "workers": {
        "host": "",                    # ssh alias of the machine that runs Claude Code workers; "" = this one
        "host_label": "the workstation",
        "remote_dir": "~/aetheris",      # Aetheris checkout on the worker host (its venv runs the worker MCP)
        "claude_bin": "~/.local/bin/claude",
        "model": "opus",
        "project_roots": ["~", "~/Projects"],
        "new_project_root": "~/Projects",
        "idle_suspend_minutes": 30,
        "builder_notes": "",           # appended to every builder's system prompt
        # failover: when `host` stops answering, workers move to this standby (it holds an aetheris.mirror copy)
        "standby": {"host": "", "remote_dir": "", "limits": {}, "id": "standby", "primary_id": "", "probe_s": 60,
                    "probe_timeout_s": 45, "fail_after": 3, "failback_after_s": 0, "failback_probes": 2, "drain_max_s": 180,
                    "pull_timeout_s": 3600},
        "desktop_mcp": {"enabled": False, "name": "desktop", "command": "", "args": [], "notes": ""},
        # detached = each agent runs on its host under a transient systemd --user unit (else setsid), its input a
        # FIFO and its output a file; the ssh link only attaches to it, so a dropped link (or a restart of the
        # orchestrator) no longer ends the agent: it re-attaches where it left off (aetheris.agent_runner)
        "detached": True,
        "ssh_keepalive_s": 15, "ssh_keepalive_count": 4,   # ssh ServerAliveInterval / ServerAliveCountMax
        "reattach_minutes": 30,        # keep re-attaching a detached agent whose link dropped this long
        # capacity: at most max_agents live agent processes; new ones start in waves of wave_size per
        # wave_seconds, and none while the host's load per CPU or memory use is over these limits
        "max_agents": 20, "max_agents_standby": 8, "wave_size": 4, "wave_seconds": 60, "reattach_parallel": 4,
        "max_load_per_cpu": 0.85, "max_mem_percent": 85, "capacity_wait_minutes": 20,
        "admit_min_mem_gb": 8, "admit_hard_max_agents": 32,
        "backend": "sdk",              # sdk only: the Claude Agent SDK in the detached runtime (the claude -p CLI is gone)
        # every worker host's Claude login (aetheris.worker_hosts, run by the proactive audit): checked every
        # login_check_minutes with `claude auth status`; missing/expired = an urgent event, at most every login_alert_hours
        "login_check": True, "login_check_minutes": 30, "login_alert_hours": 6,
        # per-agent limits on the worker host (aetheris.agent_runner, deploy/aetheris-agents.slice): every agent unit
        # runs in the user slice aetheris-agents.slice (all agents together: slice_*; RAM shares, a CPUWeight below
        # the desktop's 100, CPUQuota = slice_cpu_quota_percent x cores) with its own MemoryMax/TasksMax/CPUWeight
        "limits": {"enabled": True, "memory_max": "12G", "tasks_max": 2048, "cpu_weight": 50,
                   "slice_memory_high": "70%", "slice_memory_max": "80%", "slice_tasks_max": 16384,
                   "slice_cpu_weight": 50, "slice_cpu_quota_percent": 80},
        # the agent hosts are scanned for the processes that really run (aetheris.procscan): Stop all, and the
        # records resync at startup and every resync_s (live units adopted, orphans killed, dead records closed)
        "scan_timeout_s": 10, "resync_s": 300,
        # more worker hosts (aetheris.placement): id -> {target: ssh target, remote_dir: Aetheris checkout there
        # (with .venv), home: worker user's home (default: parent of an absolute remote_dir), label, max_agents,
        # auto: eligible for automatic placement, enabled}. Never the failover standby (the mirror overwrites it).
        "hosts": {},
        # mode: pinned = new agents start on the default host unless a host is named | auto = the reachable host
        # with the most headroom that holds the repo | classify (recommended with a second host) = heavy work
        # (GPU, display, Android SDK/emulators, Unreal/Blender, local hardware) on the default host, the rest on
        # light_host ("" = the first enabled auto host), falling back to the default host when it can't.
        # projects: project name -> host id | heavy | light (overrides the classifier; a repo's .aetheris-host file
        # does the same). default_id names workers.host. Moves (workers action=move) copy the session and the
        # repo; tree_exclude = rebuildable folders a full tree copy leaves out
        "placement": {"mode": "pinned", "balance": True, "default_id": "main", "light_host": "", "rebalance_on_resume": True, "projects": {},
                      "transfer_timeout_s": 3600, "verify_seconds": 20,
                      "tree_exclude": ["node_modules", ".venv", "venv", "__pycache__", "*.pyc", ".gradle", ".next"]},
    },
    # heavy-process lanes on every worker host (aetheris.lanes, deploy/aetheris-lanes.service): agents' heavy jobs
    # run in capped user slices aetheris-lane-<lane>.slice under aetheris.slice (low CPU weight, memory caps), at
    # most `cap` at once per lane (and groups.<g> across lanes sharing group g); over a cap the newest extra agent
    # job is SIGSTOPped until a slot frees (lanes with queue: false are only capped by their slice). match: "EXE"
    # or "EXE ARG" globs on the program's name and an argument's basename; companions go to the lane, never count.
    # The owner's own processes are never touched. A worker host's ~/.config/aetheris/lanes.json overrides this.
    "lanes": {
        "enabled": True, "interval_s": 10,
        "move": True,                  # move agents' heavy jobs into their lane slice (a scope per job)
        "queue": True,                 # SIGSTOP the newest job over a cap, SIGCONT it when a slot frees
        "bind_to_agent": True,         # a moved job ends with its agent's unit (as it did inside it)
        "count_foreign": False,        # true = the owner's own heavy processes count against the caps too
        "idle_cpu_percent": 3, "idle_s": 120,   # a job this idle this long lends its slot (an idle daemon)
        # aetheris-lane.slice, the parent of every lane: CPUWeight 10 vs the agents' 50 and the desktop's 100
        "parent": {"cpu_weight": 10, "io_weight": 10, "memory_high": "50%", "memory_max": "60%"},
        "groups": {"3d": 1},
        "lanes": {
            "emulator": {"cap": 1, "match": ["emulator", "emulator64-*", "qemu-system-*"],
                         "companions": ["netsimd"], "memory_high": "12G", "memory_max": "16G"},
            "unreal": {"cap": 1, "group": "3d", "match": ["UnrealEditor*", "UE4Editor*", "UE5Editor*"],
                       "memory_high": "24G", "memory_max": "32G"},
            "blender": {"cap": 1, "group": "3d", "match": ["blender"], "memory_high": "12G", "memory_max": "16G"},
            # queue off: a stopped daemon makes the Gradle client time out (or start yet another daemon)
            "gradle": {"cap": 2, "queue": False, "bind_to_agent": False, "match": ["java *GradleDaemon"],
                       "companions": ["java *KotlinCompileDaemon"], "memory_high": "12G", "memory_max": "16G"},
            "java_server": {"cap": 1, "match": ["java server.jar", "java *minecraft*server*.jar"],
                            "memory_high": "6G", "memory_max": "8G"},
            # queue off: a stopped browser makes Playwright/Puppeteer time out its launch
            "browser": {"cap": 2, "queue": False,
                        "match": ["chromium*", "chrome", "google-chrome*", "brave", "brave-browser*",
                                  "headless_shell", "chrome-headless-shell"],
                        "memory_high": "6G", "memory_max": "8G"},
        },
    },
    "api": {"host": "127.0.0.1", "port": 8787, "worker_url": "", "control_port": 8788},
    # The app (Android + web, github.com/0xnullsect0r/aetheris-app): /app/v1/* on the API above, enabled by
    # AETHERIS_APP_TOKEN in .env. Events are kept retention_days; stream_thinking asks the API for summarized
    # thinking so the app can show it.
    "app": {"retention_days": 90, "stream_thinking": True},
    # guests in agent threads (groups.py, docs/groups.md): hook = every worker session gets the guest-turn PreToolUse
    # hook; wake_secrets = per AI address, Pass refs of its routine token and fire URL (wake_secrets.py);
    # full_history = only read by scripts/migrate_rooms_to_threads.py (old group ids whose guests saw everything;
    # now each guest snapshot's full_history)
    "groups": {"hook": True, "wake_secrets": {}, "full_history": []},
    "behaviour": {
        "act_first": True,             # hard rule: fix/do it and report after; ask only for money or the irreversible
        "fact_check": True,            # hard rule in the prompt + code: unchecked status claims are sent back to verify
        "fact_check_rule": "",         # optional replacement text for that rule (empty = the built-in one)
        "background_dm_window_minutes": 30,   # chat hygiene: at most one background summary per window (aetheris.hygiene)
        "ack_first": True,             # the first line of a reply says what is about to happen
        "auto_ack_tools": True,        # code: a slow tool call with no text from the model gets an automatic line
        "slow_tools": ["ssh", "run_shell", "pass", "proxmox", "workers", "self_evolve", "web_search"],
        "background_inline_seconds": 20,
        "redact_outbound": True,       # scrub secret-looking strings from everything sent to Discord
        "one_agent_per_repo": True,
        "autoanswer_from_memory": True,
        "question_triage": True,
        "answer_questions": True,      # code: a turn with an owner question can't end on acknowledgements only       # worker questions: answered by the assistant unless owner-only
        "question_redeliver_minutes": 30,
        "question_redeliver_max": 3,
    },
    # the owner's Stop button (aetheris.hold): from_directives = an active directive that says "stop everything" /
    # "no worker starts" also holds; allow_events = crash/failover events still reach the owner while on hold
    "hold": {"from_directives": True, "allow_events": True},
    # the owner's messages (aetheris.inbox): every message gets an instant ack from code; messages that arrive
    # while a reply is being written are queued and answered together in one reply (or at once with Read now);
    # preempt_background = an owner message interrupts a background turn (worker events, the proactive loop)
    # The owner's newest message preempts everything (preempt_owner_turns): the running reply is interrupted and
    # re-read together with the new message; a cancelled turn's CLI is killed after preempt_kill_after_s.
    "inbox": {"enabled": True, "ack": True, "preempt_background": True, "preempt_owner_turns": True,
              "preempt_kill_after_s": 2},
    # brain tool calls that take longer than background_after_s go on as a background job (the reply goes on)
    # force_background: no exemptions, every call still running after background_after_s becomes a job (the
    # never_background list only applies with force_background off). max_inline_per_turn: after this many tool
    # calls in one turn, further calls go to the background at once (a turn can't run 30 calls in the foreground).
    "tools": {"background_after_s": 5, "never_background": ["memory", "notify", "job_status"],
              "force_background": True, "max_inline_per_turn": 8},
    # plain-language events to the owner when agents exit unexpectedly or a host fails over, batched
    "events": {"enabled": True, "batch_seconds": 45, "max_per_hour": 12},
    # stall detector (aetheris.stall), every audit tick: a working agent silent this long is diagnosed and handled
    "stall": {"enabled": True, "minutes": 15, "busy_cpu_percent": 5, "progress_cpu_seconds": 30,
              "overload_per_cpu": 2.0, "scan_timeout_seconds": 40, "report": True,
              "lanes_state": "~/.cache/aetheris-lanes/state.json", "reattach_header_seconds": 120,
              "reattach_wait_seconds": 20},
    "proactive": {
        "enabled": True,
        "tick_minutes": 10,
        "startup_delay_seconds": 90,
        "probe_hosts": [],             # ssh host aliases probed each tick (alert on change)
        "quiet_hosts": [],             # probed and reported, never alerted (e.g. a laptop)
        "mass_stop_min": 3,
        "resume_max": 3,
        "resume_window_hours": 6,
        # automatic resumes (aetheris.resume_policy): cap on live agents, per-tick waves, per-project backoff,
        # focus list; overridable at runtime by the brain (workers tool: focus / resume_policy)
        "resume": {"max_concurrent": 6, "wave_size": 2, "backoff_minutes": 10, "backoff_max_minutes": 360,
                   "only_projects": []},
        "digest_repeat_hours": 6,
        "load_alert_factor": 2.0,
        "command_timeout_seconds": 25,  # host probe: a trivial command may take this long (retried once)
        "down_ticks": 3,               # consecutive failed TCP connects before a host counts as down
        "slow_alert_minutes": 30,      # reachable but commands time out: alert only after this long
        "nudge_idle_minutes": 20,      # an unfinished, non-waiting project idle this long gets its worker restarted
        "orphan_grace_minutes": 45,    # a session orphaned by a restart may finish alone this long, then is resumed
        "orphan_quiet_minutes": 10,    # ...but its session log quiet this long means nothing runs in it: resume now
        "verify_seconds": 8,           # after a (re)start, check the worker process is really alive this much later
        "stale_alert_minutes": 20,     # watchdog: the loop not ticking this long raises an alert and restarts it
        "judgement_wait_seconds": 120,  # wait this long for a busy main conversation before deferring the review
        "retry_seconds": 90,           # a deferred review is retried this soon, not a whole tick later
        "add_owner_to_threads": True,
        "external_agents": [],         # agent sessions outside the worker system that also get a thread:
                                       # [{name, project, tmux}] (thread kept while the tmux session exists)
        "thread_audit_ignore": [],
        "stall_minutes": 20,           # a working agent with no activity this long is flagged as stalled
        "progress_minutes": 30,        # one silent progress line in a working agent's thread this often     # thread or parent-channel ids the thread audit skips (e.g. bridged channels)  # make sure the owner is a member of every live project thread (else hidden)
    },
    "promises": {"capture": True, "stale_minutes": 30, "nag_every_minutes": 60, "escalate_after_nags": 2,
                 "dedupe_window_minutes": 240, "dedupe_similarity": 0.5, "link_workers": True,
                 "vague_expire_hours": 6, "cleanup_on_startup": True},
    "memory": {"note_default_ttl_hours": 72, "max_in_context": 60},
    "threads": {
        "idle_hours": 12,
        "stopped_hours": 0.5,
        "archive_dir": "~/archive/threads",
        "families": [],                # [{pattern: regex, key: slug, title: "Display Name"}]
    },
    "voice": {
        "enabled": True,
        "tts_provider": "kokoro",      # kokoro (free, local) | elevenlabs (ELEVENLABS_API_KEY)
        "tts_voice": "bm_george",      # Kokoro voice
        "elevenlabs": {"voice_id": "JBFqnCBsd6RMkjVDRZzb", "model": "eleven_flash_v2_5", "voice_settings": {},
                       "stt_model": "scribe_v1"},
        "stt_provider": "faster-whisper",  # faster-whisper (free, local) | deepgram (DEEPGRAM_API_KEY) | openai (OPENAI_API_KEY)
                                           # | elevenlabs (Scribe, ELEVENLABS_API_KEY)
        "stt_model": "small.en",       # faster-whisper model
        "deepgram": {"model": "nova-3"},
        "openai": {"model": "gpt-4o-mini-transcribe"},
        "language": "en",
        "stt_cleanup": False,          # Wispr Flow-style dictation polish of transcripts with the small model
        "fallback_local": True,        # an API provider that fails falls back to the local engine
        "greeting": "Hello, {owner}. I'm listening.",
    },
    "ssh": {"enabled": False, "key": "~/.ssh/aetheris_master", "hosts": {}},
    "proxmox": {"enabled": False, "description": "", "verify_tls": False, "self_vmid": None},
    "sunshine": {"enabled": False, "api_url": "https://localhost:47990", "user": "sunshine",
                 "password_file": "~/.config/sunshine/password.txt",
                 "units": ["app-dev.lizardbyte.app.Sunshine", "sunshine"]},
    "secrets_vault": {"provider": "none", "env_file": "~/.config/aetheris/pass.env", "vital_pattern": DEFAULT_VITAL,
                      "local": False,    # True: pass-cli runs on the brain's host, not the worker host
                      "write_notes": ""},  # how agents write to the vault (told to the brain and every builder)
    "monitors": {"enabled": True, "interval_minutes": 15, "sites": {}, "disks": {}},
    "community_watch": {
        "enabled": False,
        "guild_id": 0,
        "guild_name_regex": "",
        "name": "community",
        "description": "a Discord community",
        "project": "",
        "repo": "",
        "reports_dir": "~/Projects/community-reports",
        "max_per_hour": 3,
        "max_classify_per_day": 400,
        "budget_fraction": 0.8,
        "keyword_regex": "",
        "strong_regex": "",
        "builder_rules": [],
    },
    "self_evolve": {"enabled": False, "repo": "~/aetheris-src", "deploy_command": "bash deploy/self-deploy.sh",
                    "notes": ""},
    "recall": {"enabled": True, "remote_export": True, "threads": 4},
    "selfcheck": {"enabled": True, "hour": 3},
    "verify": {"screenshot_cmd": ""},   # verify_threads: a command on the worker host that screenshots the live
                                        # desktop showing Discord and prints the image path ("" = API check only)
    "deploy": {"target": "", "api_url": "", "wait_seconds": 900, "unit": "aetheris", "wait_for_workers_minutes": 2,
               "memory_high": "", "memory_max": "", "tasks_max": ""},
    # the control service (python -m aetheris.control_service): Stop/Stop all even when the brain is hung, and a
    # watchdog that restarts a brain whose /health keeps failing
    "control": {"watchdog": True, "watchdog_seconds": 15, "watchdog_fails": 4,
                "watchdog_cpu_percent": 90, "startup_grace_seconds": 120,
                "watchdog_loop_window_seconds": 1800, "watchdog_loop_max": 3,
                "watchdog_hot_fails": 3, "watchdog_window_seconds": 1800, "watchdog_max_restarts": 3},
    # Continuous copy of the worker host's sessions, repos and state onto a standby host (python -m aetheris.mirror,
    # run on the worker host by deploy/aetheris-mirror.timer). dest: ssh target; dest_root: prefix on the
    # destination ("" = same absolute paths). Repos over full_repo_max_mb are copied as work in progress only.
    "mirror": {"enabled": False, "dest": "", "dest_root": "", "host_id": "", "remote_ionice": True,
               "bwlimit_kbps": 30000,
               "state_paths": ["~/.claude", "~/.claude.json", "~/.config/gh", "~/.gitconfig", "~/.config/git",
                               "~/.ssh"],
               # OAuth logins with rotating refresh tokens: two hosts sharing one would log each other out (give
               # the standby its own login, e.g. CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`)
               "state_exclude": [".credentials.json"],
               "repo_roots": [], "extra_repos": [], "skip_repos": [],
               "exclude": ["node_modules", ".gradle", "build", "dist", ".next", "target", ".venv", "venv",
                           "__pycache__", "Intermediate", "Binaries", "DerivedDataCache", "Saved", "obj",
                           ".cache", "*.pyc", ".DS_Store"],
               "max_file_mb": 50, "full_repo_max_mb": 2048,
               # end this host's workers after this long cut off from dest (0 = never); keep it below the
               # standby's failover delay (workers.standby: fail_after x probe_s) so two copies never run
               "dest_alt": [],                 # other addresses of the same destination, tried when dest fails
               "item_timeout_minutes": 360,    # one repo/state path; a slow first copy continues next pass
               "fence_after_s": 150,
               # state paths holding live databases (browser profiles): snapshotted locally before sending
               "snapshot_paths": [],
               # excluded paths the destination must keep (carried by another job, e.g. a slow bulk copy)
               "protect": []},
    # Weekly subscription usage governor (aetheris/governor.py): paces the owner's Claude week so it lasts.
    "governor": {"enabled": False, "refresh_minutes": 10, "burst_points": 5,
                 "thresholds": {"yellow": 1.0, "orange": 1.3, "red": 1.6, "red_total": 100},
                 "max_running": {"green": 60, "yellow": 40, "orange": 20, "red": 10},   # agents running per level
                 "policies": {},            # per level overrides of governor.DEFAULT_POLICIES
                 "priority_projects": [],   # ORDERED: first = most important (throttled last)
                 "throttle_order": []},     # the rest: first = throttled first
    # No suspended limbo (aetheris/limbo.py): every open project runs, is archived (done, verified) or waits on the
    # owner; the proactive loop enforces it deterministically every tick.
    "share": {"enabled": False, "url": "", "command": "share-launch", "token_ref": "", "default_visibility": "unlisted",
              "timeout_seconds": 600},
    "home_assistant": {"enabled": False, "url": "", "lan_url": "", "token_ref": "", "timeout_seconds": 20,
                       "max_chars": 4000, "max_lines": 60},
    "devices": {"enabled": True, "consent_timeout_s": 300, "output_max_chars": 12000, "ping_seconds": 15},
    # Two states only (aetheris/runstate.py): every project is running or archived; the only reasons an agent
    # may not run are the owner's pause/hold, compute headroom and the weekly budget pace. Enforced every tick.
    "runstate": {"enabled": True, "auto_answer_minutes": 10, "revive_under_pace": False,
                 "compute_never_waits": True, "budget_never_waits": True, "approval_open_days": 14,
                 "scheduled": {},   # project -> {timer, target}: a timer-driven job counts as running while active
                 "kinds": {},       # project -> one-time | product | watcher | standing (aetheris/verdict.py)
                 "one_time_standing_archive": "",   # the owner's words: verified one-time jobs are archived
                 "throttle": False, "throttle_factor": 1.5, "throttle_mem_margin": 8, "throttle_min_run_s": 120,
                 "spare_work": False, "spare_margin_points": 2, "spare_max_checks": 4, "spare_max_age_days": 30,
                 "never_restart": []},   # projects the loop never restores by itself (scrapped, given up, on hold)
    # Status watchdog (aetheris/watchdog.py, plain code): flags projects that are not working, wakes the brain
    "watchdog": {"enabled": True, "interval_minutes": 5, "persist_checks": 2, "flap_count": 3,
                 "flap_window_minutes": 30, "flap_log": "",
                 "http_probes": [], "probe_minutes": 1},
    "limbo": {"enabled": True, "idle_minutes": 5, "resume_cap": 8, "window_hours": 6, "cooldown_minutes": 30,
              "head_max_age_days": 0, "exempt_projects": [], "live_urls": {}, "pinned_projects": []},
    "storage": {"legacy_renames": {"tables": {}, "kv_prefixes": {}}},
}

# env var -> (dotted key, type). Kept so existing .env files keep working.
ENV_OVERRIDES = {
    "AETHERIS_TZ": ("owner.timezone", str),
    "AETHERIS_BRAIN_MODEL": ("models.brain", str),
    "AETHERIS_SMALL_MODEL": ("models.small", str),
    "AETHERIS_DAILY_CAP_USD": ("budget.daily_usd", float),
    "AETHERIS_MONTHLY_CAP_USD": ("budget.monthly_usd", float),
    "AETHERIS_CLAUDE_BIN": ("workers.claude_bin", str),
    "AETHERIS_WORKER_MODEL": ("workers.model", str),
    "AETHERIS_WORKER_HOST": ("workers.host", str),
    "AETHERIS_REMOTE_DIR": ("workers.remote_dir", str),
    "AETHERIS_API_HOST": ("api.host", str),
    "AETHERIS_API_PORT": ("api.port", int),
    "AETHERIS_WORKER_API_URL": ("api.worker_url", str),
    "AETHERIS_VOICE": ("voice.enabled", lambda v: v == "1" or v.lower() == "true"),
    "AETHERIS_TTS_VOICE": ("voice.tts_voice", str),
    "AETHERIS_STT_MODEL": ("voice.stt_model", str),
    "AETHERIS_TTS_PROVIDER": ("voice.tts_provider", str),
    "AETHERIS_STT_PROVIDER": ("voice.stt_provider", str),
    "AETHERIS_IGNORE_CHANNELS": ("discord.bridged_channels", lambda v: [int(x) for x in v.split(",") if x.strip()]),
    "AETHERIS_ARCHIVE": ("threads.archive_dir", str),
    "AETHERIS_THREAD_IDLE_HOURS": ("threads.idle_hours", float),
    "AETHERIS_THREAD_STOPPED_HOURS": ("threads.stopped_hours", float),
    "AETHERIS_RECALL_THREADS": ("recall.threads", int),
    "AETHERIS_DEPLOY_TARGET": ("deploy.target", str),
    "AETHERIS_DISCORD": ("discord.enabled", lambda v: v == "1" or v.lower() == "true"),
}


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k.strip().removeprefix("export "), v)


def _first(explicit: str | None, *defaults) -> Path:
    """An explicitly given path is used as-is (even if missing); else the first default that exists, else the
    first default."""
    if explicit:
        return Path(explicit).expanduser()
    for p in defaults:
        if Path(p).expanduser().exists():
            return Path(p).expanduser()
    return Path(defaults[0]).expanduser()


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _set(d: dict, dotted: str, value) -> None:
    *path, last = dotted.split(".")
    for p in path:
        d = d.setdefault(p, {})
    d[last] = value


def load(config_file: Path | None = None) -> dict:
    data: dict = {}
    f = config_file or CONFIG_FILE
    if f and f.exists():
        import yaml
        data = yaml.safe_load(f.read_text()) or {}
        if not isinstance(data, dict):
            raise SystemExit(f"{f}: top level must be a mapping")
    merged = _merge(DEFAULTS, data)
    for env, (key, typ) in ENV_OVERRIDES.items():
        if os.environ.get(env, "") != "":
            _set(merged, key, typ(os.environ[env]))
    return merged


ENV_FILE = _first(os.environ.get("AETHERIS_ENV"), HOME / ".config/aetheris/aetheris.env", Path.cwd() / ".env")
_load_env(ENV_FILE)
CONFIG_FILE = _first(os.environ.get("AETHERIS_CONFIG"), HOME / ".config/aetheris/config.yaml",
                     Path.cwd() / "config.yaml")
C: dict = load()


def get(dotted: str, default=None):
    d = C
    for p in dotted.split("."):
        if not isinstance(d, dict) or p not in d:
            return default
        d = d[p]
    return d


def enabled(feature: str) -> bool:
    return bool(get(f"{feature}.enabled", False))


# ---- names used throughout prompts and messages
NAME: str = get("assistant.name")
OWNER: str = get("owner.name")
WORKSTATION: str = get("workers.host_label")


def render(text: str, **extra) -> str:
    """Fill {name}, {owner}, {workstation} (and extra) in config-supplied text; unknown braces stay as-is."""
    vals = {"name": NAME, "owner": OWNER, "Owner": OWNER[:1].upper() + OWNER[1:], "owner_possessive": possessive(OWNER),
            "workstation": WORKSTATION, **extra}

    class _Keep(dict):
        def __missing__(self, k):
            return "{" + k + "}"
    try:
        return (text or "").format_map(_Keep(vals))
    except (ValueError, IndexError):
        return text or ""


def possessive(name: str) -> str:
    return name + ("'" if name.endswith("s") else "'s")


# ---- paths and secrets (secrets come only from the environment / .env)
DATA = Path(os.environ.get("AETHERIS_DATA", HOME / ".local/share/aetheris")).expanduser()
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "aetheris.db"
MODELS = DATA / "models"
WORK = DATA / "work"  # per-worker scratch: mcp configs, logs
WORK.mkdir(parents=True, exist_ok=True)

TZ = ZoneInfo(get("owner.timezone"))

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
BRAIN_MODEL = get("models.brain")
SMALL_MODEL = get("models.small")
DAILY_CAP_USD = float(get("budget.daily_usd"))
MONTHLY_CAP_USD = float(get("budget.monthly_usd"))

# $ per million tokens: input, output, cache read, cache write (5 min)
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
}

DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN", "")
DISCORD_APP_ID = os.environ.get("DISCORD_APP_ID", "")
DISCORD_GUILD_ID = int(os.environ.get("DISCORD_GUILD_ID", "0") or 0)
DISCORD_OWNER_ID = int(os.environ.get("DISCORD_OWNER_ID", "0") or 0)

WORKER_HOST = get("workers.host") or ""
WORKER_MODEL = get("workers.model")

API_HOST = get("api.host")
API_PORT = int(get("api.port"))
API_TOKEN = os.environ.get("AETHERIS_API_TOKEN", "")            # required when API_HOST is not loopback
WORKER_API_URL = get("api.worker_url") or ""                  # how workers reach this API
APP_TOKEN = os.environ.get("AETHERIS_APP_TOKEN", "")            # the app's backend token; unset = app routes 404
DISCORD_ENABLED = bool(get("discord.enabled", True))


def _remote_home(remote_dir: str) -> str:
    """Home directory on the worker host. AETHERIS_REMOTE_HOME wins; else the parent of an absolute remote_dir."""
    if os.environ.get("AETHERIS_REMOTE_HOME"):
        return os.environ["AETHERIS_REMOTE_HOME"]
    if remote_dir.startswith("/"):
        return str(Path(remote_dir).parent)
    return str(HOME)


_rd = get("workers.remote_dir") or "~/aetheris"
REMOTE_HOME = _remote_home(_rd)
REMOTE_AETHERIS_DIR = REMOTE_HOME + _rd[1:] if _rd.startswith("~") else _rd


def work_home() -> str:
    """Home directory on the machine where workers and shell commands run."""
    return REMOTE_HOME if WORKER_HOST else str(HOME)


def expand(p: str) -> str:
    return work_home() + p[1:] if p == "~" or p.startswith("~/") else p


def tilde(p: str) -> str:
    return p.replace(work_home(), "~")


def local(p: str) -> Path:
    """Expand ~ on the brain's own machine."""
    return Path(p).expanduser()


CLAUDE_BIN = get("workers.claude_bin")
if not WORKER_HOST:
    CLAUDE_BIN = str(local(CLAUDE_BIN))

VOICE_ENABLED = bool(get("voice.enabled"))
TTS_VOICE = get("voice.tts_voice")
STT_MODEL = get("voice.stt_model")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "get":
        v = get(argv[1], "")
        print(json.dumps(v) if isinstance(v, (dict, list)) else ("" if v is None else v))
        return 0
    if argv and argv[0] == "show":
        import yaml
        print(f"# config: {CONFIG_FILE} ({'found' if CONFIG_FILE.exists() else 'missing, defaults only'})")
        print(f"# env:    {ENV_FILE} ({'found' if ENV_FILE.exists() else 'missing'})")
        print(yaml.safe_dump(C, sort_keys=False, allow_unicode=True))
        return 0
    if argv and argv[0] == "check":
        return check()
    print("usage: python -m aetheris.config get <dotted.key> | show | check", file=sys.stderr)
    return 2


def check() -> int:
    """Validate the settings a running instance needs; prints problems, returns nonzero if any."""
    problems = []
    need = ["ANTHROPIC_API_KEY"] + (["DISCORD_TOKEN", "DISCORD_GUILD_ID", "DISCORD_OWNER_ID"] if DISCORD_ENABLED
                                    else ["AETHERIS_APP_TOKEN"])
    for k in need:
        if not os.environ.get(k):
            problems.append(f"{k} is not set (in {ENV_FILE})" + ("" if DISCORD_ENABLED or k != "AETHERIS_APP_TOKEN"
                                                                  else ": discord.enabled is false, the app is "
                                                                       "the only way in"))
    try:
        ZoneInfo(get("owner.timezone"))
    except Exception:
        problems.append(f"owner.timezone {get('owner.timezone')!r} is not a valid IANA zone")
    if API_HOST not in ("127.0.0.1", "localhost") and not API_TOKEN:
        problems.append("api.host is not loopback, so AETHERIS_API_TOKEN must be set")
    for name, h in (get("ssh.hosts") or {}).items():
        if not isinstance(h, dict) or not h.get("address"):
            problems.append(f"ssh.hosts.{name} needs at least an address")
    if enabled("community_watch") and not get("community_watch.repo"):
        problems.append("community_watch.enabled needs community_watch.repo")
    for p in problems:
        print("problem:", p)
    if not problems:
        print(f"ok: {NAME} for {OWNER}; config {CONFIG_FILE}; env {ENV_FILE}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
