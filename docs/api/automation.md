# Automation rules: `stint.schema.automation`

Declarations for Jira Automation rules and rule schemes. A project binds one
scheme with `Project.__automation_rule_scheme__`; every rule in it is scoped
to the bound projects (one multi-project scope, never copies). Rules are
reflected, diffed, applied, and recorded in state by uuid.

Two declarations:

- `AutomationRule` — a rule whose payload comes from a JSON file (the
  Automation UI's `GET rule/{uuid}` export), with tenant ids replaced by
  `{{stint.*}}` references that stint substitutes at apply time.
- `ControlFieldGuard` — the detect-and-revert rule generated from the
  schema's guarded fields and allowed writers. One rule per guarded field
  (`fieldChange` carries only the first changed value), and every guarded
  field must sit on the issue's Edit screen (Automation's Edit issue
  action honors it). The enforcement layer the screen lock cannot provide
  (the REST API ignores screens on edit since the
  override-screen-security deprecation, JRACLOUD-98054).
  `on_violation` may include `notify` (email `notify_to`: `initiator`,
  `assignee`, `reporter`, or an address) and `webhook` (`webhook_url`,
  an http(s) URL). Both actions were accepted live as DISABLED creates.

**The escape hatch is capture, not authoring.** The payload file is an
export of a rule the Automation UI built — edit it, never write one from
scratch. stint validates the refs and owns the lifecycle (adopt, diff,
update, state, delete), but the component internals are not typed or
validated: a malformed component either fails at create with Jira's 400
or — worse — saves ENABLED and silently never executes (measured: the
`advancedFields` form carrying a smart value). The working recipe: build
the rule once in the Automation UI, verify it runs (trip it, check the
audit log), export, replace tenant ids with `{{stint.*}}` refs, declare,
and let the diff keep it converged. Prefer `ControlFieldGuard` for the
detect-and-revert case — it is generated, typed, and verified. Typed
builders for the common component shapes are a tracked follow-up
([#65](https://github.com/curtis-turner/stint/issues/65)).

Both project styles are supported. The rules are tenant objects scoped by
project id, so a team-managed project binds the same scheme and reconciles
through the team-managed apply path (`stint apply --dialect jira_cloud_tmp`)
with the same cores. Team-managed guards declare `fields=` explicitly (no
screens to derive control fields from) and allow-list users/groups only
(team-managed projects have no classic project roles).

See the [Schema guide](../guides/schema.md#automation-rules-and-the-control-field-guard)
for the full walkthrough and the
[Locking guide](../guides/locking.md) for the threat model.

::: stint.schema.automation
