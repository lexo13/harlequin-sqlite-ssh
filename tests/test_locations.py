from __future__ import annotations

import pytest
from harlequin.exception import HarlequinConfigError

from harlequin_sqlite_ssh.locations import (
    RemoteDatabase,
    RemoteTarget,
    parse_location,
    split_conn_str,
)


@pytest.mark.parametrize(
    "raw",
    [
        "app.db",
        "data/app.db",
        "/srv/app.db",
        "./host:file.db",
        "../app.db",
        "~/app.db",
        ":memory:",
        "",
        "file:app.db?mode=ro",
        "file:///srv/app.db",
        "C:\\data\\app.db",
        "C:/data/app.db",
        "c:app.db",
        "\\\\server\\share\\app.db",
    ],
)
def test_local_strings_are_unchanged(raw: str) -> None:
    assert parse_location(raw) == raw


@pytest.mark.parametrize(
    ("raw", "destination", "port", "path"),
    [
        ("ssh://db.example.com/srv/app.db", "db.example.com", None, "/srv/app.db"),
        (
            "ssh://deploy@db.example.com:2222/srv/app.db",
            "deploy@db.example.com",
            2222,
            "/srv/app.db",
        ),
        ("ssh://db/~/app.db", "db", None, "~/app.db"),
        ("ssh://db/~deploy/app.db", "db", None, "~deploy/app.db"),
        ("ssh://db/srv/my%20app.db", "db", None, "/srv/my app.db"),
        ("SSH://db/srv/app.db", "db", None, "/srv/app.db"),
        ("ssh://[::1]:2222/srv/app.db", "::1", 2222, "/srv/app.db"),
        ("ssh://deploy@[::1]/srv/app.db", "deploy@::1", None, "/srv/app.db"),
        ("db.example.com:/srv/app.db", "db.example.com", None, "/srv/app.db"),
        ("deploy@db:app.db", "deploy@db", None, "app.db"),
        ("db:data/app.db", "db", None, "data/app.db"),
        (
            "prod-db:file:/srv/app.db?mode=ro",
            "prod-db",
            None,
            "file:/srv/app.db?mode=ro",
        ),
        ("[::1]:/srv/app.db", "::1", None, "/srv/app.db"),
    ],
)
def test_remote_strings(
    raw: str, destination: str, port: int | None, path: str
) -> None:
    assert parse_location(raw) == RemoteDatabase(
        target=RemoteTarget(destination=destination, port=port), path=path
    )


@pytest.mark.parametrize(
    "raw",
    [
        "ssh://db.example.com",
        "ssh://db.example.com/",
        "ssh://db.example.com/~",
        "ssh://db.example.com/~/",
        "ssh:///srv/app.db",
        "ssh://user:secret@db/srv/app.db",
        "ssh://db:99999/srv/app.db",
        "ssh://db/srv/app.db?mode=ro",
        "ssh://db/srv/app.db#x",
        "ssh://-oProxyCommand=evil/srv/app.db",
        "ssh://db;id/srv/app.db",
        "ssh://us$er@db/srv/app.db",
        "db`id`:/srv/app.db",
        "-oProxyCommand=x@db:/srv/app.db",
        "us;er@db:/srv/app.db",
        "db.example.com:",
    ],
)
def test_malformed_remote_strings(raw: str) -> None:
    with pytest.raises(HarlequinConfigError):
        parse_location(raw)


def test_split_all_local() -> None:
    assert split_conn_str(("a.db", "b.db")) == (None, ["a.db", "b.db"])


def test_split_empty() -> None:
    assert split_conn_str(()) == (None, [])


def test_split_same_host() -> None:
    target, paths = split_conn_str(("db:/srv/a.db", "ssh://db/srv/b.db"))
    assert target == RemoteTarget(destination="db")
    assert paths == ["/srv/a.db", "/srv/b.db"]


def test_split_refuses_mixed() -> None:
    with pytest.raises(HarlequinConfigError, match="local and remote"):
        split_conn_str(("local.db", "db:/srv/a.db"))


def test_split_refuses_two_hosts() -> None:
    with pytest.raises(HarlequinConfigError, match="more than one remote host"):
        split_conn_str(("one:/srv/a.db", "two:/srv/b.db"))


def test_split_tells_ports_apart() -> None:
    with pytest.raises(HarlequinConfigError, match="more than one remote host"):
        split_conn_str(("ssh://db:22/a.db", "ssh://db:2222/b.db"))


def test_label() -> None:
    assert RemoteTarget("db").label == "db"
    assert RemoteTarget("u@db", 2222).label == "u@db:2222"
    assert RemoteTarget("::1", 2222).label == "[::1]:2222"
    assert RemoteTarget("u@::1", 2222).label == "u@[::1]:2222"
    assert RemoteTarget("::1:2222").label == "::1:2222"
