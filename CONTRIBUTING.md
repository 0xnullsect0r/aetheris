# Contributing

Thanks for helping. Aetheris is small and opinionated; the goal is that anyone can run it with only `config.yaml`
and `.env`.

## Ground rules

- **No installation-specific values in code, tests or docs.** Names, hostnames, IPs, Discord ids, paths like
  `/home/<you>`, domains: all of that belongs in `config.yaml` / `.env`. If you need a new setting, add it to
  `DEFAULTS` in `aetheris/config.py` with a generic default **and** document it in `config.example.yaml`
  (`tests/test_config.py` fails if the two disagree). Use RFC 5737 addresses (`192.0.2.x`) and placeholder names
  (Alex, `~/TestProject`) in examples and tests.
- **Optional features stay optional.** A tool for an integration is only offered to the model when its feature is
  enabled (see `_feature_on` in `brain.py`); the prompt section likewise (`prompts.py`).
- **Rules go in code where they can.** If a behaviour can be enforced deterministically (a cap, a guard, a
  lifetime, a retry), do that rather than only asking the model in the prompt.
- **Mind the API's strict-tool limits.** At most 20 strict tools and 16 union-typed parameters across them; group
  related actions into one tool with an `action` field. `brain.py` asserts this at import.

## Workflow

```bash
uv sync
scripts/test.sh                    # every test file runs in its own process
python3 scripts/check_public.py    # privacy check (add your own terms in ~/.config/aetheris/private-terms.txt)
python3 scripts/gen_docs.py        # regenerate docs/tools.md (CI checks it) and CHANGELOG.md
```

Documentation is part of a change: a new tool or action shows up in `docs/tools.md` after `gen_docs.py`; a new
setting goes in `DEFAULTS` and `config.example.yaml` (and `docs/reference.md` if it is a new section or env var); a new
integration gets a section in `docs/integrations.md`.

Add tests for new behaviour in `tests/` (import `_setup` first; it provides a throwaway data dir and a generic
test config). Keep commits focused, with a message that says why. CI (tests, privacy check, gitleaks) must pass.

If you run your own instance from a checkout, install the pre-push hook so nothing private gets pushed:

```bash
ln -sf ../../scripts/pre-push .git/hooks/pre-push
```
