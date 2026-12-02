# harlequin-sqlite-ssh CHANGELOG

All notable changes to this project will be documented in this file.

## [Unreleased]

- First release: the `sqlite-ssh` adapter opens SQLite databases on this machine, exactly like Harlequin's own `sqlite` adapter, or on a remote host over SSH (`ssh://[user@]host[:port]/path` or `[user@]host:path`).
- Remote databases support every feature of the local adapter: queries, catalog, catalog search, completions, read-only mode, connection modes, attached databases, extensions, init scripts, transaction modes, and query cancellation.
- Adds the `remote-python`, `remote-ssh-option` and `remote-timeout` options, configurable in `harlequin.toml` profiles as `remote_python`, `remote_ssh_option` and `remote_timeout`.
- Nothing is installed on the remote host: it needs `python3` (3.8 or later) and an SSH server.
