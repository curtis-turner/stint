# Write-trap research (tier-3 guards, live 2026-12-12)

Probe: `scripts/probe_write_traps.py`. Shape probes only — one throwaway
issue (created + deleted), one readonly custom field (created + deleted,
screen membership removed). No rule executions, nothing billed. Update-side
facts come from `GET /issue/KEY/editmeta` (free read) on SEC-31.

## Verdicts

| Trap | Live evidence | Guard implemented |
|---|---|---|
| `creator` on create | 400 "Field 'creator' cannot be set. It is not on the appropriate screen, or unknown." — same error class as reporter | insert strips `creator` next to `reporter` (payload.py) |
| `creator` on update | editmeta does not list `creator` (nor `status`) — never editable | update path drops `creator` too; unlike reporter there is NO accepted-update path |
| `status` on update | editmeta does not list `status` — transition-only | `build_update_payload` raises `ConfigurationError` naming `session.transition()` when `status` is dirty; `transition()` re-baselines the dirty tracker, so a dirty status is always a manual assignment |
| ReadOnlyField write | field ON the SEC edit screen (screen 10159/10168, added+removed) + PUT on a real throwaway issue → 400 "Field 'customfield_10526' cannot be set" | `build_fields_payload` raises when a ReadOnlyField attr would be emitted (set or deliberate clear) |

## The readonlyfield nuance (worth keeping)

The coverage review's claim ("ReadOnlyField writes always fail") was
suspect because Atlassian's DC KB documents updating Text Field (read only)
via REST ("You can update the Text field (read-only) via REST API", with a
working PUT) and the jira-client-php docs describe the type as "populated
via the API". That behavior does NOT hold on Jira Cloud: with the field on
the edit screen and a real issue, the PUT still 400s with "cannot be set".
Cloud's readonlyfield is read-only for the API too, so the write guard is
correct for the supported dialect. The jira-client-php/KB statements
describe Data Center.

## Probe lessons

- `GET /rest/api/3/field/{id}/screens` only resolves custom field ids
  (`customfield_NNNN`); system field names 404 — and a field's screen list
  can be empty (customfield_10021) even when editmeta shows it editable.
  To find a project's screens, list `GET /rest/api/3/screens` and match by
  name (SEC's screens are named "SEC ...").
- `GET /issuetypescreenscheme/{id}` and `/screenscheme/project` reject GET
  (405); the project → ITSS chain reads via
  `/issuetypescreenscheme/project?projectId=`.
- SEC's create screen requires Severity (`customfield_10320`); a plain
  create 400s "Severity is required." (noted for future throwaway-issue
  probes).
