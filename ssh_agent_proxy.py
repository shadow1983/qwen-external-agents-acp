#!/usr/bin/env python3
"""Bridge a JSON-RPC stdio agent on a remote Mac over ssh.

Usage: ssh_agent_proxy.py <claude|codex> [agent args...]

- claude: unlocks the remote login keychain (password from this Mac's keychain
  item QWEN_AGENT_KEYCHAIN_SERVICE / QWEN_AGENT_KEYCHAIN_ACCOUNT, sent over
  stdin) so Claude Code's OAuth credentials are readable,
  then runs claude-agent-acp with optional ANTHROPIC_MODEL.
- codex: runs the codex CLI `app-server --stdio` (model from the remote
  ~/.codex/config.toml).
Local JSON-RPC "cwd" values are mapped to an existing directory on the remote
host using an explicit QWEN_AGENT_CWD_MAP rule, the same path, or a $HOME
remap. A missing or inaccessible project stops the proxy.

Configuration is read from environment variables (see config/agent_proxy.env.example).
"""
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading


def env(name, default=""):
    return os.environ.get(name, default)


HOST = env("QWEN_AGENT_SSH_HOST", "agent-remote")
REMOTE_HOME = env("QWEN_AGENT_REMOTE_HOME")
KEYCHAIN_SERVICE = env("QWEN_AGENT_KEYCHAIN_SERVICE", "qwen-acp-remote-password")
KEYCHAIN_ACCOUNT = env("QWEN_AGENT_KEYCHAIN_ACCOUNT")
CLAUDE_MODEL = env("QWEN_AGENT_CLAUDE_MODEL")
CLAUDE_BIN = env("QWEN_AGENT_CLAUDE_BIN", "$HOME/.local/bin/claude")
CLAUDE_ACP_BIN = env("QWEN_AGENT_CLAUDE_ACP_BIN", "/opt/homebrew/bin/claude-agent-acp")
CODEX_BIN = env("QWEN_AGENT_CODEX_BIN",
                "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
# Optional extra cwd remaps: comma-separated "local-rel=remote-rel" prefixes
# relative to the local and remote home directories, e.g.
# "Downloads/projects=Downloads/projects,Documents/work=work".
CWD_MAP = env("QWEN_AGENT_CWD_MAP")

SSH_OPTS = [
    "-T",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15",
    "-o", "ClearAllForwardings=yes",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
]

# Qwen's ACP executor caps initialize + session/new at 10 s total; the adapter
# on the remote host needs ~1.5-3.5 s to answer initialize (Claude Code init),
# so the proxy answers initialize immediately from this template and forwards
# the real request to the adapter in the background (its reply is validated
# and dropped).
CLAUDE_INIT_RESULT = {
    "protocolVersion": 1,
    "agentCapabilities": {
        "loadSession": True,
        "promptCapabilities": {"image": True, "embeddedContext": True},
        "mcpCapabilities": {"http": True, "sse": True, "acp": True},
        "sessionCapabilities": {},
    },
    "agentInfo": {"name": "claude-agent-acp", "title": "Claude Agent", "version": "0.120.0"},
    "authMethods": [],
    "_meta": {"sessionRead": {"supported": True}, "steering": {"supported": True}},
}

# Keep the delegated Claude Code away from lateral ssh/network-cli hops on the
# remote host (explicit deny rules via SDK settings.permissions.deny).
CLAUDE_DENY_RULES = [
    "Bash(ssh)", "Bash(ssh *)", "Bash(/usr/bin/ssh)", "Bash(/usr/bin/ssh *)",
    "Bash(scp)", "Bash(scp *)", "Bash(/usr/bin/scp)", "Bash(/usr/bin/scp *)",
    "Bash(sftp)", "Bash(sftp *)", "Bash(rsync)", "Bash(rsync *)",
    "Bash(mosh)", "Bash(mosh *)", "Bash(nc)", "Bash(nc *)",
    "Bash(ncat)", "Bash(ncat *)", "Bash(telnet)", "Bash(telnet *)",
]


def fail(msg):
    sys.stderr.write("ssh_agent_proxy: " + msg + "\n")
    sys.stderr.flush()
    # Safe from threads too (prepare() runs in a background thread).
    os._exit(1)


def dbg(msg):
    if os.environ.get("SSH_PROXY_DEBUG"):
        sys.stderr.write("ssh_agent_proxy[%d]: %s\n" % (os.getpid(), msg))
        sys.stderr.flush()


def warn(msg):
    sys.stderr.write("ssh_agent_proxy: " + msg + "\n")
    sys.stderr.flush()


def escape_security(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def ssh_command():
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*", HOST):
        fail("QWEN_AGENT_SSH_HOST must be an SSH alias or a [user@]hostname")

    qwen_dir = os.path.expanduser("~/.qwen")
    control_dir = os.path.join(qwen_dir, "ssh")
    # OpenSSH appends a 40-character hash and a temporary suffix. Darwin
    # limits Unix socket paths to 103 bytes.
    if len(os.fsencode(control_dir)) <= 44 and not any(c in control_dir for c in "%$"):
        try:
            parent = os.lstat(qwen_dir)
            if (stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid()
                    and not parent.st_mode & 0o022):
                try:
                    os.mkdir(control_dir, 0o700)
                except FileExistsError:
                    pass
                control = os.lstat(control_dir)
                if (stat.S_ISDIR(control.st_mode) and control.st_uid == os.getuid()
                        and not control.st_mode & 0o077):
                    return ["ssh"] + SSH_OPTS + [
                        "-o", "ControlMaster=auto", "-S", os.path.join(control_dir, "%C"),
                        "-o", "ControlPersist=60", HOST,
                    ]
        except OSError:
            pass
    return ["ssh"] + SSH_OPTS + ["-o", "ControlMaster=no", "-S", "none", HOST]


def valid_path(path):
    return path.startswith("/") and not any(c in path for c in "\0\n\r")


def resolve_remote(ssh):
    """Resolve the remote home directory (and keychain account) over ssh when unset."""
    global REMOTE_HOME, KEYCHAIN_ACCOUNT
    if not REMOTE_HOME:
        try:
            r = subprocess.run(
                ssh + ['printf "%s" "$HOME"'],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                REMOTE_HOME = r.stdout
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            pass
        if not valid_path(REMOTE_HOME):
            fail("cannot resolve $HOME over ssh host %s (set QWEN_AGENT_REMOTE_HOME)" % HOST)
    elif not valid_path(REMOTE_HOME):
        fail("QWEN_AGENT_REMOTE_HOME must be an absolute remote path")
    if not KEYCHAIN_ACCOUNT:
        KEYCHAIN_ACCOUNT = os.path.basename(REMOTE_HOME.rstrip("/"))


def remote_path(p):
    if p == "$HOME" or p.startswith("$HOME/"):
        return REMOTE_HOME.rstrip("/") + p[5:]
    if p == "~" or p.startswith("~/"):
        return REMOTE_HOME.rstrip("/") + p[1:]
    return p


def cwd_candidates(local):
    cands = [local]
    local_home = os.path.realpath(os.path.expanduser("~"))
    prefix_home = local_home.rstrip("/") + "/"
    if local.startswith(prefix_home):
        rest = local[len(prefix_home):]
        mapped = []
        for pair in CWD_MAP.split(",") if CWD_MAP else []:
            source, sep, target = pair.partition("=")
            source, target = source.strip(), target.strip()
            if (not sep or not source or any(
                    p.startswith("/") or ".." in p.split("/") for p in (source, target))):
                fail("QWEN_AGENT_CWD_MAP rules must use home-relative paths")
            source, target = source.rstrip("/"), target.rstrip("/")
            if rest == source or rest.startswith(source + "/"):
                suffix = rest[len(source):].lstrip("/")
                dest = os.path.join(REMOTE_HOME, target, suffix).rstrip("/") or "/"
                mapped.append((len(source), dest))
        if mapped:
            return [max(mapped, key=lambda rule: rule[0])[1]]
        cands.append(os.path.join(REMOTE_HOME, rest))
    return list(dict.fromkeys(cands))


def pick_remote_cwd(local, ssh):
    cands = cwd_candidates(local)
    probe = (
        'home=$(CDPATH= cd -P -- "$HOME" 2>/dev/null && pwd -P) || exit 1\n'
        "for d in " + " ".join(shlex.quote(c) for c in cands) + '; do\n'
        '  actual=$(CDPATH= cd -P -- "$d" 2>/dev/null && pwd -P) || continue\n'
        '  if [ "$actual" != "$home" ] && [ "$actual" != / ]; then\n'
        '    printf "%s" "$actual"; exit 0\n'
        '  fi\n'
        'done\n'
        'exit 1'
    )
    try:
        r = subprocess.run(
            ssh + [probe],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and valid_path(r.stdout):
            return r.stdout
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    return None


def read_keychain_password():
    try:
        r = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        if r.returncode == 0:
            pw = r.stdout.decode("utf-8")
            if pw.endswith("\n"):
                pw = pw[:-1]
            if pw and not any(c in pw for c in "\0\n\r"):
                return escape_security(pw)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    fail("cannot read a single-line remote login password from the client keychain")


def rewrite_cwd(obj, local, remote):
    if isinstance(obj, dict):
        res = {}
        for k, v in obj.items():
            if k == "cwd" and isinstance(v, str) and (v == local or os.path.realpath(v) == local):
                res[k] = remote
            else:
                res[k] = rewrite_cwd(v, local, remote)
        return res
    if isinstance(obj, list):
        return [rewrite_cwd(v, local, remote) for v in obj]
    return obj


CLAUDE_UNLOCK_LINES = r'''set +x
IFS= read -r pw_esc || exit 1
keychain_esc=$(printf "%s" "$HOME/Library/Keychains/login.keychain-db" | /usr/bin/sed 's/[\\"]/\\&/g')
printf 'unlock-keychain -p "%s" "%s"\n' "$pw_esc" "$keychain_esc" | /usr/bin/security -i >/dev/null 2>&1
unset pw_esc
/usr/bin/security find-generic-password -s "Claude Code-credentials" -w >/dev/null 2>&1 || {
    echo "ssh_agent_proxy: keychain unlock failed on remote host" >&2; exit 1;
}
'''


def build_remote_script(mode, remote_cwd, args):
    cd = (
        'target=%s\n' % shlex.quote(remote_cwd) +
        'home=$(CDPATH= cd -P -- "$HOME" 2>/dev/null && pwd -P) &&\n'
        'CDPATH= cd -P -- "$target" 2>/dev/null &&\n'
        '[ "$(pwd -P)" = "$target" ] && [ "$target" != "$home" ] && [ "$target" != / ] || {\n'
        '    echo "ssh_agent_proxy: remote project directory is unavailable" >&2; exit 1;\n'
        '}\n'
    )
    if mode == "claude":
        executable = remote_path(CLAUDE_ACP_BIN)
        setup = (
            CLAUDE_UNLOCK_LINES +
            'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"\n'
            'export CLAUDE_CODE_EXECUTABLE=%s\n' % shlex.quote(remote_path(CLAUDE_BIN))
        )
        if CLAUDE_MODEL:
            setup += 'export ANTHROPIC_MODEL=%s\n' % shlex.quote(CLAUDE_MODEL)
    elif mode == "codex":
        executable = remote_path(CODEX_BIN)
        setup = 'export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"\n'
    else:
        fail("unknown mode: " + mode)
    if not executable or executable.startswith("-"):
        fail("invalid remote agent executable")

    return (
        cd + setup +
        '[ . -ef "$target" ] && [ -x . ] || {\n'
        '    echo "ssh_agent_proxy: remote project directory is unavailable" >&2; exit 1;\n'
        '}\n'
        "exec " + " ".join(shlex.quote(a) for a in [executable] + args)
    )


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("claude", "codex"):
        fail("usage: ssh_agent_proxy.py <claude|codex> [args...]")
    mode = sys.argv[1]
    args = sys.argv[2:]

    try:
        local_cwd = os.path.realpath(os.getcwd())
    except OSError:
        fail("cannot determine the local project directory")
    if not valid_path(local_cwd) or local_cwd in ("/", os.path.realpath(os.path.expanduser("~"))):
        fail("start the proxy from a local project directory")
    ssh = ssh_command()
    write_lock = threading.Lock()
    id_lock = threading.Lock()
    swallow_ids = set()
    ready = threading.Event()
    state = {"proc": None}

    def write_client(data):
        with write_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def prepare():
        resolve_remote(ssh)
        remote_cwd = pick_remote_cwd(local_cwd, ssh)
        if remote_cwd is None:
            fail("no accessible remote project directory for %s on %s" % (local_cwd, HOST))
        if remote_cwd != local_cwd:
            warn("cwd %s -> %s on %s" % (local_cwd, remote_cwd, HOST))
        state["remote_cwd"] = remote_cwd
        remote_script = build_remote_script(mode, remote_cwd, args)
        pw = read_keychain_password() if mode == "claude" else None
        try:
            proc = subprocess.Popen(ssh + [remote_script], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError:
            fail("cannot start ssh")
        state["proc"] = proc
        dbg("ssh spawned pid=%s" % proc.pid)
        if pw is not None:
            try:
                proc.stdin.write((pw + "\n").encode())
                proc.stdin.flush()
            except BrokenPipeError:
                fail("ssh channel closed before auth")

        def pump_out():
            try:
                for raw in proc.stdout:
                    dbg("out %d bytes" % len(raw))
                    if mode == "claude":
                        try:
                            out_msg = json.loads(raw.decode("utf-8"))
                        except Exception:
                            out_msg = None
                        if isinstance(out_msg, dict) and out_msg.get("id") is not None:
                            with id_lock:
                                swallowed = out_msg.get("id") in swallow_ids
                                if swallowed:
                                    swallow_ids.discard(out_msg.get("id"))
                            if swallowed:
                                if out_msg.get("error") is not None:
                                    warn("adapter rejected initialize")
                                else:
                                    res = out_msg.get("result") or {}
                                    if res.get("protocolVersion") != CLAUDE_INIT_RESULT["protocolVersion"]:
                                        warn("adapter protocolVersion %r differs from proxy template" %
                                             res.get("protocolVersion"))
                                    ver = (res.get("agentInfo") or {}).get("version")
                                    if ver and ver != CLAUDE_INIT_RESULT["agentInfo"]["version"]:
                                        warn("adapter version %s differs from proxy template %s" %
                                             (ver, CLAUDE_INIT_RESULT["agentInfo"]["version"]))
                                dbg("dropped adapter initialize response")
                                continue
                    write_client(raw)
            except Exception as exc:
                dbg("out err %s" % exc)
            rc = proc.wait()
            dbg("ssh exited rc=%s" % rc)
            if rc != 0:
                warn("ssh exited rc=%s" % rc)
            # The client-facing loop blocks on stdin.readline(); exit promptly
            # so a dead ssh is never masked behind the synthetic initialize.
            os._exit(rc if rc >= 0 else 128 - rc)

        pump = threading.Thread(target=pump_out, daemon=True)
        state["pump"] = pump
        pump.start()
        ready.set()

    def on_term(signum, frame):
        proc = state.get("proc")
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        sys.exit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, on_term)
        except Exception:
            pass

    threading.Thread(target=prepare, daemon=True).start()
    try:
        while True:
            raw = sys.stdin.buffer.readline()
            if not raw:
                break
            dbg("in %d bytes" % len(raw))
            try:
                msg = json.loads(raw.decode("utf-8"))
            except Exception:
                msg = None
            params = msg.get("params") if isinstance(msg, dict) else None
            cwd = params.get("cwd") if isinstance(params, dict) else None
            if cwd is not None and (not isinstance(cwd, str) or not cwd
                                    or "\0" in cwd or os.path.realpath(cwd) != local_cwd):
                if msg.get("id") is not None:
                    error = {"jsonrpc": "2.0", "id": msg["id"], "error": {
                        "code": -32602,
                        "message": "cwd must match the proxy's local project directory",
                    }}
                    write_client((json.dumps(error) + "\n").encode())
                else:
                    warn("ignoring notification with a different project directory")
                continue
            is_init = mode == "claude" and isinstance(msg, dict) and \
                msg.get("method") == "initialize" and msg.get("id") is not None
            if is_init:
                with id_lock:
                    swallow_ids.add(msg["id"])
                synthetic = {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": CLAUDE_INIT_RESULT,
                }
                write_client((json.dumps(synthetic, separators=(",", ":")) + "\n").encode())
                dbg("answered initialize locally")
            # Even initialize can carry a cwd. Never send the original local
            # path because SSH setup took longer than an assumed deadline.
            ready.wait()
            if msg is not None:
                msg = rewrite_cwd(msg, local_cwd, state["remote_cwd"])
                if mode == "claude" and isinstance(msg, dict) and msg.get("method") == "session/new":
                    params = msg.setdefault("params", {})
                    meta = params.setdefault("_meta", {})
                    cc = meta.setdefault("claudeCode", {})
                    opts = cc.setdefault("options", {})
                    opts.setdefault("settingSources", [])
                    opts.setdefault("plugins", [])
                    settings = opts.setdefault("settings", {})
                    perms = settings.setdefault("permissions", {})
                    deny = perms.setdefault("deny", [])
                    if isinstance(deny, list):
                        for rule in CLAUDE_DENY_RULES:
                            if rule not in deny:
                                deny.append(rule)
                data = (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
            else:
                data = raw if raw.endswith(b"\n") else raw + b"\n"
            proc = state["proc"]
            proc.stdin.write(data)
            proc.stdin.flush()
    except BrokenPipeError:
        pass
    except Exception as exc:
        fail("cannot process client input (%s)" % type(exc).__name__)

    ready.wait()
    try:
        state["proc"].stdin.close()
    except BrokenPipeError:
        pass
    state["pump"].join()


if __name__ == "__main__":
    main()
