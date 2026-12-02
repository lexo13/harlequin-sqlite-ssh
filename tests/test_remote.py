"""The sqlite3 stand-ins, against a real agent started locally."""

from __future__ import annotations

import gc
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from harlequin_sqlite_ssh import _agent, remote, transport
from harlequin_sqlite_ssh.errors import ConnectionLostError
from harlequin_sqlite_ssh.remote import RemoteConnection
from tests.conftest import start_agent

LONG_QUERY = """
with recursive n(i) as (select 1 union all select i + 1 from n)
select count(*) from n
"""
"""A query that never ends on its own."""

ENDLESS = (
    "with recursive n(i) as (select 1 union all select i + 1 from n) select i from n"
)
"""Rows without end, read only as far as asked."""

UP_TO_3000 = (
    "with recursive n(i) as (select 1 union all select i + 1 from n where i < 3000) "
    "select i from n"
)


def test_values_keep_their_types(remote: RemoteConnection) -> None:
    row = remote.execute(
        "select 1, -9223372036854775808, 2.5, 'é ☃ \n', x'00ff10', null, 9e999, ?, ?",
        [b"\x00bytes", "param"],
    ).fetchone()
    assert row == (
        1,
        -9223372036854775808,
        2.5,
        "é ☃ \n",
        b"\x00\xff\x10",
        None,
        float("inf"),
        b"\x00bytes",
        "param",
    )
    assert [type(value) for value in row] == [
        int,
        int,
        float,
        str,
        bytes,
        type(None),
        float,
        bytes,
        str,
    ]


def test_description(remote: RemoteConnection) -> None:
    cursor = remote.execute("select 1 as a, 2 as a, name from customers")
    assert cursor.description is not None
    assert [column[0] for column in cursor.description] == ["a", "a", "name"]
    assert all(len(column) == 7 for column in cursor.description)


def test_statement_without_rows(remote: RemoteConnection) -> None:
    cursor = remote.execute("create table t (a)")
    assert cursor.description is None
    assert cursor.fetchall() == []
    assert cursor.fetchone() is None


def test_rowcount_and_lastrowid(remote: RemoteConnection) -> None:
    cursor = remote.execute("insert into customers (name) values ('Linus')")
    assert cursor.rowcount == 1
    assert cursor.lastrowid == 3


def test_empty_result_keeps_its_columns(remote: RemoteConnection) -> None:
    cursor = remote.execute("select id, name from customers where 0")
    assert cursor.description is not None
    assert len(cursor.description) == 2
    assert cursor.fetchone() is None


@pytest.mark.parametrize("count", [0, 1, 255, 256, 257, 4000, 4001])
def test_fetchall_across_batches(remote: RemoteConnection, count: int) -> None:
    cursor = remote.execute(
        "with recursive n(i) as (select 1 union all select i + 1 from n where i < ?) "
        "select i from n where i <= ?",
        [max(count, 1), count],
    )
    assert cursor.fetchall() == [(i,) for i in range(1, count + 1)]


def test_fetchone_then_fetchmany(remote: RemoteConnection) -> None:
    cursor = remote.execute(UP_TO_3000)
    assert cursor.fetchone() == (1,)
    assert cursor.fetchmany(2500) == [(i,) for i in range(2, 2502)]
    assert cursor.fetchmany() == [(2502,)]
    assert len(cursor.fetchmany(0)) == 498
    assert cursor.fetchmany(10) == []


def test_iteration(remote: RemoteConnection) -> None:
    assert [row for row in remote.execute("select id from customers order by id")] == [
        (1,),
        (2,),
    ]


def test_closed_cursor(remote: RemoteConnection) -> None:
    cursor = remote.execute(ENDLESS)
    cursor.close()
    with pytest.raises(sqlite3.ProgrammingError, match="closed cursor"):
        cursor.fetchone()
    # the remote cursor was released too
    assert remote.execute("select 1").fetchone() == (1,)


def test_oldest_cursors_are_evicted(remote: RemoteConnection) -> None:
    endless = ENDLESS
    cursors = [remote.execute(endless) for _ in range(_agent.MAX_OPEN_CURSORS + 1)]
    for cursor in cursors:
        cursor._buffer.clear()  # force the next read to go to the agent
    with pytest.raises(sqlite3.ProgrammingError, match="closed cursor"):
        cursors[0].fetchone()
    assert cursors[-1].fetchone() == (remote_prefetch_next(),)


def remote_prefetch_next() -> int:
    """The first row an evicted-buffer cursor fetches from the agent."""
    return remote.PREFETCH_ROWS + 1


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("select * from nowhere", sqlite3.OperationalError),
        ("insert into customers (id) values (1)", sqlite3.IntegrityError),
        ("select 1; select 2", sqlite3.ProgrammingError),
        ("selec 1", sqlite3.OperationalError),
    ],
)
def test_errors_keep_their_class(
    remote: RemoteConnection, sql: str, error: type[sqlite3.Error]
) -> None:
    with pytest.raises(error):
        remote.execute(sql)
    # and the session is still usable
    assert remote.execute("select 1").fetchone() == (1,)


def test_interrupt_stops_a_running_query(remote: RemoteConnection) -> None:
    timer = threading.Timer(0.5, remote.interrupt)
    timer.start()
    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        remote.execute(LONG_QUERY)
    assert time.monotonic() - started < 10
    assert remote.execute("select 1").fetchone() == (1,)


def test_interrupt_when_idle_does_not_stop_the_next_query(
    remote: RemoteConnection,
) -> None:
    remote.interrupt()
    assert remote.execute("select 42").fetchone() == (42,)


def test_transactions(remote: RemoteConnection, db_path: Path) -> None:
    assert remote.in_transaction is False
    remote.execute("begin")
    remote.execute("insert into customers (name) values ('Tx')")
    assert remote.in_transaction is True
    remote.rollback()
    assert remote.in_transaction is False
    remote.execute("begin")
    remote.execute("insert into customers (name) values ('Kept')")
    remote.commit()
    check = sqlite3.connect(db_path)
    try:
        names = [name for (name,) in check.execute("select name from customers")]
    finally:
        check.close()
    assert "Kept" in names and "Tx" not in names


def test_attach(remote: RemoteConnection, tmp_path: Path) -> None:
    other = tmp_path / "other base.db"
    sqlite3.connect(other).close()
    uri = remote.attach(str(other), "rwc")
    assert uri.endswith("other%20base.db?mode=rwc")
    names = [row[1] for row in remote.execute("pragma database_list").fetchall()]
    assert names == ["main", "other base"]


def test_open_read_only(db_path: Path) -> None:
    conn = start_agent()
    try:
        conn.open(str(db_path), "ro")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("delete from customers")
    finally:
        conn.close()


def test_open_read_only_uri_gets_mode_ro(db_path: Path) -> None:
    conn = start_agent()
    try:
        uri = conn.open(f"file:{db_path}", "ro")
        assert uri == f"file:{db_path}?mode=ro"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("delete from customers")
    finally:
        conn.close()


def test_open_read_only_refuses_uri_with_other_mode(db_path: Path) -> None:
    conn = start_agent()
    try:
        with pytest.raises(sqlite3.ProgrammingError, match="read-only"):
            conn.open(f"file:{db_path}?mode=rw", "ro")
    finally:
        conn.close()


def test_open_rw_does_not_create(tmp_path: Path) -> None:
    conn = start_agent()
    try:
        with pytest.raises(sqlite3.OperationalError, match="unable to open"):
            conn.open(str(tmp_path / "missing.db"), "rw")
    finally:
        conn.close()
    assert not (tmp_path / "missing.db").exists()


def test_open_not_a_database(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("not a database, but long enough to have a header" * 10)
    conn = start_agent()
    try:
        with pytest.raises(sqlite3.DatabaseError, match="not a database"):
            conn.open(str(path), None)
    finally:
        conn.close()


def test_open_expands_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # HOME is read by the agent, which inherits this process's environment
    monkeypatch.setenv("HOME", str(tmp_path))
    sqlite3.connect(tmp_path / "home.db").close()
    conn = start_agent()
    try:
        assert conn.open("~/home.db", None) == f"file:{tmp_path}/home.db"
    finally:
        conn.close()


def test_lost_connection(remote: RemoteConnection) -> None:
    remote.process._process.kill()
    remote.process._process.wait()
    with pytest.raises(ConnectionLostError, match="lost"):
        remote.execute("select 1")
    # caught by Harlequin's SQLite adapter, which catches sqlite3.Error
    assert issubclass(ConnectionLostError, sqlite3.Error)


def test_autocommit_follows_remote_python(remote: RemoteConnection) -> None:
    has_attribute = hasattr(remote, "autocommit")
    assert has_attribute is remote.hello.autocommit
    if has_attribute:
        remote.autocommit = True  # type: ignore[attr-defined]
        assert remote.autocommit is True  # type: ignore[attr-defined]
        remote.autocommit = False  # type: ignore[attr-defined]
        assert remote.autocommit is False  # type: ignore[attr-defined]


# -- regressions found in review ----------------------------------------------


def make_big_table(path: Path, rows: int = 5000) -> None:
    setup = sqlite3.connect(path)
    setup.execute("create table big (x)")
    setup.executemany("insert into big values (?)", [(i,) for i in range(rows)])
    setup.commit()
    setup.close()


def test_dropped_cursor_releases_its_read_lock(tmp_path: Path) -> None:
    path = tmp_path / "big.db"
    make_big_table(path)
    conn = start_agent()
    try:
        conn.open(str(path), None, isolation_level=None)
        cursor = conn.execute("select * from big")
        assert len(cursor.fetchmany(500)) == 500  # cut short, like a row limit
        del cursor
        gc.collect()
        # an application writing to the same file must not be locked out
        writer = sqlite3.connect(path, timeout=5)
        try:
            writer.execute("insert into big values (-1)")
            writer.commit()
        finally:
            writer.close()
        assert conn.execute("select count(*) from big").fetchone() == (5001,)
    finally:
        conn.close()


def test_interrupt_after_a_dropped_cursor_does_not_stick(tmp_path: Path) -> None:
    path = tmp_path / "big.db"
    make_big_table(path)
    conn = start_agent()
    try:
        conn.open(str(path), None, isolation_level=None)
        cursor = conn.execute("select * from big")
        cursor.fetchmany(500)
        del cursor
        gc.collect()
        threading.Timer(0.5, conn.interrupt).start()
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            conn.execute(LONG_QUERY)
        assert conn.execute("select 1").fetchone() == (1,)
        assert conn.execute("select 2").fetchone() == (2,)
    finally:
        conn.close()


def test_interrupt_between_two_fetches(remote: RemoteConnection) -> None:
    # finite, so that the test fails rather than hangs if the interrupt is lost
    cursor = remote.execute(
        "with recursive n(i) as (select 1 union all select i + 1 from n "
        "where i < 20000) select i from n"
    )
    assert cursor.fetchone() == (1,)
    remote.interrupt()  # nothing in flight: the next fetch must still stop
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        cursor.fetchall()
    assert remote.execute("select 1").fetchone() == (1,)


def test_end_of_output_fails_every_later_request() -> None:
    # says hello, then closes its stdout while the process lives on
    fake = (
        "import sys,os,time,json;sys.stdin.buffer.readline();"
        "sys.stdout.write(json.dumps({'hello':'harlequin-sqlite-ssh','protocol':1})"
        "+'\\n');sys.stdout.flush();time.sleep(0.3);os.close(1);time.sleep(30)"
    )
    process = transport.AgentProcess([sys.executable, "-c", fake], "fake")
    process.handshake(transport.agent_payload(), timeout=10)
    time.sleep(0.6)
    for _ in range(2):
        outcome: list[BaseException] = []

        def ping(outcome: list[BaseException] = outcome) -> None:
            try:
                process.request("ping")
            except BaseException as e:
                outcome.append(e)

        thread = threading.Thread(target=ping, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive(), "a request blocked after the end of output"
        assert isinstance(outcome[0], ConnectionLostError)
    process.kill()


def test_agent_stops_its_statement_when_the_client_goes_away() -> None:
    conn = start_agent()
    conn.open(":memory:", None, isolation_level=None)
    threading.Thread(
        target=lambda: pytest.raises(sqlite3.Error, conn.execute, LONG_QUERY),
        daemon=True,
    ).start()
    time.sleep(0.5)
    stdin = conn.process._process.stdin
    assert stdin is not None
    stdin.close()  # what happens when Harlequin is killed
    deadline = time.monotonic() + 5
    while conn.process.alive and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not conn.process.alive


def test_read_only_uri_with_a_fragment_stays_read_only(db_path: Path) -> None:
    # SQLite ignores the fragment: mode=ro appended after it would be lost
    conn = start_agent()
    try:
        uri = conn.open(f"file:{db_path}?cache=private#section", "ro")
        assert "#" not in uri
        assert uri.endswith("?cache=private&mode=ro")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("delete from customers")
    finally:
        conn.close()
