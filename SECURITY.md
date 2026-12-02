# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately, through GitHub's
[private vulnerability reporting](https://github.com/lexo13/harlequin-sqlite-ssh/security/advisories/new),
not in a public issue.

Include what an attacker controls (a connection string, a `harlequin.toml`
profile, the remote host, the network...) and what they obtain. You will get
an answer within a week.

## Scope

This adapter runs `ssh` on your machine and a small Python agent on the
remote host. Its security model is described in the user guide:
[Security](docs/en/user-guide.md#7-security). In short:

- values that reach the `ssh` command line are validated, and options that
  run commands, weaken host key checking or use local sockets are refused;
- nothing the remote host sends is executed locally;
- the remote agent runs with the remote user's rights, in Python's isolated
  mode, and writes nothing but the database itself.

Harlequin trusts the configuration files it finds, including in the current
directory; these checks are a second line of defence, not a sandbox.

## Supported versions

Only the latest release receives security fixes.
