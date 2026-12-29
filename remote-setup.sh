#!/usr/bin/env bash
# Run on the remote Mac that hosts Claude Code and Codex to check readiness.
set -u

say() { printf '%s\n' "$*"; }
ok() { printf 'ok       %s\n' "$*"; }
warn() { printf 'warn     %s\n' "$*"; }

say "== remote agent host check =="
say "macOS $(sw_vers -productVersion) on $(uname -m)"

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
if [ -x "$ACP_BIN" ]; then
  ok "claude-agent-acp at $ACP_BIN"
elif command -v claude-agent-acp >/dev/null 2>&1; then
  ok "claude-agent-acp on PATH: $(command -v claude-agent-acp) (set QWEN_AGENT_CLAUDE_ACP_BIN on the client)"
else
  warn "claude-agent-acp missing (install it and set QWEN_AGENT_CLAUDE_ACP_BIN on the client)"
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
say "note     check Remote Login in System Settings > General > Sharing"
say ""
say "Checklist:"
say "  [ ] ssh key from the client is in ~/.ssh/authorized_keys (BatchMode login works)"
say "  [ ] Claude Code logged in in the GUI session on this Mac"
say "  [ ] claude-agent-acp available at the configured path"
say "  [ ] codex logged in (~/.codex/auth.json) and model set in ~/.codex/config.toml"
say "  [ ] The mapped project directory exists and is accessible to the SSH user"
