# CLI reference

`stint` exposes a single top-level command built on Cyclopts. Every command accepts the shared connection flags; `-h` on any shows full detail.

```console
$ stint --help
```

## Commands

| Command | What it does |
|---|---|
| `stint validate` | Run schema-level checks on a Python schema module. **No network calls.** |
| `stint doctor` | Read-only permission preflight: print which stint operations the authenticated account can do (verified live against `/mypermissions` and the rule API), so a permission gap surfaces before a run, not as a 403 mid-run. See [permissions](permissions.md). |
| `stint check` | Runtime schema check: compare declared projects against the live tenant (one reflect per run, plus createmeta per project, read-only). Nested reads cover state ids and declared names. Non-zero exit on errors. Degrades to createmeta-only when the token lacks Administer Jira. Team-managed: `--dialect jira_cloud_tmp --project-key KEY`. |
| `stint stamp` | Brownfield: populate the state file by matching schema declarations to *existing* Jira objects (read-only, no writes). Nested reads cover state ids and declared names. `--revision` must name a migration in `--migrations-dir`. |
| `stint reflect` | Reflect the whole tenant into a snapshot (`ServerInfoSnapshot`-shaped) and print it as YAML (default) or JSON. Useful for the [autogen](migrations.md) diff to work with. |
| `stint revision` | Create a new migration file: empty skeleton, `--merge` to join heads, or `--autogenerate` to diff the schema against a live environment. |
| `stint upgrade` | Apply pending migrations to an environment, in revision order. `--to <revision>` stops early. |
| `stint downgrade` | Roll back to a prior revision (`--revision base` = unwind everything). |
| `stint current` | Print the revision recorded in the state file. |
| `stint history` | List all migrations in revision order. |
| `stint apply` ⚠️ | Team-managed only (`jira_cloud_tmp` dialect): reflect the project, diff it against schema, show a terraform-style plan, confirm, apply. Flags: `--dry-run`, `--auto-approve`, `--allow-delete`. See [Team-managed projects](team-managed.md). |

## Shared flags

| Flag | Meaning |
|---|---|
| `--schema` | Schema module (dotted) or file path. |
| `--state` | Path to the state YAML. Default: `state/<env>.yaml` when `--env` is given; required otherwise (`stint current` also accepts a lone `state/*.yaml`). Contains no secrets, but identifies your tenant — keep it out of git. |
| `--env` | Environment name — resolves connection details from `~/.stint/envs/<env>.yaml`. |
| `--url` | Tenant URL, e.g. `jira_cloud+https://you.atlassian.net`. |
| `--auth` | `api-token`, `pat`, or `basic`. |
| `--token-env` / `--user-env` | Env-var names holding the token and username (default `STINT_TOKEN` / `STINT_USER`). |
| `--dialect` | Dialect override for the URL-less case. |
| `--no-verify-ssl` | Skip TLS verification (self-signed dev proxies). |
| `--force-unlock` | On `upgrade`, `downgrade`, `stamp`, and `apply`: break an existing `<state>.lock` before acquiring. Same-host stale locks (dead PID) are reclaimed without this flag. With `--tenant-lock`, also clears a stuck tenant lock. See [State and locking](state-and-locking.md). |
| `--tenant-lock` | On `upgrade`, `downgrade`, `stamp`, and `apply`: also take the optional tenant-side advisory lock (Jira issue-type property `stint.apply.lock`) so applies serialize across machines. Off by default. |

The migration commands (`revision`, `upgrade`, `downgrade`, `history`) and `stamp --revision` default `--migrations-dir` to `migrations/`.

## Environment files

So each developer and CI pipeline can point at its own tenant with one word, connection settings live in `~/.stint/envs/<env>.yaml`:

```yaml
# ~/.stint/envs/dev.yaml
url: jira_cloud+https://dev.atlassian.net
auth: api-token
# tokens still come from the environment, never from here
user_env: STINT_USER
token_env: STINT_TOKEN
```

Domain errors (`StintError` and subclasses) print as one clean line on stderr; unexpected bugs show a full traceback.

## Typical loop

```console
# development
$ export STINT_USER='you@example.com' STINT_TOKEN='...'
$ stint validate --schema schemas/platform.py
$ stint revision --autogenerate --schema schemas.platform --env dev -m "add severity"
$ stint upgrade --env dev

# CI on main (supported multi-writer pattern: one pipeline applies)
$ stint upgrade --env prod
```

## Runtime check (service startup)

`stint check` answers the question `stint validate` cannot: does the tenant STILL match the code, right now? It reflects the tenant once per run (plus the create-metadata endpoint for each declared project — nothing written). Nested reads — field contexts and options, screen tabs, project roles, permission bindings, and security-scheme members — cover state ids and declared names. Catalog listings stay tenant-wide. It reports:

- **errors** — a declared field or option is missing, an issuetype is gone or not on the project, a field is not on the create screen, a declared `Priority` or `Resolution` name is missing from the tenant catalog;
- **warnings** — extra options on the tenant, renamed issuetype/field descriptions.

```console
$ stint check --schema schemas/platform.py --state state/prod.yaml --env prod
PLAT: error: Bug.severity: option(s) ['S5'] missing from field 'Bug Severity' (customfield_10044); live options: ['S1', 'S2']
check failed: see errors above.
$ echo $?
1
```

The same call is available to a running service, so it can fail fast at startup instead of 400-ing mid-sync after someone edits the project in the UI:

```python
report = await engine.check(MyProject, state)
report.raise_for_errors()  # ConfigurationError naming every problem
```

Team-managed projects use the same command with `--dialect jira_cloud_tmp --project-key KEY`. That path reflects one project, plans the same reconcile `stint apply --dry-run` would print, and reports every planned change as an error. `--project-key` is required for the team-managed dialect and rejected for company-managed.
