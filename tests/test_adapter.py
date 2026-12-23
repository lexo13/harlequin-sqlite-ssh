"""The adapter as Harlequin uses it, with remote databases served locally.

Every remote test goes through `HarlequinSqliteConnection` and
`HarlequinSqliteCursor`, Harlequin's own classes, with the agent started by
the `loopback` fixture instead of `ssh`.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from harlequin import HarlequinAdapter, HarlequinConnection
from harlequin.catalog import Catalog
from harlequin.exception import (
    HarlequinConfigError,
    HarlequinConnectionError,
    HarlequinQueryError,
)
from harlequin_sqlite.adapter import HarlequinSqliteAdapter, HarlequinSqliteConnection
from harlequin_sqlite.catalog import DatabaseCatalogItem, RelationCatalogItem
from harlequin_sqlite.cli_options import SQLITE_OPTIONS

from harlequin_sqlite_ssh import HarlequinSqliteSshAdapter
from harlequin_sqlite_ssh.cli_options import REMOTE_OPTIONS
from harlequin_sqlite_ssh.remote import RemoteConnection, RemoteCursor
from tests.test_remote import ENDLESS, LONG_QUERY


def remote_adapter(*paths: Path | str, **options: Any) -> HarlequinSqliteSshAdapter:
    """An adapter for `paths` on a remote host (served by the loopback)."""
    return HarlequinSqliteSshAdapter(
        conn_str=tuple(f"testhost:{path}" for path in paths), no_init=True, **options
    )


@pytest.fixture
def connection(loopback: None, db_path: Path) -> Iterator[HarlequinSqliteConnection]:
    conn = remote_adapter(db_path).connect()
    yield conn
    conn.close()


def test_plugin_discovery() -> None:
    eps = entry_points(group="harlequin.adapter")
    adapter_cls = eps["sqlite-ssh"].load()
    assert issubclass(adapter_cls, HarlequinAdapter)
    assert adapter_cls is HarlequinSqliteSshAdapter


def test_options_are_sqlite_ones_plus_remote_ones() -> None:
    options = HarlequinSqliteSshAdapter.ADAPTER_OPTIONS
    assert options is not None
    names = [option.name for option in options]
    assert names == [o.name for o in SQLITE_OPTIONS] + [o.name for o in REMOTE_OPTIONS]
    # Harlequin removes ssh_* keys from a profile before the adapter sees it
    assert not any(name.startswith("ssh") for name in names)


def test_capabilities() -> None:
    assert HarlequinSqliteSshAdapter.IMPLEMENTS_CANCEL
    assert HarlequinSqliteSshAdapter.IMPLEMENTS_CATALOG_SEARCH
    assert HarlequinSqliteSshAdapter.IMPLEMENTS_READ_ONLY


# -- local databases behave exactly as with the sqlite adapter ---------------


def test_local_connect(db_path: Path) -> None:
    conn = HarlequinSqliteSshAdapter(conn_str=(str(db_path),), no_init=True).connect()
    assert isinstance(conn, HarlequinSqliteConnection)
    assert isinstance(conn.conn, sqlite3.Connection)
    cursor = conn.execute("select name from customers order by id")
    assert cursor is not None
    assert cursor.fetchall() == [("Ada",), ("Grace",)]
    conn.close()


def test_local_in_memory_by_default() -> None:
    adapter = HarlequinSqliteSshAdapter(conn_str=(), no_init=True)
    assert adapter.connection_id == ""
    conn = adapter.connect()
    assert isinstance(conn.conn, sqlite3.Connection)
    conn.close()


def test_local_connection_id_matches_sqlite_adapter(db_path: Path) -> None:
    ours = HarlequinSqliteSshAdapter(conn_str=(str(db_path),))
    theirs = HarlequinSqliteAdapter(conn_str=(str(db_path),))
    assert ours.connection_id == theirs.connection_id


def test_extra_options_are_ignored(db_path: Path) -> None:
    conn = HarlequinSqliteSshAdapter(
        conn_str=(str(db_path),), no_init=True, foo=1, bar="baz"
    ).connect()
    conn.close()


# -- configuration ------------------------------------------------------------


def test_mixed_local_and_remote_is_refused(db_path: Path) -> None:
    with pytest.raises(HarlequinConfigError, match="local and remote"):
        HarlequinSqliteSshAdapter(conn_str=(str(db_path), "host:/srv/app.db"))


@pytest.mark.parametrize(
    "options",
    [
        {"remote_ssh_option": ["ProxyCommand=nc %h %p"]},
        {"remote_ssh_option": "LocalCommand=id"},
        {"remote_ssh_option": ["StrictHostKeyChecking=no"]},
        {"remote_ssh_option": ["UserKnownHostsFile=/dev/null"]},
        {"remote_python": "python3; id"},
        {"remote_timeout": "soon"},
        {"remote_timeout": "0"},
        {"remote_timeout": "inf"},
        {"remote_timeout": "1e12"},
        {"remote_timeout": "nan"},
        {"remote_timeout": "-5"},
        {"lock_timeout": "never"},
    ],
)
def test_bad_options(options: dict[str, Any]) -> None:
    with pytest.raises(HarlequinConfigError):
        HarlequinSqliteSshAdapter(conn_str=("host:/srv/app.db",), **options)


def test_remote_options_from_cli_and_toml() -> None:
    from_cli = HarlequinSqliteSshAdapter(
        conn_str=("host:/srv/app.db",),
        remote_ssh_option=("IdentityFile=~/.ssh/k", "Port 2200"),
        remote_timeout="12.5",
        remote_python="/usr/bin/python3.11",
    )
    assert from_cli.remote_ssh_options == ["IdentityFile=~/.ssh/k", "Port=2200"]
    assert from_cli.remote_timeout == 12.5
    assert from_cli.remote_python == "/usr/bin/python3.11"
    from_toml = HarlequinSqliteSshAdapter(
        conn_str=("host:/srv/app.db",), remote_ssh_option=["ProxyJump=bastion"]
    )
    assert from_toml.remote_ssh_options == ["ProxyJump=bastion"]
    assert from_toml.remote_python == "python3"
    assert from_toml.remote_timeout == 60


def test_remote_connection_id() -> None:
    adapter = HarlequinSqliteSshAdapter(
        conn_str=("ssh://u@db:2222/srv/b.db", "ssh://u@db:2222/srv/a.db")
    )
    assert adapter.connection_id == (
        'sqlite-ssh:{"destination":"u@db","port":2222,"ssh_options":[],'
        '"paths":["/srv/b.db","/srv/a.db"]}'
    )


def test_remote_connection_id_tells_ipv6_hosts_and_ports_apart() -> None:
    with_port = HarlequinSqliteSshAdapter(conn_str=("ssh://[::1]:2222/x.db",))
    other_host = HarlequinSqliteSshAdapter(conn_str=("ssh://[::1:2222]/x.db",))
    assert with_port.connection_id != other_host.connection_id


@pytest.mark.parametrize(
    ("first", "second"),
    [(["Port=22"], ["Port=2222"]), ([], ["HostName=10.0.0.2"])],
)
def test_remote_connection_id_includes_ssh_options(
    first: list[str], second: list[str]
) -> None:
    one = HarlequinSqliteSshAdapter(conn_str=("db:/x.db",), remote_ssh_option=first)
    two = HarlequinSqliteSshAdapter(conn_str=("db:/x.db",), remote_ssh_option=second)
    assert one.connection_id != two.connection_id


def test_remote_connection_id_keeps_the_main_database_apart() -> None:
    # the first database is main: the same files in another order are another
    # catalog, and must not share Harlequin's cache
    one = HarlequinSqliteSshAdapter(conn_str=("dbhost:/srv/a.db", "dbhost:/srv/b.db"))
    two = HarlequinSqliteSshAdapter(conn_str=("dbhost:/srv/b.db", "dbhost:/srv/a.db"))
    assert one.connection_id != two.connection_id


def test_remote_connection_id_is_unambiguous() -> None:
    one = HarlequinSqliteSshAdapter(conn_str=("dbhost:/srv/a,b.db",))
    two = HarlequinSqliteSshAdapter(conn_str=("dbhost:/srv/a", "dbhost:b.db"))
    assert one.connection_id != two.connection_id


def test_read_only_and_mode_conflict(loopback: None, db_path: Path) -> None:
    with pytest.raises(HarlequinConnectionError, match="readonly flag"):
        remote_adapter(db_path, read_only=True, mode="rw").connect()


# -- remote databases through Harlequin's own connection class ---------------


def test_remote_connect(connection: HarlequinSqliteConnection) -> None:
    assert isinstance(connection, HarlequinConnection)
    assert isinstance(connection.conn, RemoteConnection)


def test_remote_query(connection: HarlequinSqliteConnection) -> None:
    cursor = connection.execute("select id, name, balance, avatar from customers")
    assert cursor is not None
    assert cursor.columns() == [
        ("id", "##"),
        ("name", "s"),
        ("balance", "#.#"),
        ("avatar", "?"),
    ]
    assert cursor.fetchall() == [
        (1, "Ada", 10.5, b"\x00\xff"),
        (2, "Grace", None, None),
    ]


def test_remote_limit(connection: HarlequinSqliteConnection) -> None:
    cursor = connection.execute(ENDLESS)
    assert cursor is not None
    rows = cursor.set_limit(5000).fetchall()
    assert rows is not None
    assert list(rows) == [(i,) for i in range(1, 5001)]


def test_remote_empty_result_keeps_header(
    connection: HarlequinSqliteConnection,
) -> None:
    cursor = connection.execute("select id, name from customers where 0")
    assert cursor is not None
    table = cursor.fetchall()
    assert table is not None
    assert table.column_names == ["id", "name"]


def test_remote_ddl_returns_no_cursor(connection: HarlequinSqliteConnection) -> None:
    assert connection.execute("create table t (a)") is None


def test_remote_query_error(connection: HarlequinSqliteConnection) -> None:
    with pytest.raises(HarlequinQueryError, match="no such table"):
        connection.execute("select * from nowhere")


def test_remote_catalog(connection: HarlequinSqliteConnection) -> None:
    catalog = connection.get_catalog()
    assert isinstance(catalog, Catalog)
    [database] = catalog.items
    assert isinstance(database, DatabaseCatalogItem)
    assert database.label == "main"
    relations = {
        item.label: item
        for item in database.fetch_children()
        if isinstance(item, RelationCatalogItem)
    }
    assert set(relations) == {"customers", "rich"}
    columns = [
        (column.label, column.type_label)
        for column in relations["customers"].fetch_children()
    ]
    assert columns == [("id", "##"), ("name", "s"), ("balance", "#.#"), ("avatar", "b")]


def test_remote_catalog_search(connection: HarlequinSqliteConnection) -> None:
    results = connection.search_catalog("bal")
    found = [(result.parents, result.item.label) for result in results]
    assert found == [(("main", "customers"), "balance"), (("main", "rich"), "balance")]


def test_remote_completions(connection: HarlequinSqliteConnection) -> None:
    labels = {completion.label for completion in connection.get_completions()}
    assert "json_extract" in labels


def test_remote_cancel(connection: HarlequinSqliteConnection) -> None:
    timer = threading.Timer(0.5, connection.cancel)
    timer.start()
    with pytest.raises(HarlequinQueryError, match="interrupted"):
        connection.execute(LONG_QUERY)
    cursor = connection.execute("select 1")
    assert cursor is not None and cursor.fetchall() == [(1,)]


def test_remote_writes_are_kept(loopback: None, db_path: Path) -> None:
    conn = remote_adapter(db_path).connect()
    conn.execute("insert into customers (name) values ('Persisted')")
    conn.close()
    check = sqlite3.connect(db_path)
    try:
        assert check.execute(
            "select count(*) from customers where name = 'Persisted'"
        ).fetchone() == (1,)
    finally:
        check.close()


def test_remote_read_only(loopback: None, db_path: Path) -> None:
    conn = remote_adapter(db_path, read_only=True).connect()
    try:
        with pytest.raises(HarlequinQueryError, match="readonly"):
            conn.execute("delete from customers")
    finally:
        conn.close()


@pytest.mark.parametrize("uri_prefix", ["", "file:"])
def test_remote_mode_rw_does_not_create(
    loopback: None, tmp_path: Path, uri_prefix: str
) -> None:
    missing = tmp_path / "missing.db"
    with pytest.raises(HarlequinConnectionError, match="unable to open"):
        remote_adapter(f"{uri_prefix}{missing}", mode="rw").connect().close()
    assert not missing.exists()


def test_remote_mode_rw_refuses_conflicting_uri_on_attachment(
    loopback: None, db_path: Path, tmp_path: Path
) -> None:
    missing = tmp_path / "missing.db"
    with pytest.raises(HarlequinConnectionError, match="mode=rw"):
        remote_adapter(db_path, f"file:{missing}?mode=rwc", mode="rw").connect().close()
    assert not missing.exists()


def test_remote_mode_rwc_creates(loopback: None, tmp_path: Path) -> None:
    conn = remote_adapter(tmp_path / "new.db").connect()
    conn.close()
    assert (tmp_path / "new.db").exists()


def test_remote_attach(loopback: None, db_path: Path, tmp_path: Path) -> None:
    other = tmp_path / "archive.db"
    setup = sqlite3.connect(other)
    setup.execute("create table orders (id)")
    setup.close()
    conn = remote_adapter(db_path, other).connect()
    try:
        databases = [item.label for item in conn.get_catalog().items]
        assert databases == ["main", "archive"]
        cursor = conn.execute("select count(*) from archive.orders")
        assert cursor is not None and cursor.fetchall() == [(0,)]
    finally:
        conn.close()


def test_remote_init_script(loopback: None, db_path: Path, tmp_path: Path) -> None:
    script = tmp_path / "init.sql"
    script.write_text(
        ".headers on\ncreate temp table seen (a);\ninsert into seen values (1);\n"
    )
    conn = HarlequinSqliteSshAdapter(
        conn_str=(f"testhost:{db_path}",), init_path=script
    ).connect()
    try:
        assert conn.init_message.startswith("Executed 2 commands from")
        cursor = conn.execute("select a from seen")
        assert cursor is not None and cursor.fetchall() == [(1,)]
    finally:
        conn.close()


def test_remote_init_script_respects_sqlite_statement_boundaries(
    loopback: None, db_path: Path, tmp_path: Path
) -> None:
    script = tmp_path / "init.sql"
    script.write_text(
        "    .headers on\n"
        "/* ;\n.load ignored\n*/\n"
        "create temp table seen ([a;b]);\n"
        "create temp table audit (content);\n"
        "create temp trigger log_insert after insert on seen begin\n"
        "    insert into audit values (new.[a;b]);\n"
        "    insert into audit values ('end');\n"
        "end;\n"
        "insert into seen values ('naïve;\n.load preserved');\n"
        "insert into seen values ('no terminator')\n",
        encoding="utf-8",
    )
    conn = HarlequinSqliteSshAdapter(
        conn_str=(f"testhost:{db_path}",), init_path=script
    ).connect()
    try:
        assert conn.init_message.startswith("Executed 5 commands from")
        cursor = conn.execute("select content from audit order by rowid")
        assert cursor is not None
        assert cursor.fetchall() == [
            ("naïve;\n.load preserved",),
            ("end",),
            ("no terminator",),
            ("end",),
        ]
    finally:
        conn.close()


@pytest.mark.parametrize("entry_point", [(), ("sqlite3_extension_init",)])
def test_remote_init_load_binds_path_with_apostrophe(
    loopback: None,
    db_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_point: tuple[str, ...],
) -> None:
    script = tmp_path / "init.sql"
    path = "/extensions/author's;test"
    script.write_text(f".load {' '.join((path, *entry_point))}\n", encoding="utf-8")
    calls: list[tuple[str, tuple[Any, ...]]] = []
    execute = RemoteConnection.execute

    def record(
        conn: RemoteConnection, sql: str, parameters: Sequence[Any] = ()
    ) -> RemoteCursor:
        calls.append((sql, tuple(parameters)))
        return execute(conn, "select 1")

    monkeypatch.setattr(RemoteConnection, "execute", record)
    conn = HarlequinSqliteSshAdapter(
        conn_str=(f"testhost:{db_path}",), init_path=script
    ).connect()
    conn.close()
    placeholders = "?, ?" if entry_point else "?"
    assert calls == [(f"select load_extension({placeholders})", (path, *entry_point))]


@pytest.mark.parametrize(
    ("contents", "message"),
    [("select * from nowhere;\n", "no such table"), ("select 1\0;", "null character")],
)
def test_remote_init_script_error(
    loopback: None, db_path: Path, tmp_path: Path, contents: str, message: str
) -> None:
    script = tmp_path / "init.sql"
    script.write_text(contents)
    with pytest.raises(HarlequinConnectionError, match=message) as excinfo:
        HarlequinSqliteSshAdapter(
            conn_str=(f"testhost:{db_path}",), init_path=script
        ).connect()
    assert excinfo.value.title == "SQLite could not execute your initialization script."


def test_remote_transaction_modes(connection: HarlequinSqliteConnection) -> None:
    remote = connection.conn
    assert isinstance(remote, RemoteConnection)
    if not remote.hello.autocommit:
        assert connection.transaction_mode is None
        return
    assert connection.transaction_mode is not None
    assert connection.transaction_mode.label == "Auto"
    manual = connection.toggle_transaction_mode()
    assert manual is not None and manual.label == "Manual"
    connection.execute("insert into customers (name) values ('Pending')")
    assert remote.in_transaction
    assert manual.rollback is not None
    manual.rollback()
    cursor = connection.execute("select count(*) from customers where name = 'Pending'")
    assert cursor is not None and cursor.fetchall() == [(0,)]


def test_driver_details(loopback: None, db_path: Path) -> None:
    adapter = remote_adapter(db_path)
    conn = adapter.connect()
    conn.close()
    assert adapter.ADAPTER_DRIVER_DETAILS is not None
    assert "testhost" in adapter.ADAPTER_DRIVER_DETAILS
