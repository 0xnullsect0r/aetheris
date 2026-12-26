#!/bin/bash
# Provision (or refresh) an Aetheris worker host: one command, idempotent. Run it on the brain host (it has the ssh
# access and the long-lived Claude login):
#
#   bash scripts/provision-worker-host.sh <admin ssh target> [--user aetheris] [--key <ssh key>] [--env <env file>]
#
#   <admin ssh target>  root (or a sudo-less admin) on the new host, e.g. root@192.0.2.20 or an ~/.ssh/config alias
#   --user              the unprivileged account the agents run as (created if missing; default aetheris)
#   --key               ssh identity for the admin target (default: ssh's own choice)
#   --env               the brain's env file holding CLAUDE_CODE_OAUTH_TOKEN (default ~/.config/aetheris/aetheris.env)
#
# It makes sure that on the host:
#   - the user exists, lingers (its systemd --user outlives logins) and accepts this brain host's ssh keys;
#   - uv and the claude binary (the Agent SDK drives it) are installed in ~/.local/bin;
#   - ~/aetheris is this brain's checkout, with a .venv holding claude-agent-sdk (uv sync);
#   - ~/.config/aetheris/worker.env (mode 600) holds CLAUDE_CODE_OAUTH_TOKEN (a `claude setup-token` login that
#     doesn't expire with the browser session); agent_runner loads it into every agent's environment;
#   - `claude auth status` reports a login.
# Then add the host to workers.hosts in config.yaml (target <user>@<address>, remote_dir /home/<user>/aetheris,
# max_agents, limits: {memory_max: ...}) and deploy. The token is sent over stdin, never on a command line.
set -euo pipefail
ADMIN="${1:?usage: provision-worker-host.sh <admin ssh target> [--user U] [--key K] [--env F]}"; shift
USER_="aetheris"; KEY=""; ENVF="$HOME/.config/aetheris/aetheris.env"
while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_="$2"; shift 2;;
    --key) KEY="$2"; shift 2;;
    --env) ENVF="$2"; shift 2;;
    *) echo "unknown option $1" >&2; exit 2;;
  esac
done
[[ "$USER_" =~ ^[a-z_][a-z0-9_-]*$ ]] || { echo "bad user name $USER_" >&2; exit 2; }
SSHO=(-o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new)
[ -n "$KEY" ] && SSHO+=(-i "$KEY")
A() { ssh "${SSHO[@]}" "$ADMIN" "$@"; }
HOSTADDR=$(A 'hostname -I 2>/dev/null | cut -d" " -f1')
TARGET="$USER_@${HOSTADDR:-${ADMIN#*@}}"
U() { ssh -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new "$TARGET" "$@"; }
say() { echo "[provision] $*"; }

say "1/6 account $USER_ on $ADMIN"
A "set -e; id $USER_ >/dev/null 2>&1 || useradd -m -s /bin/bash $USER_; loginctl enable-linger $USER_;
   install -d -m 700 -o $USER_ -g $USER_ /home/$USER_/.ssh /home/$USER_/.config /home/$USER_/.config/aetheris /home/$USER_/Projects;
   command -v rsync >/dev/null && command -v git >/dev/null || { (apt-get -qq update && apt-get -qq install -y rsync git) >/dev/null 2>&1 || dnf -qy install rsync git >/dev/null 2>&1 || true; }"
cat ~/.ssh/*.pub | A "f=/home/$USER_/.ssh/authorized_keys; touch \$f; while read -r k; do grep -qxF \"\$k\" \$f || echo \"\$k\" >> \$f; done; chown $USER_:$USER_ \$f; chmod 600 \$f"

say "2/6 uv and claude for $TARGET"
U 'export PATH=$HOME/.local/bin:$PATH; command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1;
   command -v claude >/dev/null || { curl -fsSL https://claude.ai/install.sh -o ~/.claude-install.sh && bash ~/.claude-install.sh >/dev/null 2>&1; rm -f ~/.claude-install.sh; };
   ~/.local/bin/claude --version'

say "3/6 checkout and venv"
rsync -a --delete --exclude .venv --exclude .git --exclude __pycache__ --exclude config.yaml --exclude .env \
  ~/aetheris/ "$TARGET:aetheris/"
U 'cd ~/aetheris && ~/.local/bin/uv sync -q && .venv/bin/python -c "import claude_agent_sdk, aetheris.agent_runner; print(\"sdk\", claude_agent_sdk.__version__)"'

say "4/6 long-lived login (worker.env, mode 600)"
TOKEN=$(grep -h '^CLAUDE_CODE_OAUTH_TOKEN=' "$ENVF" 2>/dev/null | tail -1 | cut -d= -f2- || true)
if [ -n "$TOKEN" ]; then
  printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$TOKEN" | U 'umask 077; cat > ~/.config/aetheris/worker.env; chmod 600 ~/.config/aetheris/worker.env'
else
  say "WARNING: no CLAUDE_CODE_OAUTH_TOKEN in $ENVF: run \`claude setup-token\` once (it needs a browser sign-in) and put the token there, then run this again"
fi

say "5/6 login check"
U 'set -a; [ -f ~/.config/aetheris/worker.env ] && . ~/.config/aetheris/worker.env; set +a;
   ~/.local/bin/claude auth status 2>&1 | grep -E "\"loggedIn\"|authMethod" | tr -d " ,"'

say "6/6 done: $TARGET is ready. Add it to workers.hosts (target $TARGET, remote_dir /home/$USER_/aetheris) and deploy."
