# Team-managed projects

Team-managed (TMP) support is **opt-in and experimental**. The dialect
name is `jira_cloud_tmp`. Company-managed projects stay on `jira_cloud`
and never load this code.

Selecting the TMP dialect means accepting Atlassian's undocumented
internal admin APIs. Those APIs are unsupported, may change without
notice, and need maintenance when they do. A user who opts in accepts
that risk.

The runnable walkthrough is
[`examples/team_managed`](https://github.com/curtis-turner/stint/tree/main/examples/team_managed).
Schema apply uses [`stint apply`](cli.md), not the company-managed
migration commands.

## Why this path exists

The public REST API cannot author team-managed schema. Fields, work
types, and their layout are project-scoped and UI-gated. stint drives
the same internal surfaces the TMP admin UI uses, over the existing
email-and-token auth.

Those surfaces are:

| Surface | Used for |
|---|---|
| `POST /gateway/api/graphql` | Field create, edit, delete, and read |
| `/rest/internal/simplified/1.0/` | Work-type create and delete |
| `/rest/internal/1.0/issueLayouts` | Work-type layout writes |
| `/rest/gira/1/` | Issue-layout reads |

All four are undocumented. GraphQL mutations are `@optIn`-gated, which
is Atlassian reserving the right to change the shapes. stint owns
hand-written query documents, so a frontend persisted-query hash
rotation is not a breakage vector. A shape change on any of the four
surfaces still is.

## Isolation

The company-managed core has no compile-time or runtime dependency on
the TMP dialect.

- TMP lives in `stint.dialects.jira.tmp`.
- It is selected only by explicit opt-in (`jira_cloud_tmp` /
  `create_tmp_engine`). It is never auto-detected.
- A company-managed process never loads the internal-API code.
- If Atlassian changes a TMP shape, only TMP users are affected.

`TmpDialect` does not satisfy the company-managed dialect protocol. It
has its own `TmpEngine` entry point.

## Safeguards

These are required for shipping TMP support:

- **Opt-in and labeled experimental.** Constructing `TmpDialect` emits
  a `UserWarning`. TMP is never the silent default.
- **Capability probe before mutating.** On first use, stint checks that
  each surface still responds as captured. If a shape changed, the run
  stops with a clear error instead of writing against a moved endpoint.
- **Fail loud.** A changed internal API is a hard, explained error
  (`TmpApiError`), never a partial write to a live TMP project.
- **Honest docs.** Unsupported by Atlassian, may break on their
  deploys, requires maintenance when it does.

## Scope

In: projects (created in the Jira UI), work types, project-scoped
custom fields and select options, field-to-work-type association,
declared field order, and required flags.

Out: workflows, statuses, and transitions. Company-managed stint does
not manage those on TMP either. Cascading select is rejected at plan
time. Hidden fields are not a team-managed layout flag.

Work-type field order is the `IssueType` attribute order. Bind
`__field_configuration__` with a `required` list to mark layout fields
required. Team-managed projects do not create a Jira field
configuration object. Omit the field configuration to leave live
required flags unmanaged.

TMP writes have no downgrade. `stint apply --dry-run` is the preview.
`stint check --dialect jira_cloud_tmp --project-key KEY` is the read-only
drift check: it plans the same reconcile and reports every planned change
as an error. Field enumeration pages with `first`/`after`. Layout item
connections and `fieldOptions` reject cursor arguments, so a truncated
read still fails loud rather than writing a partial layout.
`--allow-delete` removes objects the schema no longer declares; it
still does not undo a previous apply.
