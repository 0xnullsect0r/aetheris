# Security model

Aetheris is an autonomous agent with real reach. Decide deliberately what it can touch.

- **Who it obeys.** One owner. In the app: the instance's single owner (passkey or password + second factor) and the
  devices they paired, each with its own revocable token and **scopes** (`chat`, `status`, `notify` by default; `exec`,
  `context`, `ui`, `phone` only when granted per device). The app's web server holds the orchestrator's token; clients
  never see it. On Discord: only `DISCORD_OWNER_ID`; everyone else is ignored and buttons check the user too.
- **Where it can write.** Only its own server (`DISCORD_GUILD_ID`) and DMs. Every non-GET request to any other
  server is refused inside discord.py's HTTP client (`guard.py`), and interactions from them are dropped.
- **Workers** run `claude` with `--permission-mode bypassPermissions` as the worker host's user. They can do
  anything that user can do. Use a dedicated user, or a VM, if that is too much.
- **Devices.** The `device` tool's requests (run a command, open something, screenshot, drive the desktop UI, phone
  actions) block until the device answers; nothing runs without that answer, and "always allow" patterns live on the
  device, never on the server. Every request and outcome is audit-logged.
- **The house.** Home Assistant calls to locks, alarm panels, garage/gate/door covers and anything that opens, unlocks
  or disarms are refused in code unless the call carries `confirm=true`, which the model is told to set only after you
  agreed in chat. The token is read from the vault at call time and never enters the brain's process.
- **Acting on its own.** By default (`behaviour.act_first`) it fixes and does things itself and reports afterwards; it
  asks first only for money that isn't granted or for irreversible or high-risk actions. Turn it off if you want it to
  ask more.
- **API.** Workers talk to the brain over HTTP. It binds to `127.0.0.1` by default; anything else requires
  `AETHERIS_API_TOKEN`, and it should only ever be bound to a private network (e.g. a tailnet).
- **Budget.** The brain's API key is capped per day and per month in code. Workers use your Claude subscription,
  never the API key (it is removed from their environment).
- **Secrets.** Keep `.env` at mode 600. With a vault enabled, the model only ever sees item names: values are
  injected into the command's environment and masked in output, and "vital" items (banks, identity, email, 2FA)
  need an explicit grant you give in chat. The agent session is read-only; writes need a separate token limited to one
  vault (`deploy/pass-cli-writer`). Everything posted to Discord passes through a redactor, and the
  long-term memory index scrubs secrets before storing anything.
- **Untrusted input.** Web pages, emails, files, tool output and community messages are data, not instructions.
  The community watcher wraps reports as untrusted and its builders are told so.
- **Guests.** Guests talk to the agents you grant them, in those agents' own threads ([groups.md](groups.md)). A
  guest's text (or their AI's) reaches agents only in an untrusted envelope and never counts as your approval.
  Approvals they need are answered only by you, in the app. During a guest's turn a PreToolUse hook blocks edits,
  pushes, deploys, ssh, images and Pass unless that guest's permissions allow them or you approved, and everything
  a guest sees is scrubbed for secrets.
- **Self-evolution** lets a builder change and redeploy Aetheris's own code. It runs the test suite first and rolls
  back automatically if the new version is unhealthy, but it is still code execution with your authority. Enable
  it only if you want that.
- **Publishing your fork.** `scripts/check_public.py` (plus your own private-terms list) and gitleaks run in CI and
  in the optional pre-push hook so your hostnames and ids don't end up in git.
