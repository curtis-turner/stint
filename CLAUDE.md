# stint

## Live tenant operations

- The `.stint/verify.env` tenant is the user's paid Jira Cloud org.
  Automation rule EXECUTIONS consume the org's paid steps allowance.
- Rule create/delete, field create/delete, and other REST reads/writes
  do not bill; only rule runs do. Still: ask the user before running any
  probe or live gate that executes rules (`scripts/probe_*.py` live
  modes, `scripts/live_gate_*.py` phases 3+) on their tenant.
- Offline tests and `--shapes-only` probe modes (create DISABLED, echo,
  delete, never executed) are always fine without asking.

## Package management

Use uv for all Python operations in this project.

- Install dependencies: `uv add <package>`
- Remove dependencies: `uv remove <package>`
- Run scripts and tools: `uv run <command>`
- Sync environment: `uv sync`
- Never use pip, pip install, or bare python/pytest/ruff

## Testing

- Run tests: `uv run pytest -m "not integration"`
- Coverage gate: `uv run pytest --strict-config --strict-markers -m "not integration" --cov=stint --cov-branch --cov-report=term-missing --cov-fail-under=100`
- Live Jira tests: `uv run pytest -m integration tests/integration` when `STINT_JIRA_URL`, `STINT_JIRA_EMAIL`, and `STINT_JIRA_TOKEN` are set. Skip unless those credentials are already available. Never print them.
- Install the commit hook once: `uv run prek install`. A commit that changes `stint/`, `tests/`, or `pyproject.toml` runs that coverage gate and fails below 100%.
- Write tests in `tests/` following pytest conventions
- Import from the installed package: `from stint import Project`

## Code quality

- Format: `uv run ruff format .`
- Lint: `uv run ruff check --fix .`
- Typecheck: `uv run ty check`
- Ruff config lives in pyproject.toml
