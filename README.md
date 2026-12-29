# qwen-external-agents-acp

Bridge Claude Code and OpenAI Codex from a remote Mac into Qwen Code Desktop as external subagents over SSH + JSON-RPC (ACP).

## What it does

Qwen Code can run external agents as subagents. This repo wires two of them to CLIs that are already logged in on another Mac ("the remote host"):

```
Qwen Code (client Mac)
  │  spawns agent command (ACP / codex executor, JSON-RPC over stdio)
  ▼
~/.qwen/bin/claude-fable-acp  |  ~/.qwen/bin/codex-astra      (wrapper, sources agent_proxy.env)
  ▼
~/.qwen/bin/ssh_agent_proxy.py <claude|codex>
  │  - maps the local cwd to an existing dir on the remote host
  │  - claude: sends the remote login password over stdin, unlocks the remote login keychain,
  │            runs claude-agent-acp (Claude Code ACP adapter) with its logged-in credentials
  │  - codex: runs the codex CLI app-server --stdio (model from remote ~/.codex/config.toml)
  ▼
ssh <host> ───► remote Mac: claude-agent-acp → Claude Code  |  codex app-server
```

The agent runs on the remote Mac and sees the **remote** filesystem, not the local one. Only the JSON-RPC traffic crosses SSH.

Why a proxy instead of pointing Qwen straight at an ssh command:

- Qwen's external ACP executor hard-caps `initialize` + `session/new` at 10 s. The proxy answers `initialize` immediately from a template and forwards the real request in the background (its reply is validated and dropped).
- It injects `_meta.claudeCode.options = {settingSources: [], plugins: []}` into `session/new` so the remote adapter does not spend seconds loading plugins.
- It remaps the JSON-RPC `cwd` to a directory that exists on the remote host.
- It unlocks the remote login keychain for the Claude Code OAuth credentials (never putting the password on argv).

## Requirements

Client Mac (where Qwen Code runs):

- macOS, `python3` (Xcode command line tools), `ssh` with key-based passwordless login to the remote host (`ssh -o BatchMode=yes <host> true` works).
- Qwen Code Desktop with external agent support (`executor:` frontmatter in agent files).

Remote Mac:

- macOS, Remote Login enabled, SSH key from the client in `~/.ssh/authorized_keys`.
- Claude Code installed at `~/.local/bin/claude` and logged in **in its GUI session** (subscription or API auth). SSH sessions see an empty keychain until the proxy unlocks it.
- `claude-agent-acp` npm package installed globally (`npm install -g claude-agent-acp`), usually at `/opt/homebrew/bin/claude-agent-acp` on Apple Silicon.
- Codex CLI: the binary bundled with ChatGPT.app (`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`) or the npm package (`npm install -g @openai/codex`, then point `QWEN_AGENT_CODEX_BIN` at it). Logged in (`~/.codex/auth.json`), model chosen in `~/.codex/config.toml`.

## Install on the client Mac

```sh
git clone git@github.com:shadow1983/qwen-external-agents-acp.git
cd qwen-external-agents-acp
bash install.sh            # add --no-builtin-links to skip /usr/local/bin routing
```

`install.sh` copies into `~/.qwen`:

| File | Purpose |
| --- | --- |
| `~/.qwen/bin/ssh_agent_proxy.py` | the bridge |
| `~/.qwen/bin/claude-fable-acp` | wrapper: proxy in `claude` mode |
| `~/.qwen/bin/codex-astra` | wrapper: proxy in `codex` mode |
| `~/.qwen/bin/agent_proxy.env` | your configuration (0600, created from the example, never overwritten) |
| `~/.qwen/agents/claude-fable.md` | Qwen agent (ACP executor) |
| `~/.qwen/agents/codex-astra.md` | Qwen agent (codex executor) |

It also routes Qwen's built-in `claude-code` and `codex` subagent types through the bridge by linking `/usr/local/bin/claude-agent-acp` and `/usr/local/bin/codex` to the wrappers. An existing non-matching `/usr/local/bin/codex` is kept as `/usr/local/bin/codex-local`. If `/usr/local/bin` is not writable the script prints the `sudo` command instead.

The wrappers are named `claude-fable` / `codex-astra`; the names are arbitrary — edit the agent files if you want different agent names.

## Configure `~/.qwen/bin/agent_proxy.env`

See `config/agent_proxy.env.example` for the annotated file. Variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `QWEN_AGENT_SSH_HOST` | `agent-remote` | ssh alias of the remote Mac (from `~/.ssh/config`) |
| `QWEN_AGENT_REMOTE_HOME` | *(resolved over ssh)* | remote user's home; leave empty to auto-detect |
| `QWEN_AGENT_REMOTE_SCRATCH` | `/tmp/qwen-agent-cwd` | fallback cwd on the remote host when the local cwd does not exist there |
| `QWEN_AGENT_KEYCHAIN_SERVICE` | `qwen-acp-remote-password` | keychain item on the client holding the remote login password |
| `QWEN_AGENT_KEYCHAIN_ACCOUNT` | *(remote user name)* | keychain account for that item |
| `QWEN_AGENT_PASSWORD_FILE` | `~/.qwen/bin/.remote_login_password` | optional 0600 password-file fallback (auto-migrated to the keychain and deleted) |
| `QWEN_AGENT_CLAUDE_MODEL` | *(empty)* | exported as `ANTHROPIC_MODEL` for Claude Code; examples: `claude-fable-5-2` — use whatever your Claude login exposes |
| `QWEN_AGENT_CLAUDE_BIN` | `$HOME/.local/bin/claude` | remote Claude Code executable (`$HOME` / `~` expand against the remote home) |
| `QWEN_AGENT_CLAUDE_ACP_BIN` | `/opt/homebrew/bin/claude-agent-acp` | remote ACP adapter |
| `QWEN_AGENT_CODEX_BIN` | ChatGPT.app bundle path | remote codex CLI |
| `QWEN_AGENT_CWD_MAP` | *(empty)* | comma-separated `local-rel=remote-rel` prefix remaps relative to the homes, e.g. `Downloads/projects=Downloads/projects` |

Example `~/.ssh/config` entry on the client:

```
Host agent-remote
  HostName <remote-ip-or-name>
  User <remote-user>
  IdentityFile ~/.ssh/id_ed25519
  IdentitiesOnly yes
```

## Store the remote login password

Claude Code stores its OAuth credentials in the remote login keychain. An SSH session does not unlock it, so over SSH Claude Code reports `Not logged in`. The proxy unlocks it with the remote user's login password, which must be available on the client:

Preferred — macOS keychain on the client (interactive `-w` prompt, nothing in shell history):

```sh
security add-generic-password -U -a "<remote-user>" -s "<keychain-service>" -w
```

The service/account must match `QWEN_AGENT_KEYCHAIN_SERVICE` / `_ACCOUNT` (defaults: `qwen-acp-remote-password` / remote user name).

Fallback — a `0600` file at `QWEN_AGENT_PASSWORD_FILE`; on the first successful run the proxy moves it into the client's keychain and deletes the file.

## Prepare the remote Mac

```sh
scp remote-setup.sh <host>:/tmp/remote-setup.sh
ssh <host> bash /tmp/remote-setup.sh
```

It checks (and where possible installs) Claude Code, `claude-agent-acp`, the codex CLI, `~/.codex/config.toml`, creates `/tmp/qwen-agent-cwd` and prints the remaining manual checklist (GUI login for Claude Code, `codex login`, Remote Login).

## Using in Qwen Code

Delegate to `claude-fable` (Claude Code) or `codex-astra` (Codex), or to the built-in `claude-code` / `codex` subagent types when builtin links were installed. They are **external subagents**, not model-provider entries — they do not appear in the Desktop model dropdown. The delegated agent works on the remote host's copy of the directory (the local cwd is mapped: same path, `$HOME` remap, any `QWEN_AGENT_CWD_MAP` rules, otherwise the scratch dir). A warning on stderr tells you when a mapping happened.

## Security notes

- No passwords or tokens are stored in this repo or in `agent_proxy.env`; the password lives only in the client keychain (or the transient 0600 file).
- The password is sent to `ssh` on stdin and passed to `security -i` on the remote side; it never appears in argv of the proxy process.
- `ssh` is run with `BatchMode=yes`, `ConnectTimeout=10`, `ServerAliveInterval=15` and a control master socket `/tmp/qwen-acp-%C` (`ControlPersist=60`).
- The injected Claude Code permission deny rules block lateral `ssh`, `scp`, `sftp`, `rsync`, `mosh`, `nc`, `ncat`, `telnet` from the delegated agent. Review `CLAUDE_DENY_RULES` in `ssh_agent_proxy.py` if your threat model differs.
- If no remote directory matches the local cwd the agent is placed in a scratch dir, never the remote `$HOME`.

## Troubleshooting

- `keychain unlock failed on remote host` — wrong/missing remote password or the keychain item name does not match the env file. Verify the remote login with `ssh <host> 'security find-generic-password -s "Claude Code-credentials" -w'` (after unlocking).
- Claude says `Not logged in` over SSH — log in once in the remote GUI session.
- `no matching dir on <host>; using scratch cwd` — the local project path does not exist on the remote host; create it there or work in a shared path.
- Timeouts in `initialize` / `session/new` — check `SSH_PROXY_DEBUG=1` stderr from the proxy; a slow adapter or a missing `claude-agent-acp` on the remote host shows up there.
- `ssh exited rc=255` — `BatchMode` login failed (key not authorized, host unreachable, wrong alias).

## License

MIT License with Attribution Requirement — Copyright (c) 2026 shadow1983 (vroves.com) <yuri.bulava@gmail.com>. Any use, distribution or modification must retain the copyright and attribution notice ("Based on software by shadow1983 (vroves.com) <yuri.bulava@gmail.com>"); see LICENSE.
