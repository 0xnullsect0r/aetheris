"""Proton Pass access through a pass-cli *agent* session (created by deploy/pass-setup.sh).

Aetheris never reads secret values: it finds items by name, then runs commands with secrets injected as
environment variables by `pass-cli run` (which also masks them in output). Every access carries a reason that
shows up in the agent's monitor/audit log in Proton Pass.

Enabled with secrets_vault.provider: proton-pass; pass-cli runs on the worker host, or on the brain's own host
with secrets_vault.local: true.
Policy (default): the vault is loosely gated. Non-vital items go through. Vital items (secrets_vault.vital_pattern:
money, identity, the vault account itself, primary email accounts, 2FA seeds) need a grant first: the owner said
"you can use X" (a stored grant memory) or approved it before.
"""
import asyncio
import logging
import json
import re
import shlex

from . import availability as av
from . import config, db, host

log = logging.getLogger("aetheris.pass_vault")

VITAL = re.compile(config.get("secrets_vault.vital_pattern") or config.DEFAULT_VITAL, re.I)
# on the worker host, written by deploy/pass-setup.sh; holds PROTON_PASS_AGENT_TOKEN (+ PROTON_PASS_AGENT_EXPIRES)
PASS_ENV = config.get("secrets_vault.env_file") or "~/.config/aetheris/pass.env"
# pass-cli on the brain's own host (secrets_vault.local) instead of the worker host: secrets keep working when the
# worker host is down
LOCAL = bool(config.get("secrets_vault.local"))


def enabled() -> bool:
    return (config.get("secrets_vault.provider") or "none") == "proton-pass"
BACKUP_KEEP = 3                          # session backups kept by the self-repair (pass-session.bak.<epoch>)
EXPIRY_WARN_DAYS = 30
RC_UNCONFIGURED, RC_BROKEN, RC_REJECTED = 96, 97, 98   # exit codes of the heal preamble
TRANSPORT_RC = (124, 255)                # host.sh timeout / ssh failure: retried, never "not connected"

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
    return f"""if ! grep -q '^PROTON_PASS_AGENT_TOKEN=.' {PASS_ENV} 2>/dev/null; then echo "AETHERIS_PASS_STATUS=unconfigured"; exit {RC_UNCONFIGURED}; fi
set -a; . {PASS_ENV}; set +a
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
    st = info["status"] or {RC_REJECTED: "rejected", RC_BROKEN: "broken", RC_UNCONFIGURED: "unconfigured"}.get(rc, "")
    if st == "unconfigured":
        return NOT_CONNECTED
    if st == "rejected":
        return (f"ERROR: Proton Pass agent token was rejected or has expired ({info['detail'] or 'login refused'}). "
                f"Needs {_owner()}: renew it (bash deploy/pass-renew.sh) or re-run deploy/pass-setup.sh.")
    if st == "broken":
        return ("ERROR: Proton Pass session is broken and self-repair failed (token itself looks fine): "
                f"{info['detail'] or 'unknown error'}. Will retry on the next call.")
    return None


async def _sh(script: str, timeout: int) -> tuple[int, str]:
    """host.sh with one retry when the worker host itself wasn't reached (ssh error / timeout before the heal
    preamble printed anything). A transport hiccup must never read as "Pass isn't connected"."""
    rc, out = await host.sh(script, timeout, local=LOCAL)
    if rc in TRANSPORT_RC and "AETHERIS_PASS_" not in (out or ""):
        await asyncio.sleep(2)
        rc, out = await host.sh(script, timeout, local=LOCAL)
    return rc, out


def unreachable(rc: int, out: str) -> str | None:
    if rc in TRANSPORT_RC and "AETHERIS_PASS_" not in (out or ""):
        return f"ERROR: couldn't reach the worker host to run pass-cli (exit {rc}): {' '.join((out or '').split())[-300:]}"
    return None


async def configured() -> bool:
    """True if the agent token is on the worker host. A host that can't be reached counts as configured
    (callers then report the real transport error instead of "not connected")."""
    rc, out = await _sh(f"grep -q '^PROTON_PASS_AGENT_TOKEN=.' {PASS_ENV}", 30)
    return rc == 0 or unreachable(rc, out) is not None


async def _pc(args: list[str], reason: str, timeout: int = 60) -> tuple[int, str]:
    """Run pass-cli on the worker host (where it is installed) with the agent token."""
    return await _sh(_prefix(reason) + "pass-cli " + " ".join(shlex.quote(a) for a in args), timeout)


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
    rc, out = await _sh(_prefix(reason) + "true", 90)
    if unreachable(rc, out):
        return {"status": "unreachable", "detail": " ".join(out.split())[-200:], "backup": "", "expires": "",
                "days_left": None}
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
    if info["status"] in ("unreachable", "unconfigured"):
        return []                         # host offline is not a Pass problem; keep the last known state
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
procs = [(v, subprocess.Popen(["pass-cli", "item", "list", v["name"], "--output", "json", "--filter-state", "active"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)) for v in vs]  # parallel
for v, p in procs:
    try:
        items = json.loads(p.communicate()[0]).get("items", [])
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
    # One round trip: the heal preamble itself reports a missing token (no separate, flaky "configured" probe).
    rc, out = await _sh(_prefix(reason) + "python3 -c " + shlex.quote(SEARCH) + " " + shlex.quote(query), 90)
    bad = unreachable(rc, out)
    if bad:
        return bad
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


FIELDS = r"""import json, subprocess, sys
r = subprocess.run(["pass-cli", "item", "view", "--vault-name", sys.argv[1], "--item-title", sys.argv[2], "--output", "json"],
                   capture_output=True, text=True)
try:
    c = json.loads(r.stdout)["item"]["content"]
except Exception:
    print("(could not read the item: " + " ".join((r.stderr or r.stdout).split())[-200:] + ")"); sys.exit(0)
names = ["note"] if (c.get("note") or "").strip() else []
for typ, body in (c.get("content") or {}).items():
    if isinstance(body, dict):
        names += [k for k, v in body.items() if isinstance(v, (str, int)) and str(v).strip()]
        names += ["totp"] if body.get("totp_uri") else []
for f in c.get("extra_fields") or []:
    if isinstance(f, dict) and f.get("name"):
        names.append(f["name"])
print(", ".join(dict.fromkeys(names)) or "(no non-empty fields)")
"""  # prints field NAMES only, never values

VALUE = r"""import json, subprocess, sys, base64
r = subprocess.run(["pass-cli", "item", "view", "--vault-name", sys.argv[1], "--item-title", sys.argv[2], "--output", "json"],
                   capture_output=True, text=True)
try:
    c = json.loads(r.stdout)["item"]["content"]
except Exception:
    print("AETHERIS_VALUE_ERR " + " ".join((r.stderr or "").split())[-160:]); sys.exit(0)
want = sys.argv[3].lower()
val = None
if want == "note":
    val = c.get("note")
for typ, body in (c.get("content") or {}).items():
    if val is None and isinstance(body, dict):
        for k, v in body.items():
            if k.lower() == want and isinstance(v, (str, int)):
                val = str(v)
        if val is None and want == "url" and body.get("urls"):
            val = body["urls"][0]
for f in c.get("extra_fields") or []:
    if val is None and isinstance(f, dict) and (f.get("name") or "").lower() == want:
        inner = f.get("content") or {}
        val = next((str(v) for v in inner.values() if isinstance(v, (str, int))), None) if isinstance(inner, dict) else None
print("AETHERIS_VALUE " + base64.b64encode((val or "").encode()).decode() if val else "AETHERIS_VALUE_ERR no such field")
"""  # prints the value base64-encoded, for the caller's memory only


async def read_secret(ref: str, reason: str) -> str | None:
    """The value of a pass:// reference (vault/item/field), for a service credential the code itself needs (e.g. a
    webhook token loaded at start). Kept in memory by the caller, never logged; vital items need a grant as usual.
    -> the value, or None (with the reason in the log, never the value)."""
    import base64
    m = re.match(r"^pass://([^/]+)/(.+)/([^/]+)$", ref or "")
    if not m:
        log.warning("read_secret: not a pass://vault/item/field reference")
        return None
    if is_vital(ref) and not granted(ref):
        log.warning("read_secret: %s looks vital and has no grant", ref)
        return None
    db.audit("aetheris", "pass_read", f"{reason} | ref={ref}")
    rc, out = await _sh(_prefix(reason) + "python3 -c " + shlex.quote(VALUE) + " "
                        + " ".join(shlex.quote(x) for x in m.groups()), 60)
    for line in (out or "").splitlines():
        if line.startswith("AETHERIS_VALUE "):
            try:
                return base64.b64decode(line.split(" ", 1)[1]).decode()
            except Exception:
                return None
    err = next((l for l in (out or "").splitlines() if l.startswith("AETHERIS_VALUE_ERR")), "no answer")
    log.warning("read_secret %s failed: %s", ref, err[:200])
    return None


FIELD_MISSING_RX = re.compile(r"Field '([^']*)' not found in item '([^']*)'")


async def field_names(vault: str, item: str, reason: str) -> str:
    rc, out = await _sh(_prefix(reason) + "python3 -c " + shlex.quote(FIELDS) + " " + shlex.quote(vault) + " "
                        + shlex.quote(item), 60)
    _, out = parse(out)
    return " ".join(out.split())[:500] or f"(exit {rc})"


async def _explain_missing(out: str, refs: dict[str, str], reason: str) -> str:
    """pass-cli said a field doesn't exist: append the item's real field names so the next try can be right."""
    m = FIELD_MISSING_RX.search(out or "")
    if not m:
        return ""
    field, item = m.groups()
    vault = next((r[7:].split("/")[0] for r in refs.values()
                  if r.startswith("pass://") and r.rstrip("/").endswith(f"/{item}/{field}")), "")
    if not vault:
        return ""
    names = await field_names(vault, item, reason + " (list field names)")
    return f"\nField '{field}' doesn't exist in pass://{vault}/{item}. Available fields: {names}"


async def run_with_secrets(command: str, refs: dict[str, str], reason: str, timeout: int = 120) -> str:
    """refs: {ENV_VAR: 'pass://Vault/Item/field'}. Secrets are masked in the output."""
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
    rc, out = await _sh(script, timeout)
    bad = unreachable(rc, out)
    if bad:
        return bad
    info, out = parse(out)
    _note(info)
    err = failure(rc, info)
    if err:
        return err
    if len(out) > 6000:
        out = out[:2500] + "\n…[truncated]…\n" + out[-3300:]
    if rc != 0:
        out += await _explain_missing(out, refs, reason)
    return f"exit {rc}\n{out}"
