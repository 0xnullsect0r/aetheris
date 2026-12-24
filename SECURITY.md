# Security policy

## Reporting a vulnerability

Please report security problems privately through GitHub's **Report a vulnerability** (Security → Advisories) on
this repository, not in a public issue. Include the version (`GET /app/v1/info` or the commit), what you found and how
to reproduce it. You'll get an answer within a week.

## The security model

Aetheris is an autonomous agent with real reach (shell, ssh, your vault, your house, your desktop). What it can touch,
what is enforced in code and what to keep private is described in [docs/security.md](docs/security.md).
