from __future__ import annotations

import base64
import shlex
import sys
import threading
import time
from pathlib import Path

import pytest

from harlequin_sqlite_ssh import transport
from harlequin_sqlite_ssh.errors import AgentStartError
from harlequin_sqlite_ssh.locations import RemoteTarget
from tests.conftest import AGENT_PYTHON, loopback_argv, start_agent


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("IdentityFile=~/.ssh/id_db", "IdentityFile=~/.ssh/id_db"),
        ("identityfile ~/.ssh/id_db", "IdentityFile=~/.ssh/id_db"),
        ("ProxyJump=bastion", "ProxyJump=bastion"),
        (" ConnectTimeout = 10 ", "ConnectTimeout=10"),
        ("ProxyJump=admin@bastion:2222,jump2", "ProxyJump=admin@bastion:2222,jump2"),
        ("Ciphers=aes256-gcm@openssh.com", "Ciphers=aes256-gcm@openssh.com"),
        ("HostName=[::1]", "HostName=[::1]"),
    ],
)
def test_ssh_option_allowed(raw: str, expected: str) -> None:
    assert transport.validate_ssh_option(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ProxyCommand=nc %h %p",
        "proxycommand nc %h %p",
        "LocalCommand=touch /tmp/x",
        "PermitLocalCommand=yes",
        "KnownHostsCommand=/bin/false",
        "PKCS11Provider=/tmp/evil.so",
        "SecurityKeyProvider=/tmp/evil.so",
        "RemoteCommand=id",
        "BatchMode=no",
        "ForwardAgent=yes",
        "LocalForward=5432 localhost:5432",
        "IdentityFile=a\nProxyCommand=b",
        "ProxyJump=-oProxyCommand=touch",
        "ProxyJump=bastion,-oProxyCommand=x",
        "ProxyJump=u@-evil",
        "HostName=db;touch /tmp/x",
        "HostName=$(id)",
        "User=-oProxyCommand=x",
        "User=a`id`",
        "IdentityFile=~/my keys/id",
        "StrictHostKeyChecking=no",
        "StrictHostKeyChecking=accept-new",
        "UserKnownHostsFile=/dev/null",
        "HostKeyAlias=trusted.example.com",
        "CheckHostIP=no",
        "UpdateHostKeys=yes",
        "ControlPath=/tmp/someone-elses-socket",
        "ControlMaster=auto",
        "ControlPersist=10m",
        "IdentityAgent=/tmp/someone-elses-agent",
        "=value",
        "IdentityFile",
        "",
    ],
)
def test_ssh_option_refused(raw: str) -> None:
    with pytest.raises(ValueError):
        transport.validate_ssh_option(raw)


@pytest.mark.parametrize(
    "raw", ["python3", "/usr/bin/python3.11", "~/.pyenv/shims/python", "python3.12"]
)
def test_python_allowed(raw: str) -> None:
    assert transport.validate_python(raw) == raw


@pytest.mark.parametrize(
    "raw", ["", "-c", "python3; rm -rf ~", "python3 -X dev", "$(id)", "py`id`"]
)
def test_python_refused(raw: str) -> None:
    with pytest.raises(ValueError):
        transport.validate_python(raw)


def test_remote_command_is_one_quoted_python_invocation() -> None:
    command = transport.remote_command("/opt/py thon/bin/python3")
    assert shlex.split(command) == [
        "exec",
        "/opt/py thon/bin/python3",
        "-I",
        "-c",
        transport.BOOTSTRAP,
    ]


def test_session_argv(target: RemoteTarget) -> None:
    argv = transport.session_argv(
        target, "python3", ["IdentityFile=~/.ssh/k"], keepalive=True
    )
    assert argv[:3] == ["ssh", "-o", "BatchMode=yes"]
    # BatchMode comes first: for ssh, the first value given wins
    assert argv.index("BatchMode=yes") < argv.index("IdentityFile=~/.ssh/k")
    assert argv[argv.index("-p") + 1] == "2222"
    for flag in ("-T", "-a", "-x", "ClearAllForwardings=yes"):
        assert flag in argv
    assert "ServerAliveInterval=30" in argv
    assert argv[-3:] == [
        "--",
        "deploy@db.example.com",
        transport.remote_command("python3"),
    ]


def test_session_argv_without_keepalive() -> None:
    argv = transport.session_argv(RemoteTarget("db"), "python3", [], keepalive=False)
    assert not any(arg.startswith("ServerAlive") for arg in argv)
    assert "-p" not in argv


def test_agent_payload_is_the_agent_source() -> None:
    payload = transport.agent_payload()
    assert payload.endswith(b"\n") and payload.count(b"\n") == 1
    source = (
        Path(__file__).parent.parent / "src" / "harlequin_sqlite_ssh" / "_agent.py"
    ).read_bytes()
    assert base64.b64decode(payload) == source


def test_needs_keepalive_reads_ssh_g(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Path(__file__).parent / "fake_ssh_g.py"
    monkeypatch.setattr(transport, "SSH", sys.executable)
    # `python fake_ssh_g.py -o BatchMode=yes -G -- host` prints the config
    monkeypatch.setattr(
        transport,
        "ssh_base_argv",
        lambda target, options: [sys.executable, str(fake), *options],
    )
    assert transport.needs_keepalive(RemoteTarget("db"), ["interval=0"]) is True
    assert transport.needs_keepalive(RemoteTarget("db"), ["interval=15"]) is False
    assert transport.needs_keepalive(RemoteTarget("db"), ["fail"]) is False


def test_handshake_reports_versions() -> None:
    conn = start_agent()
    try:
        assert conn.hello.python.count(".") == 2
        assert conn.hello.sqlite
        assert conn.hello.noise == []
        assert conn.process.alive
    finally:
        conn.close()
    assert not conn.process.alive


def test_handshake_skips_shell_noise() -> None:
    command = "echo 'Welcome to prod'; echo '{\"not\": \"hello\"}'; exec " + shlex.join(
        loopback_argv()
    )
    conn = start_agent(["sh", "-c", command])
    try:
        assert conn.hello.noise == ["Welcome to prod", '{"not": "hello"}']
        conn.open(":memory:", None)
        assert conn.execute("select 1").fetchall() == [(1,)]
    finally:
        conn.close()


def test_handshake_quotes_stderr_and_status() -> None:
    with pytest.raises(AgentStartError) as excinfo:
        start_agent(["sh", "-c", "echo 'python3: not found' >&2; exit 127"])
    message = str(excinfo.value)
    assert "python3: not found" in message
    assert "status 127" in message
    assert "remote_python" in message


def test_handshake_times_out() -> None:
    process = transport.AgentProcess(["sleep", "30"], "sleepy")
    with pytest.raises(AgentStartError, match="no answer from the agent after 0.5"):
        process.handshake(transport.agent_payload(), timeout=0.5)
    assert not process.alive


def test_handshake_rejects_old_python() -> None:
    # Python 2 style syntax error stands in for an interpreter too old to
    # compile the agent: the process dies and stderr explains it.
    with pytest.raises(AgentStartError, match="SyntaxError"):
        start_agent(
            [
                AGENT_PYTHON,
                "-c",
                "import sys; sys.stdin.readline(); "
                "raise SyntaxError('invalid syntax (agent too new)')",
            ]
        )


def test_missing_executable() -> None:
    with pytest.raises(AgentStartError, match="Could not run"):
        transport.AgentProcess(["/nonexistent/ssh"], "nowhere")


def test_handshake_deadline_covers_sending_the_agent() -> None:
    # the other end never reads: the write blocks once the pipe is full,
    # and the timeout must still apply
    process = transport.AgentProcess(["sleep", "30"], "silent")
    payload = b"x" * (4 * 1024 * 1024) + b"\n"
    outcome: list[BaseException] = []

    def start() -> None:
        try:
            process.handshake(payload, timeout=0.5)
        except BaseException as e:
            outcome.append(e)

    thread = threading.Thread(target=start, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(10)
    assert not thread.is_alive(), "the handshake ignored its timeout"
    assert time.monotonic() - started < 5
    assert isinstance(outcome[0], AgentStartError)
    assert not process.alive


@pytest.mark.parametrize(
    "raw", ["inf", "-inf", "nan", "0", "-1", "soon", "", "1e12", "3600.5"]
)
def test_timeout_refused(raw: str) -> None:
    with pytest.raises(ValueError):
        transport.validate_timeout(raw)


def test_timeout_accepted() -> None:
    assert transport.validate_timeout("12.5") == 12.5
    assert transport.validate_timeout(3) == 3.0
    assert transport.validate_timeout("3600") == 3600.0
