"""Build pinned OpenSSH commands for the installer and backup helpers."""

import os
from pathlib import Path


def openssh_command(
    host: str,
    port: int,
    known_hosts: Path,
    identity: Path | None = None,
    *,
    batch: bool = False,
    password_only: bool = True,
) -> list[str]:
    auth = []
    if identity:
        auth = [
            "-i", str(identity.resolve()), "-o", "IdentitiesOnly=yes",
            "-o", "PreferredAuthentications=publickey",
        ]
    elif password_only:
        auth = [
            "-o",
            "PreferredAuthentications=keyboard-interactive,password",
            "-o",
            "PubkeyAuthentication=no",
        ]
    return [
        "ssh",
        "-F",
        os.devnull,
        "-T",
        "-p",
        str(port),
        "-o",
        "BatchMode=yes" if batch else "BatchMode=no",
        "-o",
        "NumberOfPasswordPrompts=1",
        *auth,
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "GlobalKnownHostsFile=none",
        "-o",
        f'UserKnownHostsFile="{known_hosts.resolve().as_posix()}"',
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=5",
        "-o",
        "ServerAliveCountMax=3",
        "root@" + host,
    ]
