"""`stint apply`: reflect + diff + write, in one run, for reconcile-style
dialects (currently only ``jira_cloud_tmp``).

Deliberately not folded into `stint upgrade`: upgrade's model is a revision
graph of incremental migration files, replayed forward/backward. TMP has no
such thing -- every write is full-replacement (see
`stint.dialects.jira.tmp.reconcile`'s module docstring), so there is nothing
to record as a migration step and no inverse to run on downgrade. `apply`
instead reflects the live project, diffs it against the schema right now,
and writes whatever changed -- closer to `terraform apply` than
`alembic upgrade`. Named generically (not `tmp-apply`) since this reconcile
style isn't inherently Jira-TMP-specific -- a future dialect with the same
no-migration-file, full-replacement write model would use this same verb.

Terraform-style safety: prints the plan, then requires interactive
confirmation (type "yes") before writing, since TMP writes have no undo.
`--auto-approve` skips the prompt for scripted/CI use. `--dry-run` prints the
plan and stops, no prompt.

All ``stint.dialects.jira.tmp`` imports below are deferred to inside
``apply()``'s body, not hoisted to module level -- ``stint/cli/main.py``
imports every ``cmd_*`` module unconditionally to register its subcommand,
so a module-level import here would mean any ``stint`` invocation at all
(even ``stint upgrade`` for a pure CMP user) loads the TMP package. Same
reasoning as ``stint/engine.py``'s ``create_tmp_engine``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from cyclopts import Parameter

from stint.autogen.loader import load_schema_module
from stint.cli.app import app
from stint.cli.cmd_reflect import _build_auth
from stint.cli.env_config import default_state_path, require_resolved_connection, resolve_connection
from stint.engine import create_tmp_engine, resolve_dialect_name
from stint.exceptions import ConfigurationError
from stint.registry import registry
from stint.state.file import ProjectMapping, StateFile, TmpProjectState
from stint.state.tenant_lock import hold_apply_locks

if TYPE_CHECKING:
    from stint.dialects.jira.tmp.reconcile import TmpChange, UntrackedField
    from stint.dialects.jira.tmp.state import TmpState

AuthMode = Literal["pat", "basic", "api-token"]
DialectName = Literal["jira_cloud", "jira_cloud_tmp"]


def _state_file_exists(path: Path) -> bool:
    return path.exists()


@app.command
async def apply(
    *,
    schema: Annotated[str, Parameter(help="Schema module to import (dotted or file).")],
    project_key: Annotated[str, Parameter(help="Jira key of the team-managed project to reconcile.")],
    state: Annotated[str | None, Parameter(help="Path to the state file (created if absent).")] = None,
    env: Annotated[str, Parameter(help="Logical environment name; recorded in state.")],
    url: Annotated[
        str | None,
        Parameter(help="Jira URL (with jira_cloud_tmp+ prefix accepted). Read from env config if omitted."),
    ] = None,
    auth: Annotated[
        AuthMode | None,
        Parameter(help="Auth scheme. Read from env config if omitted."),
    ] = None,
    dialect: Annotated[
        DialectName | None,
        Parameter(help="Dialect to use. Overrides any prefix in --url. Only jira_cloud_tmp is supported today."),
    ] = None,
    token_env: Annotated[
        str | None,
        Parameter(help="Env var holding the secret. Read from env config if omitted."),
    ] = None,
    user_env: Annotated[
        str | None,
        Parameter(help="Env var holding the username/email. Read from env config if omitted."),
    ] = None,
    no_verify_ssl: Annotated[bool, Parameter(negative=())] = False,
    allow_delete: Annotated[
        bool,
        Parameter(negative=(), help="Allow deleting fields/work types no longer declared. No undo."),
    ] = False,
    dry_run: Annotated[
        bool,
        Parameter(negative=(), help="Print the plan and stop. No prompt, no writes."),
    ] = False,
    auto_approve: Annotated[
        bool,
        Parameter(negative=(), help="Skip the interactive confirmation prompt. For scripted/CI use."),
    ] = False,
    allow_lockout: Annotated[
        bool,
        Parameter(
            negative=(),
            help=(
                "Force a guard whose allowed writers do not exempt the account running apply "
                "(e.g. an admin applying rules on the service account's behalf). Without it "
                "the guard is refused: it would revert that account's own writes."
            ),
        ),
    ] = False,
    force_unlock: Annotated[
        bool,
        Parameter(negative=(), help="Break an existing state lock before acquiring. Use when a lock is stuck."),
    ] = False,
    tenant_lock: Annotated[
        bool,
        Parameter(
            negative=(),
            help="Also take the optional tenant-side Jira lock so applies serialize across machines.",
        ),
    ] = False,
) -> int:
    """Reflect a team-managed project, diff it against schema, and apply."""
    state = default_state_path(state, env)
    from stint.dialects.jira.tmp.desired import build_tmp_desired
    from stint.dialects.jira.tmp.ops import TmpApplyContext
    from stint.dialects.jira.tmp.reconcile import (
        UpsertAutomationRule,
        apply_tmp_plan,
        find_untracked_fields,
        plan_tmp,
        plan_tmp_automation,
        sort_tmp_changes,
    )
    from stint.dialects.jira.tmp.state import TmpState, from_project_state, to_project_state

    url, auth, dialect, token_env, user_env, no_verify_ssl = resolve_connection(
        env=env,
        url=url,
        auth=auth,
        dialect=dialect,
        token_env=token_env,
        user_env=user_env,
        no_verify_ssl=no_verify_ssl,
    )
    url, auth = require_resolved_connection(env=env, url=url, auth=auth)
    base_url, chosen_dialect = resolve_dialect_name(url, dialect)
    if chosen_dialect != "jira_cloud_tmp":
        raise ConfigurationError(f"stint apply does not yet support dialect {chosen_dialect!r}; only 'jira_cloud_tmp'.")

    load_schema_module(schema)
    project_cls = registry.projects.get(project_key)
    if project_cls is None:
        raise ConfigurationError(f"no Project with __key__ {project_key!r} found in schema {schema!r}")
    if getattr(project_cls, "__style__", "company-managed") != "team-managed":
        raise ConfigurationError(
            f"project {project_key!r} is company-managed; stint apply only supports team-managed "
            "projects (use 'stint upgrade' for company-managed schema)."
        )
    desired = build_tmp_desired(project_cls)

    auth_obj = _build_auth(auth, token_env, user_env)
    state_path = Path(state)
    # Fail before the reflect/plan/prompt if the state can't be recorded:
    # per-op checkpoints below write this path constantly (H2).
    StateFile.ensure_writable(state_path)
    # Construct the engine *before* acquiring the lock (H3): if construction
    # raised while holding the lock, release() would never run and the
    # lock file would leak until stale detection or --force-unlock cleared it.
    tmp_eng = create_tmp_engine(base_url, auth=auth_obj, dialect=chosen_dialect, verify_ssl=not no_verify_ssl)
    try:
        # Lock before load (H3): a state file read before the lock can be
        # stale by the time we hold it, and the whole-file saves below would
        # clobber whatever another process applied in between.
        async with hold_apply_locks(
            state,
            force_unlock=force_unlock,
            tenant_lock=tenant_lock,
            client=tmp_eng.client,
            env=env,
        ):
            if _state_file_exists(state_path):
                state_file = StateFile.load(state_path)
                # Refuse a tenant/env mismatch (M7) — same wrong-tenant hazard
                # as the migration paths.
                state_file.validate_target(env=env, jira_url=base_url, state_path=state_path)
            else:
                state_file = StateFile(env=env, jira_url=base_url)
            tmp_state = (
                from_project_state(state_file.tmp_projects[project_key])
                if project_key in state_file.tmp_projects
                else TmpState()
            )
            project_ctx = await tmp_eng.dialect.resolve_project(project_key=project_key)
            snapshot = await tmp_eng.dialect.reflect(project_key=project_key)
            # The automation ops resolve scope ARIs from state.projects —
            # record the mapping before any rule applies (idempotent; the
            # end-of-apply write below just refreshes it).
            state_file.projects[project_key] = ProjectMapping(
                id=project_ctx.project_id, style="team-managed", key=project_ctx.key
            )
            automation_changes: list[TmpChange] = []
            automation_warnings: list[str] = []
            reflected_rules: dict[str, Any] = {}
            if desired.automation_rules:
                # Only when the schema declares rules: no extra HTTP for
                # existing TMP users/tests (the same laziness as CMP).
                reflected_rules = await tmp_eng.dialect.reflect_automation_rules()
                automation_changes, automation_warnings = plan_tmp_automation(
                    desired.automation_rules,
                    reflected_rules,
                    state_file,
                    tmp_state.fields,
                    allow_delete=allow_delete,
                )
                for warning in automation_warnings:
                    print(f"NOTE: {warning}")
            changes = sort_tmp_changes(
                plan_tmp(desired, snapshot, tmp_state, allow_delete=allow_delete) + automation_changes
            )
            untracked = find_untracked_fields(desired, snapshot, tmp_state)
            _print_untracked_fields(untracked)

            if not changes:
                print("No schema changes. The team-managed project already matches the schema.")
                return 0

            _print_plan(changes)

            # Guard-actor precheck (the team-managed stand-in for
            # engine.check's guard health, which cannot run here): verify
            # each guard's actor can actually reach the project BEFORE the
            # rules apply — a guard whose actor lacks Browse/Edit is a
            # silent no-op the rule API reports as healthy. Runs in the
            # plan, the dry run, and the real apply; missing Browse/Edit
            # refuses the real apply unless --allow-lockout forces it.
            guard_wants = [
                desired.automation_rules[change.alias]
                for change in automation_changes
                if isinstance(change, UpsertAutomationRule)
                and change.action in ("create", "update")
                and desired.automation_rules[change.alias].is_guard
            ]
            if guard_wants:
                from stint.dialects.jira.tmp.precheck import precheck_guard_actors

                precheck_errors: list[str] = []
                for finding in await precheck_guard_actors(tmp_eng.dialect, project_ctx.project_id, guard_wants):
                    if finding.severity == "error":
                        precheck_errors.append(finding.message)
                    print(f"NOTE: guard actor precheck: {finding.message}")
                if precheck_errors and not allow_lockout:
                    print("Apply refused: guard actor cannot reach the issues (see above).")
                    return 1

            if dry_run:
                return 0
            if not auto_approve and not _confirm_apply():
                print("Apply cancelled.")
                return 1

            ctx = TmpApplyContext(
                dialect=tmp_eng.dialect,
                project=project_ctx,
                state=tmp_state,
                on_state_changed=_make_persist(state_file, state_path, tmp_state, project_key, to_project_state),
                file_state=state_file,
                allow_lockout=allow_lockout,
            )
            await apply_tmp_plan(ctx, changes, desired, snapshot, reflected_rules=reflected_rules)

            # Final snapshot keeps ``project.projects`` (the CMP-style mapping)
            # in sync even though per-op persist already wrote ``tmp_projects``.
            state_file.projects[project_key] = ProjectMapping(
                id=project_ctx.project_id, style="team-managed", key=project_ctx.key
            )
            state_file.save(state_path)
    finally:
        await tmp_eng.close()

    _print_summary(changes)
    print(f"wrote {state_path}")
    return 0


def _make_persist(
    state_file: StateFile,
    state_path: Path,
    tmp_state: TmpState,
    project_key: str,
    to_project_state: Callable[[TmpState], TmpProjectState],
) -> Callable[[], None]:
    """Build the per-op checkpoint closure for ``TmpApplyContext.persist``.

    Each successful op calls this; if the plan crashes halfway through,
    every change that already wrote to Jira is also on disk in
    ``state_file.tmp_projects[project_key]``. A retry sees the field and
    work-type ids in ``tmp_state.fields``/``worktypes`` and skips them; a
    later ``--allow-delete`` run can target anything left orphaned from a
    previous attempt. (``layout_ids`` is persisted for diagnostics only; a
    layout write always re-reads the id.) Fields orphaned before any
    checkpoint existed are adopted by name/type on the next plan, then
    become deletable normally.

    ``to_project_state`` is passed in (rather than imported here) so this
    helper stays at module scope while the TMP package import itself
    stays deferred to ``apply()`` -- same isolation the rest of this
    module enforces.
    """

    def _save() -> None:
        state_file.tmp_projects[project_key] = to_project_state(tmp_state)
        state_file.save(state_path)

    return _save


def _print_untracked_fields(untracked: tuple[UntrackedField, ...]) -> None:
    """Report project-scoped fields reflect sees but state/schema do not own.

    These cannot be reached by ``--allow-delete`` -- that path diffs state
    against desired, and an untracked field is in neither. The message names
    the recovery path: declare a matching ``CustomField`` to adopt it, then
    remove it from schema and re-run with ``--allow-delete``.
    """
    if not untracked:
        return
    print("Untracked project-scoped fields (present in Jira, absent from state and schema):")
    for field in untracked:
        print(f"  - {field.field_id}  {field.name!r}  ({field.type_id})")
    print()
    print("  --allow-delete cannot see these. To adopt one, declare a CustomField")
    print("  with the same name and type in the schema and re-run apply; then remove")
    print("  it and re-run with --allow-delete to delete it.")
    print()


def _change_counts(changes: list[TmpChange]) -> tuple[int, int, int]:
    symbols = [_describe_change(c)[0] for c in changes]
    return symbols.count("+"), symbols.count("~"), symbols.count("-")


def _describe_change(change: TmpChange) -> tuple[str, str]:
    """Return (symbol, label) for one change. isinstance dispatch, matching
    apply_tmp_plan's own dispatch style on this same Union type."""
    from stint.dialects.jira.tmp.reconcile import (
        AdoptField,
        CreateField,
        CreateWorkType,
        DeleteAutomationRule,
        DeleteField,
        DeleteWorkType,
        DropFieldMapping,
        DropWorkTypeMapping,
        SetLayout,
        UpdateField,
        UpsertAutomationRule,
    )

    if isinstance(change, CreateField):
        return "+", "create_field"
    if isinstance(change, AdoptField):
        return "~", "adopt_field"
    if isinstance(change, UpdateField):
        return "~", "update_field"
    if isinstance(change, DeleteField):
        return "-", "delete_field"
    if isinstance(change, CreateWorkType):
        return "+", "create_worktype"
    if isinstance(change, DeleteWorkType):
        return "-", "delete_worktype"
    if isinstance(change, DropFieldMapping):
        return "-", "drop_field_mapping"
    if isinstance(change, DropWorkTypeMapping):
        return "-", "drop_worktype_mapping"
    if isinstance(change, SetLayout):
        return "~", "set_layout"
    if isinstance(change, UpsertAutomationRule):
        return "~" if change.action == "update" else "+", f"automation_rule ({change.action})"
    if isinstance(change, DeleteAutomationRule):
        return "-", "delete_automation_rule"
    raise AssertionError(f"unhandled TmpChange type: {type(change)!r}")


def _print_plan(changes: list[TmpChange]) -> None:
    adds, updates, deletes = _change_counts(changes)
    print(f"Plan: {adds} to add, {updates} to change, {deletes} to destroy.")
    print()
    for change in changes:
        symbol, label = _describe_change(change)
        print(f"  {symbol} {label:<16} {change.alias}")
    print()


def _print_summary(changes: list[TmpChange]) -> None:
    adds, updates, deletes = _change_counts(changes)
    print(f"Apply complete! Resources: {adds} added, {updates} changed, {deletes} destroyed.")


def _confirm_apply() -> bool:
    print("Do you want to perform these actions?")
    print("  stint will make the changes described above.")
    print("  Only 'yes' will be accepted to approve.")
    print()
    response = input("Enter a value: ")
    return response.strip() == "yes"
