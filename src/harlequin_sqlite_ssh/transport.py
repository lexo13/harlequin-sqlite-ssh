"""Start the remote agent over SSH and exchange messages with it.

The adapter does not open a socket or a port forward: SQLite is a file, and
nothing on the remote host listens for it. Instead, `AgentProcess` runs the
`ssh` client found on PATH with a remote command that starts the remote
`python3` and feeds it the agent's source (`_agent.py`) on stdin. From then
on, stdin and stdout of that `ssh` process carry the newline-delimited JSON
protocol described in `_agent.py`.

Security choices, all made here:

- `ssh` runs with ``BatchMode=yes``: Harlequin's TUI owns the terminal by the
  time the adapter connects, so `ssh` could not ask for a passphrase, a
  password or a host key anyway. Authentication must come from a key, an
  `ssh-agent`, or a shared master connection (``ControlMaster``).
- Agent and X11 forwarding are turned off (``-a -x``) and forwardings declared
  in `~/.ssh/config` are cleared, since none of them is needed to query a
  file.
- Values that end up on the `ssh` command line are validated first, because a
  `harlequin.toml` in the current directory, possibly from a cloned
  repository, can set them (see `validate_ssh_option`).
- The remote Python runs in isolated mode (``-I``), so a `sqlite3.py` or
  `json.py` left in the remote home directory is never imported.
"""

from __future__ import annotations

import base64
import json
import math
import queue
import re
import shlex
import sqlite3
import subprocess
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import IO, Any

from harlequin_sqlite_ssh import _agent
from harlequin_sqlite_ssh.errors import (
    AgentStartError,
    ConnectionLostError,
    error_from_wire,
)
from harlequin_sqlite_ssh.locations import RemoteTarget

SSH = "ssh"
"""The client, found on PATH, as Harlequin's own SSH tunnels use it."""

BOOTSTRAP = (
    "import sys,base64;"
    "exec(compile(base64.b64decode(sys.stdin.buffer.readline()),"
    "'harlequin-sqlite-ssh-agent','exec'))"
)
"""The one-liner the remote Python runs: read one line of base64 from stdin,
and execute it as the agent. The rest of stdin is then the protocol."""

DEFAULT_PYTHON = "python3"
"""The remote interpreter, unless `remote_python` names another."""

MAX_TIMEOUT = 3600.0
"""The longest `remote_timeout` accepted: an hour. Waits beyond what the
platform's clock types hold would raise OverflowError."""

DEFAULT_TIMEOUT = 60.0
"""Seconds to wait for the agent's hello, as long as Harlequin's own SSH
timeout, because a slow `ProxyJump` chain is a reason to wait, not to fail."""

KEEPALIVE_SECONDS = 30
"""`ServerAliveInterval` set where the SSH configuration resolves it to 0
(OpenSSH's default), so that an idle session behind a NAT is not dropped
silently. The same value Harlequin uses for its tunnels."""

KEEPALIVE_COUNT = 3
"""`ServerAliveCountMax` that goes with `KEEPALIVE_SECONDS`."""

STDERR_LINES = 40
"""How many of the last stderr lines are kept to explain a failure."""

NOISE_LINES = 200
"""How many stdout lines that are not the hello may come first (a remote shell
startup file that prints something) before the handshake gives up."""

ALLOWED_SSH_OPTIONS = {
    key.lower(): key
    for key in (
        "AddressFamily",
        "BindAddress",
        "Ciphers",
        "Compression",
        "ConnectTimeout",
        "ConnectionAttempts",
        "HostKeyAlgorithms",
        "HostName",
        "IdentitiesOnly",
        "IdentityFile",
        "IPQoS",
        "KexAlgorithms",
        "LogLevel",
        "MACs",
        "Port",
        "PreferredAuthentications",
        "ProxyJump",
        "PubkeyAcceptedAlgorithms",
        "ServerAliveCountMax",
        "ServerAliveInterval",
        "TCPKeepAlive",
        "User",
    )
}
"""The `ssh -o` keywords `remote_ssh_option` may set, lowercased to their
canonical spelling.

An allow-list rather than a deny-list: several keywords run a local command
or load a local library (`ProxyCommand`, `LocalCommand`, `KnownHostsCommand`,
`PKCS11Provider`, `SecurityKeyProvider`, ...), and a config file found in the
current directory must not be able to set them.

Nothing that weakens host key verification is allowed either
(`StrictHostKeyChecking`, `UserKnownHostsFile`, `HostKeyAlias`,
`CheckHostIP`, `UpdateHostKeys`), nor anything that points `ssh` at a local
socket (`ControlPath`, `ControlMaster`, `ControlPersist`, `IdentityAgent`):
with them, such a config file could send queries, and the init script read
from this machine, to a host the user never accepted. Anything else still
works from `~/.ssh/config`, which only its owner writes.
"""

_SSH_OPTION = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s)\s*(\S.*?)\s*$")
_SAFE_PYTHON = re.compile(r"^[A-Za-z0-9_./+~-]+$")
_SAFE_SSH_VALUE = re.compile(r"^[A-Za-z0-9_.,:@%~/+\[\]-]+$")
"""What an option value may hold: no space, quote, or shell metacharacter.

`ssh` can paste a value into a command its shell runs: `ProxyJump` becomes
a `ProxyCommand`, and `HostName` or `User` fill the ``%h`` and ``%r`` of a
`ProxyCommand` from `~/.ssh/config`. A path with a space must therefore be
set in `~/.ssh/config`.
"""

_NO_LEADING_DASH = {"HostName", "ProxyJump", "User"}
"""Keywords whose value `ssh` may pass on as a command-line argument, where a
leading ``-`` would read as an option."""


def validate_ssh_option(raw: str) -> str:
    """Check one `remote_ssh_option` and return it as ``Keyword=value``.

    Args:
        raw: An option as `ssh -o` takes it, ``Keyword=value`` or
            ``Keyword value``.

    Returns:
        The option with its keyword in canonical case.

    Raises:
        ValueError: If the option is malformed, holds a control character,
            or uses a keyword outside `ALLOWED_SSH_OPTIONS`.
    """
    if any(ord(character) < 32 for character in raw):
        raise ValueError(f"SSH option {raw!r} contains a control character.")
    match = _SSH_OPTION.match(raw)
    if match is None:
        raise ValueError(
            f"SSH option {raw!r} is not of the form Keyword=value, as ssh -o takes it."
        )
    keyword, value = match.groups()
    canonical = ALLOWED_SSH_OPTIONS.get(keyword.lower())
    if canonical is None:
        raise ValueError(
            f"SSH option {keyword} cannot be set by this adapter. Allowed: "
            f"{', '.join(sorted(ALLOWED_SSH_OPTIONS.values()))}. "
            "Set anything else in ~/.ssh/config."
        )
    if not _SAFE_SSH_VALUE.match(value):
        raise ValueError(
            f"SSH option {canonical}: {value!r} may only hold letters, digits and "
            "_ . , : @ % ~ / + [ ] -. Set values with spaces or other characters "
            "in ~/.ssh/config."
        )
    if canonical in _NO_LEADING_DASH and any(
        part.startswith("-") for part in re.split(r"[,@]", value)
    ):
        raise ValueError(f"SSH option {canonical}: {value!r} must not start with -.")
    return f"{canonical}={value}"


def validate_timeout(raw: str | float) -> float:
    """Check the `remote_timeout` value and return it in seconds.

    Args:
        raw: A number of seconds, as a string (CLI, TOML) or a number.

    Returns:
        The timeout as a float.

    Raises:
        ValueError: If it is not a number, or not more than 0 and at most
            `MAX_TIMEOUT`: a longer wait would overflow the platform's clock
            types.
    """
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"remote_timeout {raw!r} is not a number of seconds."
        ) from None
    if not (math.isfinite(seconds) and 0 < seconds <= MAX_TIMEOUT):
        raise ValueError(
            f"remote_timeout must be a number of seconds above 0 and at most "
            f"{MAX_TIMEOUT:g}, not {raw!r}."
        )
    return seconds


def validate_python(raw: str) -> str:
    """Check the `remote_python` value and return it.

    Args:
        raw: An executable name or path on the remote host, e.g. ``python3``
            or ``/opt/python/bin/python3.12``.

    Returns:
        `raw`, unchanged.

    Raises:
        ValueError: If it is empty, starts with ``-``, or holds anything but
            letters, digits and ``_ . / + ~ -``. It is shell-quoted anyway;
            the check keeps it to an executable rather than a command line.
    """
    if not raw or raw.startswith("-") or not _SAFE_PYTHON.match(raw):
        raise ValueError(
            f"remote_python {raw!r} must be an executable name or path, such as "
            "python3 or /usr/bin/python3.11."
        )
    return raw


def remote_command(python: str) -> str:
    """Return the command line `ssh` asks the remote shell to run.

    `ssh` joins its remaining arguments with spaces and hands them to the
    remote user's login shell, so every word is quoted for a POSIX shell.
    """
    return " ".join(["exec", shlex.quote(python), "-I", "-c", shlex.quote(BOOTSTRAP)])


def agent_payload() -> bytes:
    """Return the agent's source as the base64 line the bootstrap reads."""
    text = resources.files("harlequin_sqlite_ssh").joinpath("_agent.py").read_bytes()
    return base64.b64encode(text) + b"\n"


def ssh_base_argv(target: RemoteTarget, options: Sequence[str]) -> list[str]:
    """Return the `ssh` arguments shared by the session and `ssh -G`.

    Args:
        target: Where to connect.
        options: Validated ``Keyword=value`` options.

    Returns:
        The argument list without the destination.
    """
    argv = [SSH, "-o", "BatchMode=yes"]
    for option in options:
        argv += ["-o", option]
    if target.port is not None:
        argv += ["-p", str(target.port)]
    return argv


def needs_keepalive(target: RemoteTarget, options: Sequence[str]) -> bool:
    """Tell whether the SSH configuration leaves `ServerAliveInterval` at 0.

    Asks `ssh -G`, which prints the configuration it would use without
    connecting, so that a value from `~/.ssh/config` is respected: an option
    on the command line would override it.

    Returns:
        True if keepalives are off, False if they are on or `ssh -G` could not
        say (the real connection then reports the problem).
    """
    argv = [*ssh_base_argv(target, options), "-G", "--", target.destination]
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key.lower() == "serveraliveinterval":
            return value.strip() == "0"
    return False


def session_argv(
    target: RemoteTarget, python: str, options: Sequence[str], keepalive: bool
) -> list[str]:
    """Return the full `ssh` command that starts the agent on `target`.

    Args:
        target: Where to connect.
        python: The validated remote interpreter.
        options: Validated ``Keyword=value`` options.
        keepalive: Whether to add `ServerAliveInterval` and
            `ServerAliveCountMax` (see `needs_keepalive`).
    """
    argv = ssh_base_argv(target, options)
    argv += ["-T", "-a", "-x", "-o", "ClearAllForwardings=yes"]
    if keepalive:
        argv += [
            "-o",
            f"ServerAliveInterval={KEEPALIVE_SECONDS}",
            "-o",
            f"ServerAliveCountMax={KEEPALIVE_COUNT}",
        ]
    argv += ["--", target.destination, remote_command(python)]
    return argv


@dataclass
class Hello:
    """What the agent reported about the remote host in its handshake."""

    python: str
    """The remote Python version, e.g. ``3.11.2``."""
    sqlite: str
    """The SQLite library version the remote Python links."""
    autocommit: bool
    """Whether `sqlite3.Connection.autocommit` exists (Python 3.12+)."""
    load_extension: bool
    """Whether the remote sqlite3 module can load extensions."""
    noise: list[str] = field(default_factory=list)
    """Lines printed on stdout before the hello, by a shell startup file."""


class AgentProcess:
    """A running agent, and the only way to talk to it.

    Requests are serialized: `request()` holds a lock from writing a request
    to reading its answer, so threads may share one instance. `interrupt()`
    does not take that lock, which is what lets it stop a request that is
    holding it.
    """

    def __init__(self, argv: Sequence[str], description: str) -> None:
        """Start the process; `handshake()` must be called next.

        Args:
            argv: The command to run, from `session_argv()` (or a local
                Python, in tests).
            description: How error messages name the other end, e.g.
                ``user@host``.

        Raises:
            AgentStartError: If the command cannot be started at all.
        """
        self.description = description
        self._stderr: deque[str] = deque(maxlen=STDERR_LINES)
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._request_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._in_flight: int | None = None
        self._next_id = 1
        self._closed = False
        self._broken: str | None = None
        """Why the session cannot be used any more, once it cannot."""
        try:
            self._process = subprocess.Popen(
                list(argv),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            raise AgentStartError(f"Could not run {argv[0]}: {e}") from e
        assert self._process.stdout is not None
        assert self._process.stderr is not None
        threading.Thread(
            target=self._pump_stdout,
            args=(self._process.stdout,),
            name="harlequin-sqlite-ssh-stdout",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._pump_stderr,
            args=(self._process.stderr,),
            name="harlequin-sqlite-ssh-stderr",
            daemon=True,
        ).start()

    # -- lifecycle ----------------------------------------------------------

    def handshake(self, payload: bytes, timeout: float) -> Hello:
        """Send the agent's source and wait for its hello.

        Args:
            payload: The line `agent_payload()` returns.
            timeout: Seconds to wait for the hello.

        Returns:
            What the agent reported.

        Raises:
            AgentStartError: If the process exits, the timeout expires, too
                many other lines come first, or the agent speaks another
                protocol version. The message quotes `ssh`'s stderr.
        """
        # One deadline for sending the agent and hearing back: the write is
        # done in a thread, because it blocks until the other end reads it,
        # which `ssh` only does once connected, and a pipe may hold less than
        # the agent's source.
        deadline = _Deadline(validate_timeout(timeout))
        writer = threading.Thread(
            target=self._send_payload,
            args=(payload,),
            name="harlequin-sqlite-ssh-bootstrap",
            daemon=True,
        )
        writer.start()
        try:
            return self._await_hello(deadline, timeout)
        except BaseException:
            # whatever went wrong, no ssh process is left behind
            if self.alive:
                self.kill()
            raise

    def _await_hello(self, deadline: _Deadline, timeout: float) -> Hello:
        """Read stdout until the hello, skipping shell noise; see `handshake`."""
        noise: list[str] = []
        while True:
            try:
                line = self._lines.get(timeout=deadline.remaining())
            except queue.Empty:
                self.kill()
                raise AgentStartError(
                    self._explain(f"no answer from the agent after {timeout:g} seconds")
                ) from None
            if line is None:
                self._wait_exit(1.0)
                raise AgentStartError(self._explain("the connection closed", noise))
            hello = _parse_hello(line)
            if hello is None:
                noise.append(line.decode("utf-8", "replace").rstrip())
                if len(noise) > NOISE_LINES:
                    self.kill()
                    raise AgentStartError(
                        self._explain("the agent never answered", noise)
                    )
                continue
            if hello.get("protocol") != _agent.PROTOCOL_VERSION:
                self.kill()
                raise AgentStartError(
                    f"The agent on {self.description} speaks protocol "
                    f"{hello.get('protocol')!r}, not {_agent.PROTOCOL_VERSION}."
                )
            return Hello(
                python=str(hello.get("python", "?")),
                sqlite=str(hello.get("sqlite", "?")),
                autocommit=bool(hello.get("autocommit")),
                load_extension=bool(hello.get("load_extension")),
                noise=noise,
            )

    def _send_payload(self, payload: bytes) -> None:
        """Write the agent's source; a failure shows up as end of output."""
        try:
            self._write(payload)
        except ConnectionLostError:
            pass

    def close(self, timeout: float = 3.0) -> None:
        """Ask the agent to close the database, then end the process.

        Never raises: this runs when Harlequin quits. A request in flight is
        interrupted first; if its lock is still not free after `timeout`, the
        process is killed instead.
        """
        if self._closed:
            return
        self.interrupt()
        if self._request_lock.acquire(timeout=timeout):
            try:
                self._send_close(timeout)
            finally:
                self._request_lock.release()
        self._closed = True
        try:
            assert self._process.stdin is not None
            self._process.stdin.close()
        except OSError:
            pass
        if not self._wait_exit(timeout):
            self.kill()

    def kill(self) -> None:
        """End the process at once, without asking the agent."""
        self._closed = True
        if self._process.poll() is None:
            self._process.kill()
            self._wait_exit(2.0)

    @property
    def alive(self) -> bool:
        """Whether the `ssh` process is still running."""
        return self._process.poll() is None

    # -- requests -----------------------------------------------------------

    def request(self, op: str, **arguments: Any) -> Any:
        """Send one request and return its result.

        Args:
            op: The operation, an ``op_*`` method of the agent.
            **arguments: The request's other keys.

        Returns:
            The `result` the agent answered with.

        Raises:
            sqlite3.Error: The error SQLite raised on the remote host, as the
                same class (see `errors.error_from_wire`).
            ConnectionLostError: If the process is gone or the answer cannot
                be read.
        """
        with self._request_lock:
            if self._broken is not None:
                raise ConnectionLostError(self._broken)
            if self._closed:
                raise ConnectionLostError(
                    f"The connection to {self.description} is closed."
                )
            request_id = self._next_id
            self._next_id += 1
            message = {"id": request_id, "op": op, **arguments}
            try:
                with self._write_lock:
                    # in flight only once written: an interrupt sent earlier
                    # would name a request the agent has not seen, and be lost
                    self._write_unlocked(_encode(message))
                    self._in_flight = request_id
                answer = self._read_answer(request_id, timeout=None)
            except ConnectionLostError as e:
                # Lost, or out of step with the agent: every later answer
                # would be read as the answer to the wrong request.
                self._broken = str(e)
                self.kill()
                raise
            finally:
                with self._write_lock:
                    self._in_flight = None
        if answer.get("ok"):
            return answer.get("result")
        raise error_from_wire(answer.get("error") or {})

    def interrupt(self) -> None:
        """Stop the request in flight, if there is one.

        Safe to call from any thread, including while another thread waits
        in `request()`. Does nothing when no request is in flight, so that it
        cannot stop the next one.
        """
        with self._write_lock:
            target = self._in_flight
            if target is None or self._closed:
                return
            try:
                self._write_unlocked(_encode({"op": "interrupt", "target": target}))
            except ConnectionLostError:
                pass

    # -- internals ----------------------------------------------------------

    def _send_close(self, timeout: float) -> None:
        """Send a ``close`` request and wait up to `timeout` for its answer."""
        request_id = self._next_id
        self._next_id += 1
        try:
            with self._write_lock:
                self._write_unlocked(_encode({"id": request_id, "op": "close"}))
            self._read_answer(request_id, timeout=timeout)
        except sqlite3.Error:
            pass

    def _read_answer(self, request_id: int, timeout: float | None) -> dict[str, Any]:
        """Wait for the answer to `request_id` and return it decoded."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise ConnectionLostError(
                self._explain(f"no answer within {timeout:g} seconds")
            ) from None
        if line is None:
            # keep the end-of-output marker for whoever reads next
            self._lines.put(None)
            raise ConnectionLostError(self._explain("the connection was lost"))
        try:
            answer = json.loads(line.decode("utf-8"))
        except ValueError:
            raise ConnectionLostError(
                self._explain(
                    "the agent sent something that is not a protocol message: "
                    f"{line[:200]!r}"
                )
            ) from None
        if not isinstance(answer, dict) or answer.get("id") != request_id:
            raise ConnectionLostError(
                self._explain(f"the agent answered out of order: {line[:200]!r}")
            )
        return answer

    def _write(self, data: bytes) -> None:
        """Write `data` to the agent's stdin, under the write lock."""
        with self._write_lock:
            self._write_unlocked(data)

    def _write_unlocked(self, data: bytes) -> None:
        """Write `data`; the caller holds the write lock."""
        stdin = self._process.stdin
        assert stdin is not None
        try:
            stdin.write(data)
            stdin.flush()
        except (OSError, ValueError) as e:
            # Close the pipe now: left open with unwritten data, it would
            # raise BrokenPipeError again when garbage-collected.
            try:
                stdin.close()
            except (OSError, ValueError):
                pass
            raise ConnectionLostError(self._explain("the connection was lost")) from e

    def _pump_stdout(self, stream: IO[bytes]) -> None:
        """Move stdout lines to the queue; None marks the end."""
        try:
            for line in stream:
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)

    def _pump_stderr(self, stream: IO[bytes]) -> None:
        """Keep the last stderr lines, to quote them in error messages."""
        try:
            for line in stream:
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._stderr.append(text)
        except (OSError, ValueError):
            pass

    def _wait_exit(self, timeout: float) -> bool:
        """Wait up to `timeout` for the process to end; tell whether it did."""
        try:
            self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True

    def _explain(self, what: str, noise: Sequence[str] = ()) -> str:
        """Build an error message: what happened, exit status, and stderr."""
        parts = [f"SSH session to {self.description}: {what}."]
        code = self._process.poll()
        if code is not None:
            parts.append(f"ssh exited with status {code}.")
            if code == 127:
                parts.append(
                    "Status 127 usually means the remote Python was not found; "
                    "set remote_python to its path."
                )
        if self._stderr:
            parts.append("stderr:\n" + "\n".join(self._stderr))
        if noise:
            parts.append(
                "Lines printed on stdout before the agent started (a shell "
                "startup file must not print anything for a non-interactive "
                "session):\n" + "\n".join(list(noise)[:10])
            )
        return "\n".join(parts)


class _Deadline:
    """Seconds left until a fixed point in time."""

    def __init__(self, seconds: float) -> None:
        import time

        self._time = time.monotonic
        self._end = self._time() + seconds

    def remaining(self) -> float:
        """Seconds left, never negative."""
        return max(0.0, self._end - self._time())


def _encode(message: dict[str, Any]) -> bytes:
    """Encode one protocol message as a JSON line."""
    text = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8") + b"\n"


def _parse_hello(line: bytes) -> dict[str, Any] | None:
    """Return the hello message on `line`, or None if it is something else."""
    try:
        message = json.loads(line.decode("utf-8"))
    except ValueError:
        return None
    if isinstance(message, dict) and message.get("hello") == _agent.HELLO:
        return message
    return None
