"""Exercise the proxy with local child processes in place of OpenSSH."""

import base64
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import remote_agent


def main():
    transport = sys.argv.pop(1)
    if transport == "python":
        fixture = sys.argv.pop(1)
        remote_agent.ssh_command = lambda args, terminal: [sys.executable, "-I", "-u", "-c", fixture]
        return remote_agent.main()

    production_command = remote_agent.ssh_command
    remote_agent.client_ssh = Mock(return_value="ssh-test-double")

    def launch_locally(args, terminal):
        remote_command = production_command(args, terminal)[-1]
        if transport in ("/bin/bash", "/bin/zsh"):
            return [transport, "-c", remote_command]
        system = Path(os.environ["SystemRoot"]) / "System32"
        if transport == "cmd":
            # cmd strips the outer quotes after /s /c. Pass its raw command line
            # so subprocess does not apply ordinary Windows argv quoting here.
            prefix = subprocess.list2cmdline([str(system / "cmd.exe"), "/d", "/s", "/c"])
            return f'{prefix} "{remote_command}"'
        if transport == "powershell":
            powershell = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            encoded = base64.b64encode(remote_command.encode("utf-16-le")).decode("ascii")
            return [str(powershell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        raise ValueError(f"Unknown test transport {transport!r}")

    remote_agent.ssh_command = launch_locally
    return remote_agent.main()


if __name__ == "__main__":
    sys.exit(main())
