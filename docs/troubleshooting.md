# Troubleshooting

Start with the logs and the brain's own view:

```sh
systemctl --user is-active aetheris          # a *user* unit; plain `systemctl` checks the system scope and says inactive
journalctl --user -u aetheris -f
.venv/bin/python -m aetheris.config check    # both files valid? features configured?
.venv/bin/python -m aetheris.selftest        # offline probes of every tool (add --live to touch real hosts)
```

In chat, `workers action=audit` (or "run the audit") runs the proactive audit now and returns what needs attention.

| Symptom | Likely cause | Fix |
|---|---|---|
| The service "isn't running" but replies arrive | you checked the system scope | `systemctl --user is-active aetheris` |
| Startup fails with an API 400 about tools | more than 20 strict tools or 16 union-typed parameters | `brain.py` asserts this at import; disable a feature or group actions into one tool |
| The app shows nothing / 404 on `/app/v1` | `AETHERIS_APP_TOKEN` unset on the orchestrator, or different on the web server | set the same token on both, restart |
| 401 from the API for workers | `AETHERIS_API_TOKEN` missing or different on the worker host's MCP | it is passed to workers automatically; check the env file on the brain host |
| Workers never start ("ssh: ...") | the brain host can't ssh to `workers.host` non-interactively | `ssh <host> true` as the service user; fix keys and `~/.ssh/config` |
| Workers start but stop at once | Claude Code not logged in on the worker host, or usage limit | run `claude` there once; check the usage governor (`workers action=budget text=status`) |
| A project keeps getting "continue" | the limbo rule sees it as unfinished and idle | finish it, archive it (`workers action=mark text=done`), or mark it waiting; `limbo.exempt_projects` |
| Agents queued, nothing runs | usage governor at orange/red, or a failback in progress | `workers action=budget text=status`; `GET /busy`; priority projects keep running |
| Deploy waits forever at "idle: true" | `idle` counts only brain turns; worker turns hold the restart up to `deploy.wait_for_workers_minutes` | `GET /busy` lists `restart_waits_for_workers`; the restart happens when they finish or the wait ends |
| Proton Pass: "isn't connected" | agent token missing or session broken | run `bash deploy/pass-setup.sh` again on the pass host; sessions self-heal otherwise. Don't run `pass-cli` by hand without `PROTON_PASS_KEY_PROVIDER=fs`, it logs the session out |
| Home Assistant actions missing | `home_assistant.enabled`, `url` or `token_ref` unset, or Pass not configured | configure all three and `secrets_vault.provider` |
| Voice replies silent or robotic | cloud engine refused (10-minute skip) and the local fallback answered | check the journal's `tts`/`stt` lines; fix the key or switch providers at runtime |
| Empty transcripts | a near-silent clip (muted mic): the journal shows `peak` near 0 | check the microphone; loud clips that come back empty are retried locally |
| `/tmp` fills up during development | old test runs (fixed: each test process removes its temp dirs) | delete stale `/tmp/aetheris-test-*` dirs |
| Device actions time out | no consent answer on the device within `devices.consent_timeout_s`, or the scope isn't granted | grant `exec`/`context`/`ui`/`phone` in Settings → Devices; answer the card |

Still stuck: open an issue with the version (`GET /app/v1/info`), the relevant journal lines (secrets are redacted in
most output, but check before posting), and what you expected.
