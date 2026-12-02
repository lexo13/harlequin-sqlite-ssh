"""The program that runs on the remote host and owns the SQLite connection.

This module is never imported on the remote host. Its source text is read by
`harlequin_sqlite_ssh.transport`, sent over the SSH channel, and executed by
the remote Python interpreter through a one-line bootstrap (see
`transport.BOOTSTRAP`). Nothing is installed or written on the remote host.

Constraints that follow from where this code runs:

- Standard library only, and compatible with Python 3.8, because it runs on
  whatever `python3` the remote host provides. No `X | Y` unions, no
  `match`, no `str.removeprefix`, no annotations evaluated at run time.
- It must never print anything but protocol messages on stdout. Diagnostics
  go to stderr, which the client keeps for its error messages.

Protocol (version `PROTOCOL_VERSION`), newline-delimited JSON, UTF-8:

1. On start, the agent writes one *hello* message::

       {"hello": "harlequin-sqlite-ssh", "protocol": 1, "python": "3.11.2",
        "sqlite": "3.40.1", "autocommit": true, "load_extension": true}

2. The client then sends requests, one per line, and waits for each answer
   before sending the next one::

       {"id": 7, "op": "execute", "sql": "select 1", "params": [], "prefetch": 256}

   Any request may also carry ``"release": [3, 4]``, the ids of cursors the
   client dropped, which the agent closes before handling the request.

   The agent answers with the same `id`::

       {"id": 7, "ok": true, "result": {...}}
       {"id": 7, "ok": false, "error": {"type": "OperationalError",
                                        "message": "no such table: foo"}}

3. The only message the client may send while a request is in flight is
   ``{"op": "interrupt", "target": 7}``, naming the request to stop. It gets
   no answer of its own: a reader thread calls
   `sqlite3.Connection.interrupt()` as soon as it arrives, so the running
   statement fails with ``OperationalError: interrupted``. A request that is
   interrupted before it starts fails the same way without running.

4. End of input (the client closed the pipe, or SSH dropped) closes the
   database and ends the process.

Values in rows and parameters are JSON scalars, except the types JSON cannot
carry, which travel as one-key objects (see `encode_value`).
"""

import base64
import datetime
import json
import os
import sqlite3
import sys
import threading
from collections import OrderedDict
from urllib.parse import unquote, urlparse

PROTOCOL_VERSION = 1
"""Bumped on any change the other side must know about."""

HELLO = "harlequin-sqlite-ssh"
"""The value of the `hello` key, which tells the handshake from shell noise."""

PROGRESS_STEPS = 1000
"""How many SQLite virtual machine steps between two checks for a cancel.

`sqlite3.Connection.interrupt()` alone can be lost: SQLite clears the
interrupt flag when a statement starts while no other statement is active,
so an interrupt that lands between the agent taking a request and SQLite
starting to run it would do nothing (https://sqlite.org/c3ref/interrupt.html).
A progress handler that checks the agent's own flag cannot be cleared that
way. A statement shorter than this many steps may still complete.
"""

MAX_OPEN_CURSORS = 256
"""How many partly-read cursors the agent keeps before closing the oldest.

A cursor read to its end is closed at once. One that is not (a result cut
short by Harlequin's row limit, for instance) stays open until the client
releases it, which it does as soon as it drops the cursor (see
`Agent.release`). This limit is only a safety net against a client that never
does: reading a cursor that was pushed out raises the same
`ProgrammingError` as reading a closed cursor.
"""

_SQLITE_ERRORS = (
    "NotSupportedError",
    "ProgrammingError",
    "InternalError",
    "IntegrityError",
    "OperationalError",
    "DataError",
    "DatabaseError",
    "InterfaceError",
    "Warning",
    "Error",
)
"""sqlite3 exception class names, most specific first, so that the first
match in `_error_type()` is the class the exception actually has."""


def encode_value(value):
    """Return `value` in a form `json.dumps` accepts without losing its type.

    Args:
        value: A value read from SQLite, or produced by a converter registered
            for `detect_types`.

    Returns:
        The value itself for `None`, `int`, `float` and `str`; otherwise a
        one-key dict: ``{"$b": base64}`` for bytes, ``{"$date": iso}`` and
        ``{"$datetime": iso}`` for the types the default sqlite3 converters
        produce, and ``{"$str": str(value)}`` for anything else.
    """
    if value is None or isinstance(value, (int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$b": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, datetime.datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"$date": value.isoformat()}
    return {"$str": str(value)}


def decode_value(value):
    """Return the Python value `encode_value` encoded.

    Args:
        value: A JSON-decoded scalar, or a one-key dict from `encode_value`.

    Returns:
        The decoded value. ``{"$str": ...}`` decodes to the string itself.

    Raises:
        ValueError: If `value` is a dict that `encode_value` cannot produce.
    """
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        ((tag, payload),) = value.items()
        if tag == "$b":
            return base64.b64decode(payload)
        if tag == "$datetime":
            return datetime.datetime.fromisoformat(payload)
        if tag == "$date":
            return datetime.date.fromisoformat(payload)
        if tag == "$str":
            return payload
    raise ValueError("Unknown encoded value: {!r}".format(value))


def database_uri(path, mode):
    """Return the URI and catalog name SQLite should open `path` with.

    This mirrors what Harlequin's own SQLite adapter does with a local path,
    but runs on the remote host, so that `~` and relative paths are resolved
    there: relative to the remote user's home directory, which is the
    working directory of a command run over SSH.

    Args:
        path: ``:memory:``, a ``file:`` URI, or a path.
        mode: ``ro``, ``rw``, ``rwc`` or ``None``, appended as ``?mode=`` to
            a plain path, like the local adapter does. A ``file:`` URI is
            used as it is, except with ``ro`` (see `_file_uri`): unlike the
            local adapter, read-only is never dropped.

    Returns:
        A ``(uri, name)`` tuple. `name` is the file's stem, the name an
        attached database gets in the catalog.

    Raises:
        sqlite3.ProgrammingError: If `mode` is ``ro`` and a ``file:`` URI
            asks for another mode.
    """
    if path == ":memory:":
        return path, "memory"
    if path.startswith("file:"):
        return _file_uri(path, mode)
    resolved = os.path.realpath(os.path.expanduser(path))
    uri = "file:" + _quote_path(resolved)
    if mode:
        uri += "?mode=" + mode
    return uri, os.path.splitext(os.path.basename(resolved))[0]


def _file_uri(uri, mode):
    """Return a ``file:`` URI and its catalog name, read-only if `mode` is ``ro``.

    For read-only, the URI is rebuilt rather than appended to, following
    SQLite's own URI rules (https://sqlite.org/uri.html): the fragment, which
    SQLite ignores, is dropped, so that ``mode=ro`` cannot end up inside it;
    parameter names and values are percent-decoded before they are compared,
    as SQLite decodes them; and any ``mode`` other than ``ro`` is refused.

    Args:
        uri: A URI starting with ``file:``.
        mode: The requested mode; only ``ro`` changes the URI.

    Returns:
        A ``(uri, name)`` tuple, as `database_uri` returns.

    Raises:
        sqlite3.ProgrammingError: If `mode` is ``ro`` and the URI asks for
            another mode.
    """
    base = uri.split("#", 1)[0]
    location, _, query = base.partition("?")
    name = os.path.splitext(os.path.basename(unquote(urlparse(location).path)))[0]
    if mode != "ro":
        return uri, name
    params = [part for part in query.split("&") if part]
    modes = [
        unquote(value)
        for key, value in (part.partition("=")[::2] for part in params)
        if unquote(key) == "mode"
    ]
    if any(value != "ro" for value in modes):
        raise sqlite3.ProgrammingError(
            "Cannot open {} read-only: the URI asks for mode={}.".format(
                uri, ",".join(modes)
            )
        )
    if not modes:
        params.append("mode=ro")
    return location + "?" + "&".join(params), name


def _quote_path(path):
    """Percent-encode the characters a ``file:`` URI path may not hold."""
    from urllib.parse import quote

    return quote(path, safe="/")


def _quote_identifier(name):
    """Return `name` as a double-quoted SQLite identifier."""
    return '"' + name.replace('"', '""') + '"'


def _error_type(exc):
    """Return the name of the most specific sqlite3 class `exc` belongs to."""
    for name in _SQLITE_ERRORS:
        if isinstance(exc, getattr(sqlite3, name)):
            return name
    return "Error"


class Agent:
    """Owns the connection and the open cursors, and answers requests.

    Requests are handled one at a time, in the order they arrive, by
    `serve()`. Only `interrupt()` is called from another thread.
    """

    def __init__(self, reader, writer):
        """Set up an agent that reads requests and writes answers.

        Args:
            reader: A binary file to read request lines from (stdin).
            writer: A binary file to write answer lines to (stdout).
        """
        self.reader = reader
        self.writer = writer
        self.conn = None
        self.cursors = OrderedDict()
        self.next_cursor = 1
        self.requests = []
        self.requests_ready = threading.Condition()
        self.finished = False
        self.running = None
        """The id of the request being handled, guarded by `requests_ready`."""
        self.cancelled = set()
        """Ids of queued requests an interrupt arrived for before they ran."""
        self.stop_running = False
        """Set when an interrupt arrives for the running request; read by the
        progress handler and before each statement starts."""

    # -- plumbing ---------------------------------------------------------

    def send(self, message):
        """Write one message as a JSON line and flush it."""
        line = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
        self.writer.write(line.encode("utf-8") + b"\n")
        self.writer.flush()

    def hello(self):
        """Send the handshake message that tells the client what is here."""
        self.send(
            {
                "hello": HELLO,
                "protocol": PROTOCOL_VERSION,
                "python": "{}.{}.{}".format(*sys.version_info[:3]),
                "sqlite": sqlite3.sqlite_version,
                "autocommit": hasattr(sqlite3.Connection, "autocommit"),
                "load_extension": hasattr(sqlite3.Connection, "enable_load_extension"),
            }
        )

    def read_loop(self):
        """Read requests until end of input, in a thread of its own.

        An ``interrupt`` request is acted on here, at once, because the
        thread that would otherwise read it is busy running the statement it
        is meant to stop. Every other request is queued for `serve()`.
        """
        try:
            for line in self.reader:
                if not line.strip():
                    continue
                try:
                    request = json.loads(line.decode("utf-8"))
                except ValueError:
                    sys.stderr.write("harlequin-sqlite-ssh agent: bad request line\n")
                    continue
                with self.requests_ready:
                    if request.get("op") == "interrupt":
                        self.interrupt(request.get("target"))
                        continue
                    self.requests.append(request)
                    self.requests_ready.notify()
        finally:
            with self.requests_ready:
                self.finished = True
                self.requests_ready.notify()
                # Nobody is left to read an answer: the client quit, was
                # killed, or the SSH connection dropped. A statement still
                # running must not hold the database (and its locks) any
                # longer.
                if self.running is not None:
                    self.stop_running = True
                    if self.conn is not None:
                        self.conn.interrupt()

    def next_request(self):
        """Return the next queued request, or None once input has ended.

        The request becomes the `running` one before the lock is released,
        so that an interrupt for it is either seen here (it was already in
        `cancelled`) or acted on by `interrupt()` (it arrives later).
        """
        with self.requests_ready:
            self.running = None
            while not self.requests and not self.finished:
                self.requests_ready.wait()
            if not self.requests:
                return None
            request = self.requests.pop(0)
            self.running = request.get("id")
            self.stop_running = False
            if self.running in self.cancelled:
                self.cancelled.discard(self.running)
                request = dict(request, cancelled=True)
            return request

    def serve(self):
        """Answer requests until input ends or the client sends ``close``."""
        while True:
            request = self.next_request()
            if request is None:
                break
            answer = self.handle(request)
            try:
                self.send(answer)
            except (OSError, ValueError):
                break  # the client is gone
            if request.get("op") == "close":
                break
        self.shutdown()

    def handle(self, request):
        """Run one request taken by `next_request()`; return its answer.

        Args:
            request: The decoded request.

        Returns:
            The answer message, a success or an error, never an exception:
            an error in a request must not end the session.
        """
        request_id = request.get("id")
        op = request.get("op")
        self.release(request.get("release"))
        handler = getattr(self, "op_" + str(op), None)
        try:
            if request.get("cancelled"):
                raise sqlite3.OperationalError("interrupted")
            self.check_stop()
            if handler is None:
                raise sqlite3.InterfaceError("Unknown operation: {!r}".format(op))
            return {"id": request_id, "ok": True, "result": handler(request)}
        except (sqlite3.Error, sqlite3.Warning) as e:
            # Warning is not an Error: before Python 3.12, sqlite3 raises it
            # for "You can only execute one statement at a time."
            return {
                "id": request_id,
                "ok": False,
                "error": {"type": _error_type(e), "message": str(e)},
            }
        except Exception as e:
            return {
                "id": request_id,
                "ok": False,
                "error": {
                    "type": "AgentError",
                    "message": "{}: {}".format(type(e).__name__, e),
                },
            }

    def release(self, cursor_ids):
        """Close the cursors the client let go of.

        Every request may carry a ``release`` list: the ids of cursors the
        client dropped without reading them to the end. Closing them ends
        their statements, which releases the read lock they hold on the
        database and lets SQLite clear an interrupt flag.
        """
        for cursor_id in cursor_ids or ():
            cursor = self.cursors.pop(cursor_id, None)
            if cursor is not None:
                try:
                    cursor.close()
                except sqlite3.Error:
                    pass

    def interrupt(self, target):
        """Stop request `target`: now if it is running, or before it starts.

        Called by the reader thread with `requests_ready` held. An interrupt
        for a request that already finished does nothing, so that it cannot
        stop the next one.

        Args:
            target: The id of the request to stop.
        """
        if target is None:
            return
        if target == self.running:
            self.stop_running = True
            conn = self.conn
            if conn is not None:
                conn.interrupt()
        elif any(queued.get("id") == target for queued in self.requests):
            self.cancelled.add(target)

    def check_stop(self):
        """Fail with ``interrupted`` if the running request was cancelled.

        Raises:
            sqlite3.OperationalError: ``interrupted``, as SQLite raises it.
        """
        if self.stop_running:
            raise sqlite3.OperationalError("interrupted")

    def progress(self):
        """SQLite progress handler: a non-zero answer aborts the statement."""
        return 1 if self.stop_running else 0

    def shutdown(self):
        """Close every cursor and the connection."""
        for cursor in self.cursors.values():
            try:
                cursor.close()
            except sqlite3.Error:
                pass
        self.cursors.clear()
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None

    def connection(self):
        """Return the open connection.

        Raises:
            sqlite3.ProgrammingError: If no ``open`` request succeeded yet.
        """
        if self.conn is None:
            raise sqlite3.ProgrammingError("No database is open.")
        return self.conn

    # -- operations -------------------------------------------------------

    def op_open(self, request):
        """Open the primary database.

        Request keys: `path`, `mode`, and the `sqlite3.connect()` arguments
        `timeout`, `detect_types`, `isolation_level`, `cached_statements`.
        Returns the URI that was opened and its catalog name.
        """
        if self.conn is not None:
            raise sqlite3.ProgrammingError("A database is already open.")
        uri, name = database_uri(request["path"], request.get("mode"))
        conn = sqlite3.connect(
            uri,
            timeout=float(request.get("timeout", 5.0)),
            detect_types=int(request.get("detect_types", 0)),
            isolation_level=request.get("isolation_level", "DEFERRED"),
            cached_statements=int(request.get("cached_statements", 128)),
            check_same_thread=False,
            uri=True,
        )
        conn.set_progress_handler(self.progress, PROGRESS_STEPS)
        try:
            # SQLite does not complain about a file that is not a database
            # until something reads its header, which `pragma database_list`
            # does not do; `pragma schema_version` does.
            conn.execute("pragma schema_version").fetchall()
        except sqlite3.Error:
            conn.close()
            raise
        self.conn = conn
        return {"uri": uri, "name": name}

    def op_attach(self, request):
        """Attach another database under the name its file stem gives.

        Request keys: `path`, `mode`. Returns the URI and the schema name.
        """
        uri, name = database_uri(request["path"], request.get("mode"))
        self.connection().execute(
            "attach database ? as " + _quote_identifier(name), (uri,)
        )
        return {"uri": uri, "name": name}

    def op_enable_load_extension(self, request):
        """Allow or forbid `load_extension()`. Request key: `enabled`."""
        self.connection().enable_load_extension(bool(request["enabled"]))
        return None

    def op_load_extension(self, request):
        """Load a SQLite extension from a remote path. Request key: `path`."""
        self.connection().load_extension(request["path"])
        return None

    def op_execute(self, request):
        """Run one statement and return its first rows.

        Request keys: `sql`, `params` (list of encoded values), `prefetch`
        (how many rows to return right away).

        Returns:
            A dict with `description` (None for a statement that returns no
            rows), `rowcount`, `lastrowid`, `rows` (up to `prefetch` encoded
            rows), `done` (no rows remain), and `cursor` (the id to fetch the
            rest with, or None when done).
        """
        params = [decode_value(p) for p in request.get("params") or []]
        connection = self.connection()
        self.check_stop()
        cursor = connection.execute(request["sql"], params)
        description = (
            None
            if cursor.description is None
            else [column[0] for column in cursor.description]
        )
        rows, done = self._read(cursor, int(request.get("prefetch", 0)))
        cursor_id = None
        if done:
            cursor.close()
        else:
            cursor_id = self._keep(cursor)
        return {
            "description": description,
            "rowcount": cursor.rowcount,
            "lastrowid": cursor.lastrowid,
            "rows": rows,
            "done": done,
            "cursor": cursor_id,
        }

    def op_fetch(self, request):
        """Return the next rows of an open cursor.

        Request keys: `cursor`, `size` (a positive number of rows).
        Returns `rows` and `done`; a cursor that is done is closed.
        """
        cursor_id = request["cursor"]
        cursor = self.cursors.get(cursor_id)
        if cursor is None:
            raise sqlite3.ProgrammingError("Cannot operate on a closed cursor.")
        self.cursors.move_to_end(cursor_id)
        rows, done = self._read(cursor, int(request["size"]))
        if done:
            del self.cursors[cursor_id]
            cursor.close()
        return {"rows": rows, "done": done}

    def op_close_cursor(self, request):
        """Close a cursor the client no longer needs. Request key: `cursor`."""
        cursor = self.cursors.pop(request["cursor"], None)
        if cursor is not None:
            cursor.close()
        return None

    def op_in_transaction(self, request):
        """Return `Connection.in_transaction`."""
        return self.connection().in_transaction

    def op_get_autocommit(self, request):
        """Return `Connection.autocommit` (Python 3.12 and later)."""
        return _autocommit_to_json(self.connection().autocommit)

    def op_set_autocommit(self, request):
        """Set `Connection.autocommit` (Python 3.12 and later).

        Request key: `value`, true, false, or the string ``legacy`` for
        `sqlite3.LEGACY_TRANSACTION_CONTROL`.
        """
        value = request["value"]
        if value == "legacy":
            # only reached on Python 3.12+, where the constant exists; spelled
            # with getattr so that type checkers set to 3.10 accept it
            value = getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL")  # noqa: B009
        self.connection().autocommit = value
        return None

    def op_commit(self, request):
        """Commit the open transaction, if any."""
        self.connection().commit()
        return None

    def op_rollback(self, request):
        """Roll back the open transaction, if any."""
        self.connection().rollback()
        return None

    def op_ping(self, request):
        """Answer, so that the client can tell the agent is alive."""
        return "pong"

    def op_close(self, request):
        """Close everything; `serve()` stops after answering."""
        self.shutdown()
        return None

    # -- helpers ----------------------------------------------------------

    def _read(self, cursor, size):
        """Read up to `size` rows, and tell whether the cursor is exhausted.

        One row more than `size` is never read: the cursor is known to be
        exhausted only when `fetchmany` returns fewer rows than asked for, or
        when `size` is 0 and the statement returns no rows at all.
        """
        if cursor.description is None:
            return [], True
        if size <= 0:
            return [], False
        rows = cursor.fetchmany(size)
        encoded = [[encode_value(value) for value in row] for row in rows]
        return encoded, len(rows) < size

    def _keep(self, cursor):
        """Store a cursor that still has rows; return its id."""
        cursor_id = self.next_cursor
        self.next_cursor += 1
        self.cursors[cursor_id] = cursor
        while len(self.cursors) > MAX_OPEN_CURSORS:
            _, oldest = self.cursors.popitem(last=False)
            oldest.close()
        return cursor_id


def _autocommit_to_json(value):
    """Return `Connection.autocommit` as JSON: true, false or ``legacy``."""
    if value is True or value is False:
        return value
    return "legacy"


def main():
    """Run the agent on stdin and stdout until the client goes away."""
    agent = Agent(sys.stdin.buffer, sys.stdout.buffer)
    agent.hello()
    reader = threading.Thread(target=agent.read_loop, name="reader")
    reader.daemon = True
    reader.start()
    agent.serve()
    # Exit without interpreter finalization: the reader thread is blocked in a
    # read on stdin and holds its lock, and finalization would wait for it,
    # then abort with "could not acquire lock for <stdin>".
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
