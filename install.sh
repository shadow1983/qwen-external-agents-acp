#!/usr/bin/env bash
# Install the Qwen Code external-agent ACP bridge on this Mac (client side).
# Idempotent: identical files skip; differing files are backed up as
# <dst>.pre-deploy-<stamp>. No secrets are installed; ~/.qwen/bin/agent_proxy.env
# is created from the example and must be edited by the user.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QWEN_HOME="$HOME/.qwen"
STAMP="$(date +%Y%m%dT%H%M%S)"
WITH_BUILTINS=1

for arg in "$@"; do
  case "$arg" in
    --no-builtin-links) WITH_BUILTINS=0 ;;
    -h|--help)
      echo "usage: install.sh [--no-builtin-links]"
      exit 0
      ;;
    *)
      echo "unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

command -v python3 >/dev/null 2>&1 || { echo "error: python3 is required" >&2; exit 1; }

install_file() {
  local src="$1" dst="$2" mode="${3:-644}"
  mkdir -p "$(dirname "$dst")"
  if [ -L "$dst" ]; then rm -f "$dst"; fi
  if [ -f "$dst" ] && cmp -s "$src" "$dst"; then
    chmod "$mode" "$dst"
    echo "skip     $dst"
    return 0
  fi
  if [ -e "$dst" ]; then
    cp -p "$dst" "$dst.pre-deploy-$STAMP"
    echo "backup   $dst.pre-deploy-$STAMP"
  fi
  cp "$src" "$dst"
  chmod "$mode" "$dst"
  echo "install  $dst"
}

install_file "$REPO/ssh_agent_proxy.py" "$QWEN_HOME/bin/ssh_agent_proxy.py" 755
install_file "$REPO/bin/claude-fable-acp" "$QWEN_HOME/bin/claude-fable-acp" 755
install_file "$REPO/bin/codex-astra" "$QWEN_HOME/bin/codex-astra" 755

for role in claude-fable codex-astra; do
  tmp="$(mktemp)"
  python3 - "$REPO/agents/$role.md" "$tmp" "$QWEN_HOME/bin" <<'PY'
import sys
src, dst, bindir = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src, encoding="utf-8") as fh:
    data = fh.read()
with open(dst, "w", encoding="utf-8") as fh:
    fh.write(data.replace("__QWEN_BIN__", bindir))
PY
  install_file "$tmp" "$QWEN_HOME/agents/$role.md" 644
  rm -f "$tmp"
done

ENV_FILE="$QWEN_HOME/bin/agent_proxy.env"
if [ ! -e "$ENV_FILE" ]; then
  cp "$REPO/config/agent_proxy.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "install  $ENV_FILE (edit before first use)"
else
  echo "keep     $ENV_FILE"
fi

link_builtin() {
  local target="$1" dst="$2"
  if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$target" ]; then
    echo "skip     $dst"
    return 0
  fi
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    if [ ! -e "${dst}-local" ] && [ ! -L "${dst}-local" ]; then
      mv "$dst" "${dst}-local"
      echo "backup   ${dst}-local"
    else
      rm -f "$dst"
    fi
  fi
  if ln -sf "$target" "$dst" 2>/dev/null; then
    echo "link     $dst -> $target"
  else
    echo "cannot write $dst; run: sudo ln -sf '$target' '$dst'"
  fi
}

if [ "$WITH_BUILTINS" = "1" ]; then
  # Route Qwen's built-in claude-code / codex subagent types through the bridge.
  link_builtin "$QWEN_HOME/bin/claude-fable-acp" "/usr/local/bin/claude-agent-acp"
  link_builtin "$QWEN_HOME/bin/codex-astra" "/usr/local/bin/codex"
fi

cat <<EOF

Next steps:
1. Edit $ENV_FILE (set QWEN_AGENT_SSH_HOST to your ssh alias; see README.md).
2. Make sure passwordless ssh to that host works:
     ssh -o BatchMode=yes <host> true
3. Store the remote Mac's login password in this Mac's keychain (interactive
   prompt, not in shell history):
     security add-generic-password -U -a "<remote-user>" -s "<keychain-service>" -w
   (the service/account must match QWEN_AGENT_KEYCHAIN_SERVICE / _ACCOUNT or
   use the 0600 password-file fallback from the env file).
4. On the remote Mac, run remote-setup.sh (copy it over and execute it).
5. Test from Qwen Code by delegating to the claude-fable / codex-astra agents.
EOF
