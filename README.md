# Remote agents for IDEs

Run Claude Code or Codex on a remote Mac or Windows machine from a compatible local IDE or terminal over SSH. The standalone Python launcher supports macOS and native Windows on either side. It connects one local project to one explicitly selected remote project. It does not synchronize files or provide a sandbox. Agent actions affect the remote filesystem and run with the remote user's permissions.

## Prepare both machines

1. Install Python 3.10 or newer and OpenSSH on the client. On the remote host, make Python 3.10 or newer available as `python3` on macOS or `python` on Windows.
2. Enable SSH on the remote machine. The owner verifies the host key independently and configures key-based access for an SSH alias. BatchMode must work without prompts. Stop if the host key changes unexpectedly.
3. Install and authenticate the intended native agent or adapter on the remote host. The owner handles credentials directly. Never print or share secrets. Select an existing absolute remote project path and an existing local workspace path. Ensure they contain the intended files independently. The IDE session working directory must be exactly the configured local root, meaning the same physical folder. A nested workspace needs its own explicit `--local-cwd` and `--remote-cwd` pair. The owner should verify the remote checkout, links and junctions, and remote account permissions.
4. For ACP clients disable local MCP forwarding and avoid client filesystem or terminal callbacks. Review the agent's permissions before use. Never assume a prompt was approved automatically.

## Launcher modes

`remote_agent.py` offers `claude-acp` and `codex-acp` for real ACP adapters, `codex-app-server` for the distinct Codex app-server protocol, and `claude-cli` and `codex-cli` for interactive terminals. Use the protocol expected by the client. The [Claude ACP adapter](https://github.com/agentclientprotocol/claude-agent-acp), [Codex ACP adapter](https://github.com/agentclientprotocol/codex-acp), and [Codex app-server documentation](https://developers.openai.com/codex/app-server/) describe their respective programs.

On a macOS client, for a remote Mac, an interactive example is

```sh
python3 remote_agent.py codex-cli --host agent-remote --remote-os macos --local-cwd /Users/me/project --remote-cwd /Users/remote/project
```

On a Windows client, for a remote Windows host, PowerShell can run

```powershell
python remote_agent.py codex-cli --host agent-remote --remote-os windows --local-cwd 'C:\Users\me\project' --remote-cwd 'C:\Users\remote\project'
```

For either mixed pairing use the client Python command and local path syntax from the first or second example, and the `--remote-os` and remote path syntax matching the remote host. Replace example paths and alias with your own. `--remote-bin` selects an absolute remote executable when it is not available on the remote PATH. On Windows use a native `.exe`, not a `.cmd` shim. For the official npm Codex ACP package, `--remote-bin 'C:\absolute\path\to\node_modules\@agentclientprotocol\codex-acp\dist\index.js'` selects its JavaScript entry. The remote host needs `node.exe` on PATH. ACP JavaScript entries and native executables are alternatives.

## IDE configuration

Merge these examples into the existing configuration, replacing every example path and alias with your own. Do not overwrite unrelated settings. The remote project must already exist. Windows remote paths must be absolute drive paths.

For [Zed](https://zed.dev/docs/ai/external-agents) on macOS connecting Claude ACP to Windows, add this entry to the `agent_servers` object in settings.

```json
{
  "agent_servers": {
    "Remote Claude": {
      "type": "custom",
      "command": "/usr/local/bin/python3",
      "args": ["/Users/me/tools/remote_agent.py", "claude-acp", "--host", "agent-remote", "--remote-os", "windows", "--local-cwd", "/Users/me/project", "--remote-cwd", "C:\\Users\\remote\\project", "--remote-bin", "C:\\tools\\claude-agent-acp.exe"]
    }
  }
}
```

For [JetBrains](https://www.jetbrains.com/help/air/air-in-ides-manage-agents.html) on native Windows connecting Codex ACP to macOS, merge this entry into the user-home `~/.jetbrains/acp.json`.

```json
{
  "agent_servers": {
    "Remote Codex": {
      "command": "C:\\Python312\\python.exe",
      "args": ["C:\\Users\\me\\tools\\remote_agent.py", "codex-acp", "--host", "agent-remote", "--remote-os", "macos", "--local-cwd", "C:\\Users\\me\\project", "--remote-cwd", "/Users/remote/project", "--remote-bin", "/opt/homebrew/bin/codex-acp"],
      "use_idea_mcp": false,
      "use_custom_mcp": false
    }
  }
}
```

Qwen's [subagent documentation](https://github.com/QwenLM/qwen-code/blob/main/docs/users/features/sub-agents.md) excludes native Windows external executors. On Windows use a compatible native IDE or integrated terminal with the standalone launcher, or use WSL for Qwen. Any IDE with an integrated terminal can use the CLI modes.

On a supported Qwen client, add a file such as `.qwen/agents/remote-codex.md` with the following frontmatter and instructions. The `codex` executor expects the app-server protocol.

```markdown
---
name: remote-codex
description: Codex on the remote Mac
executor:
  kind: codex
  command: /usr/local/bin/python3
  args: ["/Users/me/tools/remote_agent.py", "codex-app-server", "--host", "agent-remote", "--remote-os", "macos", "--local-cwd", "/Users/me/project", "--remote-cwd", "/Users/remote/project"]
---

Work in the selected remote project and report the result.
```

For an ACP adapter use `kind: acp` and the matching `claude-acp` or `codex-acp` launcher mode. External agent aliases do not appear in the model dropdown.

## Legacy macOS Qwen bridge

The legacy wrappers support Mac-to-Mac named agents. On the client run `bash install.sh --no-builtin-links`. It installs user-level files and retains existing configuration. Previously created system links are not removed. Edit the private `~/.qwen/bin/agent_proxy.env` to set the verified SSH alias and remote executable paths. Preserve literal `$HOME` in remote path values so it refers to the remote user. For example, use `QWEN_AGENT_CLAUDE_BIN='$HOME/.local/bin/claude'`. The installer preserves an existing environment file, so check it for an unquoted `$HOME` when updating.

For different home-relative project layouts, set `QWEN_AGENT_CWD_MAP` in that file. For example `Downloads/projects=work` maps a project below the client's `~/Downloads/projects` to the matching project below the remote `~/work`. The remote project must already exist. The longest matching prefix wins. There is no scratch fallback.

For Claude, the owner can use Keychain Access on the client to create the named item matching the configured service and account with the remote login password. Do not print or log it. The legacy Claude workflow sends the remote account login password through verified SSH stdin to unlock the remote Keychain. The remote login keychain and Claude GUI login must be available. The standalone launcher uses preauthenticated tools only. Run `remote-setup.sh` on the remote Mac for a check-only readiness report. Select the installed `claude-fable` or `codex-astra` external subagent in Qwen. They are aliases, not model dropdown entries.

For a connection failure, check host identity, BatchMode access and alias first. For a missing project, verify the remote directory and mapping. For Claude login failures, check the remote GUI login and keychain access without exposing credentials. An initialization response alone does not prove that the remote adapter is ready. Stop and inspect the first failure before retrying.

Run the unit suite from the repository root with `python -m unittest discover -s tests`.

## License

Copyright © 2026 Yuri Bulava · vroves.com · yuri.bulava@gmail.com

Yuri Bulava is the author and copyright holder. The [Yuri Bulava Attribution License 1.0](LICENSE) permits use, modification and redistribution, including commercial use, subject to its credit and license conditions.
