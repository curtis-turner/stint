"""Diff projects and issue-type schemes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _find_project_by_id,
    _maybe_emit_set_scheme,
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    CreateIssueTypeScheme,
    CreateProject,
    DeleteIssueTypeScheme,
    DeleteProject,
    DiffResult,
    SetProjectFieldConfigurationScheme,
    SetProjectIssueSecurityScheme,
    SetProjectIssueTypeScheme,
    SetProjectIssueTypeScreenScheme,
    SetProjectPermissionScheme,
    SetProjectWorkflowScheme,
    UpdateIssueTypeScheme,
    UpdateProject,
)
from stint.autogen.diff.permissions import (
    _resolve_project_key,
)
from stint.autogen.diff.workflows import (
    _maybe_emit_set_workflow_scheme,
)


# ── IssueTypeScheme ──────────────────────────────────────────────────
def _diff_its(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.issuetype_schemes.items():
        if alias not in state.issuetype_schemes:
            r.changes.append(
                CreateIssueTypeScheme(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    issuetypes=want.issuetypes,
                    default_issuetype=want.default_issuetype,
                )
            )
            continue
        existing_id = state.issuetype_schemes[alias].id
        actual = snapshot.issuetype_schemes.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"issuetype_scheme {alias!r}: state references id {existing_id!r} but it's not present in Jira"
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        # Compare desired issuetype aliases (resolved to ids via state) against actual ids.
        desired_ids: list[str] = []
        for it_alias in want.issuetypes:
            m = state.issuetypes.get(it_alias)
            if m is None:
                # Member is a desired issuetype that hasn't been stamped/created yet —
                # the diff for that issuetype runs earlier in the same migration. Skip
                # the list-level compare; the create-side change is what matters here.
                desired_ids = []
                break
            desired_ids.append(m.id)
        members_change: tuple[str, ...] | None = None
        if desired_ids and tuple(desired_ids) != tuple(actual.issuetype_ids):
            members_change = want.issuetypes
        default_m = state.issuetypes.get(want.default_issuetype)
        default_change: str | None = None
        if default_m is not None and actual.default_issuetype_id != default_m.id:
            default_change = want.default_issuetype
        if any(c is not None for c in (name_change, desc_change, members_change, default_change)):
            r.changes.append(
                UpdateIssueTypeScheme(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                    issuetypes=members_change,
                    default_issuetype=default_change,
                )
            )

    if allow_delete:
        for alias in sorted(state.issuetype_schemes):
            if alias not in desired.issuetype_schemes:
                r.changes.append(DeleteIssueTypeScheme(alias=alias))
    else:
        _warn_orphans(
            r,
            "issuetype_scheme",
            state.issuetype_schemes,
            desired.issuetype_schemes,
        )


# ── Projects ─────────────────────────────────────────────────────────
def _diff_projects(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.projects.items():
        if alias not in state.projects:
            r.changes.append(
                CreateProject(
                    alias=alias,
                    key=want.key,
                    name=want.name,
                    project_type_key=want.project_type_key,
                    lead=want.lead,
                    description=want.description,
                    lead_role=want.lead_role,
                )
            )
            if want.issuetype_scheme is not None:
                r.changes.append(
                    SetProjectIssueTypeScheme(
                        project_alias=alias,
                        scheme_alias=want.issuetype_scheme,
                    )
                )
            if want.issuetype_screen_scheme is not None:
                r.changes.append(
                    SetProjectIssueTypeScreenScheme(
                        project_alias=alias,
                        scheme_alias=want.issuetype_screen_scheme,
                    )
                )
            if want.field_configuration_scheme is not None:
                r.changes.append(
                    SetProjectFieldConfigurationScheme(
                        project_alias=alias,
                        scheme_alias=want.field_configuration_scheme,
                    )
                )
            if want.security_scheme is not None:
                r.changes.append(
                    SetProjectIssueSecurityScheme(
                        project_alias=alias,
                        scheme_alias=want.security_scheme,
                    )
                )
            if want.permission_scheme is not None:
                r.changes.append(
                    SetProjectPermissionScheme(
                        project_alias=alias,
                        scheme_alias=want.permission_scheme,
                    )
                )
            if want.workflow_scheme is not None:
                r.changes.append(
                    SetProjectWorkflowScheme(
                        project_alias=alias,
                        scheme_alias=want.workflow_scheme,
                        live=False,
                    )
                )
            continue
        # Existing project — name/lead/description diff.
        existing_id = state.projects[alias].id
        actual = _find_project_by_id(snapshot, existing_id)
        if actual is None:
            r.warnings.append(f"project {alias!r}: state references id {existing_id!r} but it's not present in Jira")
            continue
        # Style mismatch is informational only — Jira does not allow style
        # conversion via REST. The schema needs to align with Jira, or the
        # project needs to be recreated by hand.
        existing_style = state.projects[alias].style
        if existing_style and existing_style != want.style:
            r.warnings.append(
                f"project {alias!r}: schema declares {want.style!r} but state "
                f"records {existing_style!r}. Jira does not support style "
                f"conversion via REST; align the schema or recreate the project."
            )
        name_change = want.name if actual.name != want.name else None
        # Lead drift is intentionally NOT auto-detected on existing projects.
        # The schema declares __lead__ as an email, but the reflected snapshot
        # reports the backend identity (Jira Cloud accountId).
        # The two are never directly comparable, so comparing them would emit an
        # UpdateProject lead change on every autogenerate run forever. Lead is
        # still applied on project creation; change an existing project's lead
        # with a hand-written migration. (#7 follow-up)
        if name_change is not None:
            r.changes.append(UpdateProject(alias=alias, name=name_change))
        # L21: description drift used to be silently undetectable because
        # ProjectSnapshot carried no description; /project/search provides
        # it now. Team-managed snapshots leave description "" (lives in the
        # work-type, not PUT /project), so skips there.
        if actual.description != want.description and state.projects[alias].style != "team-managed":
            r.changes.append(UpdateProject(alias=alias, description=want.description))
        # Scheme rebinds when the project's actual binding drifts from desired.
        # Skip when the desired scheme alias isn't yet in state — the create-
        # side change emits the binding for newly-created schemes.
        _maybe_emit_set_scheme(
            r,
            project_alias=alias,
            desired_scheme=want.issuetype_scheme,
            state_table=state.issuetype_schemes,
            actual_id=actual.issuetype_scheme_id,
            change_cls=SetProjectIssueTypeScheme,
        )
        _maybe_emit_set_scheme(
            r,
            project_alias=alias,
            desired_scheme=want.issuetype_screen_scheme,
            state_table=state.issuetype_screen_schemes,
            actual_id=actual.issuetype_screen_scheme_id,
            change_cls=SetProjectIssueTypeScreenScheme,
        )
        _maybe_emit_set_scheme(
            r,
            project_alias=alias,
            desired_scheme=want.field_configuration_scheme,
            state_table=state.field_configuration_schemes,
            actual_id=actual.field_configuration_scheme_id,
            change_cls=SetProjectFieldConfigurationScheme,
        )
        _maybe_emit_set_scheme(
            r,
            project_alias=alias,
            desired_scheme=want.security_scheme,
            state_table=state.security_schemes,
            actual_id=actual.issue_security_scheme_id,
            change_cls=SetProjectIssueSecurityScheme,
        )
        _maybe_emit_set_scheme(
            r,
            project_alias=alias,
            desired_scheme=want.permission_scheme,
            state_table=state.permission_schemes,
            actual_id=actual.permission_scheme_id,
            change_cls=SetProjectPermissionScheme,
        )
        _maybe_emit_set_workflow_scheme(
            r,
            project_alias=alias,
            desired_scheme=want.workflow_scheme or "",
            state=state,
            actual_scheme_id=actual.workflow_scheme_id,
            project_in_state=True,
        )

    if allow_delete:
        for alias in sorted(state.projects):
            if alias not in desired.projects:
                # Need the key to render delete_project; pull from snapshot if known.
                key = _resolve_project_key(alias, state, snapshot) or alias
                r.changes.append(DeleteProject(alias=alias, key=key))
    else:
        _warn_orphans(r, "project", state.projects, desired.projects)


__all__ = [
    "_diff_its",
    "_diff_projects",
]
