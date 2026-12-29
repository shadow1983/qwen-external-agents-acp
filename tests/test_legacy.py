import importlib.util
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "darwin", "the legacy bridge is macOS-only")
class LegacyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home é"
        self.home.mkdir()
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "TMPDIR": str(self.root)}

    def shell_stub(self, path, command):
        path.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        path.chmod(0o700)

    def legacy_script(self, cwd, executable):
        spec = importlib.util.spec_from_file_location("legacy_proxy", ROOT / "ssh_agent_proxy.py")
        proxy = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {**self.env, "QWEN_AGENT_CODEX_BIN": str(executable)}, clear=True):
            spec.loader.exec_module(proxy)
        return proxy.build_remote_script("codex", str(cwd), ["app-server", "--stdio"])

    def test_codex_reads_json_rpc_in_remote_directory(self):
        work = self.root / "space and apostrophe's é"
        work.mkdir()
        stub = self.root / "codex stub é"
        echo_request = (
            "import json, os, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': [os.getcwd(), sys.argv[1:]]}))\n"
        )
        self.shell_stub(stub, f"exec {shlex.quote(sys.executable)} -c {shlex.quote(echo_request)} \"$@\"")
        script = self.legacy_script(work, stub)

        for shell in ("/bin/bash", "/bin/zsh"):
            with self.subTest(shell=shell):
                result = subprocess.run(
                    [shell, "-c", script], input=b'{"jsonrpc":"2.0","id":43,"method":"initialize"}\n',
                    capture_output=True, cwd=self.home, env=self.env, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {
                    "jsonrpc": "2.0", "id": 43, "result": [str(work), ["app-server", "--stdio"]],
                })

    def test_missing_codex_directory_does_not_launch_in_home(self):
        stub = self.root / "codex stub"
        self.shell_stub(stub, "pwd")
        script = self.legacy_script(self.root / "missing directory", stub)

        for shell in ("/bin/bash", "/bin/zsh"):
            with self.subTest(shell=shell):
                result = subprocess.run(
                    [shell, "-c", script], stdin=subprocess.DEVNULL, capture_output=True,
                    cwd=self.home, env=self.env, timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")

    def installer(self):
        stub_dir = self.root / "install commands"
        stub_dir.mkdir(exist_ok=True)
        self.shell_stub(stub_dir / "python3", f"exec {shlex.quote(sys.executable)} \"$@\"")
        forbidden = self.root / "outside-home-install"
        for command in ("ln", "mv", "rm"):
            self.shell_stub(stub_dir / command, (
                'for arg in "$@"; do\n'
                '    case "$arg" in\n'
                f'        /usr/local/bin/*) : > {shlex.quote(str(forbidden))}; exit 91 ;;\n'
                '    esac\n'
                'done\n'
                f'exec /bin/{command} "$@"'
            ))
        result = subprocess.run(
            ["/bin/bash", str(ROOT / "install.sh"), "--no-builtin-links"],
            stdin=subprocess.DEVNULL, capture_output=True, cwd=self.home, timeout=10,
            env={**self.env, "PATH": f"{stub_dir}:/usr/bin:/bin"},
        )
        self.assertFalse(forbidden.exists(), result.stdout + result.stderr)
        return result

    def test_repeated_install_keeps_existing_env(self):
        bin_dir = self.home / ".qwen" / "bin"
        bin_dir.mkdir(parents=True)
        config = bin_dir / "agent_proxy.env"
        config.write_bytes(b"# Local configuration fixture\n")
        config.chmod(0o600)
        wrapper = bin_dir / "codex-astra"

        for _ in range(2):
            result = self.installer()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(config.read_bytes(), b"# Local configuration fixture\n")
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertEqual(wrapper.read_bytes(), (ROOT / "bin" / "codex-astra").read_bytes())

    def test_installer_leaves_wrapper_symlink_and_target_untouched(self):
        bin_dir = self.home / ".qwen" / "bin"
        bin_dir.mkdir(parents=True)
        outside = self.root / "preserved"
        outside.write_bytes(b"wrapper destination must stay untouched\n")
        outside.chmod(0o640)
        wrapper = bin_dir / "codex-astra"
        wrapper.symlink_to(outside)

        result = self.installer()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b"symlink", (result.stdout + result.stderr).lower())
        self.assertEqual(wrapper.readlink(), outside)
        self.assertEqual(outside.read_bytes(), b"wrapper destination must stay untouched\n")
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o640)

    def test_installer_rejects_symlinked_bin_directory(self):
        qwen_dir = self.home / ".qwen"
        qwen_dir.mkdir()
        outside = self.root / "outside bin"
        outside.mkdir()
        (qwen_dir / "bin").symlink_to(outside, target_is_directory=True)

        result = self.installer()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_installer_does_not_follow_dangling_env_symlink(self):
        bin_dir = self.home / ".qwen" / "bin"
        bin_dir.mkdir(parents=True)
        outside = self.root / "missing override"
        config = bin_dir / "agent_proxy.env"
        config.symlink_to(outside)

        result = self.installer()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b"symlink", (result.stdout + result.stderr).lower())
        self.assertEqual(config.readlink(), outside)
        self.assertFalse(outside.exists(), result.stdout + result.stderr)
