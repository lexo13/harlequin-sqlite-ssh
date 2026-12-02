"""Tell local databases from remote ones, from the connection strings alone.

A connection string names a remote database in one of two spellings:

- ``ssh://[user@]host[:port]/absolute/path.db``, where a path starting with
  ``/~`` is relative to the remote home directory
  (``ssh://host/~/data/app.db``). Percent-escapes in the path are decoded.
- ``[user@]host:path``, as `scp` spells it, where a relative path is
  relative to the remote home directory (``host:data/app.db``) and the path
  may be a SQLite ``file:`` URI (``host:file:/srv/app.db?mode=ro``).

Everything else is a local database, handled exactly as Harlequin's own
SQLite adapter handles it: a path, ``:memory:``, or a ``file:`` URI. To open a
local file whose name contains a colon, prefix it with ``./``, as with `scp`.

The decision is made from the text alone, never by looking for a file, so
that the same string always means the same thing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from harlequin.exception import HarlequinConfigError

CONFIG_ERROR_TITLE = "Harlequin could not initialize the sqlite-ssh adapter."

_SCP_LIKE = re.compile(
    r"^(?:(?P<user>[^@/:\s]+)@)?(?P<host>\[[^\]/\s]+\]|[^@/:\[\]\s]+):(?P<path>.*)$",
    re.DOTALL,
)
"""``[user@]host:path``; an IPv6 host must be in brackets, like `scp` wants."""

_SAFE_HOST = re.compile(r"^[A-Za-z0-9._:%-]+$")
_SAFE_USER = re.compile(r"^[A-Za-z0-9._-]+$")
"""What a host and a user may hold. `ssh` pastes them into the command of a
`ProxyCommand` (``%h``, ``%r``) and a connection string may come from a
`harlequin.toml` in the current directory, so no shell metacharacter gets
through. A host alias from `~/.ssh/config` covers any other need."""

_LOCAL_PREFIXES = ("/", "./", "../", "~", "file:", ":memory:", "\\")
"""Starts that always mean a local database."""


@dataclass(frozen=True)
class RemoteTarget:
    """The SSH destination of one or more remote databases."""

    destination: str
    """``host`` or ``user@host``, as `ssh` takes it: a host may be an alias
    from `~/.ssh/config`."""

    port: int | None = None
    """The port from an ``ssh://`` connection string; None lets `ssh` decide."""

    @property
    def label(self) -> str:
        """The destination as shown to users, with the port if one was given.

        An IPv6 host is put back in brackets when a port follows it, so that
        ``[::1]:2222`` and the host ``::1:2222`` read differently. For display
        only: the cache key does not rely on it.
        """
        if self.port is None:
            return self.destination
        user, at, host = self.destination.rpartition("@")
        if ":" in host:
            host = f"[{host}]"
        return f"{user}{at}{host}:{self.port}"


@dataclass(frozen=True)
class RemoteDatabase:
    """One database file on a remote host."""

    target: RemoteTarget
    """Where it is."""

    path: str
    """Its path on the remote host, as the agent receives it: absolute,
    relative to the remote home directory, ``~``-prefixed, or a ``file:``
    URI."""


def parse_location(raw: str) -> str | RemoteDatabase:
    """Return a remote database for a remote connection string, else `raw`.

    Args:
        raw: One connection string.

    Returns:
        A `RemoteDatabase`, or the string unchanged when it names a local
        database.

    Raises:
        HarlequinConfigError: If the string is remote but malformed: no path,
            a password, a bad port, a query string, or a destination `ssh`
            would read as an option.
    """
    if raw.lower().startswith("ssh://"):
        return _parse_ssh_url(raw)
    if raw.startswith(_LOCAL_PREFIXES):
        return raw
    match = _SCP_LIKE.match(raw)
    if match is None:
        return raw
    user, host, path = match.group("user", "host", "path")
    if user is None and len(host) == 1:
        # a Windows drive letter: C:\data\app.db, or C:app.db
        return raw
    if not path:
        raise _config_error(
            f"{raw!r} names a host but no database path after the colon."
        )
    return RemoteDatabase(
        target=_target(raw, user, _strip_brackets(host), None), path=path
    )


def split_conn_str(conn_str: Sequence[str]) -> tuple[RemoteTarget | None, list[str]]:
    """Sort connection strings into local ones, or remote ones on one host.

    Args:
        conn_str: Every connection string Harlequin received.

    Returns:
        ``(None, strings)`` when all are local, the strings unchanged; or
        ``(target, paths)`` when all are on the same remote host, with the
        remote paths in the order given.

    Raises:
        HarlequinConfigError: If local and remote databases are mixed, or
            remote databases are on different hosts. One SQLite connection
            runs in one place, and attached databases must be reachable from
            it.
    """
    parsed = [parse_location(raw) for raw in conn_str]
    remote = [item for item in parsed if isinstance(item, RemoteDatabase)]
    if not remote:
        return None, list(conn_str)
    if len(remote) != len(parsed):
        local = [item for item in parsed if not isinstance(item, RemoteDatabase)]
        raise _config_error(
            "Cannot open local and remote databases in the same session: the "
            f"local ones ({', '.join(map(str, local))}) would have to be "
            "attached to a connection that runs on the remote host. Start one "
            "Harlequin session for each."
        )
    targets = {item.target for item in remote}
    if len(targets) > 1:
        raise _config_error(
            "Cannot open databases on more than one remote host in the same "
            f"session ({', '.join(sorted(t.label for t in targets))}). Start one "
            "Harlequin session for each host."
        )
    return remote[0].target, [item.path for item in remote]


def _parse_ssh_url(raw: str) -> RemoteDatabase:
    """Parse ``ssh://[user@]host[:port]/path``."""
    parts = urlsplit(raw)
    if parts.query or parts.fragment:
        raise _config_error(
            f"{raw!r}: an ssh:// connection string takes no query or fragment. "
            "To pass SQLite URI parameters, use the host:file:/path?... form."
        )
    if parts.password is not None:
        raise _config_error(
            f"{raw!r}: passwords are not supported. Use a key or an ssh-agent."
        )
    netloc = parts.netloc
    user, _, hostport = netloc.rpartition("@")
    try:
        port = parts.port
    except ValueError as e:
        raise _config_error(f"{raw!r}: {e}.") from e
    host = hostport
    if port is not None:
        host = hostport[: hostport.rfind(":")]
    host = _strip_brackets(host)
    if not host:
        raise _config_error(f"{raw!r} names no host.")
    path = unquote(parts.path)
    if path.startswith("/~"):
        path = path[1:]
    if path in ("", "/", "~", "~/"):
        raise _config_error(f"{raw!r} names no database path after the host.")
    return RemoteDatabase(target=_target(raw, user or None, host, port), path=path)


def _target(raw: str, user: str | None, host: str, port: int | None) -> RemoteTarget:
    """Build and check the destination `ssh` will be given."""
    destination = f"{user}@{host}" if user else host
    if (
        not _SAFE_HOST.match(host)
        or host.startswith("-")
        or (user is not None and (not _SAFE_USER.match(user) or user.startswith("-")))
    ):
        raise _config_error(
            f"{raw!r}: {destination!r} is not a valid SSH destination. A host may "
            "hold letters, digits and . _ - : %, a user letters, digits and . _ -; "
            "use an alias from ~/.ssh/config for anything else."
        )
    return RemoteTarget(destination=destination, port=port)


def _strip_brackets(host: str) -> str:
    """``[::1]`` becomes ``::1``; other hosts are returned unchanged."""
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def _config_error(message: str) -> HarlequinConfigError:
    """A configuration error with this adapter's title."""
    return HarlequinConfigError(msg=message, title=CONFIG_ERROR_TITLE)
