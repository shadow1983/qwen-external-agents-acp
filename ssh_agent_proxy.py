#!/usr/bin/env python3
"""Bridge a JSON-RPC stdio agent on a remote Mac over ssh.

Usage: ssh_agent_proxy.py <claude|codex> [agent args...]

- claude: unlocks the remote login keychain (password from this Mac's keychain
  item QWEN_AGENT_KEYCHAIN_SERVICE / QWEN_AGENT_KEYCHAIN_ACCOUNT or a 0600 file,
  sent over stdin, never argv) so Claude Code's OAuth credentials are readable,
  then runs claude-agent-acp with optional ANTHROPIC_MODEL.
- codex: runs the codex CLI `app-server --stdio` (model from the remote
  ~/.codex/config.toml).
Local JSON-RPC "cwd" values are mapped to an existing directory on the remote
host (same path, $HOME remap, or configured QWEN_AGENT_CWD_MAP rules, else a
scratch directory on the remote host).

Configuration is read from environment variables (see config/agent_proxy.env.example).
"""
import json
import os
import shlex
import signal
import subprocess
import sys
import threading


def env(name, default=""):
    return os.environ.get(name, default)


HOST = env("QWEN_AGENT_SSH_HOST", "agent-remote")
REMOTE_HOME = env("QWEN_AGENT_REMOTE_HOME")
REMOTE_SCRATCH = env("QWEN_AGENT_REMOTE_SCRATCH", "/tmp/qwen-agent-cwd")
KEYCHAIN_SERVICE = env("QWEN_AGENT_KEYCHAIN_SERVICE", "qwen-acp-remote-password")
KEYCHAIN_ACCOUNT = env("QWEN_AGENT_KEYCHAIN_ACCOUNT")
PASSWORD_FILE = os.path.expanduser(
    env("QWEN_AGENT_PASSWORD_FILE", "~/.qwen/bin/.remote_login_password"))
CLAUDE_MODEL = env("QWEN_AGENT_CLAUDE_MODEL")
CLAUDE_BIN = env("QWEN_AGENT_CLAUDE_BIN", "$HOME/.local/bin/claude")
CLAUDE_ACP_BIN = env("QWEN_AGENT_CLAUDE_ACP_BIN", "/opt/homebrew/bin/claude-agent-acp")
CODEX_BIN = env("QWEN_AGENT_CODEX_BIN",
                "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
# Optional extra cwd remaps: comma-separated "local-rel=remote-rel" prefixes
# relative to the local and remote home directories, e.g.
# "Downloads/projects=Downloads/projects,Documents/work=work".
CWD_MAP = env("QWEN_AGENT_CWD_MAP")
READY_TIMEOUT = 8.0

SSH_OPTS = [
    "-T",
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15",
    "-o", "ControlMaster=auto",
    "-o", "ControlPath=/tmp/qwen-acp-%C",
    "-o", "ControlPersist=60",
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


def resolve_remote():
    """Resolve the remote home directory (and keychain account) over ssh when unset."""
    global REMOTE_HOME, KEYCHAIN_ACCOUNT
    if not REMOTE_HOME:
        try:
            r = subprocess.run(
                ["ssh"] + SSH_OPTS + [HOST, 'printf "%s" "$HOME"'],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            if r.returncode == 0 and r.stdout.strip():
                REMOTE_HOME = r.stdout.strip()
        except Exception:
            pass
        if not REMOTE_HOME:
            fail("cannot resolve $HOME over ssh host %s (set QWEN_AGENT_REMOTE_HOME)" % HOST)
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
    local_home = os.path.expanduser("~")
    prefix_home = local_home.rstrip("/") + "/"
    if local.startswith(prefix_home):
        rest = local[len(prefix_home):]
        cands.append(REMOTE_HOME.rstrip("/") + "/" + rest)
        for pair in CWD_MAP.split(","):
            if "=" not in pair:
                continue
            lrel, rrel = [p.strip().strip("/") for p in pair.split("=", 1)]
            if lrel and rest.startswith(lrel + "/"):
                cands.append(REMOTE_HOME.rstrip("/") + "/" + rrel + "/" + rest[len(lrel) + 1:])
    seen = set()
    out = []
    for c in cands:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def pick_remote_cwd(local):
    cands = cwd_candidates(local)
    # NOTE: $HOME is intentionally not a fallback - the agent must not work in
    # the remote home; a dedicated scratch dir is used when no candidate exists.
    probe = (
        "for d in " + " ".join(shlex.quote(c) for c in cands) + '; do '
        '[ -d "$d" ] && { printf "%s" "$d"; exit 0; }; done; '
        'mkdir -p ' + shlex.quote(REMOTE_SCRATCH) +
        ' 2>/dev/null; printf "%s" ' + shlex.quote(REMOTE_SCRATCH)
    )
    try:
        r = subprocess.run(
            ["ssh"] + SSH_OPTS + [HOST, probe],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def read_keychain_password():
    try:
        r = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and r.stdout:
            return r.stdout.rstrip("\n")
    except Exception:
        pass
    try:
        with open(PASSWORD_FILE, "r") as fh:
            pw = fh.read().rstrip("\n")
    except Exception:
        pw = ""
    if pw:
        # Try to migrate the plaintext file into this Mac's keychain (the
        # wrapper runs inside the GUI session where the keychain is unlocked).
        try:
            cmd = 'add-generic-password -U -a "%s" -s "%s" -w "%s"\n' % (
                escape_security(KEYCHAIN_ACCOUNT),
                escape_security(KEYCHAIN_SERVICE),
                escape_security(pw))
            subprocess.run(
                ["/usr/bin/security", "-i"],
                input=cmd, capture_output=True, text=True, timeout=10)
            chk = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                 "-a", KEYCHAIN_ACCOUNT, "-w"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            if chk.returncode == 0 and chk.stdout.rstrip("\n") == pw:
                try:
                    os.remove(PASSWORD_FILE)
                except Exception:
                    pass
                warn("migrated %s into the login keychain and removed the file" % PASSWORD_FILE)
        except Exception:
            pass
        return pw
    fail("no remote login password (keychain item %s / %s or %s)" % (
        KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, PASSWORD_FILE))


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


CLAUDE_UNLOCK_LINES = r'''IFS= read -r pw
pw_esc=$(printf "%s" "$pw" | sed "s/\\\\/\\\\\\\\/g; s/\"/\\\\\"/g")
printf 'unlock-keychain -p "%s" "%s"\n' "$pw_esc" "$HOME/Library/Keychains/login.keychain-db" | /usr/bin/security -i >/dev/null 2>&1
/usr/bin/security find-generic-password -s "Claude Code-credentials" -w >/dev/null 2>&1 || echo "ssh_agent_proxy: keychain unlock failed on remote host" >&2
'''


def build_remote_script(mode, remote_cwd, args):
    quoted = " ".join(shlex.quote(a) for a in args)
    cd = 'cd %s 2>/dev/null || cd "$HOME"' % shlex.quote(remote_cwd)
    run_bg = (
        '{cmd} {args} &\n'
        'apid=$!\n'
        "trap 'kill -TERM \"$apid\" 2>/dev/null; wait \"$apid\" 2>/dev/null; exit 143' HUP TERM INT\n"
        'wait "$apid"\n'
    )
    if mode == "claude":
        model_line = ""
        if CLAUDE_MODEL:
            model_line = 'export ANTHROPIC_MODEL=%s\n' % shlex.quote(CLAUDE_MODEL)
        return (
            CLAUDE_UNLOCK_LINES +
            'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"\n'
            'export CLAUDE_CODE_EXECUTABLE=%s\n' % shlex.quote(remote_path(CLAUDE_BIN)) +
            model_line +
            cd + "\n" +
            run_bg.format(cmd=shlex.quote(remote_path(CLAUDE_ACP_BIN)), args=quoted)
        )
    if mode == "codex":
        return (
            'export PATH="/usr/bin:/bin:/usr/sbin:/sbin"\n'
            + cd + "\n" +
            run_bg.format(cmd=shlex.quote(remote_path(CODEX_BIN)), args=quoted)
        )
    fail("unknown mode: " + mode)


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("claude", "codex"):
        fail("usage: ssh_agent_proxy.py <claude|codex> [args...]")
    mode = sys.argv[1]
    args = sys.argv[2:]

    local_cwd = os.getcwd()
    write_lock = threading.Lock()
    id_lock = threading.Lock()
    send_lock = threading.Lock()
    pending_lock = threading.Lock()
    swallow_ids = set()
    pending = []
    ready = threading.Event()
    cwd_ready = threading.Event()
    state = {"proc": None, "remote_cwd": None}

    def write_client(data):
        with write_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def forward(data):
        with pending_lock:
            if not ready.is_set():
                pending.append(data)
                return
        with send_lock:
            proc = state["proc"]
            if proc is None:
                return
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except Exception:
                pass

    def prepare():
        resolve_remote()
        remote_cwd = pick_remote_cwd(local_cwd)
        if remote_cwd is None:
            warn("cannot reach %s to resolve cwd" % HOST)
            os._exit(1)
        if remote_cwd != local_cwd:
            if remote_cwd == REMOTE_SCRATCH:
                warn("no matching dir on %s; using scratch cwd %s (local %s)" % (
                    HOST, remote_cwd, local_cwd))
            else:
                warn("cwd %s -> %s on %s" % (local_cwd, remote_cwd, HOST))
        state["remote_cwd"] = remote_cwd
        cwd_ready.set()
        remote_script = build_remote_script(mode, remote_cwd, args)
        dbg("cwd %s -> %s" % (local_cwd, remote_cwd))
        pw = read_keychain_password() if mode == "claude" else None
        proc = subprocess.Popen(
            ["ssh"] + SSH_OPTS + [HOST, remote_script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        state["proc"] = proc
        dbg("ssh spawned pid=%s" % proc.pid)
        if pw is not None:
            try:
                proc.stdin.write((pw + "\n").encode())
                proc.stdin.flush()
                dbg("pw sent")
            except BrokenPipeError:
                warn("ssh channel closed before auth")
                os._exit(1)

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
                                    warn("adapter initialize error: %s" % json.dumps(out_msg["error"])[:400])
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
            os._exit(rc if rc >= 0 else 1)

        threading.Thread(target=pump_out, daemon=True).start()

        with send_lock:
            with pending_lock:
                ready.set()
                items = pending[:]
                pending.clear()
            for data in items:
                try:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                except Exception:
                    break

    threading.Thread(target=prepare, daemon=True).start()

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
            if not is_init:
                # cwd rewrite / session-new options need the resolved remote cwd
                cwd_ready.wait(9.0)
            remote_cwd = state.get("remote_cwd")
            try:
                if msg is not None and remote_cwd:
                    msg = rewrite_cwd(msg, local_cwd, remote_cwd)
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
                if msg is not None:
                    data = (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
                else:
                    data = raw if raw.endswith(b"\n") else raw + b"\n"
            except Exception:
                data = raw if raw.endswith(b"\n") else raw + b"\n"
            forward(data)
    except BrokenPipeError:
        pass
    except Exception as exc:
        sys.stderr.write("ssh_agent_proxy: stdin pump: %s\n" % exc)

    if ready.wait(READY_TIMEOUT):
        with send_lock:
            proc = state["proc"]
            if proc is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
    proc = state.get("proc")
    if proc is None:
        sys.exit(1)
    rc = proc.wait()
    sys.exit(rc if rc >= 0 else 1)


if __name__ == "__main__":
    main()
