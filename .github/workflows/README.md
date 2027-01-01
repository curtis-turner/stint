# CI/CD workflows

## `ci.yml`

Runs on every push to `main` and every pull request. The token is
`contents: read`. Workflow concurrency is per ref: in-progress runs on
`main` are left alone; pull request runs cancel when a newer commit
lands. `jira-integration` uses a separate repository-wide group, so
only one live suite talks to Jira at a time. That live job is not
cancelled mid-run.

Jobs:

- `test` across Python 3.11, 3.12, 3.13, 3.14, and 3.15:
  - `uv sync --locked --all-extras --dev`
  - `ruff format --check .`
  - `ruff check .`
  - `ty check`
  - `pytest -m "not integration"` with the 100% branch-coverage gate
- `floors` on Python 3.11: install every direct dependency at its
  lowest declared version, then run the same pytest coverage gate
- `jira-credentials`: records whether `STINT_JIRA_URL`,
  `STINT_JIRA_EMAIL`, and `STINT_JIRA_TOKEN` are present. GitHub does
  not allow the `secrets` context in `jobs.<job_id>.if`, so this job
  maps the secrets into env and exposes an `available` output.
- `jira-integration` on Python 3.13: live Jira Cloud checks. The job
  runs only when `jira-credentials` reports the three secrets present.
  Fork pull requests never receive those secrets, so the job skips and
  the unit matrix stays green. The job waits on the repository-wide
  `jira-integration` concurrency group so a `main` run and a pull
  request cannot share the tenant. A running live suite is left to
  finish.

`scripts/test-all.sh` reproduces the pytest matrix locally.

### Jira integration secrets

Add these as repository secrets (**Settings → Secrets and variables →
Actions**). Do not commit them.

| Secret | Required | Value |
| --- | --- | --- |
| `STINT_JIRA_URL` | yes | Cloud site URL, e.g. `https://example.atlassian.net` |
| `STINT_JIRA_EMAIL` | yes | Service-account email |
| `STINT_JIRA_TOKEN` | yes | Service-account API token |

The live tests authenticate, read `/myself` and `/serverInfo`, search
projects, run a bounded JQL query, and reject a bad token. They then
create a throwaway company-managed project and apply a schema covering
the field types and schema objects the tenant allows, including
options, workflows, permissions, security, roles, and a disabled
automation guard when the plan supports them. After upgrade they run
`validate`, `doctor`, `check`, `stamp`, `reflect`, `current`,
`history`, and `downgrade`, call `Engine.check`, `Engine.reflect`, and
`Engine.audit_control_fields`, and exercise ORM sessions: `select`,
writes, transitions, comments, attachments, links, changelog, and
bulk create. They do the same data-plane checks on a throwaway
team-managed project with `stint apply`. Cleanup runs even when a step
fails. They never enable or execute automation rules. If the tenant
or plan cannot support a surface, the suite records that limit and
covers what it can.

Locally:

```bash
export STINT_JIRA_URL=https://example.atlassian.net
export STINT_JIRA_EMAIL=bot@example.com
export STINT_JIRA_TOKEN=...
uv run pytest --strict-config --strict-markers -m integration tests/integration
```

## `docs.yml`

Runs on pull requests and on push to `main`:

- `uv sync --group docs`
- `mkdocs build --strict`

Pages deploy runs only after a merge to `main`.

## `publish.yml`

Runs when a GitHub **release** is published. The `gate` job reuses
`ci.yml` (the 3.11–3.15 matrix and `floors`) against the tagged commit,
then the workflow builds once and routes by channel:

1. `classify` — decides the channel. A release is a **pre-release** when its
   tag carries a PEP 440 pre-release/dev marker (`a1`, `b2`, `rc1`, `.dev3`)
   **or** the GitHub "Set as a pre-release" checkbox is ticked.
2. `build` — checks that the tag matches `pyproject.toml`,
   `stint/__init__.py`, and `uv.lock`, then `uv build` produces the sdist
   and wheel.
3. `testpypi` — runs **only for pre-releases**. A dry run to validate the
   publish path before cutting a prod release.
4. `pypi` — runs **only for final releases**. Publishes to PyPI prod.

`testpypi` and `pypi` are mutually exclusive: a single release goes to exactly
one index. Validate on TestPyPI with an alpha tag, then cut a final tag for
prod.

Both uploads use OIDC **trusted publishing** (`uv publish --trusted-publishing
always`). No API tokens are stored anywhere.

`--check-url` makes each upload skip files already present on the index, so a
re-run on an existing version is a no-op instead of a hard failure.

## One-time setup (required before the first release)

The workflow cannot configure these itself.

### 1. Register the trusted publisher on each index

On **TestPyPI** (https://test.pypi.org/manage/account/publishing/) and again on
**PyPI** (https://pypi.org/manage/account/publishing/), add a GitHub
trusted publisher with:

| Field            | Value         |
| ---------------- | ------------- |
| PyPI project     | `stint`       |
| Owner            | `curtis-turner` |
| Repository       | `stint`       |
| Workflow name    | `publish.yml` |
| Environment      | `testpypi` (on TestPyPI) / `pypi` (on PyPI) |

If the project does not exist on the index yet, register it as a *pending*
publisher — the first successful upload creates it.

### 2. Create the GitHub environments

In **Settings → Environments**, create `testpypi` and `pypi`. The environment
names must match the values registered above and in `publish.yml`.

Recommended: add a **required reviewer** protection rule to the `pypi`
environment. Prod then waits for a manual approval after TestPyPI succeeds,
giving you a chance to verify the TestPyPI upload first.

## Cutting a release

**Dry run on TestPyPI** (pre-release):

1. Bump the version in `pyproject.toml`, `stint/__init__.py` (`__version__`), and `uv.lock` to a pre-release (e.g. `0.2.0a1`), and update `CHANGELOG.md`.
2. Publish a GitHub release for that tag with **"Set as a pre-release"**
   ticked (the PEP 440 marker alone also triggers it).
3. The pipeline builds and publishes to TestPyPI only.

**Prod release** (final):

1. Bump the version in `pyproject.toml`, `stint/__init__.py` (`__version__`), and `uv.lock` to a final version (e.g. `0.2.0`), and update `CHANGELOG.md`.
2. Publish a GitHub release for that tag as a normal (non-pre-release) release.
3. The pipeline builds and publishes to PyPI prod (after approval, if the
   `pypi` environment has a required-reviewer rule).
