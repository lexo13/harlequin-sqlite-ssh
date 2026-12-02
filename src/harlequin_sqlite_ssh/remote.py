"""Stand-ins for `sqlite3.Connection` and `sqlite3.Cursor` that run remotely.

Harlequin's SQLite adapter wraps a `sqlite3.Connection` in its
`HarlequinSqliteConnection`, and everything it does with it (queries, the
catalog, catalog search, completions, transactions, cancellation) goes
through a small part of the DB-API: `execute()`, the cursor's `description`
and `fetch*()` methods, `interrupt()`, `commit()`, `rollback()`,
`in_transaction`, `autocommit` and `close()`.

`RemoteConnection` implements exactly that part, forwarding each call to the
agent on the remote host. Handing one to `HarlequinSqliteConnection` gives a
remote database the behaviour of a local one, without copying any of
Harlequin's code. Errors are raised as the same `sqlite3` exception classes,
so the adapter's error handling works unchanged.

These classes are not a general-purpose DB-API driver: what Harlequin does
not call is not implemented.
"""

from __future__ import annotations

import queue
import sqlite3
import threading
import weakref
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from harlequin_sqlite_ssh import _agent
from harlequin_sqlite_ssh.errors import ConnectionLostError
from harlequin_sqlite_ssh.transport import AgentProcess, Hello

PREFETCH_ROWS = 256
"""Rows the agent returns with the answer to `execute()`, so that a small
result, such as every catalog query, costs a single round trip."""

FETCH_ROWS = 2000
"""Rows asked for per round trip when more are wanted than are buffered."""

_CLOSED_CURSOR = "Cannot operate on a closed cursor."

_STOP_RELEASER = -1
"""Put in the release queue to end the releaser thread."""

encode_value: Callable[[Any], Any] = _agent.encode_value
"""The agent's value encoding (the agent module is untyped: it runs on 3.8)."""

decode_value: Callable[[Any], Any] = _agent.decode_value
"""The agent's value decoding."""

Row = tuple[Any, ...]


class RemoteCursor:
    """The rows of one statement, fetched from the agent as they are read.

    Rows arrive in batches and wait in a local buffer. The agent closes the
    remote cursor as soon as its last row has been sent. A cursor dropped
    before that (Harlequin reads results up to its row limit, and never
    closes a cursor) is released when it is garbage-collected, as a local
    sqlite3 cursor is: until then its statement holds a read lock on the
    remote database.
    """

    arraysize: int = 1
    """Rows `fetchmany()` returns when called without a size, as in sqlite3."""

    def __init__(self, connection: RemoteConnection, answer: dict[str, Any]) -> None:
        """Build a cursor from the agent's answer to an ``execute`` request.

        Args:
            connection: The connection the statement ran on.
            answer: The `result` of the ``execute`` request.
        """
        self._connection = connection
        names = answer.get("description")
        self.description: tuple[tuple[Any, ...], ...] | None = (
            None
            if names is None
            else tuple((name, None, None, None, None, None, None) for name in names)
        )
        """Like `sqlite3.Cursor.description`: one 7-tuple per column, of
        which only the name is set; None for a statement without rows."""
        self.rowcount: int = int(answer.get("rowcount", -1))
        """Like `sqlite3.Cursor.rowcount`."""
        self.lastrowid: int | None = answer.get("lastrowid")
        """Like `sqlite3.Cursor.lastrowid`."""
        self._buffer: deque[Row] = deque(_decode_rows(answer.get("rows") or []))
        self._done = bool(answer.get("done", True))
        self._cursor_id: int | None = answer.get("cursor")
        self._closed = False
        self._interrupts = connection._interrupts
        self._finalizer: weakref.finalize[Any, RemoteCursor] | None = None
        if not self._done and self._cursor_id is not None:
            # Called by the garbage collector, possibly in the middle of
            # another request on this very thread: it only queues the id
            # (SimpleQueue.put is reentrant), the releaser thread sends it.
            self._finalizer = weakref.finalize(
                self, connection._released.put, self._cursor_id
            )

    def fetchone(self) -> Row | None:
        """Return the next row, or None when there are no more."""
        self._check_open()
        if not self._buffer:
            self._fill(FETCH_ROWS)
        if not self._buffer:
            return None
        return self._buffer.popleft()

    def fetchmany(self, size: int | None = None) -> list[Row]:
        """Return up to `size` more rows (`arraysize` by default).

        A `size` below 1 returns every remaining row, as `sqlite3` does.
        """
        self._check_open()
        wanted = self.arraysize if size is None else size
        if wanted < 1:
            return self.fetchall()
        while len(self._buffer) < wanted and not self._done:
            self._fill(max(wanted - len(self._buffer), 1))
        return [self._buffer.popleft() for _ in range(min(wanted, len(self._buffer)))]

    def fetchall(self) -> list[Row]:
        """Return every remaining row."""
        self._check_open()
        while not self._done:
            self._fill(FETCH_ROWS)
        rows = list(self._buffer)
        self._buffer.clear()
        return rows

    def close(self) -> None:
        """Release the cursor here and on the remote host."""
        if self._closed:
            return
        self._closed = True
        self._buffer.clear()
        if not self._done and self._cursor_id is not None:
            self._set_done()
            self._connection._request("close_cursor", cursor=self._cursor_id)

    def __iter__(self) -> Iterator[Row]:
        return self

    def __next__(self) -> Row:
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def _fill(self, size: int) -> None:
        """Ask the agent for up to `size` more rows into the buffer.

        Raises:
            sqlite3.OperationalError: ``interrupted``, if the connection was
                interrupted since this cursor was created. Locally, an
                interrupt also stops every statement still being read; here
                it would otherwise be lost when it comes between two fetches.
        """
        if self._done or self._cursor_id is None:
            self._set_done()
            return
        if self._connection._interrupts != self._interrupts:
            self._set_done()
            self._connection._released.put(self._cursor_id)
            raise sqlite3.OperationalError("interrupted")
        answer = self._connection._request(
            "fetch", cursor=self._cursor_id, size=min(size, FETCH_ROWS)
        )
        self._buffer.extend(_decode_rows(answer.get("rows") or []))
        if answer.get("done"):
            self._set_done()

    def _set_done(self) -> None:
        """Mark the remote cursor as gone: nothing is left to release."""
        self._done = True
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None

    def _check_open(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError(_CLOSED_CURSOR)


class RemoteConnection:
    """A SQLite connection held open by the agent on a remote host."""

    def __init__(self, process: AgentProcess, hello: Hello) -> None:
        """Wrap a started agent; the database is opened by `open()`.

        Args:
            process: The running agent.
            hello: What the agent reported in its handshake.
        """
        self.process = process
        self.hello = hello
        self._interrupts = 0
        """How many times `interrupt()` was called; cursors compare it."""
        self._released: queue.SimpleQueue[int] = queue.SimpleQueue()
        """Ids of cursors dropped before their last row, to close remotely."""
        threading.Thread(
            target=self._release_loop,
            name="harlequin-sqlite-ssh-releaser",
            daemon=True,
        ).start()

    # -- set-up, used by the adapter -----------------------------------------

    def open(self, path: str, mode: str | None, **connect_arguments: Any) -> str:
        """Open the primary database; return the URI SQLite opened.

        Args:
            path: The remote path (see `RemoteDatabase.path`).
            mode: ``ro``, ``rw``, ``rwc`` or None.
            **connect_arguments: `timeout`, `detect_types`,
                `isolation_level` and `cached_statements`, as
                `sqlite3.connect()` takes them.
        """
        result = self._request("open", path=path, mode=mode, **connect_arguments)
        return str(result["uri"])

    def attach(self, path: str, mode: str | None) -> str:
        """Attach another database, named after its file stem; return its URI."""
        result = self._request("attach", path=path, mode=mode)
        return str(result["uri"])

    def enable_load_extension(self, enabled: bool) -> None:
        """Like `sqlite3.Connection.enable_load_extension`."""
        self._request("enable_load_extension", enabled=enabled)

    def load_extension(self, path: str) -> None:
        """Like `sqlite3.Connection.load_extension`, with a remote path."""
        self._request("load_extension", path=path)

    # -- the part of sqlite3.Connection Harlequin uses -------------------------

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> RemoteCursor:
        """Run one statement on the remote host and return its cursor.

        Raises:
            sqlite3.Error: As `sqlite3.Connection.execute` would.
        """
        answer = self._request(
            "execute",
            sql=sql,
            params=[encode_value(value) for value in parameters],
            prefetch=PREFETCH_ROWS,
        )
        return RemoteCursor(self, answer)

    def interrupt(self) -> None:
        """Abort the statement running on the remote host, if any.

        Also makes every cursor created before this call fail with
        ``interrupted`` on its next fetch from the agent, as statements that
        are still being read do with a local connection.
        """
        self._interrupts += 1
        self.process.interrupt()

    def commit(self) -> None:
        """Commit the open transaction, if any."""
        self._request("commit")

    def rollback(self) -> None:
        """Roll back the open transaction, if any."""
        self._request("rollback")

    @property
    def in_transaction(self) -> bool:
        """Like `sqlite3.Connection.in_transaction`; asks the remote host."""
        return bool(self._request("in_transaction"))

    def close(self) -> None:
        """Close the database and end the SSH session. Never raises."""
        self._released.put(_STOP_RELEASER)
        self.process.close()

    def _request(self, op: str, release: Sequence[int] = (), **arguments: Any) -> Any:
        """Send one request to the agent and return its result.

        Cursors waiting to be released travel with it, so that the agent
        closes them before it runs the request.
        """
        pending = [*release, *self._take_released()]
        if pending:
            arguments["release"] = pending
        return self.process.request(op, **arguments)

    def _take_released(self) -> list[int]:
        """Empty the release queue; return the cursor ids it held."""
        ids: list[int] = []
        while True:
            try:
                cursor_id = self._released.get_nowait()
            except queue.Empty:
                return ids
            if cursor_id == _STOP_RELEASER:
                # not ours to consume: the releaser thread must see it
                self._released.put(cursor_id)
                return ids
            ids.append(cursor_id)

    def _release_loop(self) -> None:
        """Release dropped cursors without waiting for the next query.

        Runs in a thread of its own, so that a cursor dropped while the
        session is idle does not keep its read lock until the user's next
        query.
        """
        while True:
            cursor_id = self._released.get()
            if cursor_id == _STOP_RELEASER:
                return
            try:
                self._request("ping", release=[cursor_id])
            except ConnectionLostError:
                return
            except sqlite3.Error:
                continue


class RemoteAutocommitConnection(RemoteConnection):
    """A remote connection whose Python has `Connection.autocommit` (3.12+).

    A separate class, because Harlequin's adapter decides whether to offer
    its Auto/Manual transaction modes with ``hasattr(conn, "autocommit")``:
    the attribute exists exactly when the remote sqlite3 module has it.
    """

    @property
    def autocommit(self) -> bool | int:
        """Like `sqlite3.Connection.autocommit`; asks the remote host."""
        value = self._request("get_autocommit")
        if value == "legacy":
            return int(getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL", -1))
        return bool(value)

    @autocommit.setter
    def autocommit(self, value: bool | int) -> None:
        if value is True or value is False:
            self._request("set_autocommit", value=value)
        else:
            self._request("set_autocommit", value="legacy")


def connection_for(process: AgentProcess, hello: Hello) -> RemoteConnection:
    """Return the connection class that matches the remote Python."""
    if hello.autocommit:
        return RemoteAutocommitConnection(process, hello)
    return RemoteConnection(process, hello)


def _decode_rows(rows: list[list[Any]]) -> list[Row]:
    """Turn encoded rows from the agent into tuples of Python values."""
    return [tuple(decode_value(value) for value in row) for row in rows]
