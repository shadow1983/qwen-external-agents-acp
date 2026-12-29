#!/usr/bin/env bash
# Run ON the remote Mac that hosts Claude Code / Codex. Idempotent; prints a
# checklist and installs the claude-agent-acp adapter when npm is available.
# No sudo automation: Remote Login must be enabled by hand.
set -u

say() { printf '%s\n' "$*"; }
ok() { printf 'ok       %s\n' "$*"; }
warn() { printf 'warn     %s\n' "$*"; }

say "== remote agent host check =="
say "macOS $(sw_vers -productVersion) on $(uname -m)"

SCRATCH="/tmp/qwen-agent-cwd"
mkdir -p "$SCRATCH" 2>/dev/null && ok "scratch dir $SCRATCH" || warn "cannot create $SCRATCH"

# --- Claude Code + ACP adapter ---
CLAUDE_BIN="${QWEN_AGENT_CLAUDE_BIN:-$HOME/.local/bin/claude}"
case "$CLAUDE_BIN" in
  '$HOME'*) CLAUDE_BIN="$HOME${CLAUDE_BIN#\$HOME}" ;;
  '~'*) CLAUDE_BIN="$HOME${CLAUDE_BIN#~}" ;;
esac
if [ -x "$CLAUDE_BIN" ]; then
  ok "Claude Code at $CLAUDE_BIN"
else
  warn "Claude Code not found at $CLAUDE_BIN (install it and log in once in the GUI session)"
fi
say "note     Claude Code credentials live in the login keychain; over SSH the client proxy unlocks it"

ACP_BIN="${QWEN_AGENT_CLAUDE_ACP_BIN:-/opt/homebrew/bin/claude-agent-acp}"
if [ -x "$ACP_BIN" ] || command -v claude-agent-acp >/dev/null 2>&1; then
  ok "claude-agent-acp: ${ACP_BIN} $(command -v claude-agent-acp >/dev/null 2>&1 && command -v claude-agent-acp || true)"
else
  if command -v npm >/dev/null 2>&1; then
    say "install  npm install -g claude-agent-acp"
    npm install -g claude-agent-acp && ok "claude-agent-acp installed" || warn "npm install failed"
  else
    warn "claude-agent-acp missing and npm not found (install Node.js, then: npm install -g claude-agent-acp)"
  fi
fi

# --- Codex CLI ---
CODEX_BIN="${QWEN_AGENT_CODEX_BIN:-/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex}"
if [ -x "$CODEX_BIN" ]; then
  ok "codex at $CODEX_BIN"
elif command -v codex >/dev/null 2>&1; then
  ok "codex on PATH: $(command -v codex) (set QWEN_AGENT_CODEX_BIN on the client)"
else
  warn "codex not found (ChatGPT.app bundle or npm install -g @openai/codex)"
fi
if [ -f "$HOME/.codex/config.toml" ]; then
  ok "~/.codex/config.toml present (model selection for codex)"
else
  warn "~/.codex/config.toml missing (codex login + model config)"
fi

# --- SSH access ---
REMOTE_LOGIN="$(sudo -n systemsetup -getremotelogin 2>/dev/null || true)"
if [ -n "$REMOTE_LOGIN" ]; then
  say "$REMOTE_LOGIN"
else
  say "note     ensure Remote Login (SSH) is enabled: System Settings > General > Sharing,"
  say "         or: sudo systemsetup -setremotelogin on"
fi
say ""
say "Checklist:"
say "  [ ] ssh key from the client is in ~/.ssh/authorized_keys (BatchMode login works)"
say "  [ ] Claude Code logged in in the GUI session on this Mac"
say "  [ ] claude-agent-acp available at the configured path"
say "  [ ] codex logged in (~/.codex/auth.json) and model set in ~/.codex/config.toml"
say "  [ ] $SCRATCH exists"
