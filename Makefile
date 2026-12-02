.PHONY: check
check:
	uv run ruff format .
	uv run ruff check . --fix
	uv run mypy
	uv run pytest

# End-to-end tests: needs an sshd on this machine that accepts your key
# without a prompt (`ssh -o BatchMode=yes localhost true` must succeed).
.PHONY: e2e
e2e:
	HARLEQUIN_SQLITE_SSH_TEST_HOST=localhost uv run pytest -m ssh

# The agent must run on the oldest Python a remote host may have.
.PHONY: agent-compat
agent-compat:
	uv python install 3.8
	HARLEQUIN_SQLITE_SSH_TEST_AGENT_PYTHON="$$(uv python find 3.8)" uv run pytest

.PHONY: serve
serve:
	uv run harlequin -P None -a sqlite-ssh
