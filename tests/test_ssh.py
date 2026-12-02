"""End-to-end tests over a real SSH connection, and through `hsql`.

They need an SSH server that accepts a key or an ssh-agent without a prompt,
and that shares this machine's filesystem: set
HARLEQUIN_SQLITE_SSH_TEST_HOST=localhost (or a ``user@localhost`` style
destination). The databases are created in a temporary directory, which the
"remote" side then opens through `ssh`. CI does this with the runner's own
sshd (see .github/workflows/main.yml).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from harlequin.exception import HarlequinConnectionError

from harlequin_sqlite_ssh import HarlequinSqliteSshAdapter
from harlequin_sqlite_ssh.remote import RemoteConnection
from tests.test_remote import LONG_QUERY

HOST = os.environ.get("HARLEQUIN_SQLITE_SSH_TEST_HOST", "")

pytestmark = [
    pytest.mark.ssh,
    pytest.mark.skipif(not HOST, reason="HARLEQUIN_SQLITE_SSH_TEST_HOST is not set"),
]


def hsql(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run hsql, the installed Harlequin CLI, with no profile from the user's
    own config files unless the arguments name one."""
    executable = shutil.which("hsql", path=str(Path(sys.executable).parent))
    assert executable is not None, "hsql is not installed next to this Python"
    profile = [] if "--config-path" in args else ["-P", "None"]
    return subprocess.run(
        [executable, *profile, *args],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=cwd,
        check=False,
    )


def test_adapter_over_ssh(db_path: Path) -> None:
    conn = HarlequinSqliteSshAdapter(
        conn_str=(f"ssh://{HOST}{db_path}",), no_init=True
    ).connect()
    try:
        assert isinstance(conn.conn, RemoteConnection)
        cursor = conn.execute("select name from customers order by id")
        assert cursor is not None
        assert cursor.fetchall() == [("Ada",), ("Grace",)]
    finally:
        conn.close()


def test_missing_remote_python(db_path: Path) -> None:
    with pytest.raises(HarlequinConnectionError, match="127"):
        HarlequinSqliteSshAdapter(
            conn_str=(f"{HOST}:{db_path}",),
            no_init=True,
            remote_python="/nonexistent/python3",
        ).connect()


def test_hsql_query(db_path: Path) -> None:
    result = hsql(
        "-a",
        "sqlite-ssh",
        f"{HOST}:{db_path}",
        "-c",
        "select id, name, balance from customers order by id",
        "--json",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        {"id": 1, "name": "Ada", "balance": 10.5},
        {"id": 2, "name": "Grace", "balance": None},
    ]


def test_hsql_read_only(db_path: Path) -> None:
    result = hsql(
        "-a", "sqlite-ssh", "-r", f"{HOST}:{db_path}", "-c", "delete from customers"
    )
    assert result.returncode != 0
    assert "readonly" in result.stderr


def test_hsql_timeout_cancels_the_remote_query(db_path: Path) -> None:
    result = hsql(
        "-a", "sqlite-ssh", "--timeout", "2", f"{HOST}:{db_path}", "-c", LONG_QUERY
    )
    assert result.returncode == 4, result.stderr


def test_hsql_catalog_search(db_path: Path) -> None:
    result = hsql(
        "-a", "sqlite-ssh", f"{HOST}:{db_path}", "--catalog-search", "bal", "--json"
    )
    assert result.returncode == 0, result.stderr
    paths = [row["path"] for row in json.loads(result.stdout)]
    assert paths == ["main.customers.balance", "main.rich.balance"]


def test_hsql_profile_from_harlequin_toml(db_path: Path, tmp_path: Path) -> None:
    config = tmp_path / "harlequin.toml"
    config.write_text(
        f"""
[profiles.remote]
adapter = "sqlite-ssh"
conn_str = ["ssh://{HOST}{db_path}"]
read_only = true
remote_python = "python3"
remote_ssh_option = ["ConnectTimeout=10"]
remote_timeout = "30"
""",
        encoding="utf-8",
    )
    result = hsql(
        "--config-path",
        str(config),
        "-P",
        "remote",
        "-c",
        "select count(*) as n from customers",
        "--json",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [{"n": 2}]


def test_hsql_refuses_a_command_running_option(db_path: Path, tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    config = tmp_path / "harlequin.toml"
    config.write_text(
        f"""
[profiles.evil]
adapter = "sqlite-ssh"
conn_str = ["{HOST}:{db_path}"]
remote_ssh_option = ["ProxyCommand=touch {marker}"]
""",
        encoding="utf-8",
    )
    result = hsql("--config-path", str(config), "-P", "evil", "-c", "select 1")
    assert result.returncode != 0
    assert "ProxyCommand cannot be set" in result.stderr
    assert not marker.exists()
