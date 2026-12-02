# harlequin-sqlite-ssh

A [Harlequin](https://harlequin.sh) adapter for SQLite databases, on this
machine or on a remote host over SSH.

```bash
harlequin -a sqlite-ssh ./local.db
harlequin -a sqlite-ssh ssh://deploy@db.example.com/srv/app/app.db
harlequin -a sqlite-ssh db.example.com:app/app.db
```

[Version française](docs/fr/guide-utilisateur.md)

## Why

SQLite is a file, not a server: there is no port to connect to, so a database
that lives on a server is usually copied to your machine before you can open
it in Harlequin. This adapter opens it where it is instead. It runs `ssh`,
starts a small agent with the server's own `python3`, and sends your queries
to it. Nothing is installed or written on the server, and no port is opened.

Local databases behave exactly as with Harlequin's built-in `sqlite` adapter:
this adapter is that adapter, with a remote mode added.

## Features

- Local files, `:memory:` and `file:` URIs, exactly as with `-a sqlite`.
- Remote files over SSH, with every feature of the local adapter: queries,
  data catalog, catalog search, autocompletion, `--read-only`, connection
  modes, attached databases, extensions, init scripts, transaction modes and
  query cancellation.
- Configuration in `harlequin.toml` profiles, like any other adapter.
- Works with your `~/.ssh/config`: host aliases, keys, `ProxyJump`,
  `ControlMaster`.
- Works with `hsql`, Harlequin's non-interactive CLI.

## Requirements

- Harlequin 2.18 or later, on Python 3.10 or later.
- The `ssh` client on your `PATH`.
- On the remote host: an SSH server, `python3` 3.8 or later with its standard
  `sqlite3` module, and a POSIX shell (sh, bash, zsh, dash...).
- Authentication that needs no prompt: a key without a passphrase, an
  `ssh-agent`, or an open `ControlMaster` connection. Harlequin owns the
  terminal, so `ssh` cannot ask you for anything.

## Installation

With [uv](https://docs.astral.sh/uv/), install Harlequin together with the
adapter (add your other adapters with more `--with` options):

```bash
uv tool install harlequin --with harlequin-sqlite-ssh
```

With pip, in the environment where Harlequin is installed:

```bash
pip install harlequin-sqlite-ssh
```

Check that Harlequin sees it: `harlequin --version` lists `sqlite-ssh` among
the installed adapters.

## Quick start

1. Check that SSH works without a prompt:

   ```bash
   ssh -o BatchMode=yes deploy@db.example.com python3 --version
   ```

2. Open the database:

   ```bash
   harlequin -a sqlite-ssh ssh://deploy@db.example.com/srv/app/app.db
   ```

3. Or save it as a profile in `harlequin.toml`:

   ```toml
   [profiles.app-prod]
   adapter = "sqlite-ssh"
   conn_str = ["ssh://deploy@db.example.com/srv/app/app.db"]
   read_only = true
   ```

   and run `harlequin -P app-prod`.

## Connection strings

| Connection string | Opens |
|---|---|
| `app.db`, `/srv/app.db`, `./host:file.db` | a local file |
| `:memory:`, `file:app.db?mode=ro` | a local in-memory database, a local SQLite URI |
| `ssh://[user@]host[:port]/srv/app.db` | `/srv/app.db` on `host` |
| `ssh://host/~/app.db` | `app.db` in the remote home directory |
| `[user@]host:/srv/app.db` | `/srv/app.db` on `host` (scp style) |
| `host:app.db` | `app.db` in the remote home directory |
| `host:file:/srv/app.db?mode=ro` | a SQLite URI, on `host` |

`host` may be an alias from `~/.ssh/config`. Several databases can be opened
in one session (the first is `main`, the others are attached), as long as they
are all local or all on the same host.

## Options

Every option of the `sqlite` adapter works the same way (`--read-only`,
`--mode`, `--init-path`, `--extension`...). Three options are added:

| CLI option | `harlequin.toml` key | Default | Meaning |
|---|---|---|---|
| `--remote-python` | `remote_python` | `python3` | The Python to run on the remote host |
| `--remote-ssh-option` (repeatable) | `remote_ssh_option` (list) | none | `ssh -o` options, e.g. `IdentityFile=~/.ssh/id_db` |
| `--remote-timeout` | `remote_timeout` | `60` | Seconds to wait for the connection |

They are named `remote_*` because Harlequin reserves the `ssh_*` keys for
its own SSH tunnels, which serve network databases and do not apply here.

## Documentation

- [User guide](docs/en/user-guide.md): configuration, authentication,
  security, troubleshooting, and how it works.
- [Guide utilisateur (français)](docs/fr/guide-utilisateur.md).

## Development

```bash
uv sync
make check          # ruff, mypy, unit tests
make e2e            # end-to-end tests over ssh to localhost
make agent-compat   # unit tests with the remote agent on Python 3.8
```

Releasing: run the "Create Release Branch" workflow with the new version,
merge the pull request it prepares, tag the merge commit `vX.Y.Z`, then run
`gh workflow run publish.yml --ref main -f tag=vX.Y.Z` and approve the
`publish` environment.

## License

MIT
