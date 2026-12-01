# Company-managed (CMP) walkthrough

A runnable walkthrough against a real Jira Cloud tenant, using the
migration-based path. It uses the schema in [`platform_schema.py`](platform_schema.py):
one project (`PLAT`), a `Bug` issue type, a `Severity` select field, screens,
and the schemes that bind them.

Budget about 10 minutes. You need a Jira Cloud tenant where you are a site
admin, and an API token.

Commands below assume you cloned this repo, so they use `uv run stint`. If you
installed the package (`uv add stint` / `pip install stint`), drop the
`uv run` prefix. They also assume you're running from the repo root.

## 1. Install

```bash
uv sync
```

## 2. Validate the schema (no network)

```bash
uv run stint validate --schema examples/company_managed/platform_schema.py
```

Expect `OK: examples/company_managed/platform_schema.py is valid.` This runs every
schema-level check without touching Jira.

## 3. Point the example lead at a real user

`platform_schema.py` sets `__lead__ = "cturner@example.com"`. stint resolves that email
to a Jira account id at apply time, so it must be a real user on your tenant.
Edit the line to your own account email.

## 4. Configure the connection

```bash
mkdir -p .stint
cp examples/company_managed/devel.env.example.yaml .stint/devel.yaml
```

Edit `.stint/devel.yaml` and set `url` to your tenant
(`jira_cloud+https://YOURSITE.atlassian.net`). Then export the two secrets:

```bash
export STINT_USER='you@example.com'   # your Jira Cloud account email
export STINT_TOKEN='...'              # https://id.atlassian.com/manage-profile/security/api-tokens
```

`.stint/` is gitignored, and the token never lands in a file.

## 5. Adopt what already exists (brownfield)

Every Jira tenant ships built-in objects. `stamp` matches your schema against
the live tenant by name and records the matches in state, so the next step does
not try to recreate them:

```bash
uv run stint stamp \
    --schema examples/company_managed/platform_schema.py \
    --state examples/company_managed/devel.state \
    --env devel
```

Read the `matched` / `unmatched` lines. Unmatched objects are the ones stint
will create.

Starting from a truly empty tenant? Skip this step. The built-in `Bug` issue
type is adopted automatically on apply, so a greenfield run still works.

## 6. Generate a migration

```bash
uv run stint revision --autogenerate \
    --schema examples/company_managed/platform_schema.py \
    --state examples/company_managed/devel.state \
    --migrations-dir examples/company_managed/migrations \
    --env devel \
    -m "initial platform schema"
```

stint reflects the tenant, diffs it against the schema, and writes one migration
file with the ops needed to converge. If everything already matches, it prints
`no changes detected` and writes nothing.

## 7. Review the migration

```bash
ls examples/company_managed/migrations
```

Open the newest file. It is plain Python: an `upgrade()` of `op.*` calls and a
`downgrade()`. Nothing has touched Jira yet.

## 8. Apply it

```bash
uv run stint upgrade --env devel \
    --state examples/company_managed/devel.state \
    --migrations-dir examples/company_managed/migrations
```

Each op is idempotent and records its Jira id in
`examples/company_managed/devel.state`. A failed run is safe to re-run; it
resumes where it stopped.

## 9. The control-field guard (automation)

The schema also declares a `ControlFieldGuard` bound to the project with
`__automation_rule_scheme__`, guarding `Severity` with an explicit
`fields=` — and `Severity` sits ON the Edit screen: Automation's Edit
issue action only writes fields the issue's Edit screen exposes, so a
guard on a field off it cannot restore anything (measured live;
`stint validate` rejects it). The enforcement against other writers is
the PermissionScheme's narrow `EDIT_ISSUES` grant, plus the guard: an
Automation rule fires when `Severity` changes and puts the previous value
back if the writer is not in `allowed_writers` (the REST API ignores
screens on edit, so the guard — not the screen — is the control).

Before the guard can apply, the account stint authenticates as must be
exempt from it. The example allow-lists the group `stint-service-accounts`:
create that group in Jira (**Admin → User management → Groups**) and add
your `STINT_USER` account — or edit the guard's `allowed_writers` to
`User("you@example.com")` directly. Either way, applying a guard that would
revert the service's own writes refuses (the lockout guard).

The flow is unchanged from steps 6-8: `revision --autogenerate` picks the
guard up as `create_automation_rule` ops (plus the edit-screen change),
`upgrade` creates the real rule scoped to the project, and state records
its uuid. Re-runs diff clean. To see the guard work: change `Severity` on
any issue as a user *not* in `allowed_writers` — the value snaps back in
seconds and the issue gains a comment. Your own edits are left alone.

## 10. Inspect

```bash
uv run stint current --state examples/company_managed/devel.state
uv run stint history --migrations-dir examples/company_managed/migrations
```

`current` prints the applied revision; `history` lists the chain.

## 11. Create issues and query them (data plane)

The migration path manages the *structure*; the data plane (ORM) manages the
*content*. [`create_and_query_issues.py`](create_and_query_issues.py) proves
the full end-to-end flow against the `SEC` schema in
[`security_scheme.py`](security_scheme.py):

- construct `Bug(...)` instances as plain Pydantic objects and insert with
  `session.add()` + `await session.commit()`
- read one back with `session.get(Bug, "SEC-1")`, filtered reads with
  `select(Bug).where(Bug.c.severity == "S1")` (stint translates that to JQL
  `cf[...] = "S1"` using the state file's alias maps)
- change a field and commit — only the dirty field goes into the `PUT`
- delete the demo issues again at the end (pass `--keep` to leave them)

```bash
STINT_USER='...' STINT_TOKEN='...' \
uv run python examples/company_managed/create_and_query_issues.py
```

The script locates its own sibling schema (`security_scheme.py`) through stint's
schema loader, so it works from any directory — the state file default is
relative to the repo root, though; pass `--state` if you keep state elsewhere.
Prerequisite: the migration for `security_scheme.py`
(`SEC` project) is applied — the state file supplies the custom-field maps the
ORM reads and writes through.

## Reset the playground

`examples/company_managed/migrations/` and `examples/company_managed/*.state`
are gitignored scratch. Delete them to start over:

```bash
rm -rf examples/company_managed/migrations examples/company_managed/devel.state
```

This does not undo changes in Jira. To roll those back, downgrade to base
before deleting, or remove the objects in the Jira UI:

```bash
uv run stint downgrade --env devel \
    --state examples/company_managed/devel.state \
    --migrations-dir examples/company_managed/migrations \
    --revision base
```

## Troubleshooting

- **`missing required connection params`** — `url`/`auth` are unset. Check
  `.stint/devel.yaml` and that you passed `--env devel`.
- **Lead resolution fails with a permission error** — the token lacks "Browse
  users and groups". Grant it, or set `__lead__` to a raw account id.
- **`N pending migration(s) not yet applied`** — you ran autogenerate twice
  without applying. Run `upgrade` first, or pass `--force` to stack anyway.
- **A `create_*` op fails mid-migration** — Jira admin REST has no
  transactions. Fix the cause and re-run `upgrade`; completed ops are skipped.
