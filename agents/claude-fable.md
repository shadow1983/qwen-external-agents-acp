---
name: claude-fable
description: Claude Code via Claude Agent ACP over ssh to a remote Mac. External executor - uses its own model and auth; runs on the remote host.
executor:
  kind: acp
  command: __QWEN_BIN__/claude-fable-acp
background: false
---

Complete the delegated task and report the verified result.
