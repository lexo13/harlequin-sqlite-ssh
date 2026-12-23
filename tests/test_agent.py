"""The agent's own logic, run in this process rather than over a pipe."""

from __future__ import annotations

import io
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from harlequin_sqlite_ssh import _agent
from tests.test_remote import LONG_QUERY


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("file:/srv/a.db", "file:/srv/a.db?mode=ro"),
        ("file:/srv/a.db#frag", "file:/srv/a.db?mode=ro"),
        ("file:/srv/a.db?cache=shared#frag", "file:/srv/a.db?cache=shared&mode=ro"),
        ("file:/srv/a.db?mode=ro", "file:/srv/a.db?mode=ro"),
        ("file:/srv/a.db?mode=r%6F", "file:/srv/a.db?mode=r%6F"),
        ("file:/srv/a.db?immutable=1&", "file:/srv/a.db?immutable=1&mode=ro"),
    ],
)
def test_read_only_file_uri(uri: str, expected: str) -> None:
    assert _agent.database_uri(uri, "ro") == (expected, "a")


@pytest.mark.parametrize(
    "uri",
    [
        "file:/srv/a.db?mode=rw",
        "file:/srv/a.db?%6Dode=rw",
        "file:/srv/a.db?mode=ro&mode=rwc",
        "file:/srv/a.db?mode=memory",
    ],
)
def test_read_only_file_uri_refuses_another_mode(uri: str) -> None:
    with pytest.raises(sqlite3.ProgrammingError, match="read-only"):
        _agent.database_uri(uri, "ro")


@pytest.mark.parametrize("mode", ["rw", "rwc"])
def test_write_modes_for_file_uri(mode: str) -> None:
    uri = "file:/srv/a.db?cache=shared#frag"
    expected = f"file:/srv/a.db?cache=shared&mode={mode}"
    assert _agent.database_uri(uri, mode) == (expected, "a")
    assert _agent.database_uri(expected, mode) == (expected, "a")


def test_leave_file_uri_alone_without_requested_mode() -> None:
    uri = "file:/srv/a.db?cache=shared&mode=rw#frag"
    assert _agent.database_uri(uri, None) == (uri, "a")


@pytest.fixture
def agent(db_path: Path) -> _agent.Agent:
    agent = _agent.Agent(io.BytesIO(), io.BytesIO())
    answer = agent.handle({"id": 0, "op": "open", "path": str(db_path)})
    assert answer["ok"], answer
    return agent


def take(agent: _agent.Agent, request: dict[str, object]) -> dict[str, object]:
    """Queue a request and take it, as the reader and serve() would."""
    agent.requests.append(request)
    taken = agent.next_request()
    assert taken is not None
    return taken


# finite, so that a lost interrupt fails the test instead of hanging it
SLOW_QUERY = (
    "with recursive n(i) as (select 1 union all select i + 1 from n "
    "where i < 3000000) select count(*) from n"
)


@pytest.mark.parametrize("sql", ["select 42", SLOW_QUERY])
def test_interrupt_between_taking_and_running_a_request(
    agent: _agent.Agent, sql: str
) -> None:
    request = take(agent, {"id": 1, "op": "execute", "sql": sql, "prefetch": 10})
    with agent.requests_ready:  # as the reader thread does
        agent.interrupt(1)
    answer = agent.handle(request)
    assert not answer["ok"]
    assert answer["error"] == {"type": "OperationalError", "message": "interrupted"}
    # the next request is not affected
    answer = agent.handle(take(agent, {"id": 2, "op": "execute", "sql": "select 1"}))
    assert answer["ok"], answer


def test_progress_handler_stops_a_statement_sqlite_never_saw_interrupted(
    agent: _agent.Agent,
) -> None:
    # SQLite clears its interrupt flag when a statement starts with no other
    # one active; the agent's own flag, checked by the progress handler, is
    # what stops the statement then
    request = take(agent, {"id": 1, "op": "execute", "sql": LONG_QUERY})
    answers: list[dict[str, object]] = []
    thread = threading.Thread(
        target=lambda: answers.append(agent.handle(request)), daemon=True
    )
    thread.start()
    time.sleep(0.3)
    agent.stop_running = True  # no conn.interrupt() at all
    thread.join(10)
    assert not thread.is_alive()
    assert answers[0]["error"] == {
        "type": "OperationalError",
        "message": "interrupted",
    }
