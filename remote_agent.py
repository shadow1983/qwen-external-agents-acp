#!/usr/bin/env python3
"""Launch an authenticated agent on an SSH host from an IDE or terminal."""

import argparse
import base64
import json
import ntpath
import os
import re
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath


PROGRAMS = {
    "claude-acp": ("claude-agent-acp",),
    "codex-acp": ("codex-acp",),
    "codex-app-server": ("codex", "app-server"),
    "claude-cli": ("claude",),
    "codex-cli": ("codex",),
}
SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=2",
    "-o", "ClearAllForwardings=yes",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
    "-o", "ControlPath=none",
)
EXTRA_ROOTS = ("additionalDirectories", "additionalRoots", "workspaceFolders", "workspaceRoots", "writableRoots")
ACP_WORKSPACE_METHODS = ("session/new", "session/load", "session/resume")
CLOSE_TIMEOUT = 3

# Only constant ASCII code goes into the remote shell command. The argument
# contains structured data, never shell words or Python source.
BOOTSTRAP = r"""
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

def main():
    platform, directory, binary, arguments = json.loads(base64.urlsafe_b64decode(sys.argv[1]))
    if sys.version_info < (3, 10):
        sys.exit('remote-agent: remote Python 3.10 or newer is required')
    if not sys.platform == platform:
        sys.exit('remote-agent: host OS does not match --remote-os')
    project = Path(directory).resolve(strict=True)
    if not project.is_dir() or project == Path.home().resolve() or project == project.parent:
        sys.exit('remote-agent: select an existing project directory')
    path = Path(binary)
    if not path.is_absolute():
        for item in os.get_exec_path():
            folder = Path(item)
            if not folder.is_absolute():
                continue
            candidate = (folder / binary).resolve()
            if candidate.is_relative_to(project):
                continue
            if platform == 'win32' and not candidate.suffix.lower() == '.exe':
                continue
            if candidate.is_file() and os.access(candidate, os.X_OK):
                path = candidate
                break
    if not path.is_absolute() or not path.is_file():
        sys.exit('remote-agent: executable unavailable, check remote PATH or set --remote-bin')
    path = path.resolve()
    if platform == 'win32':
        if not path.suffix.lower() == '.exe' or path.is_relative_to(project):
            sys.exit('remote-agent: Windows requires a native .exe outside the project directory')
        if binary == 'node.exe':
            adapter = Path(arguments[0]).resolve(strict=True)
            if not adapter.is_file() or not adapter.suffix.lower() == '.js' or adapter.is_relative_to(project):
                sys.exit('remote-agent: select an installed .js adapter outside the project directory')
            arguments[0] = str(adapter)
    if not os.access(path, os.X_OK):
        sys.exit('remote-agent: executable unavailable, check --remote-bin')
    sys.exit(subprocess.call([str(path), *arguments], cwd=project))

try:
    main()
except (OSError, RuntimeError):
    sys.exit('remote-agent: could not access the project or start the executable')
"""
BOOTSTRAP_ARG = "exec('" + BOOTSTRAP.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "')"


def windows_component(name):
    if (
        not name
        or name[-1] in ". "
        or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
    ):
        return False
    if hasattr(ntpath, "isreserved"):
        return not ntpath.isreserved(name)
    return not PureWindowsPath(name).is_reserved()


def remote_path(value, platform):
    path = PureWindowsPath(value) if platform == "win32" else PurePosixPath(value)
    if not path.is_absolute() or not path.name or ".." in path.parts or "\0" in value:
        raise ValueError("remote paths must be absolute and contain no parent traversal")
    if platform == "win32" and (
        not re.fullmatch(r"[A-Za-z]:", path.drive)
        or not all(windows_component(part) for part in path.parts[1:])
    ):
        raise ValueError("Windows remote paths must use a local drive and valid path components")
    return path


def parse_args(argv):
    if argv[:1] == ["codex-app-server"]:
        for trailer in (
            ["app-server", "--listen", "stdio://"],
            ["app-server", "--stdio"],
            ["app-server"],
        ):
            if argv[-len(trailer):] == trailer:
                argv = argv[:-len(trailer)]
                break

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=PROGRAMS)
    parser.add_argument("--host", required=True, help="verified SSH config alias")
    parser.add_argument("--remote-os", required=True, choices=("macos", "windows"))
    parser.add_argument("--remote-cwd", required=True, help="absolute project path on the SSH host")
    parser.add_argument("--local-cwd", help="absolute IDE workspace path, defaults to the current directory")
    parser.add_argument("--remote-bin", help="absolute path to the remote executable")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}", args.host):
        parser.error("--host must be a simple SSH alias, without a user, port, or extra options")
    args.platform = "win32" if args.remote_os == "windows" else "darwin"
    try:
        args.remote_cwd = remote_path(args.remote_cwd, args.platform)
        if args.remote_bin is not None:
            args.remote_bin = remote_path(args.remote_bin, args.platform)
            if args.platform == "win32":
                extensions = (".exe", ".js") if args.mode.endswith("-acp") else (".exe",)
                if args.remote_bin.suffix.lower() not in extensions:
                    raise ValueError("Windows --remote-bin requires a native .exe or an installed .js entry for ACP")
        local_cwd = Path(args.local_cwd) if args.local_cwd else Path.cwd()
        if not local_cwd.is_absolute() or ".." in local_cwd.parts:
            raise ValueError("--local-cwd must be an absolute directory without parent traversal")
        args.local_root = local_cwd.resolve(strict=True)
        if not args.local_root.is_dir():
            raise ValueError("--local-cwd must be an existing directory")
    except (OSError, RuntimeError):
        parser.error("--local-cwd must be an accessible directory")
    except ValueError as exc:
        parser.error(str(exc))
    return args


def client_ssh(workspace):
    if sys.platform != "win32":
        return "ssh"
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    system_dirs = (system / "Sysnative" / "OpenSSH", system / "System32" / "OpenSSH")
    for folder in (*system_dirs, *map(Path, os.get_exec_path())):
        if folder.is_absolute():
            candidate = (folder / "ssh.exe").resolve()
            if candidate.suffix.lower() == ".exe" and candidate.is_file() and not candidate.is_relative_to(workspace):
                return str(candidate)
    raise FileNotFoundError("Windows OpenSSH client executable is unavailable")


def ssh_command(args, terminal):
    binary, *arguments = PROGRAMS[args.mode]
    if args.platform == "win32":
        binary += ".exe"
    if args.remote_bin is not None:
        if args.platform == "win32" and args.remote_bin.suffix.lower() == ".js":
            binary, arguments = "node.exe", [str(args.remote_bin)]
        else:
            binary = str(args.remote_bin)
    payload = json.dumps([args.platform, str(args.remote_cwd), binary, arguments]).encode("utf-8")
    payload_arg = base64.urlsafe_b64encode(payload).decode("ascii")
    python = "python" if args.platform == "win32" else "python3"
    remote_command = f'{python} -I -u -c "{BOOTSTRAP_ARG}" {payload_arg}'
    return [client_ssh(args.local_root), "-tt" if terminal else "-T", *SSH_OPTIONS, args.host, remote_command]


def map_cwd(value, args):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("IDE must specify the workspace as an absolute working directory")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("IDE working directory must be absolute without parent traversal")
    try:
        if path.samefile(args.local_root):
            return str(args.remote_cwd)
    except OSError:
        pass
    raise ValueError("Set --local-cwd and --remote-cwd for the exact IDE workspace directory")


def read_message(line, side):
    try:
        message = json.loads(line)
    except ValueError:
        raise ValueError(f"{side} sent invalid newline-delimited JSON") from None
    if not isinstance(message, dict):
        raise ValueError(f"{side} must send one JSON-RPC object per line")
    return message


def map_message(line, args):
    message = read_message(line, "IDE")
    method = message.get("method")
    if not isinstance(method, str):
        return line
    acp = args.mode.endswith("-acp")
    requires_cwd = acp and method in ACP_WORKSPACE_METHODS
    params = message.get("params")
    if params is None and not requires_cwd:
        return line
    if not isinstance(params, dict):
        raise ValueError("IDE must send named JSON-RPC parameters")
    sandbox = params.get("sandboxPolicy")
    if (
        any(params.get(key) for key in EXTRA_ROOTS)
        or (isinstance(sandbox, dict) and sandbox.get("writableRoots"))
    ):
        raise ValueError("IDE requested extra roots. Open a single workspace for this connection")
    if params.get("mcpServers"):
        raise ValueError("Disable forwarding IDE MCP servers for this connection and configure them on the host")

    changed = False
    cwd = params.get("cwd")
    if requires_cwd or cwd is not None:
        params["cwd"] = map_cwd(cwd, args)
        changed = True
    if acp and method == "initialize":
        capabilities = params.get("clientCapabilities")
        if isinstance(capabilities, dict):
            for name in ("fs", "terminal"):
                if name in capabilities:
                    capabilities.pop(name)
                    changed = True
    return (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8") if changed else line


def report(message):
    print(f"remote-agent: {message}", file=sys.stderr, flush=True)


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=CLOSE_TIMEOUT)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def stream_ide(child, args):
    failed = threading.Event()

    def send():
        try:
            # A private reader keeps a blocked daemon off sys.stdin's lock.
            with open(sys.stdin.fileno(), "rb", closefd=False) as source:
                for line in source:
                    if line.strip():
                        child.stdin.write(map_message(line, args))
                        child.stdin.flush()
        except BrokenPipeError:
            pass
        except (OSError, RuntimeError, ValueError) as exc:
            report(str(exc))
            failed.set()
            stop(child)
        finally:
            try:
                child.stdin.close()
            except BrokenPipeError:
                pass

    threading.Thread(target=send, daemon=True).start()
    try:
        for line in child.stdout:
            if not line.strip():
                continue
            message = read_message(line, "SSH host")
            method = message.get("method")
            if args.mode.endswith("-acp") and isinstance(method, str) and method.startswith(("fs/", "terminal/")):
                raise ValueError("The remote agent requested IDE filesystem or terminal access")
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        status = child.wait(timeout=CLOSE_TIMEOUT)
        return 1 if failed.is_set() or status < 0 else status
    except (OSError, ValueError) as exc:
        report(str(exc))
    except subprocess.TimeoutExpired:
        report("SSH kept running after its output closed")
    finally:
        stop(child)
    return 1


def main():
    args = parse_args(sys.argv[1:])
    terminal = args.mode.endswith("-cli")
    try:
        command = ssh_command(args, terminal)
        if terminal:
            return subprocess.call(command)
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        return stream_ide(child, args)
    except FileNotFoundError:
        report("OpenSSH client executable is unavailable")
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        report(str(exc))
    return 1


if __name__ == "__main__":
    sys.exit(main())
