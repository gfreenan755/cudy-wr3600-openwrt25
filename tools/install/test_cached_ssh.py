import io
import socket
import subprocess
import threading
from queue import Empty, Queue

import cached_ssh
import pytest


@pytest.mark.parametrize("interactive", [False, True])
def test_password_is_reused_and_only_sent_to_pinned_host(
    tmp_path, monkeypatch, interactive
):
    paramiko = pytest.importorskip("paramiko")
    host_key = paramiko.RSAKey.generate(2048)
    other_key = paramiko.RSAKey.generate(2048)
    password = "test password with spaces"
    payload = bytes(range(256)) * 32768
    logins = []
    prompts = []
    transfers = Queue()
    errors = Queue()

    class Server(paramiko.ServerInterface):
        def verify_password(self, username, supplied_password):
            logins.append((username, supplied_password))
            return (
                paramiko.AUTH_SUCCESSFUL
                if supplied_password == password
                else paramiko.AUTH_FAILED
            )

        def get_allowed_auths(self, username):
            return "keyboard-interactive" if interactive else "password"

        def check_auth_password(self, username, supplied_password):
            if interactive:
                return paramiko.AUTH_FAILED
            return self.verify_password(username, supplied_password)

        def check_auth_interactive(self, username, submethods):
            self.username = username
            return paramiko.InteractiveQuery("", "", ("Password: ", False))

        def check_auth_interactive_response(self, responses):
            return self.verify_password(self.username, responses[0])

        def check_channel_request(self, kind, chanid):
            if kind == "session":
                return paramiko.OPEN_SUCCEEDED
            return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

        def check_channel_exec_request(self, channel, command):
            transfers.put(command)
            return True

    def serve(listener):
        try:
            for key, command_count in ((host_key, 2), (host_key, 1), (other_key, 0)):
                sock, _ = listener.accept()
                with paramiko.Transport(sock) as transport:
                    transport.add_server_key(key)
                    try:
                        transport.start_server(server=Server())
                    except (EOFError, ConnectionResetError, ConnectionAbortedError):
                        if command_count:
                            raise
                        # The client may reject the replacement key during negotiation.
                        return
                    for _ in range(command_count):
                        with transport.accept(timeout=5) as channel:
                            command = transfers.get(timeout=5)
                            channel.settimeout(5)
                            if command == b"echo binary":
                                channel.sendall_stderr(b"test stderr\n")
                                while chunk := channel.recv(65536):
                                    channel.sendall(chunk)
                            channel.send_exit_status(0)
                            channel.shutdown_write()
                    if command_count:
                        # Wait until the client has received the final channel result.
                        transport.accept(timeout=5)
        except (Empty, EOFError, OSError, paramiko.SSHException) as error:
            errors.put(error)

    def prompt(message):
        prompts.append(message)
        return password

    monkeypatch.setattr(cached_ssh, "getpass", prompt)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    known_hosts = tmp_path / "known_hosts"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        server = threading.Thread(target=serve, args=(listener,), daemon=True)
        server.start()
        port = listener.getsockname()[1]
        session = cached_ssh.PasswordSession(
            "127.0.0.1", port, "root", known_hosts, allow_new_host=True
        )
        try:
            session.run("status", timeout=5, check=True)
            output = io.BytesIO()
            result = session.run(
                "echo binary",
                input=io.BytesIO(payload),
                stdout=output,
                stderr=subprocess.PIPE,
                timeout=5,
                check=True,
            )
            assert output.getvalue() == payload
            assert result.stderr == b"test stderr\n"
            assert len(logins) == 1

            session._transport.close()
            session.run("status", timeout=5, check=True)
            assert logins == [("root", password), ("root", password)]
            assert len(prompts) == 1

            session._transport.close()
            with pytest.raises(OSError, match="host key changed"):
                session.run("status", timeout=5, check=True)
            assert len(logins) == 2
        finally:
            session.close()
            server.join(timeout=10)

    assert not server.is_alive()
    if not errors.empty():
        raise errors.get_nowait()
    assert password not in known_hosts.read_text()
    assert session._password is None
