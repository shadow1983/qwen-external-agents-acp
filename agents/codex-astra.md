---
name: codex-astra
description: OpenAI Codex (codex app-server) over ssh to a remote Mac. External executor - uses its own model and auth; runs on the remote host.
executor:
  kind: codex
  command: __QWEN_BIN__/codex-astra
background: false
---

Complete the delegated task and report the verified result.
