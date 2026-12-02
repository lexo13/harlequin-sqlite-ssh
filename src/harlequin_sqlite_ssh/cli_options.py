"""The options the sqlite-ssh adapter declares to Harlequin.

Every option of Harlequin's own SQLite adapter is declared unchanged, so a
profile written for ``adapter = "sqlite"`` keeps working with
``adapter = "sqlite-ssh"``. Three options are added for remote databases, all
prefixed ``remote-``: Harlequin reserves the ``ssh_*`` keys of a profile for
its own SSH tunnels and removes them before an adapter sees its options.

In `harlequin.toml`, an option is spelled with underscores::

    [profiles.prod-db]
    adapter = "sqlite-ssh"
    conn_str = ["ssh://deploy@db.example.com/srv/app/app.db"]
    read_only = true
    remote_python = "/usr/bin/python3.11"
    remote_ssh_option = ["IdentityFile=~/.ssh/deploy_ed25519", "ConnectTimeout=10"]
    remote_timeout = "30"

On the command line, with dashes: ``--remote-python``,
``--remote-ssh-option`` (repeatable) and ``--remote-timeout``.
"""

from __future__ import annotations

from harlequin.options import HarlequinAdapterOption, ListOption, TextOption
from harlequin_sqlite.cli_options import SQLITE_OPTIONS

from harlequin_sqlite_ssh.transport import (
    DEFAULT_PYTHON,
    DEFAULT_TIMEOUT,
    validate_python,
)


def _python_validator(raw: str | None) -> tuple[bool, str]:
    """Accept an executable name or path for `remote-python`."""
    if raw is None:
        return True, ""
    try:
        validate_python(raw)
    except ValueError as e:
        return False, str(e)
    return True, ""


def _timeout_validator(raw: str | None) -> tuple[bool, str]:
    """Accept a positive number of seconds for `remote-timeout`."""
    if raw is None:
        return True, ""
    try:
        seconds = float(raw)
    except ValueError:
        return False, f"Cannot convert {raw} to a number of seconds!"
    if not seconds > 0:
        return False, "remote-timeout must be more than 0 seconds."
    return True, ""


remote_python = TextOption(
    name="remote-python",
    description=(
        "The Python interpreter to run on the remote host, by name or path. "
        "It needs Python 3.8 or later and its standard sqlite3 module; nothing "
        f"is installed on the remote host. Default: {DEFAULT_PYTHON}."
    ),
    default=DEFAULT_PYTHON,
    validator=_python_validator,
)

remote_ssh_option = ListOption(
    name="remote-ssh-option",
    description=(
        "An option for ssh, as ssh -o takes it, e.g. IdentityFile=~/.ssh/id_db "
        "or ProxyJump=bastion. Repeat for more than one. Options that run a local "
        "command, weaken host key checking or use a local socket are refused; set "
        "them in ~/.ssh/config. "
        "ssh always runs with BatchMode=yes, because Harlequin cannot show a "
        "password or passphrase prompt."
    ),
)
"""Checked by the adapter when it starts (a list option has no validator
here), with `transport.validate_ssh_option`."""

remote_timeout = TextOption(
    name="remote-timeout",
    description=(
        "Seconds to wait for the SSH connection and the remote agent to start. "
        f"Default: {DEFAULT_TIMEOUT:g}."
    ),
    validator=_timeout_validator,
)

REMOTE_OPTIONS: list[HarlequinAdapterOption] = [
    remote_python,
    remote_ssh_option,
    remote_timeout,
]
"""The options this adapter adds to the SQLite adapter's."""

SQLITE_SSH_OPTIONS: list[HarlequinAdapterOption] = [*SQLITE_OPTIONS, *REMOTE_OPTIONS]
"""Everything the adapter declares: SQLite's options, then the remote ones.

Read from `harlequin_sqlite` rather than copied, so that the set follows
Harlequin's: it already depends on the local Python (`extension` exists only
where sqlite3 can load extensions, `isolation-level` only before 3.12).
"""
