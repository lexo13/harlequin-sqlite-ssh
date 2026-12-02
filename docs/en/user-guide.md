# harlequin-sqlite-ssh user guide

This guide covers everything the [README](../../README.md) only touches:
configuration, authentication, how remote databases behave, security,
troubleshooting, and how the adapter works.

[Version française](../fr/guide-utilisateur.md)

## Contents

1. [Local or remote](#1-local-or-remote)
2. [Connection strings](#2-connection-strings)
3. [Options and `harlequin.toml`](#3-options-and-harlequintoml)
4. [Authentication](#4-authentication)
5. [How remote databases behave](#5-how-remote-databases-behave)
6. [Using `hsql`](#6-using-hsql)
7. [Security](#7-security)
8. [Troubleshooting](#8-troubleshooting)
9. [Limitations](#9-limitations)
10. [How it works](#10-how-it-works)

## 1. Local or remote

The adapter decides from the connection strings alone, never by looking for a
file:

- **Local**: a path, `:memory:`, or a `file:` URI. The adapter then is
  Harlequin's built-in `sqlite` adapter, unchanged: same options, same
  behaviour, same error messages.
- **Remote**: a string starting with `ssh://`, or of the form
  `[user@]host:path`. The database is opened on that host, over SSH.

One session is either local or remote. Every database in a session is opened
by one SQLite connection, which runs in one place, so local and remote
databases cannot be mixed, and remote databases must all be on the same host.
Start one Harlequin session per host.

With no connection string, the adapter opens a local in-memory database, like
the `sqlite` adapter.

## 2. Connection strings

### `ssh://` URLs

```text
ssh://[user@]host[:port]/absolute/path/to/app.db
```

- The path after the host is absolute: `ssh://db/srv/app.db` opens
  `/srv/app.db`.
- A path starting with `/~` is relative to a home directory on the remote
  host: `ssh://db/~/app.db`, `ssh://db/~deploy/app.db`.
- Characters that are special in a URL are percent-encoded:
  `ssh://db/srv/my%20app.db` opens `/srv/my app.db`.
- IPv6 hosts go in brackets: `ssh://[2001:db8::1]:2222/srv/app.db`.
- Query strings, fragments and passwords are refused.

### scp-style strings

```text
[user@]host:path
```

- A relative path is relative to the remote home directory: `db:app.db`,
  `db:data/app.db`. An absolute path is absolute: `db:/srv/app.db`.
- The path may be a SQLite URI, to pass URI parameters:
  `db:file:/srv/app.db?mode=ro&immutable=1`.
- IPv6 hosts go in brackets: `[2001:db8::1]:/srv/app.db`.

### What stays local

Strings starting with `/`, `./`, `../`, `~`, `\`, `file:` or `:memory:` are
always local, and so is a single letter followed by a colon (`C:\data\app.db`,
a Windows drive). To open a local file whose name contains a colon, write it
with `./` in front, as with `scp`: `./backup:2026.db`.

### Hosts and users

The host may be any name `ssh` accepts, including an alias from
`~/.ssh/config`, where you can set its real address, user, port, key and jump
hosts. A host may contain letters, digits and `. _ - : %`; a user letters,
digits and `. _ -`. Use an alias for anything else.

### Several databases

```bash
harlequin -a sqlite-ssh db:/srv/app.db db:/srv/archive.db
```

The first database is `main`; the others are attached under their file name
without extension (`archive`), as with the `sqlite` adapter.

## 3. Options and `harlequin.toml`

### SQLite options

Every option of Harlequin's `sqlite` adapter is accepted, with the same
meaning. For remote databases:

| Option | Remote behaviour |
|---|---|
| `--read-only` / `read_only` | Opens every database with `mode=ro`, including `file:` URIs, which the `sqlite` adapter leaves as they are: the URI's fragment, which SQLite ignores, is dropped, and a URI that asks for another mode is refused. |
| `--mode` / `mode` | `ro`, `rw`, `rwc` (default), or `memory`. With `rwc`, a database that does not exist is created on the remote host: a typo in the path creates an empty file there. Use `rw` to refuse missing files. |
| `--lock-timeout` | Applied by the remote SQLite. |
| `--detect-types` | Applied by the remote Python. `date` and `timestamp` values arrive as dates; other converted values arrive as text. |
| `--cached-statements` | Applied by the remote SQLite. |
| `--extension` / `extension` | Paths on the remote host. The remote Python must be able to load extensions. |
| `--init-path` / `init_path` | The script is read on your machine (`~/.sqliterc` by default) and run on the remote database. Paths in its `.open` and `.load` commands are remote paths. Other dot commands are ignored, as with the `sqlite` adapter. |
| `--no-init` | Skips the init script. |

### Remote options

| CLI option | `harlequin.toml` key | Default | Meaning |
|---|---|---|---|
| `--remote-python` | `remote_python` | `python3` | Name or path of the Python to run on the remote host, e.g. `/usr/bin/python3.11`. Letters, digits and `_ . / + ~ -` only. |
| `--remote-ssh-option` | `remote_ssh_option` | none | An `ssh -o` option, `Keyword=value`. Repeat it on the command line; give a list in a profile. See the allowed keywords below. |
| `--remote-timeout` | `remote_timeout` | `60` | Seconds to wait for SSH to connect and the agent to answer. |

Allowed `remote_ssh_option` keywords: `AddressFamily`, `BindAddress`,
`Ciphers`, `Compression`, `ConnectTimeout`, `ConnectionAttempts`,
`HostKeyAlgorithms`, `HostName`, `IPQoS`, `IdentitiesOnly`, `IdentityFile`,
`KexAlgorithms`, `LogLevel`, `MACs`, `Port`, `PreferredAuthentications`,
`ProxyJump`, `PubkeyAcceptedAlgorithms`, `ServerAliveCountMax`,
`ServerAliveInterval`, `TCPKeepAlive`, `User`.

Host key settings (`StrictHostKeyChecking`, `UserKnownHostsFile`...) and
local sockets (`ControlPath`, `IdentityAgent`...) are deliberately not on
the list: set them in `~/.ssh/config`.

Values may contain letters, digits and `_ . , : @ % ~ / + [ ] -`, without
spaces. Anything else, including any keyword that runs a command, belongs in
`~/.ssh/config` (see [Security](#7-security)).

The options are named `remote_*` because Harlequin reserves the `ssh_*` keys
(`ssh_host`, `ssh_forward`...) for its own SSH tunnels. Those tunnels forward
a port to a database server; a SQLite file has none, so they do not apply to
this adapter.

### Profiles

Harlequin reads `harlequin.toml` (or `.harlequin.toml`, or the
`[tool.harlequin]` table of `pyproject.toml`) in the current directory, in
its user configuration directory and in your home directory. A profile for
this adapter:

```toml
default_profile = "app-prod"

[profiles.app-prod]
adapter = "sqlite-ssh"
conn_str = ["ssh://deploy@db.example.com/srv/app/app.db"]
read_only = true
remote_python = "/usr/bin/python3.11"
remote_ssh_option = ["IdentityFile=~/.ssh/deploy_ed25519", "ConnectTimeout=10"]
remote_timeout = "30"

[profiles.app-staging]
adapter = "sqlite-ssh"
conn_str = ["staging:app/app.db", "staging:app/audit.db"]
mode = "rw"
```

Run `harlequin -P app-prod`, or just `harlequin` for the default profile.
`hsql --config validate` checks every profile against the options each
adapter declares.

## 4. Authentication

`ssh` runs with `BatchMode=yes`. Harlequin connects after its interface has
taken over the terminal, so `ssh` could not show a password, passphrase or
host key prompt; with `BatchMode`, it fails at once with a clear message
instead of hanging.

Any of these works:

- **A key without a passphrase**, set with `IdentityFile` in `~/.ssh/config`
  or `remote_ssh_option`.
- **An `ssh-agent`** holding your key: `ssh-add ~/.ssh/id_ed25519` once per
  session of your desktop.
- **A shared master connection**, which also lets you use passwords or
  one-time codes: open it once in a terminal, then Harlequin reuses it.

  ```text
  # ~/.ssh/config
  Host db
      HostName db.example.com
      User deploy
      ControlMaster auto
      ControlPath ~/.ssh/cm-%C
      ControlPersist 10m
  ```

  ```bash
  ssh -fN db                         # asks for the password, then stays open
  harlequin -a sqlite-ssh db:/srv/app/app.db
  ```

**Host keys.** The first connection to a host must be accepted once in a
terminal (`ssh db.example.com`), so that its key is in `~/.ssh/known_hosts`.
Alternatively, `StrictHostKeyChecking accept-new` under that host in
`~/.ssh/config` accepts and records a key the first time, and still refuses a
changed key.

**Test it** with exactly the conditions the adapter uses:

```bash
ssh -o BatchMode=yes db.example.com python3 --version
```

## 5. How remote databases behave

**The same as local ones**, with these differences:

- **Paths** are resolved on the remote host: `~` is the remote home, relative
  paths start from it, and symbolic links are resolved there.
- **Transactions.** With Python 3.12 or later on the remote host, Harlequin's
  Auto and Manual transaction modes work as with a local database. With an
  older remote Python, the connection runs in autocommit mode: every
  statement is committed when it completes, and `BEGIN` ... `COMMIT` still
  groups statements.
- **Cancelling** a query in Harlequin, or `hsql --timeout`, interrupts it on
  the remote host. A query waiting for a lock held by another connection is
  not stopped by a cancel, as with a local database, because SQLite does not
  interrupt that wait: if the lock is still held after `lock_timeout` seconds
  (5 by default), the query fails with `database is locked`; if it is
  released sooner, the query runs, and **a write cancelled while it waited is
  applied and committed**. Check the data after cancelling a write that was
  waiting, or write inside a transaction you can roll back.
- **Results** travel in batches: the first 256 rows with the answer to the
  query, then 2000 rows per round trip. Harlequin's result limit still
  applies. BLOBs are base64-encoded on the way, a third larger.
- **Connection loss.** If the SSH connection drops, the next query fails with
  "the connection was lost". There is no automatic reconnection, since a
  reconnection would silently lose temporary tables and open transactions:
  restart the session. Keepalives (`ServerAliveInterval=30`,
  `ServerAliveCountMax=3`) are turned on unless your SSH configuration sets
  them, so that an idle session is not dropped silently.
- **Results cut short** by Harlequin's row limit keep a read lock on the
  remote database until Harlequin drops them, which it does as soon as the
  results are displayed, as with a local database. The release happens in
  the background, even if you send no other query.
- **Shell noise.** If the remote shell prints something when it starts (a
  banner in `.bashrc`), it is skipped, and Harlequin shows how many lines
  were ignored.

## 6. Using `hsql`

`hsql` runs SQL without the interface, with the same adapters and profiles:

```bash
hsql -a sqlite-ssh db:/srv/app/app.db -c "select count(*) from orders"
hsql -a sqlite-ssh -r db:/srv/app/app.db -c "select * from orders" --csv -o orders.csv
hsql -P app-prod --catalog-search customer
hsql -a sqlite-ssh --timeout 30 db:/srv/app/app.db -f report.sql
```

## 7. Security

What happens on the remote host:

- `ssh` runs `exec python3 -I -c '<bootstrap>'` in your remote shell. The
  bootstrap reads the agent's source code from the SSH channel and runs it.
  Nothing is installed or written, except the database itself when you write
  to it (or create it, with mode `rwc`).
- The agent runs with your remote user's rights, and can only do what SQLite
  can do with them. Its source is `src/harlequin_sqlite_ssh/_agent.py`.
- `-I` (isolated mode) keeps Python from importing a module left in the
  remote home directory, such as a `sqlite3.py` or `json.py` planted there.
- Queries and results travel inside the SSH connection only.

What happens on your machine:

- `ssh` runs with `BatchMode=yes`, `-T` (no terminal), `-a` (no agent
  forwarding), `-x` (no X11 forwarding) and `ClearAllForwardings=yes` (no port
  forwarding from your SSH configuration).
- Harlequin reads `harlequin.toml` from the current directory. A directory
  you did not create, such as a cloned repository, could therefore supply a
  profile. That is why everything that ends up on the `ssh` command line is
  checked: only the `ssh -o` keywords listed above are accepted, none of
  which runs a command (`ProxyCommand`, `LocalCommand`, `KnownHostsCommand`,
  `PKCS11Provider`... are refused); values, hosts and users may not contain
  spaces or shell characters, since `ssh` may paste them into a command; and
  `remote_python` must be a plain executable name or path. Nothing in a
  profile can weaken host key verification or point `ssh` at a local socket,
  so queries only ever go to a host whose key you already accepted. Options
  in your own `~/.ssh/config` are never restricted.
- The init script (`init_path`, `~/.sqliterc` by default) is read on your
  machine and its content is sent to the remote host, as SQL. A profile can
  name any file as its init script: only connect to hosts you trust.
- These checks are a second line of defence, not a sandbox: Harlequin trusts
  the profiles it finds, and a profile can already make the local `sqlite`
  adapter load a native extension, which is code. Treat a `harlequin.toml`
  you did not write like a script you are about to run.
- Nothing the remote host sends is executed locally: answers are JSON, and
  values are only numbers, text, bytes and dates.

Recommendations:

- Prefer `read_only = true` for production databases.
- Prefer `mode = "rw"` to `rwc` when you do write, so that a typo in a path
  cannot create a new empty database.
- Before using a profile from a directory you did not create, read it:
  `hsql --config show`.

## 8. Troubleshooting

Errors are shown with the last lines `ssh` printed on its error output, which
usually name the cause.

| Message | Cause | Fix |
|---|---|---|
| `Permission denied (publickey...)` | No usable key without a prompt | See [Authentication](#4-authentication); test with `ssh -o BatchMode=yes host true`. |
| `Host key verification failed.` | The host's key is not in `known_hosts` | Connect once with `ssh host`, or set `StrictHostKeyChecking accept-new` for that host in `~/.ssh/config`. |
| `ssh exited with status 127` | The remote Python was not found | Set `remote_python` to its path (`ssh host command -v python3`). |
| `SyntaxError` in the stderr lines | The remote Python is older than 3.8 | Point `remote_python` at a newer one. |
| `no answer from the agent after N seconds` | A slow network or jump host, or an interactive prompt in a shell startup file | Raise `remote_timeout`; make the shell startup files silent for non-interactive sessions. |
| `the agent never answered`, with lines printed before | A shell startup file prints too much | Print banners only in interactive shells (`[[ $- == *i* ]]` in bash). |
| `unable to open database file` | Wrong path, missing directory or permissions, or `mode=rw` on a missing file | Check the path on the remote host; remember relative paths start from the remote home. |
| `attempt to write a readonly database` | `read_only` or `mode=ro` | Expected; remove it to write. |
| `the connection was lost` | The SSH connection dropped | Restart the session; set `ServerAliveInterval` if idle sessions drop. |
| `Cannot open local and remote databases in the same session` | Mixed connection strings | One session per place. |
| `SSH option X cannot be set by this adapter` | A keyword outside the allowed list | Set it in `~/.ssh/config` for that host. |

## 9. Limitations

- No password, passphrase or one-time code prompt: use a key, an agent or a
  `ControlMaster` connection.
- One host per session, and no mixing of local and remote databases.
- The remote host needs a POSIX shell and Python 3.8 or later; Windows
  servers are not supported as remote hosts.
- No automatic reconnection after the SSH connection drops.
- `remote_ssh_option` values cannot contain spaces; use `~/.ssh/config`.
- The remote database is not cached: every query and catalog refresh is a
  round trip. Over a slow link, prefer narrow queries.

## 10. How it works

```text
 your machine                               remote host
 ┌───────────────────────────────┐   ssh    ┌───────────────────────────┐
 │ Harlequin                     │◀────────▶│ python3 -I -c <bootstrap> │
 │  HarlequinSqliteConnection    │  JSON    │  agent (_agent.py)        │
 │   └─ RemoteConnection (proxy) │  lines   │   └─ sqlite3.Connection   │
 └───────────────────────────────┘          │        └─ app.db          │
                                            └───────────────────────────┘
```

1. `locations.py` reads the connection strings and picks local or remote.
2. For a local session, Harlequin's `sqlite` adapter does everything.
3. For a remote session, `transport.py` asks `ssh -G` whether keepalives are
   configured, then runs `ssh` with a remote command that starts the remote
   Python on a one-line bootstrap. The bootstrap reads the agent's source,
   base64-encoded, from the first line of its input and runs it.
4. The agent says hello with the remote Python and SQLite versions, then
   answers requests one at a time: open, attach, execute, fetch, commit...
   A separate reader thread acts on interrupts immediately, which is how
   cancellation stops a running statement.
5. `remote.py` provides `RemoteConnection` and `RemoteCursor`, which implement
   the part of `sqlite3.Connection` and `sqlite3.Cursor` that Harlequin uses,
   and raise the same `sqlite3` exceptions. They are handed to Harlequin's
   own `HarlequinSqliteConnection`, so the catalog, search, completions,
   transaction modes and cancellation are Harlequin's code, unchanged.
6. When the session ends, the agent closes the database and exits; if the
   SSH connection is cut, it exits on its own when its input closes.
