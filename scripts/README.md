# Maintainer scripts

These scripts talk to a live Jira Cloud tenant. They are not part of
the installed package. Offline pytest never runs them.

The `.stint/verify.env` tenant is a paid Jira Cloud org. **Automation
rule executions consume the org's paid steps allowance.** Rule create,
delete, field create/delete, and other REST reads/writes do not bill.
Only rule runs do.

Ask before running any live mode that executes rules. Offline tests and
`--shapes-only` probe modes (create DISABLED, echo, delete, never
executed) are fine without asking.

## Billable: rule executions

Default / live-revert modes of these scripts enable rules and wait for
them to fire. Do not run them on the paid tenant without asking.

| Script | Why it bills |
|---|---|
| `probe_conditional_comment.py` | Default mode runs the live execution matrix |
| `probe_field_type_matrix.py` | Default mode enables guards and waits for restore |
| `probe_multi_field_edit.py` | Enables one guard per field and violates both |
| `probe_text_labels_restore.py` | Enables guards and waits for restore |
| `live_gate_021.py --live-revert` | Phase 3 enables a guard and waits for restore |
| `live_gate_022.py --live-revert` | Phase 4 enables a guard and waits for restore |

`--shapes-only` on the two probes that support it does **not** execute
rules.

## Not billable

These never execute automation rules. REST reads/writes and DISABLED
rule create/echo/delete do not consume steps.

| Script | What it does |
|---|---|
| `probe_adf_roundtrip.py` | ADF write/read on the verify issue |
| `probe_adf_system_fields.py` | System-field ADF shapes |
| `probe_cascading_select.py` | Cascading option and value shapes |
| `probe_comment_visibility.py` | DISABLED rule create/echo/delete |
| `probe_jql_names.py` | JQL parse, plus throwaway field create/delete |
| `probe_project_picker.py` | Project-picker write shapes |
| `probe_status_properties.py` | Workflow status-property round-trip |
| `probe_system_list_fields.py` | List-of-name system field shapes |
| `probe_tmp_cascading.py` | TMP cascading child options |
| `probe_write_traps.py` | Creator / read-only field write traps |
| `live_gate_019.py` | Read-only reflect, check, and dry diff |
| `live_gate_021.py` without `--live-revert` | DISABLED rule round-trip |
| `live_gate_022.py` without `--live-revert` | DISABLED restore-shape echo |
| `bench_reflect.py` | Read-only reflect timing |
| `verify_screen_lock.py` | editmeta, and optional issue PUT with `--apply` |
| `test-all.sh` | Local pytest matrix for Python 3.11–3.15 |

Live tools under `tools/` (`tmp_discovery.py`, `tmp_type_probe.py`,
`smoke_dataplane.py`, `smoke_dataplane_fixes.py`) are REST-only and do
not execute automation rules. They still write to a live tenant; point
them at a throwaway project.
