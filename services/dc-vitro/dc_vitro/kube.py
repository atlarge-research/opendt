"""kubectl on the in-vitro datacenter: where dc-vitro runs, or through ssh on the host that has it."""

import shlex
import subprocess

from odt_common.config import DcVitroConfig


def kubectl(config: DcVitroConfig, *arguments: str) -> list[str]:
    """The command that runs `kubectl arguments`; through ssh the remote shell parses the command
    again, so it goes as one quoted argument."""
    command = ["kubectl", *arguments]
    return [*config.ssh, shlex.join(command)] if config.ssh else command


def run(arguments: list[str]) -> bytes:
    """The command's output; raises if it fails or takes over 30 s."""
    return subprocess.run(arguments, capture_output=True, check=True, timeout=30).stdout
