"""Proton Pass access through a pass-cli *agent* session (created by deploy/pass-setup.sh).

Aetheris never reads secret values: it finds items by name, then runs commands with secrets injected as
environment variables by `pass-cli run` (which also masks them in output). Every access carries a reason that
shows up in the agent's monitor/audit log in Proton Pass.

Enabled with secrets_vault.provider: proton-pass; pass-cli runs on the worker host.
Policy (default): the vault is loosely gated. Non-vital items go through. Vital items (secrets_vault.vital_pattern:
money, identity, the vault account itself, primary email accounts, 2FA seeds) need a grant first: the owner said
"you can use X" (a stored grant memory) or approved it before.
"""
import asyncio
import json
import re
import shlex

from . import availability as av
from . import config, db, host

VITAL = re.compile(config.get("secrets_vault.vital_pattern") or config.DEFAULT_VITAL, re.I)
# on the worker host, written by deploy/pass-setup.sh; holds PROTON_PASS_AGENT_TOKEN (+ PROTON_PASS_AGENT_EXPIRES)
PASS_ENV = config.get("secrets_vault.env_file") or "~/.config/aetheris/pass.env"


def enabled() -> bool:
    return (config.get("secrets_vault.provider") or "none") == "proton-pass"
BACKUP_KEEP = 3                          # session backups kept by the self-repair (pass-session.bak.<epoch>)
EXPIRY_WARN_DAYS = 30
RC_BROKEN, RC_REJECTED = 97, 98          # exit codes of the heal preamble

# pass-cli output that means the PAT itself is bad (only the owner can fix that). Anything else that breaks
# login (sqlcipher "hmac check failed", key-provider mismatch, corrupt session db) is repaired locally.
REJECT_RX = (r"invalid personal access token|personal access token.*(expired|revoked|invalid|not found)|"
             r"token (has )?expired|expired token|revoked|unauthori[sz]ed|forbidden|\b401\b|\b403\b|"
             r"must have exactly|failed to parse personal access token")


def _owner() -> str:
    return config.OWNER


def heal_script() -> str:
    """Shell preamble run before every pass-cli use. Self-healing session:
    1. `pass-cli vault list` works -> done.
    2. else `pass-cli login --pat` (fresh session from the agent token).
    3. if that fails and the error is not a PAT rejection: move the session dir to a timestamped backup
       (keep the last BACKUP_KEEP), log in again, check once more.
    Prints AETHERIS_PASS_STATUS=<ok|repaired|relogin|rejected|broken> and exits RC_REJECTED / RC_BROKEN on failure.
    PROTON_PASS_KEY_PROVIDER=fs is always exported: a session created under another key provider can't be
    decrypted (sqlcipher hmac failure), a real failure mode seen in production."""
    rx = REJECT_RX.replace("'", "'\\''")
    return f"""set -a; . {PASS_ENV}; set +a
export PROTON_PASS_PERSONAL_ACCESS_TOKEN=$PROTON_PASS_AGENT_TOKEN PROTON_PASS_KEY_PROVIDER=fs PROTON_PASS_DISABLE_TELEMETRY=1
unset ANTHROPIC_API_KEY
_jp_d="${{XDG_DATA_HOME:-$HOME/.local/share}}"; _jp_s="$_jp_d/proton-pass-cli/.session"
echo "AETHERIS_PASS_EXPIRES=${{PROTON_PASS_AGENT_EXPIRES:-}}"
_jp_login() {{ _jp_out=$(pass-cli login --pat "$PROTON_PASS_AGENT_TOKEN" 2>&1); }}
_jp_rejected() {{ printf '%s' "$_jp_out" | grep -qiE '{rx}'; }}
_jp_last() {{ printf '%s' "$_jp_out" | grep -v '^[[:space:]]*$' | tail -2 | tr '\n' ' ' | cut -c1-300; }}
if [ -z "${{PROTON_PASS_AGENT_TOKEN:-}}" ]; then echo "AETHERIS_PASS_STATUS=rejected no agent token in {PASS_ENV}"; exit {RC_REJECTED}; fi
if pass-cli vault list >/dev/null 2>&1; then echo "AETHERIS_PASS_STATUS=ok"
elif _jp_login && pass-cli vault list >/dev/null 2>&1; then echo "AETHERIS_PASS_STATUS=relogin"
else
  if _jp_rejected; then echo "AETHERIS_PASS_STATUS=rejected $(_jp_last)"; exit {RC_REJECTED}; fi
  _jp_why=$(_jp_last)
  if [ -d "$_jp_s" ]; then
    _jp_b="$_jp_d/pass-session.bak.$(date +%s)"
    mv "$_jp_s" "$_jp_b" && echo "AETHERIS_PASS_BACKUP=$_jp_b"
    ls -1dt "$_jp_d"/pass-session.bak.* 2>/dev/null | tail -n +{BACKUP_KEEP + 1} | while read -r o; do rm -rf -- "$o"; done
  fi
  if _jp_login && pass-cli vault list >/dev/null 2>&1; then echo "AETHERIS_PASS_STATUS=repaired $_jp_why"
  elif _jp_rejected; then echo "AETHERIS_PASS_STATUS=rejected $(_jp_last)"; exit {RC_REJECTED}
  else echo "AETHERIS_PASS_STATUS=broken $(_jp_last)"; exit {RC_BROKEN}; fi
fi
"""


def _prefix(reason: str) -> str:
    return heal_script() + f"export PROTON_PASS_AGENT_REASON={shlex.quote(reason[:200])}\n"


MARK_RX = re.compile(r"^AETHERIS_PASS_(STATUS|BACKUP|EXPIRES)=(.*)$", re.M)


def parse(out: str) -> tuple[dict, str]:
    """Split heal markers from the command's own output -> ({status, detail, backup, expires}, rest)."""
    info = {"status": "", "detail": "", "backup": "", "expires": ""}
    for k, v in MARK_RX.findall(out or ""):
        if k == "STATUS":
            st, _, det = v.partition(" ")
            info["status"], info["detail"] = st, det.strip()
        else:
            info[k.lower()] = v.strip()
    return info, MARK_RX.sub("", out or "").lstrip("\n")


def _note(info: dict) -> None:
    if info["status"] in ("repaired", "relogin"):
        db.audit("aetheris", "pass_repair", f"{info['status']}: {info['detail'][:200]} backup={info['backup']}")


def failure(rc: int, info: dict) -> str | None:
    """User-facing error for a failed heal, or None if the session is usable."""
    st = info["status"] or {RC_REJECTED: "rejected", RC_BROKEN: "broken"}.get(rc, "")
    if st == "rejected":
        return (f"ERROR: Proton Pass agent token was rejected or has expired ({info['detail'] or 'login refused'}). "
                f"Needs {_owner()}: renew it (bash deploy/pass-renew.sh) or re-run deploy/pass-setup.sh.")
    if st == "broken":
        return ("ERROR: Proton Pass session is broken and self-repair failed (token itself looks fine): "
                f"{info['detail'] or 'unknown error'}. Will retry on the next call.")
    return None


async def configured() -> bool:
    rc, _ = await host.sh(f"grep -q '^PROTON_PASS_AGENT_TOKEN=.' {PASS_ENV}", 20)
    return rc == 0


async def _pc(args: list[str], reason: str, timeout: int = 60) -> tuple[int, str]:
    """Run pass-cli on the worker host (where it is installed) with the agent token."""
    return await host.sh(_prefix(reason) + "pass-cli " + " ".join(shlex.quote(a) for a in args), timeout)


def days_left(expires: str) -> int | None:
    from datetime import date
    try:
        return (date.fromisoformat(expires.strip()[:10]) - date.today()).days
    except Exception:
        return None


async def repair(reason: str = "health check") -> dict:
    """Probe the session and self-repair it. -> {status, detail, backup, expires, days_left}.
    status: ok | relogin | repaired | rejected | broken | unconfigured."""
    if not await configured():
        return {"status": "unconfigured", "detail": "", "backup": "", "expires": "", "days_left": None}
    rc, out = await host.sh(_prefix(reason) + "true", 90)
    info, _ = parse(out)
    if not info["status"]:
        info["status"], info["detail"] = "broken", " ".join(out.split())[-200:]
    _note(info)
    info["days_left"] = days_left(info["expires"]) if info["expires"] else None
    return info


async def health() -> list[str]:
    """Proactive-loop check: probe + self-repair each tick. Returns alert lines, only on a state change
    (and the expiry warning at most weekly)."""
    import time
    if not await configured():
        return []
    info = await repair("aetheris health check")
    st = db.kv_get("pass_health", {}) or {}
    alerts = []
    bad = info["status"] in ("rejected", "broken")
    if bad and st.get("status") != info["status"]:
        alerts.append((failure(RC_REJECTED if info["status"] == "rejected" else RC_BROKEN, info) or "")
                      .replace("ERROR: ", ""))
    elif not bad and st.get("status") in ("rejected", "broken"):
        alerts.append("Proton Pass works again.")
    if info["status"] == "repaired":
        alerts.append(f"Proton Pass session was broken ({info['detail'][:120]}); repaired automatically, "
                      f"old session saved to {info['backup'] or '(none)'}.")
    dl = info.get("days_left")
    if dl is not None and dl <= EXPIRY_WARN_DAYS and time.time() - (st.get("expiry_warned") or 0) > 7 * 86400:
        alerts.append(f"Proton Pass agent token expires in {dl} days ({info['expires']}). An agent can't renew "
                      f"itself; {_owner()} needs to run: bash deploy/pass-renew.sh")
        st["expiry_warned"] = time.time()
    st["status"] = info["status"]
    db.kv_set("pass_health", st)
    return alerts


SEARCH = r"""import json, subprocess, sys
q = sys.argv[1].lower()
vs = json.loads(subprocess.run(["pass-cli", "vault", "list", "--output", "json"], capture_output=True, text=True).stdout)["vaults"]
hits = []
for v in vs:
    r = subprocess.run(["pass-cli", "item", "list", v["name"], "--output", "json", "--filter-state", "active"],
                       capture_output=True, text=True)
    try:
        items = json.loads(r.stdout).get("items", [])
    except Exception:
        continue
    for it in items:
        t = (it.get("title") or "").strip()
        if q in t.lower():
            hits.append(f"pass://{v['name']}/{t}  ({it.get('item_type')})")
print("\n".join(hits[:25]) or "(no matching items)")
"""


NOT_CONNECTED = "ERROR: Proton Pass isn't connected yet (run `bash deploy/pass-setup.sh` on the worker host once)."


async def search(query: str, reason: str) -> str:
    if not await configured():
        return NOT_CONNECTED
    rc, out = await host.sh(_prefix(reason) + "python3 -c " + shlex.quote(SEARCH) + " " + shlex.quote(query), 90)
    info, out = parse(out)
    _note(info)
    err = failure(rc, info)
    if err:
        return err
    if rc != 0:
        return f"ERROR: pass-cli: {out[-500:]}"
    return out.strip()[:4000] + "\nFields: use pass://Vault/Title/password, /username, /totp etc. in pass action=run."


def is_vital(ref: str) -> bool:
    return bool(VITAL.search(ref))


def granted(ref: str) -> bool:
    item = ref.split("/")[3] if ref.startswith("pass://") and ref.count("/") >= 4 else ref
    for m in av.active_memories("grant"):
        if item.lower() in m["text"].lower():
            return True
    return False


async def run_with_secrets(command: str, refs: dict[str, str], reason: str, timeout: int = 120) -> str:
    """refs: {ENV_VAR: 'pass://Vault/Item/field'}. Secrets are masked in the output."""
    if not await configured():
        return NOT_CONNECTED
    blocked = [r for r in refs.values() if is_vital(r) and not granted(r)]
    if blocked:
        return (f"ERROR: needs {config.possessive(config.OWNER)} OK first, these look vital: " + ", ".join(blocked) +
                ". Ask; if the answer is yes, remember a grant naming the item, then retry.")
    lines = []
    for k, v in refs.items():
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", k):
            return f"ERROR: bad env var name {k}"
        lines.append(f"{k}={v}")
    db.audit("aetheris", "pass_run", f"{reason} | refs={list(refs.values())} | cmd={command[:300]}")
    script = (_prefix(reason) + "umask 077; f=$(mktemp); printf '%s\\n' "
              + " ".join(shlex.quote(l) for l in lines)
              + " > \"$f\"; pass-cli run --env-file \"$f\" -- bash -lc " + shlex.quote(command)
              + "; rc=$?; rm -f \"$f\"; exit $rc")
    rc, out = await host.sh(script, timeout)
    info, out = parse(out)
    _note(info)
    err = failure(rc, info)
    if err:
        return err
    if len(out) > 6000:
        out = out[:2500] + "\n…[truncated]…\n" + out[-3300:]
    return f"exit {rc}\n{out}"
