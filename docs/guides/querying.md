# Querying and writing (the ORM)

The **data plane** reads and writes *issues* using the same model classes declared in the [schema plane](schema.md). Sessions are introduced through an [`Engine`](../api/engine.md) plus a loaded [`StateFile`](../api/state.md); the state's alias → id maps are what translate model attributes into `cf[<id>]` payloads and `where` clauses into JQL.

!!! note "Team-managed projects"
    Schema apply for a team-managed project stays on the experimental `jira_cloud_tmp` dialect. Session still uses `create_engine` and the public issue API. Custom-field ids for those projects live in `state.tmp_projects[key].fields`, recorded by `stint apply` or `stint stamp` for that project. `state.custom_fields` remains the company-managed map. The same alias in two team-managed projects can have different ids; a query that spans both projects raises when those ids differ.

## Sessions

Sync and async flavours share the same surface; async adds `await`:

```python
from stint.query import AsyncSession, Session

async with AsyncSession(engine, state) as session:  # or Session(...)
    ...
```

Both provide an **identity map** (one instance per row per session) and **dirty tracking** (an update sends only changed fields). `commit()` returns— or raises —a [`CommitResult`](../api/query.md) batch.

## Creating

```python
bug = Bug(summary="Crash on save", severity="S1")
session.add(bug)  # project inferred if Bug belongs to exactly one
session.add(bug, project="SEC")  # or pass the key explicitly

results = await session.commit()
print(bug.key)  # populated after a successful insert,
# e.g.  PLAT-1234
```

One pending insert still posts `POST /rest/api/3/issue`. Two or more pending inserts in the same `commit()` go to `POST /rest/api/3/issue/bulk`, 50 issues per call.

!!! note "reporter and creator on create"
    Create payloads omit `reporter`: Jira derives it from the API token's identity, and sending it on create 400s. If the instance has a `reporter`, the same `commit()` PUTs it after the insert. `creator` is derived the same way and is never accepted on create or update, so the write path drops it. The ORM write path takes a raw `accountId` for `reporter`/`assignee` on Cloud.

## Reading one issue

```python
first = await session.get(Bug, "PLAT-1234", fresh=True)  # Session.get(..., fresh=True) too
```

`get()` hydrates custom fields through the state maps (your typed attributes land as their declared Python types). By default hits are served from the identity map; `fresh=True` bypasses it — needed whenever Jira-side security or drift might make the served identity stale, e.g. right after an insert under an issue-security scheme that hides the issue.

## Querying with JQL

`select(Bug)` begins a buildable query; run it with `session.scalars()`:

```python
from stint.query import or_, select

s1_bugs = await session.scalars(select(Bug).where(Bug.c.severity == "S1").order_by(Bug.c.created, "DESC").limit(10))
```

`Model.c.<attr>` gives a [`Column`](../api/query.md) supporting the comparison operators plus `in_`, `not_in`, `contains`, `is_null`, `is_not_null`. Predicates combine with `and_` / `or_` / `not_` (or the operators `&`, `|`, `~`):

```python
urgent = select(Bug).where(
    or_(
        Bug.c.severity.in_(["S1", "S2"]),
        and_(Bug.c.root_cause.is_not_null(), not_(Bug.c.severity == "S4")),
    )
)
```

Use `stmt.compile(state)` to peek at the rendered JQL (`cf[10042] = "S1"`).

!!! note "How attributes compile to JQL"
    Jira validates operators against the field's **type**, and JQL field
    names differ from Jira's field ids in a few places (live-verified
    2026-12-11 against `/rest/api/3/jql/parse`). stint's compiler handles
    both for you:

    - System attributes map to their JQL names: `fix_versions` →
      `fixVersion`, `components` → `component`, `versions` /
      `affects_versions` → `affectedVersion`, `duedate` → `due`,
      `status_category` → `statusCategory`. (`time_tracking` has no JQL
      equivalent and raises at compile instead of emitting invalid JQL.)
    - Text fields — `summary`, `description`, `environment`, and
      Text/TextArea/ReadOnly custom fields — only support `~` / `!~` /
      `IS` in JQL (`= "boom"` is "not supported by the field"). `==` and
      `in_` search with escaped `~` (contains), then `session.scalars()`
      keeps rows whose hydrated text equals the value. `!=` and `not_in`
      cannot use `!~` (that means "does not contain"), so search uses the
      other filters and `scalars()` drops exact matches. Lucene specials
      in a `~` operand (`+ - & | ! ( ) { } [ ] ^ " ~ * ? \ :`) are
      escaped. `contains()` is the explicit Lucene form and is not
      post-filtered.
    - Cascading selects only support `IN`/`NOT IN` with the
      `cascadeOption()` function: `location == ("USA", "New York")`
      compiles to `cf[N] in cascadeOption("USA", "New York")`, a bare
      string matches the parent tier (`cascadeOption("USA")` — any or no
      child), `is_null()` / `is_not_null()` use `cascadeOption(none)`,
      and other comparison operators raise at compile time.
    - Datetime values compile to Jira's `yyyy/MM/dd HH:mm` form
      (`created > "2026/01/02 03:04"`). Date values keep `YYYY-MM-DD`.
    - User fields (`assignee`, `reporter`, `creator`, and custom
      `UserField`/`MultiUserField` attributes) match by accountId on
      Cloud. `session.scalars()` resolves emails before search.
      `compile()` raises if a user-field email is still unresolved.
    - Everything else (selects, pickers, labels, dates, numbers, users)
      keeps the operator you wrote.


## Updating and deleting

```python
bug.severity = "S2"
await session.commit()  # PUT carries only `severity`

session.delete(bug)
await session.commit()
```

Updates and deletes in one `commit()` run together, in bounded waves, instead of one request after another.

## Partial commits: the honest failure mode

Jira admin operations are not transactional, and the issue write path commits a **batch** of operations at once. If *any* operation in a commit fails, stint raises [`PartialCommitError`](../api/exceptions.md) — **successful work is not rolled back** (there's no transaction to roll back to). The exception carries `results`, a `CommitResult` per operation:

```python
from stint.query.session import PartialCommitError

try:
    results = await session.commit()
except PartialCommitError as exc:
    for result in exc.results:
        if result.error is not None:
            print(f"{result.operation} FAILED: {result.error}")
    raise
```

Each result also names the operation kind and the affected instance. Failed inserts and deletes stay pending, so the next `commit()` retries them. Failed updates stay dirty and retry the same way. An instance staged for delete skips the update PUT.

## Workflow transitions

Status changes are not field writes; they move the issue through the project's workflow:

```python
bug = await session.get(Bug, "PLAT-123")
await session.transition(bug, to_status="Done", resolution="Fixed")
```

- `to_status=` is matched **case-insensitively** against the target status of each available transition. A raw transition id works too, via `transition_id=`.
- Transitioning to the issue's **current status is a no-op**, so a sync loop that re-derives the desired state every pass stays idempotent.
- `resolution=` and `fields={...}` (raw Jira JSON for transition-screen fields) ride in the same POST as the transition.
- When no transition leads to the requested status, stint raises [`TransitionError`](../api/exceptions.md) naming the statuses that ARE reachable.
- `available_transitions(issue)` lists what the workflow allows right now; each entry unpacks as `(id, name, to_status)`:

```python
for tid, name, to_status in await session.available_transitions(bug):
    print(tid, name, "->", to_status)
```

Models can declare the read-only `status_category` attribute alongside `status`. It is hydrated from the status payload's category (`"new"`, `"indeterminate"` or `"done"`), so callers can ask "is it done?" without hardcoding each workflow's status names:

```python
class Bug(IssueType):
    __alias__ = "bug"
    summary: str
    status: str | None = None
    status_category: str | None = None  # "new" / "indeterminate" / "done"


if bug.status_category == "done":
    ...
```

After a successful transition, a hydrated instance's `status`/`status_category` are refreshed in place and excluded from dirty tracking, so a later `commit()` does not PUT the old status back.

!!! warning "status is transition-only"
    Assigning `issue.status = "Done"` directly and committing raises a clear
    error instead of a per-issue 400: Jira cannot edit status via PUT. Move
    the issue through its workflow with `session.transition(issue,
    to_status="Done")` — which also re-baselines the dirty tracker.

## ReadOnlyField: hydrate-only

`ReadOnlyField` custom fields (Jira's *Text Field (read only)* type) are
declarable so `stint check`/reflect and hydration see them, but stint never
writes them: Jira rejects PUTs to the type even with the field on the edit
screen (live-verified 2026-12-12). Assigning one raises at commit build time
instead of 400ing per issue; the values are managed out-of-band (apps, CSV
import, database tooling).

## Comments

```python
await session.add_comment(bug, "Validation passed, upstream record is in sync.")
comments = await session.comments(bug)
await session.delete_comment(bug, comments[0].id)
```

- Plain-text bodies are wrapped in ADF on Cloud (reusing `stint.query.adf`); a dict body is taken as raw ADF and sent untouched.
- `comments()` paginates and renders every body to plain text (`Comment(id, author, created, body_text)`), so a sync loop can deduplicate: read first, only post when the message is not already there.

```python
existing = {c.body_text for c in await session.comments(bug)}
if "nag text" not in existing:
    await session.add_comment(bug, "nag text")
```

## Issue links

```python
await session.link(blocker, blocked, link_type="Blocks")  # outward/inward resolved for you
links = await session.links(bug)  # [IssueLink(id, type, direction, other_key)]
await session.unlink(links[0].id)
```

- Link types are addressed by name; `source` is the outward subject ("A blocks B"), `target` the inward object. Accepts instances or keys.
- **Creating a link that already exists (same type, same direction, same pair) is a no-op** — checked locally before the request, with a duplicate race tolerated server-side — so a sync loop can re-derive dependencies every pass.
- `links()` reads `fields.issuelinks` in one GET (never one request per link); `direction` is relative to the issue that was read.

## Attachments

```python
await session.attach(bug, "export.csv")  # path; name inferred
await session.attach(bug, raw_bytes, filename="export.csv")

files = await session.attachments(bug)  # [Attachment(id, filename, size, created)]
data = await session.download_attachment(files[0].id)
await session.delete_attachment(files[0].id)
```

- Uploads are multipart with the required `X-Atlassian-Token: no-check` header; size limits and server errors surface as `StintError` subclasses (e.g. a 413 arrives as `TransportError` with `status_code=413`).
- The regenerated-export pattern — delete the old copy, upload the new one — is a helper:

```python
await session.replace_attachment(bug, "export.csv")  # deletes same-named files, then uploads
```

## Changelog

```python
async for change in session.changelog(bug):
    print(change.created, change.author, change.field, change.from_value, "->", change.to_value)
```

- Paginates the changelog endpoint; one `ChangeItem(created, author, field, from_value, to_value)` per changed field per event.
- Custom field ids are mapped back to declared aliases where the state file knows them (`customfield_10044` -> `bug_severity`), so audit and migration exports speak the schema's language.
- `from_value`/`to_value` prefer the human-readable strings Jira records; a freshly-set value has `from_value=None`.

## System fields: duedate and parent

Beyond `summary`, `description`, `priority`, `reporter` and `assignee`, models can declare the typed system fields `duedate` and `parent`. `resolution`, `issuetype`, and `security` are sent as `{"name": ...}` objects. `created`, `updated`, and `status` hydrate on reads and are omitted from write payloads; move status with `session.transition()`.

```python
from datetime import date


class WorkItem(IssueType):
    __alias__ = "workitem"
    summary: str
    duedate: date | None = None  # system "duedate", sent as YYYY-MM-DD


class FollowUp(IssueType):  # a sub-task type
    __alias__ = "followup"
    __subtask__ = True
    summary: str
    parent: str | None = None  # parent issue key, e.g. "PLAT-9"
```

Behavior:

- `duedate` is sent as `YYYY-MM-DD`; a datetime value uses its calendar date. Setting it to `None` on update clears it (sends `null`), and it's queryable in JQL.
- DateTime custom fields are written as UTC `YYYY-MM-DDTHH:MM:SS.sss+0000`. A naive datetime is treated as UTC.
- `parent` is sent as `{"key": ...}` and hydrated back as the parent's key. It also works for moving a sub-task to a new parent on update.
- A model with `__subtask__ = True` must carry a `parent` on insert; stint raises a `ConfigurationError` before the request is sent. Types without the flag treat `parent` as an ordinary optional field.

## Other system fields: the passthrough

The payload and hydration layers pass any unrecognized attribute name through to Jira as a system field of the same name. Fields stint knows the JSON shapes of are translated (selects, users, dates, parent, ...); bare-scalar system fields such as `environment` work as plain attributes without needing a stint release:

```python
class Patch(IssueType):
    __alias__ = "patch"
    summary: str
    environment: str | None = None  # sent as-is, read back as-is
```

Object-shaped system fields (`components`, `fixVersions`) also pass through, but the caller supplies the raw Jira JSON shape (e.g. `[{"name": "Backend"}]`) and gets it back the same way; those may gain typed support later. Check the create/update screen carries the field, or Jira will reject the request.

## Users by email

The service knows people by email; Jira Cloud wants accountIds. On commit, stint resolves email values in user-typed fields — `assignee`, `reporter`, `creator`, and custom `UserField`/`MultiUserField` attributes — through the same user-search resolver the schema plane uses:

```python
session.add(WorkItem(summary="...", assignee="someone@example.com"))
await session.commit()  # sent as {"accountId": "..."}
```

- **One lookup per email per engine** (cached), no matter how many issues or fields name the same person. Raw accountIds pass through untouched. `session.scalars()` uses the same resolver for user-field filters.
- **No silent drops**: an email that matches no active user, or more than one without an exact match, fails the commit for that issue with an error naming the field and email — surfaced through `PartialCommitError` like every other per-issue write failure.
- After the write the instance carries the accountId, the same shape hydration fills, so read-modify-write comparisons don't flap.

## Descriptions: Atlassian Document Format

Jira descriptions (and `environment`) are ADF documents on Cloud, not plain text. Plain strings are wrapped automatically on write (`"First line\nSecond line"` becomes paragraphs with `hardBreak` line breaks) and parsed back to text on read. A `str` attribute is all you need for text:

```python
bug.description = "First line\n\nSecond paragraph"
```

For rich content, type the attribute `str | dict`, build ADF nodes with the helpers in [`stint.adf`](../api/query.md), and assign the document — a dict value is sent as raw ADF untouched:

```python
from stint import adf

bug.description = adf.doc(
    adf.heading(2, "Repro"),
    adf.bullet_list("step one", "step two"),
    adf.paragraph("Fails on ", adf.bold("every"), adf.link(" attempt", "https://...")),
)
```

Marks available: `adf.bold`, `adf.italic`, `adf.code`, `adf.strike`, `adf.link`; blocks: `adf.paragraph`, `adf.heading`, `adf.bullet_list`, `adf.ordered_list`, `adf.code_block`. Comments accept the same: a `str` body wraps to ADF on Cloud, a `dict` body is sent as raw ADF.

Reading rich content back: `adf.parse_text` flattens to plain text (headings get `#` prefixes, list items get `-`/`1.` markers, table rows join with ` | `, links render as `text (href)`), so the model's `str` attributes stay comparable for read-modify-write. When the flattening is not enough — original ADF nodes, changelog, plugin fields — `session.get_raw(key)` returns the untouched issue JSON.

A runnable ADF walkthrough lives in [`examples/adf/`](https://github.com/curtis-turner/stint/tree/main/examples/adf), including round-tripping generated ADF JSON.

## Sync vs async

| | `Session` | `AsyncSession` |
|---|---|---|
| Query | `session.scalars(select(Bug).where(...))` | `await session.scalars(...)` |
| `get` | `session.get(Bug, key, fresh=True)` | `await session.get(...)` |
| `get_raw` | `session.get_raw(key)` | `await session.get_raw(...)` |
| `add` / `delete` | same | same |
| `commit` | `session.commit()` | `await session.commit()` |
| Transitions | `session.transition(bug, to_status="Done")` | `await session.transition(...)` |
| Comments | `session.add_comment(bug, "...")` | `await session.add_comment(...)` |
| Changelog | `session.changelog(bug)` (list) | `async for change in session.changelog(...)` |
| Attachments | `session.attach(bug, "export.csv")` | `await session.attach(...)` |
| Links | `session.link(a, b, link_type="Blocks")` | `await session.link(...)` |
| Context manager | `with` | `async with` |
