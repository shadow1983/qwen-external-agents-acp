import base64
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import remote_agent


TRANSPORT = Path(__file__).with_name("offline_transport.py").resolve()
NATIVE_OS = "windows" if os.name == "nt" else "macos"
REMOTE_PATHS = {"macos": "/work/Projet é &$", "windows": r"D:\Work\Projet é &$"}
ECHO_REQUESTS = """\
import json
import os
import sys
for line in sys.stdin.buffer:
    request = json.loads(line)
    result = {'source': 'fixture-agent', 'request': request, 'cwd': os.getcwd(), 'args': sys.argv[1:]}
    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)
"""


def rpc(request_id, method, **params):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def lines(*messages):
    return b"".join(json.dumps(message).encode("ascii") + b"\n" for message in messages)


class RemoteAgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.workspace = self.root / "IDE Project é"
        self.workspace.mkdir()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.env = {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.name == "nt":
            system_root = Path(os.environ["SystemRoot"])
            self.env.update({
                "SystemRoot": str(system_root), "PATHEXT": ".COM;.EXE;.BAT;.CMD",
                "PATH": os.pathsep.join((str(Path(sys.executable).parent), str(system_root / "System32"))),
            })
        else:
            (self.tools / "python3").symlink_to(sys.executable)
            self.env["PATH"] = os.pathsep.join((str(self.tools), "/usr/bin", "/bin"))

    def options(self, mode="claude-acp", remote_os="macos", **overrides):
        options = {
            "host": "verified-host", "remote-os": remote_os, "remote-cwd": REMOTE_PATHS[remote_os],
            "local-cwd": str(self.workspace),
        }
        options.update(overrides)
        return [mode, *(f"--{key}={value}" for key, value in options.items())]

    def ssh_argv(self, options):
        args = remote_agent.parse_args(options)
        with patch.object(remote_agent, "client_ssh", return_value="ssh-test-double", create=True):
            return remote_agent.ssh_command(args, terminal=args.mode.endswith("-cli"))

    def payload(self, command):
        return json.loads(base64.urlsafe_b64decode(command.rsplit(" ", 1)[-1]))

    def invoke(self, transport, options, *requests):
        return subprocess.run(
            [sys.executable, "-B", str(TRANSPORT), *transport, *options],
            input=lines(*requests), capture_output=True, cwd=self.home, env=self.env, timeout=10,
        )

    def invoke_with_open_stdin(self, fixture):
        command = [sys.executable, "-B", str(TRANSPORT), "python", fixture, *self.options()]
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.home, env=self.env,
        ) as proxy:
            try:
                status = proxy.wait(timeout=6)
            finally:
                if proxy.poll() is None:
                    proxy.kill()
            stdout, stderr = proxy.communicate(timeout=2)
            return status, stdout, stderr

    def test_supported_modes_build_one_safe_remote_command(self):
        modes = {
            "claude-acp": ("claude-agent-acp", []),
            "codex-acp": ("codex-acp", []),
            "codex-app-server": ("codex", ["app-server"]),
            "claude-cli": ("claude", []),
            "codex-cli": ("codex", []),
        }
        for remote_os, path in REMOTE_PATHS.items():
            for mode, (binary, arguments) in modes.items():
                with self.subTest(remote_os=remote_os, mode=mode):
                    command = self.ssh_argv(self.options(mode, remote_os))
                    self.assertEqual(command[-2], "verified-host")
                    self.assertEqual(command[1], "-tt" if mode.endswith("-cli") else "-T")
                    options = dict(option.split("=", 1) for option in command[3:-2:2])
                    for name, value in {
                        "BatchMode": "yes", "StrictHostKeyChecking": "yes", "UpdateHostKeys": "no",
                        "ClearAllForwardings": "yes", "ForwardAgent": "no", "ForwardX11": "no",
                    }.items():
                        self.assertEqual(options[name], value)
                    self.assertGreater(int(options["ConnectTimeout"]), 0)
                    platform, cwd, executable, argv = self.payload(command[-1])
                    self.assertEqual(platform, "win32" if remote_os == "windows" else "darwin")
                    self.assertEqual(cwd, path)
                    self.assertEqual(executable, binary + (".exe" if remote_os == "windows" else ""))
                    self.assertEqual(argv, arguments)
                    self.assertNotIn(path, command[-1])

    def test_app_server_accepts_ide_launch_trailers(self):
        options = self.options("codex-app-server")
        for trailer in (["app-server"], ["app-server", "--stdio"], ["app-server", "--listen", "stdio://"]):
            with self.subTest(trailer=trailer):
                self.assertEqual(self.ssh_argv(options + trailer), self.ssh_argv(options))

    def test_windows_acp_javascript_override_uses_node(self):
        entrypoint = r"C:\ACP Tools\codex é\index.js"
        for mode in ("claude-acp", "codex-acp"):
            with self.subTest(mode=mode):
                command = self.ssh_argv(self.options(mode, "windows", **{"remote-bin": entrypoint}))
                self.assertEqual(self.payload(command[-1])[2:], ["node.exe", [entrypoint]])
                self.assertNotIn(entrypoint, command[-1])

    def test_rejects_invalid_cli_targets_and_arguments(self):
        bad_options = [
            self.options(host="-oProxyCommand=forbidden"), self.options(host="user@host"),
            self.options(host="host:2222"), self.options(host="multi host"),
            self.options(**{"remote-cwd": "relative/project"}),
            self.options(**{"remote-cwd": "/work/../outside"}),
            self.options(**{"remote-cwd": "/"}),
            self.options(**{"local-cwd": str(self.root / "missing")}),
            self.options(**{"local-cwd": "relative"}),
            self.options("codex-app-server") + ["app-server", "--listen", "ws://localhost:8000"],
            self.options("claude-cli") + ["arbitrary-argument"],
            self.options("claude-cli", "windows", **{"remote-bin": r"D:\Tool\agent.js"}),
            self.options("codex-acp", "windows", **{"remote-bin": r"D:\Tool\agent.cmd"}),
            *(self.options(remote_os="windows", **{"remote-cwd": path}) for path in (
                r"D:relative", r"\drive-relative", r"\\server\share\workspace", r"D:\work\..\outside",
                r"D:\work\NUL", 'D:\\work\\stream:alternate', 'D:\\work\\tail. ',
            )),
        ]
        for options in bad_options:
            with self.subTest(options=options), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    remote_agent.parse_args(options)
                self.assertEqual(caught.exception.code, 2)

    def test_ide_cwd_maps_only_the_configured_directory_for_each_remote_os(self):
        subdirectory = self.workspace / "nested project" / "雪"
        subdirectory.mkdir(parents=True)
        for remote_os, path in REMOTE_PATHS.items():
            for local_dir in (self.workspace, subdirectory):
                with self.subTest(remote_os=remote_os, local_dir=local_dir):
                    args = remote_agent.parse_args(self.options(remote_os=remote_os, **{"local-cwd": str(local_dir)}))
                    request = rpc(1, "session/new", cwd=str(local_dir), mcpServers=[], prompt=str(local_dir))
                    mapped = json.loads(remote_agent.map_message(lines(request), args))
                    self.assertEqual(mapped, rpc(1, "session/new", cwd=path, mcpServers=[], prompt=str(local_dir)))

    def test_invalid_and_unmapped_cwd_fail_closed_for_each_remote_os(self):
        child = self.workspace / "nested project"
        child.mkdir()
        outside = self.workspace.with_name(self.workspace.name + " sibling")
        outside.mkdir()
        file_path = self.workspace / "note.txt"
        file_path.touch()
        working_directories = (
            str(child), str(self.workspace / "missing"), str(outside), str(file_path),
            "relative", str(self.workspace / ".." / self.workspace.name), "bad\0path", 42,
        )
        for remote_os in REMOTE_PATHS:
            args = remote_agent.parse_args(self.options(remote_os=remote_os))
            for cwd in working_directories:
                with self.subTest(remote_os=remote_os, cwd=cwd), self.assertRaises(ValueError):
                    request = lines(rpc(1, "session/new", cwd=cwd))
                    remote_agent.map_message(request, args)

    def test_codex_app_server_keeps_optional_cwd(self):
        args = remote_agent.parse_args(self.options("codex-app-server"))
        for request in (rpc(1, "thread/start"), rpc(1, "thread/start", cwd=None)):
            with self.subTest(request=request):
                message = lines(request)
                self.assertEqual(remote_agent.map_message(message, args), message)

    def test_extra_roots_and_forwarded_mcp_fail_closed(self):
        outside = self.workspace.with_name(self.workspace.name + " sibling")
        inputs = (
            {"additionalDirectories": [str(outside)]}, {"workspaceFolders": [{"uri": outside.as_uri()}]},
            {"sandboxPolicy": {"writableRoots": [str(outside)]}},
            {"mcpServers": [{"name": "fixture", "command": "never-run", "args": [], "env": []}]},
        )
        args = remote_agent.parse_args(self.options())
        for params in inputs:
            with self.subTest(params=params), self.assertRaises(ValueError):
                request = lines(rpc(1, "session/new", cwd=str(self.workspace), **params))
                remote_agent.map_message(request, args)

    @unittest.skipUnless(os.name == "posix", "Windows symlink creation needs developer mode or privilege")
    def test_cwd_must_resolve_to_the_same_physical_directory(self):
        (self.workspace / "alias").symlink_to(self.home, target_is_directory=True)
        workspace_alias = self.root / "workspace alias"
        workspace_alias.symlink_to(self.workspace, target_is_directory=True)
        args = remote_agent.parse_args(self.options())
        mapped = json.loads(remote_agent.map_message(lines(rpc(1, "session/new", cwd=str(workspace_alias))), args))
        self.assertEqual(mapped["params"]["cwd"], REMOTE_PATHS["macos"])
        with self.assertRaises(ValueError):
            request = lines(rpc(1, "session/new", cwd=str(self.workspace / "alias")))
            remote_agent.map_message(request, args)

    def test_acp_returns_real_initialize_and_strips_local_capabilities(self):
        initialize = rpc(19, "initialize", protocolVersion=1, clientCapabilities={
            "fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True, "testCapability": True,
        })
        session = rpc(20, "session/new", cwd=str(self.workspace), mcpServers=[])
        for mode in ("claude-acp", "codex-acp"):
            with self.subTest(mode=mode):
                completed = self.invoke(["python", ECHO_REQUESTS], self.options(mode), initialize, session)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                handshake, opened = [json.loads(line) for line in completed.stdout.splitlines()]
                self.assertEqual(handshake["id"], 19)
                self.assertEqual(handshake["result"]["source"], "fixture-agent")
                upstream = handshake["result"]["request"]["params"]
                self.assertEqual(upstream["clientCapabilities"], {"testCapability": True})
                self.assertEqual(opened["result"]["request"]["params"]["cwd"], REMOTE_PATHS["macos"])

    def test_remote_cannot_request_ide_files_or_terminal(self):
        for method in ("fs/read_text_file", "fs/write_text_file", "terminal/create"):
            with self.subTest(method=method):
                fixture = f"print({lines(rpc(9, method)).decode('ascii').strip()!r}, flush=True)"
                completed = self.invoke(["python", fixture], self.options())
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, b"")
                self.assertIn(b"IDE filesystem or terminal", completed.stderr)

    def test_child_failure_propagates_while_client_keeps_stdin_open(self):
        status, stdout, stderr = self.invoke_with_open_stdin("raise SystemExit(23)")
        self.assertEqual(status, 23, stderr)
        self.assertEqual(stdout, b"")

    def test_client_input_eof_allows_remote_to_finish_response(self):
        fixture = (
            "import json, sys, time\n"
            "request = json.loads(sys.stdin.buffer.read())\n"
            "time.sleep(3.5)\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': 'finished'}), flush=True)\n"
        )
        completed = self.invoke(["python", fixture], self.options(), rpc(19, "initialize"))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {"jsonrpc": "2.0", "id": 19, "result": "finished"})

    def test_child_is_stopped_if_stdout_closes_before_process_exits(self):
        fixture = "import os, time; os.close(1); time.sleep(8)"
        status, stdout, stderr = self.invoke_with_open_stdin(fixture)
        self.assertNotEqual(status, 0)
        self.assertEqual(stdout, b"")
        self.assertIn(b"SSH kept running", stderr)

    @unittest.skipUnless(sys.platform in ("darwin", "win32"), "CI exercises native macOS and Windows shells")
    def test_native_remote_shells_preserve_stdio_cwd_and_exit_status(self):
        work = self.root / "Remote & work é's $"
        work.mkdir()
        # Python executes this test fixture as its app-server subcommand.
        (work / "app-server").write_text(ECHO_REQUESTS + "\nraise SystemExit(23)\n", encoding="utf-8")
        options = self.options("codex-app-server", NATIVE_OS, **{
            "remote-cwd": str(work), "remote-bin": sys.executable,
        })
        request = rpc(31, "thread/start", cwd=str(self.workspace))
        shells = ("cmd", "powershell") if os.name == "nt" else ("/bin/bash", "/bin/zsh")
        for shell in shells:
            with self.subTest(shell=shell):
                completed = self.invoke([shell], options, request)
                if shell == "powershell":
                    self.assertIn(completed.returncode, (1, 23), completed.stderr)
                else:
                    self.assertEqual(completed.returncode, 23, completed.stderr)
                response = json.loads(completed.stdout)
                self.assertEqual(response["id"], 31)
                result = response["result"]
                self.assertEqual(result["source"], "fixture-agent")
                self.assertEqual(Path(result["cwd"]), work)
                self.assertEqual(Path(result["request"]["params"]["cwd"]), work)

                missing_options = [
                    option.replace(f"--remote-cwd={work}", f"--remote-cwd={work / 'missing'}")
                    for option in options
                ]
                missing = self.invoke([shell], missing_options)
                self.assertNotEqual(missing.returncode, 0)
                self.assertEqual(missing.stdout, b"")
                self.assertIn(b"project", missing.stderr)
