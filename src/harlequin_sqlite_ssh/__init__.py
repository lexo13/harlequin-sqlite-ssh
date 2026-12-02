"""harlequin-sqlite-ssh: a Harlequin adapter for SQLite databases, local or over SSH.

The adapter is registered under the name ``sqlite-ssh`` (see the
``harlequin.adapter`` entry point in `pyproject.toml`).
"""

from harlequin_sqlite_ssh.adapter import (
    HarlequinSqliteSshAdapter as HarlequinSqliteSshAdapter,
)
from harlequin_sqlite_ssh.cli_options import (
    SQLITE_SSH_OPTIONS as SQLITE_SSH_OPTIONS,
)
