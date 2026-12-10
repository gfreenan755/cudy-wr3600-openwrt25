"""Keep a verified SSH connection and its password inside the installer."""

from __future__ import annotations

import base64
import hashlib
import io
import socket
import subprocess
import sys
import threading
import time
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path
from typing import BinaryIO


class PasswordSession:
    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        known_hosts: Path,
        *,
        source: str | None = None,
        allow_new_host: bool = False,
        password: str | None = None,
    ) -> None:
        try:
            import paramiko
        except ImportError as error:
            raise OSError(
                "Cached password SSH requires Paramiko in the project virtual environment."
            ) from error
        self._paramiko = paramiko
        self._host = host
        self._port = port
        self._username = username
        self._known_hosts = known_hosts
        self._source = (source, 0) if source else None
        self._allow_new_host = allow_new_host
        self._key = None
        self._password = password
        self._transport = None

    def close(self) -> None:
        self._password = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def authenticated_password(self) -> str | None:
        if self._transport is not None and self._transport.is_authenticated():
            return self._password
        return None

    def _connect(self):
        if self._transport is not None:
            if self._transport.is_active() and self._transport.is_authenticated():
                return self._transport
            self._transport.close()
            self._transport = None

        paramiko = self._paramiko
        sock = socket.create_connection(
            (self._host, self._port), timeout=8, source_address=self._source
        )
        transport = None
        try:
            transport = paramiko.Transport(sock)
            transport.banner_timeout = 8
            transport.auth_timeout = 15
            transport.start_client(timeout=8)
            key = transport.get_remote_server_key()
            host = self._host if self._port == 22 else f"[{self._host}]:{self._port}"
            if self._key is not None:
                if key != self._key:
                    raise OSError(f"SSH host key changed for {host}.")
            else:
                keys = paramiko.HostKeys()
                if self._known_hosts.is_file():
                    keys.load(str(self._known_hosts))
                if keys.lookup(host) is not None:
                    if not keys.check(host, key):
                        raise OSError(
                            f"SSH host key does not match the verified key for {host}."
                        )
                elif not self._allow_new_host:
                    raise OSError(f"No verified SSH host key for {host}.")
                else:
                    fingerprint = base64.b64encode(
                        hashlib.sha256(key.asbytes()).digest()
                    )
                    print(
                        f"{host} {key.get_name()} SHA256:{fingerprint.decode().rstrip('=')}"
                    )
                    if (
                        input(
                            "Verify the SSH host fingerprint. Accept this key? [y/N]: "
                        )
                        .strip()
                        .lower()
                        != "y"
                    ):
                        raise OSError("SSH host key was declined.")
                    with self._known_hosts.open("a", encoding="ascii") as known_hosts:
                        known_hosts.write(
                            f"{host} {key.get_name()} {key.get_base64()}\n"
                        )
                self._key = key

            if self._password is None:
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("error", GetPassWarning)
                        self._password = getpass(
                            f"{self._username}@{host}'s password: "
                        )
                except GetPassWarning:
                    raise OSError(
                        "SSH password entry requires a terminal with echo disabled."
                    ) from None
            try:
                transport.auth_password(self._username, self._password, fallback=False)
            except paramiko.BadAuthenticationType as error:
                if "keyboard-interactive" not in error.allowed_types:
                    raise
                transport.auth_interactive(self._username, self._answer_password)
            if not transport.is_authenticated():
                raise OSError("SSH server requires additional authentication.")
            transport.set_keepalive(5)
        except BaseException:
            self._password = None
            if transport is None:
                sock.close()
            else:
                transport.close()
            raise
        self._transport = transport
        return transport

    def _answer_password(
        self, title: str, instructions: str, prompts: list[tuple[str, bool]]
    ) -> list[str]:
        if not prompts:
            return []
        if len(prompts) == 1 and not prompts[0][1] and self._password is not None:
            return [self._password]
        raise OSError("Unsupported keyboard-interactive SSH password prompt.")

    def run(
        self,
        command: str,
        *,
        input: bytes | BinaryIO | None = None,
        stdout: BinaryIO | int = subprocess.PIPE,
        stderr: BinaryIO | int | None = None,
        timeout: int,
        check: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            with self._connect().open_session(timeout=min(timeout, 8)) as channel:
                expired = threading.Event()

                def stop() -> None:
                    expired.set()
                    channel.close()

                timer = threading.Timer(timeout, stop)
                timer.start()
                try:
                    channel.exec_command(command)
                    result = self._transfer(channel, input, stdout, stderr)
                except (EOFError, OSError, self._paramiko.SSHException):
                    if expired.is_set():
                        raise subprocess.TimeoutExpired(
                            "SSH command", timeout
                        ) from None
                    raise
                finally:
                    timer.cancel()
                if expired.is_set():
                    raise subprocess.TimeoutExpired("SSH command", timeout)
        except (EOFError, self._paramiko.SSHException) as error:
            raise OSError(f"SSH failed: {error}") from error
        if check:
            result.check_returncode()
        return result

    @staticmethod
    def _transfer(channel, data, stdout, stderr):
        source = io.BytesIO(data) if isinstance(data, bytes) else data
        output = io.BytesIO() if stdout == subprocess.PIPE else stdout
        errors = io.BytesIO() if stderr == subprocess.PIPE else stderr
        if errors is None:
            errors = sys.stderr.buffer
        pending = b""
        sending = True
        while True:
            progressed = False
            for ready, receive, stream in (
                (channel.recv_ready, channel.recv, output),
                (channel.recv_stderr_ready, channel.recv_stderr, errors),
            ):
                if ready():
                    stream.write(receive(64 * 1024))
                    progressed = True
            if (channel.closed or channel.eof_received) and not (
                channel.recv_ready() or channel.recv_stderr_ready()
            ):
                break
            if sending and channel.send_ready():
                if not pending and source is not None:
                    pending = source.read(64 * 1024)
                if pending:
                    pending = pending[channel.send(pending) :]
                else:
                    channel.shutdown_write()
                    sending = False
                progressed = True
            if not progressed:
                time.sleep(0.005)
        return subprocess.CompletedProcess(
            "SSH command",
            channel.recv_exit_status(),
            output.getvalue() if stdout == subprocess.PIPE else None,
            errors.getvalue() if stderr == subprocess.PIPE else None,
        )


def run_ssh(
    ssh: list[str] | PasswordSession,
    command: str,
    *,
    input: bytes | BinaryIO | None = None,
    stdout: BinaryIO | int = subprocess.PIPE,
    stderr: BinaryIO | int | None = None,
    timeout: int,
    check: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    if isinstance(ssh, PasswordSession):
        return ssh.run(
            command,
            input=input,
            stdout=stdout,
            stderr=stderr,
            timeout=timeout,
            check=check,
        )
    if isinstance(input, bytes):
        stdin_options = {"input": input}
    else:
        stdin_options = {"stdin": subprocess.DEVNULL if input is None else input}
    return subprocess.run(
        [*ssh, command],
        **stdin_options,
        stdout=stdout,
        stderr=stderr,
        timeout=timeout,
        check=check,
    )
