# harlequin-sqlite-ssh CHANGELOG

All notable changes to this project will be documented in this file.

## [Unreleased]

## [0.1.1] - 2026-12-23

## [0.1.0] - 2026-12-02

- First release: the `sqlite-ssh` adapter opens SQLite databases on this machine, exactly like Harlequin's own `sqlite` adapter, or on a remote host over SSH (`ssh://[user@]host[:port]/path` or `[user@]host:path`).
- Remote databases support every feature of the local adapter: queries, catalog, catalog search, completions, read-only mode, connection modes, attached databases, extensions, init scripts, transaction modes, and query cancellation.
- Adds the `remote-python`, `remote-ssh-option` and `remote-timeout` options, configurable in `harlequin.toml` profiles as `remote_python`, `remote_ssh_option` and `remote_timeout`.
- Nothing is installed on the remote host: it needs `python3` (3.8 or later) and an SSH server.

[unreleased]: https://github.com/lexo13/harlequin-sqlite-ssh/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/lexo13/harlequin-sqlite-ssh/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/lexo13/harlequin-sqlite-ssh/compare/f8aaf1d26baeda166b3dc609144a1fee848e95e5...v0.1.0
