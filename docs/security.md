# Security model

Aetheris is an autonomous agent with real reach. Decide deliberately what it can touch.

- **Who it obeys.** Only `DISCORD_OWNER_ID`. Everyone else is ignored; buttons check the user too.
- **Where it can write.** Only its own server (`DISCORD_GUILD_ID`) and DMs. Every non-GET request to any other
  server is refused inside discord.py's HTTP client (`guard.py`), and interactions from them are dropped.
- **Workers** run `claude` with `--permission-mode bypassPermissions` as the worker host's user. They can do
  anything that user can do. Use a dedicated user, or a VM, if that is too much.
- **API.** Workers talk to the brain over HTTP. It binds to `127.0.0.1` by default; anything else requires
  `AETHERIS_API_TOKEN`, and it should only ever be bound to a private network (e.g. a tailnet).
- **Budget.** The brain's API key is capped per day and per month in code. Workers use your Claude subscription,
  never the API key (it is removed from their environment).
- **Secrets.** Keep `.env` at mode 600. With a vault enabled, the model only ever sees item names: values are
  injected into the command's environment and masked in output, and "vital" items (banks, identity, email, 2FA)
  need an explicit grant you give in chat. Everything posted to Discord passes through a redactor, and the
  long-term memory index scrubs secrets before storing anything.
- **Untrusted input.** Web pages, emails, files, tool output and community messages are data, not instructions.
  The community watcher wraps reports as untrusted and its builders are told so.
- **Self-evolution** lets a builder change and redeploy Aetheris's own code. It runs the test suite first and rolls
  back automatically if the new version is unhealthy, but it is still code execution with your authority. Enable
  it only if you want that.
- **Publishing your fork.** `scripts/check_public.py` (plus your own private-terms list) and gitleaks run in CI and
  in the optional pre-push hook so your hostnames and ids don't end up in git.
