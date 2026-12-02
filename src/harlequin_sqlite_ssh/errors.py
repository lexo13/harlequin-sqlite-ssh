"""Exceptions raised by the remote side of the adapter.

Harlequin's SQLite adapter, whose connection and cursor classes this package
reuses, catches `sqlite3.Error` around every call it makes. So every failure
that can happen after the connection is open is raised as a `sqlite3.Error`
subclass: an error SQLite raised on the remote host comes back as the very
same class, and a failure of the SSH session itself is an `InterfaceError`.
Failures while connecting are `AgentStartError`, which the adapter turns into
a `HarlequinConnectionError`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

_WIRE_TYPES: dict[str, type[sqlite3.Error]] = {
    "Error": sqlite3.Error,
    "InterfaceError": sqlite3.InterfaceError,
    "DatabaseError": sqlite3.DatabaseError,
    "DataError": sqlite3.DataError,
    "OperationalError": sqlite3.OperationalError,
    "IntegrityError": sqlite3.IntegrityError,
    "InternalError": sqlite3.InternalError,
    "ProgrammingError": sqlite3.ProgrammingError,
    "NotSupportedError": sqlite3.NotSupportedError,
    # Before Python 3.12, sqlite3 raised Warning, which is not an Error, for
    # "You can only execute one statement at a time."; 3.12 made that a
    # ProgrammingError. A remote Python may be older than the local one, so
    # the error is raised as the newer class, which Harlequin catches.
    "Warning": sqlite3.ProgrammingError,
}
"""sqlite3 exception classes by the name the agent reports them under."""


class AgentStartError(Exception):
    """The agent could not be started or did not complete its handshake."""


class ConnectionLostError(sqlite3.InterfaceError):
    """The SSH session ended, or sent something that is not the protocol.

    Nothing can be sent over this connection any more: reconnect.
    """


class RemoteAgentError(sqlite3.InterfaceError):
    """The agent failed on a request for a reason other than SQLite.

    That is a bug in this package; the message names the Python exception the
    agent caught. The session itself is still usable.
    """


def error_from_wire(error: Mapping[str, Any]) -> sqlite3.Error:
    """Rebuild the exception the agent reported.

    Args:
        error: The `error` object of a failed answer, with `type` and
            `message` keys.

    Returns:
        An instance of the sqlite3 class named by `type` (or of
        `RemoteAgentError` for an agent failure), carrying `message`.
    """
    name = str(error.get("type", "Error"))
    message = str(error.get("message", "unknown error"))
    if name == "AgentError":
        return RemoteAgentError(message)
    return _WIRE_TYPES.get(name, sqlite3.Error)(message)
