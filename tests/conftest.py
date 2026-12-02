"""Shared fixtures.

Most tests need no SSH server: the `loopback` fixture makes the adapter start
the agent with a local Python instead of `ssh`, so that everything but `ssh`
itself (bootstrap, protocol, agent, proxy, adapter) runs for real. Set
HARLEQUIN_SQLITE_SSH_TEST_AGENT_PYTHON to run the agent under another
interpreter, e.g. a Python 3.8 to check the agent's compatibility.

The end-to-end tests in test_ssh.py use a real SSH server instead.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from harlequin_sqlite_ssh import transport
from harlequin_sqlite_ssh.locations import RemoteTarget
from harlequin_sqlite_ssh.remote import RemoteConnection, connection_for

AGENT_PYTHON = (
    os.environ.get("HARLEQUIN_SQLITE_SSH_TEST_AGENT_PYTHON") or sys.executable
)


def loopback_argv(*_: object, **__: object) -> list[str]:
    """The command that starts the agent locally, as `ssh` would remotely."""
    return [AGENT_PYTHON, "-I", "-c", transport.BOOTSTRAP]


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the adapter run the agent locally instead of over SSH."""
    monkeypatch.setattr(transport, "session_argv", loopback_argv)
    monkeypatch.setattr(transport, "needs_keepalive", lambda *_: False)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A database with a table, a view and a few rows."""
    path = tmp_path / "shop.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        create table customers (id integer primary key, name text, balance real,
                                avatar blob);
        insert into customers values (1, 'Ada', 10.5, x'00ff'),
                                     (2, 'Grace', null, null);
        create view rich as select * from customers where balance > 5;
        """
    )
    conn.commit()
    conn.close()
    return path


def start_agent(argv: Sequence[str] | None = None) -> RemoteConnection:
    """Start an agent locally and return its connection (no database open)."""
    process = transport.AgentProcess(argv or loopback_argv(), "loopback")
    hello = process.handshake(transport.agent_payload(), timeout=30)
    return connection_for(process, hello)


@pytest.fixture
def remote(db_path: Path) -> Iterator[RemoteConnection]:
    """A remote connection, through a local agent, to `db_path`."""
    conn = start_agent()
    conn.open(str(db_path), None, isolation_level=None)
    yield conn
    conn.close()


@pytest.fixture
def target() -> RemoteTarget:
    """A remote target for tests that only build command lines."""
    return RemoteTarget(destination="deploy@db.example.com", port=2222)
