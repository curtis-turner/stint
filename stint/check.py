"""Runtime schema check: a read-only drift report a long-running service
can call at startup.

``engine.check(Project, state)`` reflects the tenant (one reflect's worth of
reads, no writes) plus the create-metadata endpoint, then compares what the
code declares against what Jira actually has. It answers the question
`stint validate` cannot: does the project STILL match, right now — before
the first insert 400s mid-sync because someone edited the project in the UI.

Findings split by severity:

- **errors** — the declared schema cannot work against this tenant as-is:
  a declared custom field or option is missing, an issuetype is gone or not
  on the project, a field is not on the create screen, a declared priority
  or resolution name is missing from the tenant catalog.
- **warnings** — drift worth knowing about but not fatal: extra options on
  the tenant, renamed issuetype/field descriptions.

``report.raise_for_errors()`` turns errors into a ConfigurationError; the
CLI (`stint check`) exits non-zero on the same condition.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from stint.autogen.desired import declared_field_configuration_items
from stint.autogen.diff import field_configuration_item_changes
from stint.exceptions import ConfigurationError, PermissionError, StintError
from stint.fields import (
    CascadingSelectField,
    CheckboxesField,
    CustomField,
    MultiSelectField,
    RadioButtonsField,
    SelectField,
    jira_system_field_id,
)
from stint.holders import HolderKind, holder_kind_key, is_holder_kind
from stint.registry import registry
from stint.roles import (
    casefold_role_index,
    held_role_ids,
    live_role_name,
    resolve_declared_role_id,
    role_named,
)
from stint.schema.permissions import ProjectRole
from stint.schema.roles import Group, User
from stint.schema.workflows import Permission

if TYPE_CHECKING:
    from stint.engine import Engine
    from stint.schema.issuetype import IssueType
    from stint.schema.project import Project
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

_SELECT_STYLES = (SelectField, MultiSelectField, RadioButtonsField, CheckboxesField)


_role_named = role_named


# Attributes never expected on a create screen: derived/read-only, set
# through transitions, or stripped by stint's own insert builder.
_CREATE_EXEMPT = frozenset({"key", "status", "status_category", "created", "updated", "resolution", "reporter"})


@dataclass
class CheckReport:
    """Findings for one declared project. ``errors`` mean the declared
    schema cannot work against the live tenant; ``warnings`` do not block;
    ``infos`` report healthy coverage worth knowing about (a guard covering
    the control fields)."""

    project: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def raise_for_errors(self) -> None:
        if self.errors:
            details = "\n".join(f"  - {e}" for e in self.errors)
            raise ConfigurationError(
                f"schema check failed for project {self.project!r} ({len(self.errors)} error(s)):\n{details}"
            )


def _reflection_skipped_info(error: PermissionError) -> str:
    return (
        f"tenant reflection skipped ({error}): the tenant-wide snapshot needs the "
        f"Administer Jira global permission and this token lacks it — verified "
        f"create-screen coverage only; run with an admin token for the full check."
    )


async def check_project(
    engine: Engine,
    project_cls: type[Project],
    state: StateFile,
    *,
    snapshot: Snapshot | None = None,
    permission_error: PermissionError | None = None,
) -> CheckReport:
    """Reflect the tenant and compare the declared project against it.

    Read-only: one reflect plus one createmeta GET. Nested reads stay
    limited to state ids and declared names. No state is written, nothing
    is applied. Pass ``snapshot`` (or ``permission_error`` from a failed
    reflect) to reuse one tenant read across projects.

    Least privilege: the tenant-wide reflection needs the Administer
    Jira global permission (screens, schemes, workflows, field contexts).
    A token without it gets the degraded check instead of a 403:
    createmeta only (Create issues + Browse project permissions), which
    still verifies the insert-critical contract — declared issuetypes
    exist on the project and every declared field is on the create
    screen — with everything admin-tier named as "not verifiable".
    """
    report = CheckReport(project=project_cls.__key__)
    dialect = engine.dialect
    if permission_error is not None:
        report.infos.append(_reflection_skipped_info(permission_error))
        await _check_createmeta_only(dialect, project_cls, state, report)
        return report
    if snapshot is None:
        try:
            snapshot = await dialect.reflect(state=state)
        except PermissionError as e:
            report.infos.append(_reflection_skipped_info(e))
            await _check_createmeta_only(dialect, project_cls, state, report)
            return report

    project_key = project_cls.__key__
    proj_snap = snapshot.projects.get(project_key)
    if proj_snap is None:
        report.errors.append(f"project {project_key!r} does not exist on the tenant")
    scheme_members: set[str] | None = None
    if proj_snap is not None and proj_snap.issuetype_scheme_id:
        scheme = snapshot.issuetype_schemes.get(proj_snap.issuetype_scheme_id)
        if scheme is not None:
            scheme_members = set(scheme.issuetype_ids)

    create_fields = await _createmeta_fields(dialect, project_key)

    issuetypes: list[type[IssueType]] = list(getattr(project_cls, "__issuetypes__", ()) or ())
    for it in issuetypes:
        _check_issuetype(it, state, snapshot, report, scheme_members, create_fields)
    _check_field_configurations(project_cls, state, snapshot, report)
    await _check_roles(dialect, project_cls, state, snapshot, report)
    await _check_permission_scheme(dialect, project_cls, state, snapshot, report)
    await _check_notification_scheme(dialect, project_cls, state, snapshot, report)
    await _check_security_scheme(dialect, project_cls, state, snapshot, report)
    await _check_screen_lock_coverage(dialect, project_cls, state, snapshot, report)
    await _check_guards(dialect, project_cls, state, snapshot, report)
    await _check_workflows(dialect, project_cls, state, snapshot, report)
    await _report_schema_drift(dialect, project_cls, snapshot, state, report)
    _check_declared_catalog_names(
        priorities=snapshot.priorities,
        resolutions=snapshot.resolutions,
        report=report,
    )
    return report


_ROLE_LOCKOUT_NOTE = "the service account may lose access it relies on"


async def _check_createmeta_only(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    report: CheckReport,
) -> None:
    """The degraded check: createmeta only, no tenant snapshot.

    What survives without Administer Jira — and what an insert actually
    needs — is the create-screen contract: each declared issuetype is
    still on the project's createmeta, and each declared field's id is
    settable on create. What does not survive (option membership,
    description drift, screens, schemes, roles, guard health, workflow
    lockout) is reported as an info, never as an error: a finding the
    token cannot verify must not read as drift.
    """
    create_fields = await _createmeta_fields(dialect, project_cls.__key__)
    verified = 0
    for it in list(getattr(project_cls, "__issuetypes__", ()) or ()):
        alias = getattr(it, "__alias__", "")
        label = it.__name__
        it_mapping = state.issuetypes.get(alias)
        if it_mapping is None:
            report.errors.append(
                f"{label}: issuetype {alias!r} is not in state; run `stint stamp` or `stint upgrade` first."
            )
            continue
        meta_fields = create_fields.get(it_mapping.id)
        if meta_fields is None:
            report.errors.append(
                f"{label}: issuetype {alias!r} (id {it_mapping.id}) is not on project "
                f"{report.project}'s createmeta (gone from the project, or Create issues permission lost)"
            )
            continue
        # createmeta answers Jira's real field ids ("fixVersions"); the
        # reference space is lowercase (jira_system_field_id). Compare
        # case-folded so camelCase ids match their lowercase attrs.
        meta_ids = {jira_system_field_id(f) for f in meta_fields}
        for attr_name, field_info in it.model_fields.items():
            if attr_name == "key" or attr_name in _CREATE_EXEMPT:
                continue
            cf = next((m for m in field_info.metadata if isinstance(m, CustomField)), None)
            if cf is None:
                field_id = jira_system_field_id(attr_name)
            else:
                mapping = state.custom_fields.get(cf.alias)
                if mapping is None:
                    report.errors.append(
                        f"{label}.{attr_name}: custom field {cf.alias!r} is not in state; "
                        f"run `stint stamp` or `stint upgrade` first."
                    )
                    continue
                field_id = mapping.id
            missing = field_id not in meta_ids if cf is None else field_id not in meta_fields
            if missing:
                report.errors.append(
                    f"{label}.{attr_name}: field "
                    f"{cf.alias if cf is not None else attr_name!r} ({field_id}) "
                    f"is not on the create screen for this issuetype"
                )
                continue
            verified += 1
    report.infos.append(
        f"degraded check verified {verified} field-on-create-screen binding(s); option "
        f"membership, screens, schemes, roles, guard health and workflow lockout are "
        f"NOT verified with this token."
    )
    await _check_declared_catalogs_from_dialect(dialect, report)


def _declared_catalog_needed() -> bool:
    return bool(registry.priorities or registry.resolutions)


def _live_catalog_names(catalog: Any) -> dict[str, str]:
    """Casefolded live name -> the tenant's spelling."""
    names: dict[str, str] = {}
    for item in (catalog or {}).values():
        name = str(getattr(item, "name", "") or "")
        if name:
            names[name.casefold()] = name
    return names


def _check_declared_catalog_names(
    *,
    priorities: Any,
    resolutions: Any,
    report: CheckReport,
) -> None:
    """Error when a declared priority or resolution name is missing.

    Matching is exact: issue writes send ``{"name": ...}``, so a case-only
    drift is still a missing name. Priority schemes (Premium) are out of
    scope; this compares against the global catalog.
    """
    _check_one_catalog(
        kind="priority",
        declared=registry.priorities,
        live=_live_catalog_names(priorities),
        report=report,
    )
    _check_one_catalog(
        kind="resolution",
        declared=registry.resolutions,
        live=_live_catalog_names(resolutions),
        report=report,
    )


def _check_one_catalog(
    *,
    kind: str,
    declared: dict[str, Any],
    live: dict[str, str],
    report: CheckReport,
) -> None:
    live_exact = set(live.values())
    live_listed = ", ".join(sorted(live_exact)) or "(none)"
    for item in declared.values():
        name = str(getattr(item, "name", "") or "")
        if name in live_exact:
            continue
        folded = live.get(name.casefold())
        if folded is not None:
            report.errors.append(f"declared {kind} {name!r} is not on the tenant; live spelling is {folded!r}")
            continue
        report.errors.append(f"declared {kind} {name!r} does not exist on the tenant; live {kind} names: {live_listed}")


async def _check_declared_catalogs_from_dialect(dialect: Any, report: CheckReport) -> None:
    """Read the catalogs when tenant reflection was skipped.

    ``GET /priority`` and ``GET /resolution`` need permission to access
    Jira, not Administer Jira, so a degraded check can still verify
    declared names.
    """
    if not _declared_catalog_needed():
        return
    reflect_priorities = getattr(dialect, "reflect_priorities", None)
    reflect_resolutions = getattr(dialect, "reflect_resolutions", None)
    if reflect_priorities is None or reflect_resolutions is None:
        report.infos.append("priority and resolution catalogs were not verified: this dialect cannot list them")
        return
    try:
        priorities = await reflect_priorities()
        resolutions = await reflect_resolutions()
    except PermissionError as exc:
        report.infos.append(f"priority and resolution catalogs were not verified ({exc})")
        return
    _check_declared_catalog_names(priorities=priorities, resolutions=resolutions, report=report)


async def check_declared_catalogs_from_client(client: Any, report: CheckReport) -> None:
    """Team-managed check: list the same catalogs through the HTTP client."""
    if not _declared_catalog_needed():
        return
    if client is None:
        report.infos.append("priority and resolution catalogs were not verified: no HTTP client is available")
        return
    try:
        raw_priorities = await client.get_json("/rest/api/3/priority")
        raw_resolutions = await client.get_json("/rest/api/3/resolution")
    except PermissionError as exc:
        report.infos.append(f"priority and resolution catalogs were not verified ({exc})")
        return
    from stint.dialects.jira.cloud.catalogs import _parse_named_catalog
    from stint.exceptions import ReflectionError
    from stint.state.snapshot import PrioritySnapshot, ResolutionSnapshot

    try:
        priorities = _parse_named_catalog(raw_priorities, path="/rest/api/3/priority", snapshot_cls=PrioritySnapshot)
        resolutions = _parse_named_catalog(
            raw_resolutions, path="/rest/api/3/resolution", snapshot_cls=ResolutionSnapshot
        )
    except ReflectionError as exc:
        report.errors.append(str(exc))
        return
    _check_declared_catalog_names(priorities=priorities, resolutions=resolutions, report=report)


def _check_field_configurations(
    project_cls: type[Project],
    state: StateFile,
    snapshot: Snapshot,
    report: CheckReport,
) -> None:
    """Required and hidden flags are the full desired set.

    A declared flag Jira does not have is an error: the schema's contract
    is not what the tenant enforces. A live required or hidden flag the
    schema dropped is also an error: an insert the model allows can 400
    until the next revision clears it. A custom field that cannot be named
    by alias stays a warning. The revision cannot clear it portably.
    """
    seen: set[str] = set()
    issuetypes: list[type[IssueType]] = list(getattr(project_cls, "__issuetypes__", ()) or ())
    for it in issuetypes:
        fc = getattr(it, "__field_configuration__", None)
        if fc is None or fc.alias in seen:
            continue
        seen.add(fc.alias)
        mapping = state.field_configurations.get(fc.alias)
        if mapping is None:
            continue
        actual = snapshot.field_configurations.get(mapping.id)
        if actual is None:
            report.errors.append(
                f"field_configuration {fc.alias!r}: state references id {mapping.id!r} but it is not in Jira"
            )
            continue
        want = SimpleNamespace(items=declared_field_configuration_items(fc))
        changes, warnings = field_configuration_item_changes(fc.alias, want, actual, state)
        report.warnings.extend(warnings)
        for change in changes:
            if change.required or change.hidden:
                report.errors.append(
                    f"field_configuration {fc.alias!r}: {change.field_alias!r} should be "
                    f"required={change.required}, hidden={change.hidden}"
                )
            else:
                report.errors.append(
                    f"field_configuration {fc.alias!r}: {change.field_alias!r} is required or hidden "
                    "in Jira but not in the schema"
                )


async def _check_roles(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Compare declared ``__roles__`` memberships against the snapshot."""
    roles = getattr(project_cls, "__roles__", None)
    if not roles:
        return
    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return  # project existence already reported
    for role_name, actors in roles.items():
        live_name = live_role_name(
            role_name,
            live_roles=snapshot.project_roles or {},
            state_roles=getattr(state, "project_roles", None),
            declared_roles=registry.roles,
        )
        live = _role_named(proj_snap.roles, live_name)
        if live is None:
            report.errors.append(f"role {role_name!r} declared in __roles__ does not exist on project {report.project}")
            continue
        live_params = {(a.type, a.parameter) for a in live if a.parameter}
        declared_params: set[tuple[str, str]] = set()
        for actor in actors:
            actor_type = HolderKind.USER if isinstance(actor, User) else HolderKind.GROUP
            declared_value = actor.value if actor_type is HolderKind.USER else actor.name
            try:
                parameter = (
                    await dialect.resolve_user(declared_value) if actor_type is HolderKind.USER else declared_value
                )
            except ConfigurationError as exc:
                report.warnings.append(f"role {role_name!r}: cannot resolve actor {declared_value!r}: {exc}")
                continue
            declared_params.add((actor_type, parameter))
            if (actor_type, parameter) not in live_params:
                report.errors.append(
                    f"role {role_name!r}: actor {actor_type} {declared_value!r} is not in the "
                    f"live role ({_ROLE_LOCKOUT_NOTE})"
                )
        for actor_type, parameter in sorted(live_params - declared_params):
            report.warnings.append(
                f"role {role_name!r}: actor {actor_type} {parameter!r} is in the live role but "
                f"not declared in __roles__"
            )


async def _check_screen_lock_coverage(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Split the "cosmetic lock" finding by guard coverage.

    The Edit screen is no longer an API gate on Jira Cloud: since the
    override-screen-security deprecation, fields off the edit screen are
    still editable through the REST API (JRACLOUD-98054), and Rovo exposes
    that to every licensed user. The practical control is detect-and-revert
    with an automation guard, so the warning splits three ways:

    - **Uncovered** — screen-locked fields (create/view minus edit) with
      ``EDIT_ISSUES`` wide and no guard protecting them. The original
      warning.
    - **Covered** — the guards' fields cover the locked set (guards may
      cover MORE than the locked set: their fields sit on the Edit screen
      so Automation's restore can write them). An info line naming the
      rules.
    - **Drift** — a guard is disabled, its rules are missing from state or
      Jira, its declared actor is not an allowed writer, or (unless the
      rule was applied with ``--allow-lockout``, recorded in state) the
      authenticated account is not in the allow-list. A warning per
      cause; the lockout-recorded case is an info, because an admin
      managing the guard on the service's behalf leaves the operator out
      of the allow-list by design.

    The guard's field space is its declared ``fields`` (explicit) — the
    fields a guard can actually restore, on the Edit screen by
    construction. The screen-locked set stays the create/view-minus-edit
    derivation: that warning is about the SCREENS, and it only fires for
    locked fields no guard protects.
    """
    from stint.audit import (
        allowed_writer_checker,
        control_fields_for_project,
        declared_control_fields,
        declared_guards,
        guard_rule_aliases,
    )

    locked = declared_control_fields(project_cls)
    fields = sorted({name for names in locked.values() for name in names})
    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return
    scheme_snap = snapshot.permission_schemes.get(proj_snap.permission_scheme_id or "")
    if scheme_snap is None:
        return
    grants = [g for g in scheme_snap.grants if g.permission == "EDIT_ISSUES"]
    if not grants:
        return  # narrow (or absent): the lock holds for API callers
    roles_by_id = {role_id: name for name, role_id in (snapshot.project_roles or {}).items()}

    def _holder(g: Any) -> str:
        htype = holder_kind_key(g.holder_type)
        if htype == HolderKind.PROJECT_ROLE:
            return f"project role {roles_by_id.get(g.holder_parameter, g.holder_parameter)!r}"
        if htype == HolderKind.GROUP:
            return f"group {g.holder_parameter!r}"
        if htype == HolderKind.USER:
            return f"user {g.holder_parameter!r}"
        if htype == HolderKind.APPLICATION_ROLE:
            return f"application role {g.holder_parameter!r}" if g.holder_parameter else "any logged-in user"
        return f"{g.holder_type} {g.holder_parameter!r}".strip()

    guards = declared_guards(project_cls)
    covered: set[str] = set()
    account_id: str | None = None
    for guard in guards:
        guard_fields = set(_guard_field_refs(guard, project_cls))
        if not guard_fields:
            continue  # nothing derivable yet; the diff will surface it
        # A multi-field guard is one rule per field under suffixed aliases
        # (mirroring autogen.desired); check every alias it applies under.
        rule_aliases = guard_rule_aliases(guard, project_cls)
        missing_rules: list[str] = []
        rule_states: list[str] = []
        for rule_alias in rule_aliases:
            mapping = state.automation_rules.get(rule_alias)
            if mapping is None:
                missing_rules.append(rule_alias)
                continue
            rule_snap = snapshot.automation_rules.get(mapping.id)
            if rule_snap is None:
                missing_rules.append(f"{rule_alias} (uuid {mapping.id!r} not in Jira)")
                continue
            rule_states.append(rule_snap.state)
        if missing_rules:
            report.warnings.append(
                f"project {report.project}: guard {guard.alias!r} is not fully applied "
                f"(missing: {missing_rules}) — guarded field(s) {sorted(guard_fields)} are "
                f"editable through the REST API by anyone holding EDIT_ISSUES."
            )
            continue
        if any(state_ == "DISABLED" for state_ in rule_states):
            report.warnings.append(
                f"project {report.project}: guard {guard.alias!r} has a disabled rule in Jira — "
                f"guarded field(s) {sorted(guard_fields)} are unprotected until every rule is enabled."
            )
            continue
        is_allowed = await allowed_writer_checker(
            dialect,
            list(guard.allowed_writers),
            project_id=proj_snap.id,
            state=state,
            snapshot=snapshot,
        )
        # The never-fight-the-service invariant: the declared actor — the
        # identity the guard's own reverts are authored as, and often the
        # automation identity other rules share — must be exempt.
        if guard.actor is not None:
            actor_id = await dialect.resolve_user(guard.actor.value)
            if not await is_allowed(actor_id):
                report.warnings.append(
                    f"project {report.project}: guard {guard.alias!r} allow-list does not "
                    f"include its declared actor ({actor_id}) — the guard would revert "
                    f"writes made as the actor; add it to allowed_writers."
                )
                continue
        # The operator is NOT assumed to be the service: an admin applying
        # the guard with --allow-lockout leaves the operator out of the
        # allow-list by design, and the rule mapping records that choice.
        mappings = [state.automation_rules.get(alias) for alias in rule_aliases]
        if mappings and all(m is not None and m.allow_lockout for m in mappings):
            report.infos.append(
                f"project {report.project}: guard {guard.alias!r} was applied with "
                f"--allow-lockout — the authenticated account is intentionally not an "
                f"allowed writer (its edits are reverted by design)."
            )
            covered |= guard_fields
            continue
        if account_id is None:
            account_id = await _account_id(dialect)
        if account_id is not None and not await is_allowed(account_id):
            report.warnings.append(
                f"project {report.project}: guard {guard.alias!r} allow-list does not "
                f"include the authenticated account ({account_id}). If this account also "
                f"writes the guarded fields at runtime, the guard would revert those "
                f"writes — add it to allowed_writers; if an admin manages the guard on "
                f"the service's behalf, apply with --allow-lockout (recorded in state, "
                f"and check then reports this as an info)."
            )
            continue
        covered |= guard_fields

    uncovered = sorted(set(fields) - covered)
    if guards and covered and not uncovered:
        guard_names = ", ".join(repr(guard.name) for guard in guards)
        report.infos.append(
            f"project {report.project}: control field(s) {sorted(covered)} are covered by automation "
            f"guard rule(s) {guard_names} (edits by non-allowed writers are reverted); the audit "
            f"space is the guards' fields ({', '.join(sorted(control_fields_for_project(project_cls)))})."
        )
        return
    if not uncovered:
        return
    report.warnings.append(
        f"project {report.project}: control field(s) {uncovered} are locked in the UI "
        f"(absent from a declared Edit screen) but the live permission scheme grants "
        f"EDIT_ISSUES to {', '.join(_holder(g) for g in grants)}. Screen-locked fields "
        f"are editable through the REST API (JRACLOUD-98054) by anyone holding "
        f"EDIT_ISSUES, and Rovo exposes that to every licensed user — narrow the grant "
        f"or declare a ControlFieldGuard; the restricted Edit screen is cosmetic for "
        f"API clients."
    )


async def _check_guards(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Runtime health of applied guards: can each rule actually restore?

    Two failure modes the rule API reports as healthy (measured live
    2026-12-01, both silent until the rule's audit log was opened):

    - **Field off the Edit screen** — Automation's Edit issue action only
      writes fields the issue's edit metadata exposes, and editmeta
      follows the Edit screen. An error per guard field absent from the
      live Edit screen of any issuetype on the project (the guard fires,
      comments, and never restores).
    - **Actor cannot reach the issues** — the rule actor (declared, or
      Jira's "Automation for Jira" app account) must hold
      ``BROWSE_PROJECTS``/``EDIT_ISSUES``, be a member of the project's
      default security level when one is stamped, and hold
      ``ADMINISTER_PROJECTS`` (the generated restore runs with
      notifications off, and suppressing them needs project admin). A
      warning per missing piece — the guard is then a silent no-op.
    """
    from stint.audit import declared_guards, guard_rule_aliases
    from stint.fields import CustomField

    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return  # project existence already reported
    guards = [g for g in declared_guards(project_cls) if g.fields is not None]
    if not guards:
        return
    edit_fields_by_issue_type = _live_edit_screen_fields(snapshot, proj_snap, state)
    security_scheme = snapshot.security_schemes.get(proj_snap.issue_security_scheme_id or "")

    for guard in guards:
        applied = any(alias in state.automation_rules for alias in guard_rule_aliases(guard, project_cls))
        if not applied:
            continue  # the diff will create the rule(s); runtime checks apply once it exists
        _check_labels_restore_pin(guard, project_cls, state, snapshot, report)
        field_ids: dict[str, str] = {}
        for ref in guard.fields:
            mapping = state.custom_fields.get(ref.alias) if isinstance(ref, CustomField) else None
            field_ids[ref.alias if isinstance(ref, CustomField) else str(ref)] = (
                mapping.id if mapping is not None else jira_system_field_id(str(ref))
            )
        if edit_fields_by_issue_type:
            for label, live_fields in sorted(edit_fields_by_issue_type.items()):
                off_screen = sorted(key for key, fid in field_ids.items() if fid not in live_fields)
                if off_screen:
                    report.errors.append(
                        f"project {report.project}: guard {guard.alias!r} guards {off_screen}, "
                        f"which are not on the live Edit screen of issuetype {label!r}. "
                        f"Automation's Edit issue action only writes fields the issue's Edit "
                        f"screen exposes — the guard fires, comments, and never restores (its "
                        f"audit log shows the field ignored). Add the field(s) to the Edit "
                        f"screen or drop them from the guard."
                    )
        try:
            actor_id: str | None = (
                await dialect.resolve_user(guard.actor.value)
                if guard.actor
                else (await dialect.find_automation_actor_id())
            )
        except ConfigurationError as exc:
            report.warnings.append(f"project {report.project}: cannot resolve guard {guard.alias!r}'s actor: {exc}")
            continue
        except StintError as exc:
            report.warnings.append(f"project {report.project}: cannot find guard {guard.alias!r}'s actor: {exc}")
            continue
        if security_scheme is not None:
            default_level = next(
                (lvl for lvl in security_scheme.levels if lvl.id == (security_scheme.default_security_level_id or "")),
                None,
            ) or next((lvl for lvl in security_scheme.levels if lvl.is_default), None)
            if default_level is not None:
                member_user_ids = {m.parameter for m in default_level.members if m.type == "user" and m.parameter}
                member_groups = {m.parameter for m in default_level.members if m.type == "group" and m.parameter}
                ok = actor_id in member_user_ids
                if not ok and member_groups:
                    try:
                        ok = bool(await dialect.user_groups(actor_id) & member_groups)
                    except StintError:
                        ok = False
                if not ok:
                    report.warnings.append(
                        f"project {report.project}: guard {guard.alias!r} actor ({actor_id}) is not a "
                        f"member of the project's default security level ({default_level.name!r}) — the "
                        f"actor cannot see the issues it is supposed to revert, so the guard never "
                        f"fires (audit log: \"The flow actor doesn't have permission to view the "
                        f'event that triggered this flow"). Add the actor to the level or declare '
                        f"actor=User(...) with a member."
                    )
        perms = await dialect.user_project_permissions(
            actor_id, proj_snap.id, ["BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS"]
        )
        if perms is None:
            report.infos.append(
                f"project {report.project}: guard {guard.alias!r} actor permissions could not be "
                f"verified (the /permissions/check endpoint is not usable for this account)."
            )
            continue
        missing = sorted(key for key, has in perms.items() if not has)
        if "BROWSE_PROJECTS" in missing or "EDIT_ISSUES" in missing:
            report.warnings.append(
                f"project {report.project}: guard {guard.alias!r} actor ({actor_id}) lacks "
                f"{[m for m in missing if m in ('BROWSE_PROJECTS', 'EDIT_ISSUES')]} — it cannot see "
                f"or edit the issues, so the guard never restores."
            )
        if "ADMINISTER_PROJECTS" in missing:
            report.warnings.append(
                f"project {report.project}: guard {guard.alias!r} actor ({actor_id}) lacks "
                f"ADMINISTER_PROJECTS — the generated restore runs with notifications off, and "
                f'Jira only lets a project admin suppress them (audit log: "To discard the user '
                f'notification either admin or project admin permissions are required"). Give '
                f"the actor project admin or accept watcher notifications."
            )


def _guard_has_labels_field(guard: Any) -> bool:
    from stint.fields import CustomField, LabelsField

    if guard.fields is None:
        return False
    for ref in guard.fields:
        if isinstance(ref, CustomField) and ref.type is LabelsField:
            return True
        if not isinstance(ref, CustomField) and jira_system_field_id(str(ref)) == "labels":
            return True
    return False


def _payload_has_labels_restore(payload: Any) -> bool:
    text = str(payload)
    return "asJsonStringArray" in text and "advancedFields" in text


def _check_labels_restore_pin(
    guard: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Pin the labels restore *shape* from the live rule.

    Runtime restore is build-dependent and needs an executing probe
    (``scripts/probe_text_labels_restore.py``). Check can still verify
    that the live rule carries the advancedFields split form stint writes.
    """
    from stint.audit import guard_rule_aliases

    if not _guard_has_labels_field(guard):
        return
    report.warnings.append(
        f"project {report.project}: guard {guard.alias!r} restores labels through "
        f"advancedFields; runtime restore is build-dependent. Pin it with "
        f"scripts/probe_text_labels_restore.py before trusting the restore."
    )
    for alias in guard_rule_aliases(guard, project_cls):
        mapping = state.automation_rules.get(alias)
        if mapping is None:
            continue
        rule = snapshot.automation_rules.get(mapping.id)
        if rule is None or rule.unreadable:
            continue
        if not _payload_has_labels_restore(rule.payload):
            report.errors.append(
                f"project {report.project}: guard {guard.alias!r} live rule {alias!r} "
                f"does not carry the labels advancedFields restore form"
            )


def _live_edit_screen_fields(
    snapshot: Any,
    proj_snap: Any,
    state: Any,
) -> dict[str, set[str]]:
    """issuetype label -> the field ids on its live Edit screen.

    Resolved through the reflected chain: the project's issue-type screen
    scheme, its per-issuetype screen-scheme mappings, each mapped screen
    scheme's "edit" screen, and that screen's tabs. Empty when any link is
    missing (a project on the global defaults has nothing to compare
    against here).
    """
    itss_id = proj_snap.issuetype_screen_scheme_id or ""
    itss = snapshot.issuetype_screen_schemes.get(itss_id) if itss_id else None
    if itss is None:
        return {}
    label_by_id: dict[str, str] = {}
    for _alias, mapping in (state.issuetypes or {}).items():
        snap = snapshot.issuetypes.get(mapping.id)
        if snap is not None:
            label_by_id[mapping.id] = snap.name
    out: dict[str, set[str]] = {}
    for m in itss.mappings:
        screen_scheme = snapshot.screen_schemes.get(m.screen_scheme_id)
        if screen_scheme is None:
            continue
        edit_screen_id = screen_scheme.mappings.get("edit")
        if not edit_screen_id:
            continue
        screen = snapshot.screens.get(edit_screen_id)
        if screen is None:
            continue
        label = "default" if m.issuetype_id == "default" else label_by_id.get(m.issuetype_id, m.issuetype_id)
        fields: set[str] = set()
        for tab in screen.tabs:
            fields.update(tab.fields)
        out[label] = fields
    return out


def _guard_field_refs(guard: Any, project_cls: type[Project]) -> list[str]:
    """The guard's declared field references (explicit or derived), in the
    same reference space as ``declared_control_fields`` (custom-field alias
    or system field name)."""
    from stint.audit import declared_control_fields
    from stint.fields import CustomField

    if guard.fields is not None:
        return [f.alias if isinstance(f, CustomField) else str(f) for f in guard.fields]
    return sorted({key for keys in declared_control_fields(project_cls).values() for key in keys})


async def _account_id(dialect: Any) -> str | None:
    try:
        return await dialect.my_account_id()
    except Exception:
        return None


async def _check_workflows(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Workflow drift: binding, statuses, transitions, and the transition
    lockout evaluation (read-only — runs the same restrict comparison the
    apply-time guard runs, so a schema change that would strand the
    service account's transitions surfaces at check time too)."""
    from stint.lockout import (
        AccountFacts,
        lost_transitions,
        restrict_rule_parameters,
    )

    scheme_alias = getattr(getattr(project_cls, "__workflow_scheme__", None), "alias", "")
    if not scheme_alias:
        return
    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return  # project existence already reported
    scheme_state = state.workflow_schemes.get(scheme_alias)
    scheme_snap = snapshot.workflow_schemes.get(proj_snap.workflow_scheme_id or "")
    if scheme_state is None or scheme_snap is None:
        return  # not yet applied: the diff will create/adopt/bind
    if scheme_snap.id != scheme_state.id:
        report.errors.append(
            f"workflow_scheme {scheme_alias!r}: project binds scheme {proj_snap.workflow_scheme_id!r} "
            f"but state records {scheme_state.id!r} (out-of-band rebind?)"
        )
    declared_default = getattr(getattr(project_cls, "__workflow_scheme__", None), "default", None)
    declared_default_name = getattr(declared_default, "name", None) or getattr(declared_default, "alias", None)
    if (
        scheme_snap.default_workflow
        and declared_default_name
        and scheme_snap.default_workflow.casefold() != str(declared_default_name).casefold()
    ):
        report.errors.append(
            f"workflow_scheme {scheme_alias!r}: default workflow is {scheme_snap.default_workflow!r} "
            f"in Jira but the schema declares {declared_default_name!r}"
        )
    declared_wf_aliases = {scheme_state.default_workflow, *scheme_state.mappings.values()}
    declared_wf_aliases.discard("")
    for wf_alias in sorted(declared_wf_aliases):
        wf_state = state.workflows.get(wf_alias)
        if wf_state is None:
            continue
        live = next((w for w in snapshot.workflows.values() if w.id == wf_state.id), None)
        if live is None:
            live = snapshot.workflows.get(wf_state.name)
        if live is None:
            report.errors.append(
                f"workflow {wf_alias!r}: state references id {wf_state.id!r} but no workflow "
                f"named {wf_state.name!r} is live in Jira (out-of-band delete?)"
            )
            continue
        project_cls_workflow = _declared_workflow(project_cls, wf_alias)
        if project_cls_workflow is None:
            continue
        declared_name = getattr(project_cls_workflow, "name", None) or wf_state.name
        if live.name != declared_name:
            report.errors.append(
                f"workflow {wf_alias!r}: name is {live.name!r} in Jira but the schema declares {declared_name!r}"
            )
        declared_status_names = {s.name for s in project_cls_workflow.statuses}
        live_status_names = {s.name for s in live.statuses}
        for missing in sorted(declared_status_names - live_status_names):
            report.errors.append(f"workflow {wf_alias!r}: declared status {missing!r} is not on the live workflow")
        live_by_name = {status.name: status for status in live.statuses}
        for status in project_cls_workflow.statuses:
            live_status = live_by_name.get(status.name)
            if live_status is not None and live_status.category != status.category:
                report.errors.append(
                    f"workflow {wf_alias!r}: status {status.name!r} is {live_status.category!r} in Jira "
                    f"but the schema declares {status.category!r}"
                )
        declared_initial = getattr(getattr(project_cls_workflow, "initial", None), "name", None)
        live_initial = next((transition.to_status for transition in live.transitions if transition.is_initial), "")
        if declared_initial and live_initial and live_initial != declared_initial:
            report.errors.append(
                f"workflow {wf_alias!r}: initial status is {live_initial!r} in Jira "
                f"but the schema declares {declared_initial!r}"
            )
        # Status properties drift: declared maps vs the live status node's
        # (the server-enforced whole-issue locks like jira.issue.editable
        # live here, so silent drift is a security-relevant finding).
        declared_props = getattr(project_cls_workflow, "status_properties", None) or {}
        for status_name in sorted(declared_status_names & live_status_names):
            declared = dict(declared_props.get(status_name) or {})
            live_props = dict(live.status_properties.get(status_name) or {})
            if declared != live_props:
                report.warnings.append(
                    f"workflow {wf_alias!r}: status {status_name!r} properties drift — declared "
                    f"{declared or '{}'} vs live {live_props or '{}'}"
                )
        declared_transitions = {t.name: t for t in project_cls_workflow.transitions}
        live_transitions = {t.name: t for t in live.transitions}
        for name in sorted(set(declared_transitions) - set(live_transitions)):
            report.errors.append(
                f"workflow {wf_alias!r}: declared transition {name!r} does not exist on the live workflow"
            )
        for name in sorted(set(live_transitions) - set(declared_transitions)):
            report.warnings.append(
                f"workflow {wf_alias!r}: transition {name!r} is on the live workflow but not declared "
                f"(preserved unmanaged; validators/postfunctions ride along)"
            )
        for name in sorted(set(declared_transitions) & set(live_transitions)):
            declared_t = declared_transitions[name]
            live_t = live_transitions[name]
            declared_to = getattr(declared_t.to, "name", None) or str(declared_t.to)
            if live_t.to_status != declared_to:
                report.errors.append(
                    f"workflow {wf_alias!r}: transition {name!r} goes to {live_t.to_status!r} in Jira "
                    f"but the schema declares {declared_to!r}"
                )
            declared_from = {getattr(status, "name", None) or str(status) for status in declared_t.from_}
            if declared_from != set(live_t.from_statuses):
                report.errors.append(
                    f"workflow {wf_alias!r}: transition {name!r} starts from {sorted(live_t.from_statuses)} "
                    f"in Jira but the schema declares {sorted(declared_from)}"
                )

    # Transition lockout evaluation (read-only): declared restrict vs live
    # restrict for every workflow the scheme references. Same evaluator the
    # apply-time guard runs; roles resolve via the account's project
    # memberships, groups via group-id lookup, permissions via
    # /mypermissions.
    facts = await AccountFacts.load(dialect)
    account_id = facts.account_id
    account_groups = facts.groups
    group_ids = await dialect.resolve_group_ids(sorted(account_groups)) if account_groups else {}
    memberships = await dialect.project_role_memberships(proj_snap.id, account_id)
    global_roles = await dialect.global_project_role_ids()
    role_ids = held_role_ids(memberships, global_roles)
    before: dict[str, dict[str, str] | None] = {}
    after: dict[str, dict[str, str] | None] = {}
    permission_keys: set[str] = set()
    for wf_alias in sorted(declared_wf_aliases):
        wf_state = state.workflows.get(wf_alias)
        declared = _declared_workflow(project_cls, wf_alias)
        if wf_state is None or declared is None:
            continue
        live = next((w for w in snapshot.workflows.values() if w.id == wf_state.id), None) or snapshot.workflows.get(
            wf_state.name
        )
        if live is None:
            continue
        declared_names = {t.name for t in declared.transitions}
        for t in live.transitions:
            params = restrict_rule_parameters(t.conditions)
            key = f"{wf_state.name}:{t.name}"
            before[key] = params
            # Undeclared live transitions, including INITIAL Create, are
            # preserved unmanaged. Apply-time lockout already copies them
            # into the after set; check must do the same or it reports
            # those transitions as deleted.
            if t.name not in declared_names:
                after[key] = params
            if params:
                permission_keys.update(k.strip() for k in str(params.get("permissionKeys", "")).split(",") if k.strip())
        for t in declared.transitions:
            user_values = [h.value for h in t.restrict_to if isinstance(h, User)]
            resolved_users: dict[str, str] = {}
            for value in user_values:
                if "@" in value:
                    try:
                        resolved_users[value] = await dialect.resolve_user(value)
                    except ConfigurationError:
                        resolved_users[value] = value
                else:
                    resolved_users[value] = value
            resolved = _declared_restrict_parameters(
                t.restrict_to,
                snapshot.project_roles,
                group_ids,
                resolved_users,
                state=state,
            )
            after[f"{wf_state.name}:{t.name}"] = resolved
            if resolved:
                permission_keys.update(
                    k.strip() for k in str(resolved.get("permissionKeys", "")).split(",") if k.strip()
                )
    held: set[str] = set()
    keys = sorted(permission_keys)
    if keys:
        have = await dialect.my_project_permissions(proj_snap.id, keys)
        held = {key for key, ok in have.items() if ok}
    lost = lost_transitions(
        before,
        after,
        account_id=account_id,
        account_role_ids=role_ids,
        account_group_ids=set(group_ids.values()),
        held_permission_keys=held,
    )
    if lost:
        report.errors.append(
            f"applying the declared workflow restrict set would take away the authenticated "
            f"account's ability to use transition(s) {sorted(lost)}; regenerate with "
            f"--allow-lockout to force it"
        )


def _declared_restrict_parameters(
    holders: list[Any],
    role_name_to_id: dict[str, str],
    group_name_to_id: dict[str, str],
    resolved_users: dict[str, str],
    *,
    state: Any = None,
) -> dict[str, str] | None:
    """Declared restrict holders → restrict-rule parameters (check-time
    form, best-effort). Unresolvable role/group names return None
    (conservatively unrestricted — the apply-time resolution is
    authoritative and raises on unknown names). ``resolved_users`` maps
    declared user values (emails) to accountIds, pre-resolved by the
    async caller."""
    roles = [h.name for h in holders if isinstance(h, ProjectRole)]
    groups = [h.name for h in holders if isinstance(h, Group)]
    users = [h.value for h in holders if isinstance(h, User)]
    perms = [h.key for h in holders if isinstance(h, Permission)]
    if not (roles or groups or users or perms):
        return None
    from stint.roles import role_ids_by_declared

    lookup = role_ids_by_declared(
        role_name_to_id,
        state_roles=getattr(state, "project_roles", None) if state is not None else None,
        declared_roles=registry.roles,
    )
    folded_roles = casefold_role_index(lookup)
    role_ids = [folded_roles.get(n.casefold()) for n in roles]
    if roles and any(rid is None for rid in role_ids):
        return None
    group_ids = [group_name_to_id.get(n) for n in groups]
    if groups and any(gid is None for gid in group_ids):
        return None
    resolved: dict[str, str] = {}
    if role_ids:
        resolved["roleIds"] = ",".join(str(rid) for rid in role_ids)
    if group_ids:
        resolved["groupIds"] = ",".join(str(gid) for gid in group_ids)
    if users:
        resolved["accountIds"] = ",".join(resolved_users.get(v, v) for v in users)
    if perms:
        resolved["permissionKeys"] = ",".join(perms)
    return resolved or None


def _declared_workflow(project_cls: type[Project], wf_alias: str):
    """The declared Workflow object for an alias, searched through the
    project's bound WorkflowScheme (default + mappings)."""
    scheme = getattr(project_cls, "__workflow_scheme__", None)
    if scheme is None:
        return None
    if getattr(scheme.default, "alias", "") == wf_alias:
        return scheme.default
    for workflow in (scheme.mappings or {}).values():
        if getattr(workflow, "alias", "") == wf_alias:
            return workflow
    return None


async def _permission_catalog(dialect: Any) -> set[str] | None:
    """Live permission keys from ``GET /permissions``, or None when unread."""
    client = getattr(dialect, "client", None)
    api_root = getattr(dialect, "api_root", "/rest/api/3")
    if client is None:
        return None
    try:
        payload = await client.get_json(f"{api_root}/permissions")
    except StintError:
        return None
    permissions = payload.get("permissions") if isinstance(payload, dict) else None
    if not isinstance(permissions, dict):
        return None
    return {str(key) for key in permissions}


async def _check_permission_scheme(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Compare the declared ``__permission_scheme__`` binding and grants
    against the snapshot."""
    scheme = getattr(project_cls, "__permission_scheme__", None)
    if scheme is None:
        return
    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return
    mapping = state.permission_schemes.get(scheme.alias)
    if mapping is None:
        report.errors.append(
            f"permission scheme {scheme.alias!r} is not in state; run `stint stamp` or `stint upgrade` first."
        )
    elif proj_snap.permission_scheme_id is not None and proj_snap.permission_scheme_id != mapping.id:
        report.errors.append(
            f"project {report.project} is bound to permission scheme {proj_snap.permission_scheme_id!r} "
            f"but the schema binds {scheme.alias!r} ({mapping.id!r})"
        )
    catalog = await _permission_catalog(dialect)
    if catalog is not None:
        for permission in getattr(scheme, "grants", {}) or {}:
            if permission not in catalog:
                report.errors.append(
                    f"permission scheme {scheme.alias!r} grants {permission!r}, which "
                    f"GET /permissions does not list on this tenant"
                )
    scheme_snap = snapshot.permission_schemes.get(proj_snap.permission_scheme_id or "")
    if scheme_snap is None:
        return
    live_grants = list(scheme_snap.grants)
    live: set[tuple[str, str, str]] = {
        (g.permission, holder_kind_key(g.holder_type), g.holder_parameter) for g in live_grants
    }
    declared: set[tuple[str, str, str]] = set()
    unresolved_role_permissions: set[str] = set()
    recorded_copy_from = mapping.copy_from if mapping is not None else None
    copy_from = scheme.copy_from or recorded_copy_from
    for permission, holders in scheme.grants.items():
        for holder in holders:
            from stint.schema.permissions import (
                holder_jira_type,
            )
            from stint.schema.permissions import (
                holder_parameter as holder_param,
            )

            holder_type = holder_jira_type(holder)
            declared_value = holder_param(holder)
            try:
                if is_holder_kind(holder_type, HolderKind.PROJECT_ROLE):
                    resolved = resolve_declared_role_id(
                        declared_value,
                        live_roles=snapshot.project_roles or {},
                        state_roles=getattr(state, "project_roles", None),
                        declared_roles=registry.roles,
                    )
                    if resolved is None:
                        resolved = await dialect.resolve_permission_holder(holder_type, declared_value)
                else:
                    resolved = await dialect.resolve_permission_holder(holder_type, declared_value)
            except ConfigurationError as exc:
                report.warnings.append(
                    f"permission scheme {scheme.alias!r}: cannot resolve {holder_type} holder {declared_value!r}: {exc}"
                )
                if is_holder_kind(holder_type, HolderKind.PROJECT_ROLE):
                    unresolved_role_permissions.add(permission)
                continue
            key = (permission, holder_kind_key(holder_type), resolved or "")
            declared.add(key)
            if key not in live:
                report.errors.append(
                    f"permission scheme {scheme.alias!r}: grant {permission} to {holder_type} "
                    f"{declared_value!r} is not in the live scheme ({_ROLE_LOCKOUT_NOTE})"
                )
    for grant in sorted(live_grants, key=lambda g: (g.permission, g.holder_type, g.holder_parameter)):
        key = (grant.permission, holder_kind_key(grant.holder_type), grant.holder_parameter)
        if key in declared:
            continue
        if (
            is_holder_kind(grant.holder_type, HolderKind.PROJECT_ROLE)
            and grant.permission in unresolved_role_permissions
        ):
            continue
        if copy_from is None:
            report.warnings.append(
                f"permission scheme {scheme.alias!r}: grant {grant.permission} to {grant.holder_type} "
                f"{grant.holder_parameter!r} is in the live scheme but not declared in the schema"
            )
        else:
            report.warnings.append(
                f"permission scheme {scheme.alias!r}: grant {grant.permission} to {grant.holder_type} "
                f"{grant.holder_parameter!r} is inherited/unmanaged (copy_from={copy_from!r})"
            )


async def _check_notification_scheme(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Compare the declared ``__notification_scheme__`` binding and recipients."""
    from stint.schema.notifications import (
        is_managed_notification,
        notification_type_key,
    )

    scheme = getattr(project_cls, "__notification_scheme__", None)
    if scheme is None:
        return
    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return
    mapping = state.notification_schemes.get(scheme.alias)
    if mapping is None:
        report.errors.append(
            f"notification scheme {scheme.alias!r} is not in state; run `stint stamp` or `stint upgrade` first."
        )
    elif proj_snap.notification_scheme_id is not None and proj_snap.notification_scheme_id != mapping.id:
        report.errors.append(
            f"project {report.project} is bound to notification scheme {proj_snap.notification_scheme_id!r} "
            f"but the schema binds {scheme.alias!r} ({mapping.id!r})"
        )
    scheme_id = proj_snap.notification_scheme_id or (mapping.id if mapping is not None else "")
    scheme_snap = snapshot.notification_schemes.get(scheme_id)
    if scheme_snap is None:
        return
    live: set[tuple[str, str, str]] = {
        (item.event_id, notification_type_key(item.notification_type), item.parameter)
        for item in scheme_snap.notifications
    }
    declared: set[tuple[str, str, str]] = set()
    unresolved_events: set[str] = set()
    for event_id, notification_type, parameter in scheme.declared_notifications():
        try:
            if notification_type_key(notification_type) == "projectrole":
                resolved = resolve_declared_role_id(
                    parameter,
                    live_roles=snapshot.project_roles or {},
                    state_roles=getattr(state, "project_roles", None),
                    declared_roles=registry.roles,
                )
                if resolved is None:
                    resolved = await dialect.resolve_notification_recipient(notification_type, parameter)
            else:
                resolved = await dialect.resolve_notification_recipient(notification_type, parameter)
        except ConfigurationError as exc:
            report.warnings.append(
                f"notification scheme {scheme.alias!r}: cannot resolve {notification_type} "
                f"recipient {parameter!r}: {exc}"
            )
            if notification_type_key(notification_type) == "projectrole":
                unresolved_events.add(event_id)
            continue
        key = (event_id, notification_type_key(notification_type), resolved or "")
        declared.add(key)
        if key not in live:
            report.errors.append(
                f"notification scheme {scheme.alias!r}: {notification_type} recipient {parameter!r} "
                f"on event {event_id} is not in the live scheme"
            )
    for item in scheme_snap.notifications:
        if not is_managed_notification(event_id=item.event_id, notification_type=item.notification_type):
            report.warnings.append(
                f"notification scheme {scheme.alias!r}: {item.notification_type} on event {item.event_id} is unmanaged"
            )
            continue
        if notification_type_key(item.notification_type) == "projectrole" and item.event_id in unresolved_events:
            continue
        key = (item.event_id, notification_type_key(item.notification_type), item.parameter)
        if key not in declared:
            report.warnings.append(
                f"notification scheme {scheme.alias!r}: {item.notification_type} recipient "
                f"{item.parameter!r} on event {item.event_id} is in the live scheme but not declared"
            )


async def _check_security_scheme(
    dialect: Any,
    project_cls: type[Project],
    state: Any,
    snapshot: Any,
    report: CheckReport,
) -> None:
    """Compare the declared ``__security_scheme__`` against the snapshot.

    Missing declared levels and members are errors (the repo says they
    exist and Jira does not). Extra live levels and managed members are
    warnings: ``stint check`` used to compare additively, so a level the
    schema dropped still looked fine and kept guarding issues. Holder
    types the schema cannot declare are warnings and are not treated as
    removable drift.
    """
    from stint.schema.security import canonical_security_member_type

    scheme = getattr(project_cls, "__security_scheme__", None)
    if scheme is None:
        return
    proj_snap = snapshot.projects.get(project_cls.__key__)
    if proj_snap is None:
        return
    mapping = state.security_schemes.get(scheme.alias)
    if mapping is None:
        report.errors.append(
            f"security scheme {scheme.alias!r} is not in state; run `stint stamp` or `stint upgrade` first."
        )
        return
    if proj_snap.issue_security_scheme_id and proj_snap.issue_security_scheme_id != mapping.id:
        report.errors.append(
            f"project {report.project} is bound to issue security scheme "
            f"{proj_snap.issue_security_scheme_id!r} but the schema binds "
            f"{scheme.alias!r} ({mapping.id!r})"
        )
    scheme_snap = snapshot.security_schemes.get(mapping.id)
    if scheme_snap is None:
        report.errors.append(
            f"security scheme {scheme.alias!r}: state references id {mapping.id!r} but it is not in Jira"
        )
        return
    if scheme_snap.name != (scheme.name or scheme.alias):
        report.warnings.append(
            f"security scheme {scheme.alias!r}: live name {scheme_snap.name!r} "
            f"does not match declared {(scheme.name or scheme.alias)!r}"
        )
    live_by_id = {level.id: level for level in scheme_snap.levels}
    live_by_name = {level.name: level for level in scheme_snap.levels}
    matched: set[str] = set()
    for level in scheme.levels:
        found = live_by_id.get(mapping.level_ids.get(level.id or level.name, ""))
        if found is None:
            found = live_by_name.get(level.name)
        designation = level.id or level.name
        if found is None:
            report.errors.append(
                f"security scheme {scheme.alias!r}: level {level.name!r} ({designation}) is not in the live scheme"
            )
            continue
        matched.add(found.id)
        if found.description != (level.description or ""):
            report.warnings.append(
                f"security scheme {scheme.alias!r}: level {level.name!r} description differs "
                f"(live {found.description!r}, declared {level.description!r})"
            )
        declared_keys: set[tuple[str, str]] = set()
        live_keys = {
            (holder_kind_key(canonical_security_member_type(live.type) or live.type), live.parameter or "")
            for live in found.members
        }
        for member in level.members:
            canonical = canonical_security_member_type(member.type) or member.type
            try:
                if is_holder_kind(canonical, HolderKind.PROJECT_ROLE) and member.name:
                    resolved = resolve_declared_role_id(
                        member.name,
                        live_roles=snapshot.project_roles or {},
                        state_roles=getattr(state, "project_roles", None),
                        declared_roles=registry.roles,
                    )
                    if resolved is None:
                        resolved = await dialect.resolve_security_level_member(
                            member_type=canonical,
                            member_value=member.name,
                        )
                else:
                    resolved = await dialect.resolve_security_level_member(
                        member_type=canonical,
                        member_value=member.name,
                    )
            except ConfigurationError as exc:
                report.warnings.append(
                    f"security scheme {scheme.alias!r}: cannot resolve {canonical} member {member.name!r}: {exc}"
                )
                continue
            key = (holder_kind_key(canonical), resolved or "")
            declared_keys.add(key)
            # The raw declared value also counts: a group name and an
            # already-resolved accountId both appear as the live parameter.
            if key not in live_keys and (holder_kind_key(canonical), member.name) not in live_keys:
                report.errors.append(
                    f"security scheme {scheme.alias!r}: level {level.name!r} member "
                    f"{canonical} {member.name or canonical!r} is not in the live level"
                )
        for live in found.members:
            canonical = canonical_security_member_type(live.type)
            shown = live.parameter or (canonical or live.type)
            if canonical is None:
                report.warnings.append(
                    f"security scheme {scheme.alias!r}: level {level.name!r} member type "
                    f"{live.type!r} ({live.parameter!r}) is not declarable and is left in place"
                )
                continue
            if (holder_kind_key(canonical), live.parameter or "") in declared_keys:
                continue
            report.warnings.append(
                f"security scheme {scheme.alias!r}: level {level.name!r} member "
                f"{canonical} {shown!r} is in Jira but not declared. "
                f"Re-run revision with --allow-delete to remove it."
            )
    for live in scheme_snap.levels:
        if live.id in matched:
            continue
        report.warnings.append(
            f"security scheme {scheme.alias!r}: level {live.name!r} ({live.id}) is in Jira "
            f"but not in the schema. It still guards issues. Re-run revision with "
            f"--allow-delete, and set level_replacements[{live.name!r}] if issues use it."
        )


def _check_issuetype(
    it: type[IssueType],
    state: Any,
    snapshot: Any,
    report: CheckReport,
    scheme_members: set[str] | None,
    create_fields: dict[str, set[str]],
) -> None:
    """Compare one declared issuetype (and its fields) against the snapshot."""
    label = it.__name__
    alias = getattr(it, "__alias__", "")
    it_mapping = state.issuetypes.get(alias)
    if it_mapping is None:
        report.errors.append(
            f"{label}: issuetype {alias!r} is not in state; run `stint stamp` or `stint upgrade` first."
        )
        return
    it_snap = snapshot.issuetypes.get(it_mapping.id)
    if it_snap is None:
        report.errors.append(f"{label}: issuetype {alias!r} (id {it_mapping.id}) does not exist on the tenant")
    elif it_snap.name != it.__title__:
        report.warnings.append(
            f"{label}: issuetype renamed on the tenant: declared {it.__title__!r}, live {it_snap.name!r}"
        )
    declared_avatar = getattr(it, "__avatar__", None)
    if it_snap is not None and declared_avatar is not None and str(it_snap.avatar_id) != str(declared_avatar):
        report.warnings.append(
            f"{label}: issuetype avatar drifted: declared {declared_avatar!r}, live {it_snap.avatar_id!r}"
        )
    if scheme_members is not None and it_mapping.id not in scheme_members:
        report.errors.append(
            f"{label}: issuetype {alias!r} (id {it_mapping.id}) is not on project {report.project}'s issue-type scheme"
        )

    meta_fields = create_fields.get(it_mapping.id)
    if meta_fields is None:
        report.errors.append(f"{label}: no create screen for this issuetype on project {report.project}")
        return
    # createmeta answers Jira's real field ids ("fixVersions"); the
    # reference space is lowercase. Compare case-folded.
    meta_ids = {jira_system_field_id(f) for f in meta_fields}

    for attr_name, field_info in it.model_fields.items():
        if attr_name == "key" or attr_name in _CREATE_EXEMPT:
            continue
        cf = next((m for m in field_info.metadata if isinstance(m, CustomField)), None)
        if cf is None:
            if jira_system_field_id(attr_name) not in meta_ids:
                report.errors.append(
                    f"{label}.{attr_name}: system field {attr_name!r} is not on the create screen for this issuetype"
                )
            continue

        mapping = state.custom_fields.get(cf.alias)
        if mapping is None:
            report.errors.append(
                f"{label}.{attr_name}: custom field {cf.alias!r} is not in state; "
                f"run `stint stamp` or `stint upgrade` first."
            )
            continue
        cf_snap = snapshot.custom_fields.get(mapping.id)
        if cf_snap is None:
            report.errors.append(
                f"{label}.{attr_name}: custom field {cf.alias!r} ({mapping.id}) does not exist on the tenant"
            )
            continue
        live_options, live_children, context_label = _live_options_for_check(
            cf, cf_snap, mapping, report.project, getattr(it, "__alias__", "")
        )
        if cf.type in _SELECT_STYLES:
            declared = list(_declared_options_for_check(cf, report.project, getattr(it, "__alias__", "")))
            live = set(live_options)
            missing = [o for o in declared if o not in live]
            if missing:
                report.errors.append(
                    f"{label}.{attr_name}: option(s) {missing} missing from field "
                    f"{cf.name!r} ({mapping.id}){context_label}; live options: {sorted(live)}"
                )
            extra = sorted(live - set(declared))
            if extra:
                report.warnings.append(
                    f"{label}.{attr_name}: field {cf.name!r} has option(s) not declared in the schema: {extra}"
                )
        if cf.type is CascadingSelectField:
            declared_children = _declared_child_options_for_check(cf, report.project, getattr(it, "__alias__", ""))
            for parent, children in declared_children.items():
                live_child_set = set(live_children.get(parent, ()))
                missing = [c for c in children if c not in live_child_set]
                if missing:
                    report.errors.append(
                        f"{label}.{attr_name}: child option(s) {missing} missing under parent "
                        f"{parent!r} of field {cf.name!r} ({mapping.id}){context_label}"
                    )
                extra = sorted(live_child_set - set(children))
                if extra:
                    report.warnings.append(
                        f"{label}.{attr_name}: field {cf.name!r} has child option(s) under "
                        f"parent {parent!r} not declared in the schema: {extra}"
                    )
        if cf.description and cf_snap.description and cf_snap.description != cf.description:
            report.warnings.append(f"{label}.{attr_name}: field {cf.name!r} description changed on the tenant")
        if mapping.id not in meta_fields:
            report.errors.append(
                f"{label}.{attr_name}: field {cf.alias!r} ({mapping.id}) is not on the create screen for this issuetype"
            )


def _context_for_issue(cf: CustomField, project_key: str, issue_alias: str) -> Any:
    """Declared context that applies to this project and issue type, if any."""
    matches = []
    for ctx in cf.contexts:
        if ctx.projects and project_key not in ctx.projects:
            continue
        if ctx.issue_types and issue_alias not in ctx.issue_types:
            continue
        matches.append(ctx)
    specific = [ctx for ctx in matches if ctx.projects]
    if specific:
        return specific[0]
    return matches[0] if matches else None


def _declared_options_for_check(cf: CustomField, project_key: str, issue_alias: str) -> tuple[str, ...]:
    ctx = _context_for_issue(cf, project_key, issue_alias)
    if ctx is None or ctx.options is None:
        return tuple(cf.options)
    return tuple(ctx.options)


def _declared_child_options_for_check(cf: CustomField, project_key: str, issue_alias: str) -> dict[str, list[str]]:
    ctx = _context_for_issue(cf, project_key, issue_alias)
    if ctx is None or ctx.child_options is None:
        return dict(cf.child_options)
    return dict(ctx.child_options)


def _live_options_for_check(
    cf: CustomField,
    cf_snap: Any,
    mapping: Any,
    project_key: str,
    issue_alias: str,
) -> tuple[Any, Any, str]:
    ctx = _context_for_issue(cf, project_key, issue_alias)
    if ctx is None:
        return cf_snap.options, cf_snap.child_options, ""
    state_ctx = mapping.contexts.get(ctx.alias)
    live = None
    if state_ctx is not None:
        live = next((item for item in cf_snap.contexts if item.id == state_ctx.id), None)
    if live is None:
        named = [item for item in cf_snap.contexts if item.name == ctx.name]
        live = named[0] if len(named) == 1 else None
    if live is None:
        return cf_snap.options, cf_snap.child_options, f" context {ctx.alias!r}"
    return live.options, live.child_options, f" context {ctx.alias!r}"


async def _createmeta_fields(dialect: Any, project_key: str) -> dict[str, set[str]]:
    """issuetype id -> set of field keys settable on create.

    Read-only: one ``GET /issue/createmeta?projectKeys=...&expand=projects.issuetypes.fields``.
    """
    raw = await dialect.get_createmeta(project_key)
    out: dict[str, set[str]] = {}
    if not isinstance(raw, dict):
        return out
    for proj in raw.get("projects") or []:
        for it in proj.get("issuetypes") or []:
            fields = it.get("fields") or {}
            out[str(it.get("id", ""))] = set(fields.keys())
    return out


_DELETE_REGISTRY_TABLE = {
    "DeleteCustomField": "custom_fields",
    "DeleteIssueType": "issuetypes",
    "DeleteScreen": "screens",
    "DeleteScreenScheme": "screen_schemes",
    "DeleteFieldConfiguration": "field_configurations",
    "DeleteIssueTypeScheme": "issuetype_schemes",
    "DeleteIssueTypeScreenScheme": "issuetype_screen_schemes",
    "DeleteFieldConfigurationScheme": "field_configuration_schemes",
    "DeleteIssueSecurityScheme": "security_schemes",
    "DeletePermissionScheme": "permission_schemes",
    "DeleteNotificationScheme": "notification_schemes",
    "DeleteWorkflow": "workflows",
    "DeleteWorkflowScheme": "workflow_schemes",
    "DeleteAutomationRule": "automation_rules",
    "DeleteProject": "projects",
    "DeleteComponent": "components",
    "DeleteVersion": "versions",
}


async def _resolve_member_params(dialect: Any, desired: Any) -> dict[str, str]:
    """Resolve declared user emails the same way ``revision --autogenerate`` does."""
    resolved: dict[str, str] = {}
    resolve_user = getattr(dialect, "resolve_user", None)
    resolve_member = getattr(dialect, "resolve_security_level_member", None)
    for scheme in desired.security_schemes.values():
        for level in scheme.levels:
            for member in level.members:
                if (
                    not is_holder_kind(member.type, HolderKind.USER)
                    or "@" not in member.value
                    or member.value in resolved
                ):
                    continue
                if resolve_member is not None:
                    resolved[member.value] = await resolve_member(member_type="user", member_value=member.value)
                elif resolve_user is not None:
                    resolved[member.value] = await resolve_user(member.value)
    if resolve_user is None:
        return resolved
    for project in desired.projects.values():
        for role in project.roles:
            for actor_type, actor_value in role.actors:
                if not is_holder_kind(actor_type, HolderKind.USER) or "@" not in actor_value or actor_value in resolved:
                    continue
                resolved[actor_value] = await resolve_user(actor_value)
    for scheme in desired.permission_schemes.values():
        for grant in scheme.grants:
            if (
                not is_holder_kind(grant.holder_type, HolderKind.USER)
                or "@" not in grant.holder_parameter
                or grant.holder_parameter in resolved
            ):
                continue
            resolved[grant.holder_parameter] = await resolve_user(grant.holder_parameter)
    from stint.schema.notifications import notification_type_key

    for scheme in desired.notification_schemes.values():
        for _event_id, notification_type, parameter in scheme.notifications:
            if notification_type_key(notification_type) != "user" or "@" not in parameter or parameter in resolved:
                continue
            resolved[parameter] = await resolve_user(parameter)
    for rule in desired.automation_rules.values():
        declared_users: list[str] = []
        if rule.actor and "@" in rule.actor:
            declared_users.append(rule.actor)
        for _name, kind, declared in rule.refs:
            if kind == "user" and "@" in declared:
                declared_users.append(declared)
        for email in declared_users:
            if email not in resolved:
                resolved[email] = await resolve_user(email)
    for component in desired.components.values():
        if component.lead and "@" in component.lead and component.lead not in resolved:
            resolved[component.lead] = await resolve_user(component.lead)
    return resolved


def _foreign_delete(change: Any, desired: Any) -> bool:
    """True when allow_delete would drop an object that another schema module still declares."""
    table = _DELETE_REGISTRY_TABLE.get(type(change).__name__)
    alias = getattr(change, "alias", None)
    if table is None or not alias:
        return False
    from stint.registry import registry

    registered = getattr(registry, table)
    desired_table = getattr(desired, table)
    return alias in registered and alias not in desired_table


async def _report_schema_drift(
    dialect: Any,
    project_cls: type[Project],
    snapshot: Any,
    state: StateFile,
    report: CheckReport,
) -> None:
    """Surface the same declared-vs-live drift ``revision --autogenerate`` sees.

    Check's own comparisons cover the insert path. The diff covers the rest
    of the schema: screens, schemes, workflows, rules, bindings, and roles.
    ``allow_delete=True`` so destructive drift revision would emit is an
    error here too. A pending change is an error, because the tenant does
    not match the declaration. Diff warnings stay warnings.
    """
    from dataclasses import fields, is_dataclass

    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import diff
    from stint.registry import registry

    # ``engine.check`` is also called with a Project class whose module was
    # never imported into the registry. Diffing an empty desired snapshot
    # would report every state mapping as an orphan.
    registered = any(
        cls is project_cls or getattr(cls, "__key__", None) == project_cls.__key__ for cls in registry.projects.values()
    )
    if not registered:
        return
    module = getattr(project_cls, "_declared_module", None) or project_cls.__module__
    desired = build_desired_snapshot(project_module=module)
    member_params = await _resolve_member_params(dialect, desired)
    result = diff(
        desired=desired,
        snapshot=snapshot,
        state=state,
        allow_delete=True,
        member_params=member_params,
    )
    seen = set(report.errors) | set(report.warnings)
    for change in result.changes:
        if _foreign_delete(change, desired):
            continue
        label = type(change).__name__
        alias = getattr(change, "alias", None) or getattr(change, "scheme_alias", None) or ""
        detail = ""
        if is_dataclass(change):
            bits = []
            for item in fields(change):
                value = getattr(change, item.name)
                if item.name in {"alias", "scheme_alias"} or value in (None, "", (), [], {}):
                    continue
                bits.append(f"{item.name}={value!r}")
            detail = "; ".join(bits)
        message = f"schema drift: {label}"
        if alias:
            message += f" {alias}"
        if detail:
            message += f" ({detail})"
        if message not in seen:
            report.errors.append(message)
            seen.add(message)
    for warning in result.warnings:
        # A state file can hold mappings for another project. Those are not
        # drift in the project being checked.
        if "is in state but not in schema" in warning:
            continue
        message = f"schema drift: {warning}"
        if message not in seen:
            report.warnings.append(message)
            seen.add(message)
