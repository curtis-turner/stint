# Permissions: what the service account needs

stint separates what its **data plane** needs (project permissions only)
from what its **configuration plane** needs (the Administer Jira global
permission). A service account doing inserts, updates, transitions,
comments, attachments and links never needs to be a Jira admin — and
`stint check` still works for it, in degraded form (see below).

Use this page to write the exact permission ask for your IT team. To
verify a token against a live tenant before the first run, use
`stint doctor` — it prints which of the operations below the
authenticated account can actually do.

```
stint doctor --schema examples.company_managed.platform --env devel
```

## The data plane: project permissions only

Every issue-level operation (the ORM/`Session` surface and
`engine.audit_control_fields`) sits on project permissions for the
project the issues live in. No global permissions.

| Operation | Project permission(s) | Endpoints |
|---|---|---|
| Query issues (scalars, filters, audit scans) | Browse projects | `POST /rest/api/3/search/jql` |
| Insert issues | Browse projects + Create issues | `POST /rest/api/3/issue`, or `POST /rest/api/3/issue/bulk` when `commit()` has two or more pending inserts |
| Update issues | Browse projects + Edit issues | `PUT /rest/api/3/issue/{key}` |
| Transition issues | Browse projects + Transition issues | `POST /rest/api/3/issue/{key}/transitions` |
| Add comments | Browse projects + Add comments | `POST /rest/api/3/issue/{key}/comment` |
| Attach files | Browse projects + Create attachments | `POST /rest/api/3/issue/{key}/attachments` |
| Download attachments | Browse projects | `GET /rest/api/3/attachment/content/{id}` |
| Link issues | Browse projects on both projects + Link issues | `POST /rest/api/3/issueLink` |
| Delete issues | Browse projects + Delete issues | `DELETE /rest/api/3/issue/{key}` |
| Read the changelog (audit) | Browse projects | `GET /rest/api/3/issue/{key}/changelog` |

Two caveats the permission list cannot express:

- **Issue-level security**: when the project's security scheme is in
  play, the actor also needs the issue-level security permission to see
  (and therefore edit/transition) an issue.
- **Transition-level conditions**: Transition issues lets the actor call
  the transition endpoint; validators and workflow restrict rules can
  still deny a specific transition. The workflow lockout evaluation in
  `stint check` exists precisely to catch that before it strands the
  service account.

## User resolution: the silent one

Resolving emails to accountIds (role actors, permission-scheme holders,
security-level members, guard actors) uses:

| Operation | Permission | Endpoints |
|---|---|---|
| Resolve a user by email | **Browse users and groups** (global) | `GET /rest/api/3/user/search` |
| Find the Automation for Jira actor | **Browse users and groups** (global) | `GET /rest/api/3/user/search` |
| Resolve a user's groups | **Browse users and groups** (global) | `GET /rest/api/3/user?accountId=...&expand=groups` |
| Resolve group names to ids | **Browse users and groups** (global) | `GET /rest/api/3/group/bulk` |

This is the failure mode to know about: without Browse users and
groups, these endpoints answer **200 with an empty list** — not 403.
User resolution then fails with "no such user", which reads like a data
problem, not a permission one. `stint doctor` checks this permission
explicitly for exactly that reason.

## The configuration plane: Administer Jira

Reading tenant structure (`stint reflect`, `stint stamp`, the full
`stint check`, `revision --autogenerate`) and every configuration write
(`stint upgrade`, `stint downgrade`) needs the **Administer Jira**
global permission. A few notable exceptions inside reflection:

| Endpoint | Permission |
|---|---|
| `GET /field/search` | Access to Jira only |
| `GET /issuetype` | None |
| `GET /project/search` | Browse projects (results filtered to them) |
| `GET /permissionscheme` (+ by id) | Access to Jira only |
| `GET /screens`, `/screens/{id}/tabs`, `/tabs/{tabId}/fields` | Administer Jira |
| `GET /screenscheme` | Administer Jira |
| `GET /issuetypescheme`, `/mapping`, `/project` | Administer Jira |
| `GET /issuetypescreenscheme`, `/mapping`, `/project` | Administer Jira |
| `GET /fieldconfiguration*`, `/fieldconfigurationscheme*` | Administer Jira |
| `GET /config/fieldschemes*` (v2 Field Schemes) | Administer Jira |
| `GET /field/{id}/context`, `.../context/{id}/option` | Administer Jira |
| `GET /issuesecurityschemes`, `/level/member` | Administer Jira |
| `GET /role` (all project roles) | Administer Jira |
| `GET /workflows/search`, `/workflowscheme`, `/workflowscheme/project` | Administer Jira |
| `GET /project/{id}/role`, `/{roleId}` | Administer projects OR Administer Jira |
| `GET /project/{id}/permissionscheme` | Administer projects OR Administer Jira |
| `GET /project/{id}` (existence, lead) | Browse projects |

All configuration **writes** (fields, screens, schemes, workflows,
projects, permission grants) require Administer Jira; the migration
write surface is the same for `upgrade` and `downgrade`.

## Automation rules

The rule-management API (`api.atlassian.com/automation/public/jira/...`)
is a separate host with its own authorization model:

- Atlassian documents product-level permission checks ("for many APIs
  this will require being a site- or container-level admin"); there is
  no permission key to request — the account must be able to manage
  rules in the product.
- OAuth2 apps cannot access it; API-token (or browser session) auth
  works.
- Reading rules degrades: when the account cannot read them, reflect
  warns and returns an empty rule map instead of failing.
- The rule API is only called when the schema declares automation rules
  (guards). A schema without guards never touches it.

## `stint check` without admin: the degraded check

`stint check`'s tenant-wide snapshot needs Administer Jira. A token
without it does not fail — it degrades:

- **Still verified** (the insert-critical contract, from createmeta,
  which needs only Create issues + Browse projects): each declared
  issuetype is on the project, and every declared field is on the create
  screen.
- **Not verified** (reported as info, never as drift): option
  membership, screen/scheme/permission/security bindings, role
  memberships, guard rule health, and the workflow lockout evaluation.

This keeps the guarantee sharp: a finding the token could not verify is
never reported as an error, so a degraded `OK` still means "inserts will
not 400 because of a missing field or issuetype".

## `stint doctor`

`stint doctor` derives its verdicts from the matrix above and verifies
them live with `GET /mypermissions` (global and per project), a project
read, and a rule-management probe — it never writes anything:

```
ok: insert issues  [Session commit (new objects)]
denied: reflect tenant structure (...)  [stint reflect, stamp, full check, ...]
    need: Administer Jira (global permission)
```

Exit code is 0 when the probes complete (denials are findings, not
failures); 1 only when identity/connection fails, since no verdict can
be trusted without it.
