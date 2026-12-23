"""The Harlequin adapter: SQLite on this machine, or on a remote host over SSH.

`HarlequinSqliteSshAdapter` is Harlequin's own SQLite adapter
(`harlequin_sqlite.HarlequinSqliteAdapter`) with one addition: when the
connection strings name a remote host (see `locations`), the database is
opened there, by an agent started over SSH (see `transport`), and the
connection Harlequin works with forwards every call to it (see `remote`).

For local databases nothing changes: `connect()` is the parent's, line for
line. For remote ones, `connect()` follows the same steps in the same order
(open, attach, extensions, init script), with the same options and error
messages, so that the two behave alike. The connection object Harlequin
receives is the parent's `HarlequinSqliteConnection` in both cases, so the
catalog, catalog search, completions, transactions and cancellation are
Harlequin's own code.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from harlequin.exception import HarlequinConfigError, HarlequinConnectionError
from harlequin.options import HarlequinAdapterOption
from harlequin_sqlite.adapter import (
    IN_MEMORY_CONN_STR,
    HarlequinSqliteAdapter,
    HarlequinSqliteConnection,
)

from harlequin_sqlite_ssh import transport
from harlequin_sqlite_ssh.cli_options import SQLITE_SSH_OPTIONS
from harlequin_sqlite_ssh.errors import AgentStartError
from harlequin_sqlite_ssh.locations import CONFIG_ERROR_TITLE, split_conn_str
from harlequin_sqlite_ssh.remote import RemoteConnection, connection_for

CONNECT_ERROR_TITLE = "SQLite couldn't connect to your database."
"""The title Harlequin's SQLite adapter uses; kept for remote databases."""

START_ERROR_TITLE = "Harlequin could not start SQLite on the remote host."
INIT_ERROR_TITLE = "SQLite could not execute your initialization script."


class HarlequinSqliteSshAdapter(HarlequinSqliteAdapter):
    """Harlequin's SQLite adapter, for local files and files on SSH hosts.

    Select it with ``harlequin -a sqlite-ssh`` or ``adapter = "sqlite-ssh"`` in
    a `harlequin.toml` profile.
    """

    ADAPTER_OPTIONS: list[HarlequinAdapterOption] | None = SQLITE_SSH_OPTIONS
    IMPLEMENTS_CANCEL = True
    IMPLEMENTS_CATALOG_SEARCH = True
    IMPLEMENTS_READ_ONLY = True
    ADAPTER_DETAILS = (
        "The SQLite adapter of Harlequin core, extended by harlequin-sqlite-ssh "
        "to open databases on remote hosts over SSH "
        "(ssh://[user@]host[:port]/path or [user@]host:path)."
    )

    def __init__(
        self,
        conn_str: Sequence[str],
        init_path: Path | str | None = None,
        no_init: bool | str = False,
        read_only: bool = False,
        mode: Literal["ro", "rw", "rwc", "memory"] | None = None,
        lock_timeout: str | float = 5.0,
        detect_types: str | int = 0,
        isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = None,
        cached_statements: str | int = 128,
        extension: list[str] | None = None,
        remote_python: str | None = None,
        remote_ssh_option: Sequence[str] | str | None = None,
        remote_timeout: str | float | None = None,
        **options: Any,
    ) -> None:
        """Read the options; nothing is opened until `connect()`.

        Args:
            conn_str: Connection strings: all local, or all on one remote
                host (see `locations`).
            init_path: A SQLite init script, ``~/.sqliterc`` by default. For
                a remote database it is read here and run there, so paths in
                its ``.open`` and ``.load`` commands are remote paths.
            no_init: Skip the init script.
            read_only: Open every database with ``mode=ro``.
            mode: ``ro``, ``rw``, ``rwc`` or ``memory``, as for Harlequin's
                SQLite adapter.
            lock_timeout: Seconds to wait for a locked database.
            detect_types: `sqlite3.connect()`'s `detect_types`, applied by
                the Python that opens the database.
            isolation_level: `sqlite3.connect()`'s legacy
                `isolation_level`. Left unset for a remote Python older than
                3.12, the remote connection runs in autocommit mode (see
                `_prepare_remote`).
            cached_statements: `sqlite3.connect()`'s `cached_statements`.
            extension: Extensions to load; remote paths for a remote
                database.
            remote_python: The remote interpreter (default ``python3``).
            remote_ssh_option: ``Keyword=value`` options for `ssh`, from the
                allow-list in `transport.ALLOWED_SSH_OPTIONS`.
            remote_timeout: Seconds to wait for the agent to start
                (default 60).
            **options: Options of other adapters, ignored, as Harlequin
                requires.

        Raises:
            HarlequinConfigError: If an option has a bad value, or the
                connection strings mix local and remote databases or name
                several hosts.
        """
        self.target, paths = split_conn_str(conn_str)
        self.isolation_level_given = isolation_level
        super().__init__(
            # a tuple, as Harlequin passes it: the parent compares it to tuples
            conn_str=tuple(paths),
            init_path=init_path,
            no_init=no_init,
            read_only=read_only,
            mode=mode,
            lock_timeout=lock_timeout,
            detect_types=detect_types,
            isolation_level=isolation_level or "DEFERRED",
            cached_statements=cached_statements,
            # remote extensions are checked against the remote Python, later
            extension=extension if self.target is None else None,
            **options,
        )
        if self.target is None:
            return
        self.extensions = list(extension or [])
        try:
            self.remote_python = transport.validate_python(
                transport.DEFAULT_PYTHON
                if remote_python is None
                else str(remote_python)
            )
            self.remote_ssh_options = [
                transport.validate_ssh_option(str(option))
                for option in _as_list(remote_ssh_option)
            ]
            self.remote_timeout = transport.validate_timeout(
                transport.DEFAULT_TIMEOUT if remote_timeout is None else remote_timeout
            )
        except (TypeError, ValueError) as e:
            raise HarlequinConfigError(msg=str(e), title=CONFIG_ERROR_TITLE) from e

    @property
    def connection_id(self) -> str | None:
        """A stable id for Harlequin's catalog and history cache.

        Local databases get the parent's id. Remote ones are identified by
        host and paths as given, since they cannot be resolved before
        connecting; an in-memory database gets none, as locally.

        Everything that decides which files are opened is in it, each in a
        field of its own: the destination, the port, the `ssh` options (a
        `Port` or `HostName` option changes the server) and the paths, which
        keep their order, because the first one is ``main``. Serialized as
        JSON, so that no value can be mistaken for two. Settings in
        `~/.ssh/config` are not known here, and are not part of it.
        """
        if self.target is None:
            return super().connection_id
        if self.conn_str == IN_MEMORY_CONN_STR:
            return ""
        return "sqlite-ssh:" + json.dumps(
            {
                "destination": self.target.destination,
                "port": self.target.port,
                "ssh_options": list(self.remote_ssh_options),
                "paths": list(self.conn_str),
            },
            separators=(",", ":"),
        )

    def connect(self) -> HarlequinSqliteConnection:
        """Open the databases and return Harlequin's SQLite connection.

        Raises:
            HarlequinConnectionError: If SSH, the remote agent, SQLite, an
                extension or the init script fails.
        """
        if self.target is None:
            return super().connect()
        return self._connect_remote()

    # -- remote ---------------------------------------------------------------

    def _connect_remote(self) -> HarlequinSqliteConnection:
        """`connect()` for a remote host: the parent's steps, over SSH."""
        assert self.target is not None
        if self.read_only and self.mode is not None and self.mode != "ro":
            raise HarlequinConnectionError(
                "Cannot specify readonly flag and a connection mode."
            )
        mode = "ro" if self.read_only else self.mode
        if mode == "memory":
            mode = None

        conn = self._start_agent()
        try:
            init_message = self._prepare_remote(conn, mode)
        except BaseException:
            conn.close()
            raise
        hello = conn.hello
        if hello.noise:
            init_message = "\n".join(
                filter(
                    None,
                    [
                        init_message,
                        f"Ignored {len(hello.noise)} line(s) your remote shell "
                        "printed on startup.",
                    ],
                )
            )
        self.ADAPTER_DRIVER_DETAILS = (
            f"Connected to `{self.target.label}` over SSH: remote Python "
            f"{hello.python}, SQLite {hello.sqlite}.\n\n"
            f"Databases: {', '.join(f'`{path}`' for path in self.conn_str)}"
        )
        return HarlequinSqliteConnection(
            # a duck-typed stand-in: see harlequin_sqlite_ssh.remote
            conn=cast(sqlite3.Connection, conn),
            init_message=init_message,
        )

    def _start_agent(self) -> RemoteConnection:
        """Run `ssh`, start the agent, and return its connection."""
        assert self.target is not None
        keepalive = transport.needs_keepalive(self.target, self.remote_ssh_options)
        argv = transport.session_argv(
            self.target, self.remote_python, self.remote_ssh_options, keepalive
        )
        try:
            process = transport.AgentProcess(argv, self.target.label)
            hello = process.handshake(transport.agent_payload(), self.remote_timeout)
        except AgentStartError as e:
            raise HarlequinConnectionError(msg=str(e), title=START_ERROR_TITLE) from e
        return connection_for(process, hello)

    def _prepare_remote(self, conn: RemoteConnection, mode: str | None) -> str:
        """Open, attach, load extensions and run the init script, remotely.

        Returns:
            The message Harlequin shows once connected (init script count).
        """
        primary, *others = self.conn_str
        isolation_level: str | None = self.isolation_level
        if not conn.hello.autocommit and self.isolation_level_given is None:
            # Before Python 3.12, Harlequin offers no Auto/Manual modes and
            # nothing ever commits: with sqlite3's default implicit
            # transactions, a write would be rolled back when the session
            # ends. Autocommit is what the Auto mode means on 3.12+.
            isolation_level = None
        try:
            conn.open(
                primary,
                mode,
                timeout=self.lock_timeout,
                detect_types=self.detect_types,
                isolation_level=isolation_level,
                cached_statements=self.cached_statements,
            )
        except sqlite3.Error as e:
            raise HarlequinConnectionError(
                msg=f"{e} ({primary} on {conn.process.description})",
                title=CONNECT_ERROR_TITLE,
            ) from e

        # Python 3.12 added an autocommit attribute, which should be turned on
        # by default (as the parent does)
        if conn.hello.autocommit:
            conn.autocommit = True  # type: ignore[attr-defined]

        for path in others:
            try:
                conn.attach(path, mode)
            except sqlite3.Error as e:
                raise HarlequinConnectionError(
                    msg=f"{e} ({path} on {conn.process.description})",
                    title=CONNECT_ERROR_TITLE,
                ) from e

        self._load_remote_extensions(conn)
        return self._run_remote_init_script(conn)

    def _load_remote_extensions(self, conn: RemoteConnection) -> None:
        """Enable extension loading where possible, and load the requested ones."""
        if self.extensions and not conn.hello.load_extension:
            raise HarlequinConnectionError(
                title="SQLite couldn't load your extension.",
                msg=(
                    "The adapter received --extension, but the Python on "
                    f"{conn.process.description} cannot load SQLite extensions. "
                    "See https://harlequin.sh/docs/sqlite/extensions"
                ),
            )
        try:
            if conn.hello.load_extension:
                conn.enable_load_extension(True)
            for extension in self.extensions:
                conn.load_extension(extension)
        except sqlite3.Error as e:
            raise HarlequinConnectionError(
                str(e), title="SQLite couldn't load your extension."
            ) from e

    def _run_remote_init_script(self, conn: RemoteConnection) -> str:
        """Lit le script d’initialisation local et l’exécute sur la base distante.

        Les chemins de ``.open`` et ``.load`` sont interprétés sur l’hôte SSH.

        Args:
            conn: La connexion à la base distante.

        Returns:
            Le bilan des commandes exécutées, ou une chaîne vide.

        Raises:
            HarlequinConnectionError: Si SQLite refuse une commande du script.
        """
        if self.init_path is None or self.no_init:
            return ""
        init_script = self._read_init_script(self.init_path)
        if "\0" in init_script:
            raise HarlequinConnectionError(
                f"The script at {self.init_path} contains a null character.",
                title=INIT_ERROR_TITLE,
            )
        count = 0
        for command in _remote_init_commands(init_script):
            statement = command
            parameters: list[str] = []
            try:
                if command.startswith(".load"):
                    parameters = command.split()[1:]
                    if len(parameters) not in (1, 2):
                        raise sqlite3.ProgrammingError(
                            ".load expects a path and an optional entry point."
                        )
                    placeholders = ", ".join("?" for _ in parameters)
                    statement = f"select load_extension({placeholders})"
                else:
                    statement = self._rewrite_init_command(command)
                    if not statement:
                        continue
                conn.execute(statement, parameters)
            except sqlite3.Error as e:
                raise HarlequinConnectionError(
                    f"Attempted to execute script at {self.init_path}. "
                    f"Contents:\n{command}\nCurrently executing:\n"
                    f"{statement}\nError:\n{e}",
                    title=INIT_ERROR_TITLE,
                ) from e
            count += 1
        if count == 0:
            return ""
        return (
            f"Executed {count} {'command' if count == 1 else 'commands'} "
            f"from {self.init_path} on {conn.process.description}"
        )


def _remote_init_commands(script: str) -> Iterator[str]:
    """Découpe le script distant aux limites reconnues par SQLite.

    Args:
        script: Le texte du script, composé de SQL et de commandes point.

    Yields:
        Les instructions SQL et commandes point, dans leur ordre d’apparition.
        Les séparateurs `/` et `go` seuls sur une ligne terminent le SQL en cours.
    """
    start = 0
    line_start = 0
    for line in script.splitlines(keepends=True):
        marker = line.strip()
        line_end = line_start + len(line)
        if (marker.startswith(".") or marker in ("/", "go")) and (
            sqlite3.complete_statement(script[start:line_start] + "\n;")
        ):
            # Le point-virgule ajouté reste dans une chaîne, un commentaire
            # ouvert ou un trigger incomplet si la ligne fait encore partie du SQL.
            pending = script[start:line_start].strip()
            if pending:
                yield pending
            if marker.startswith("."):
                yield marker
            start = line_end
        else:
            for delimiter in re.finditer(";", line):
                end = line_start + delimiter.end()
                statement = script[start:end].strip()
                if sqlite3.complete_statement(statement):
                    if statement != ";":
                        yield statement
                    start = end
        line_start = line_end

    pending = script[start:].strip()
    if pending:
        yield pending


def _as_list(value: Sequence[str] | str | None) -> list[str]:
    """A list option's value, whether it came from the CLI, TOML or code.

    The CLI gives a tuple, a TOML profile a list, and a single string is
    accepted as a one-item list.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)
