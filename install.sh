#!/usr/bin/env bash
# Install the Qwen Code external-agent ACP bridge on this Mac (client side).
# Idempotent: identical files skip; differing files are backed up as
# <dst>.pre-deploy-<stamp>.*. No secrets are installed; ~/.qwen/bin/agent_proxy.env
# is created from the example and must be edited by the user.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QWEN_HOME="$HOME/.qwen"
ENV_FILE="$QWEN_HOME/bin/agent_proxy.env"
STAMP="$(date +%Y%m%dT%H%M%S)"

for arg in "$@"; do
  case "$arg" in
    --no-builtin-links) ;; # Accepted for compatibility with earlier installers.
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

for dir in "$QWEN_HOME" "$QWEN_HOME/bin" "$QWEN_HOME/agents"; do
  if [ -L "$dir" ] || { [ -e "$dir" ] && [ ! -d "$dir" ]; }; then
    echo "error: preserving existing path $dir. An install directory is required." >&2
    exit 1
  fi
done

for dest in bin/agent_proxy.env bin/ssh_agent_proxy.py bin/claude-fable-acp bin/codex-astra agents/claude-fable.md agents/codex-astra.md; do
  dst="$QWEN_HOME/$dest"
  if [ -L "$dst" ]; then
    echo "error: preserving existing symlink $dst. A regular file is required." >&2
    exit 1
  elif [ -e "$dst" ] && [ ! -f "$dst" ]; then
    echo "error: preserving existing path $dst. A regular file is required." >&2
    exit 1
  fi
done

mkdir -p "$QWEN_HOME/bin" "$QWEN_HOME/agents"

install_file() {
  local src="$1" dst="$2" mode="$3" backup staged
  if [ -f "$dst" ] && cmp -s "$src" "$dst"; then
    if [ "$mode" != 755 ] || [ -x "$dst" ]; then
      echo "skip     $dst"
      return 0
    fi
  elif [ -e "$dst" ]; then
    backup="$(mktemp "$dst.pre-deploy-$STAMP.XXXXXX")"
    cp -p "$dst" "$backup"
    echo "backup   $backup"
  fi
  staged="$(mktemp "$dst.install.XXXXXX")"
  cp "$src" "$staged"
  chmod "$mode" "$staged"
  mv -f "$staged" "$dst"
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

if [ ! -e "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ]; then
  (umask 077; set -C; cat "$REPO/config/agent_proxy.env.example" > "$ENV_FILE")
  echo "install  $ENV_FILE (edit before first use)"
else
  echo "keep     $ENV_FILE"
fi

cat <<EOF

Next steps
1. Edit $ENV_FILE (set QWEN_AGENT_SSH_HOST to your ssh alias; see README.md).
2. Verify and trust the remote host key in OpenSSH, then confirm BatchMode login.
3. For Claude, use Keychain Access to add the remote Mac login password to this
   Mac's login keychain. Match the item name and account to the configured
   QWEN_AGENT_KEYCHAIN_SERVICE and QWEN_AGENT_KEYCHAIN_ACCOUNT.
4. On the remote Mac, run remote-setup.sh (copy it over and execute it).
5. Test from Qwen Code by delegating to the claude-fable / codex-astra agents.
EOF
