"""Diff a DesiredSnapshot against a reflected Snapshot, using the StateFile
as the management boundary.

Rules:
  - Aliases declared in schema but absent from state          → CREATE
  - Aliases in state AND in schema                            → strict per-attribute UPDATE(s)
  - Aliases in state but NOT in schema                        → DELETE (requires allow_delete=True)
  - Objects in Jira not tracked by state and not in schema    → IGNORED (out of management)
  - Aliases in state but their Jira id is absent from snapshot → WARNING (drift)

Emits ordered `Change` records grouped by op family. The sort module turns
this into a final phase-ordered list for emission.

Implementations live in domain modules. This package re-exports them so
``from stint.autogen.diff import diff`` stays valid.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from stint.autogen.desired import DesiredSnapshot

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _alias_by_custom_field_id,
    _emit_remembered_unhides,
    _fc_field_key,
    _fcs_mappings_changed,
    _find_project_by_id,
    _index_fc_items,
    _itss_mappings_changed,
    _maybe_emit_set_scheme,
    _missing_screen_fields,
    _screen_field_key,
    _screen_field_key_from_live,
    _screen_field_keys,
    _warn_orphans,
    field_configuration_item_changes,
)
from stint.autogen.diff.automation import (
    _actor_drift,
    _desired_scope_projects,
    _diff_automation_rules,
    _diff_resolve_refs,
    _rule_payload_comparable,
    _scope_apis,
)
from stint.autogen.diff.catalogs import _diff_priorities, _diff_resolutions
from stint.autogen.diff.changes import (
    AddCustomFieldOption,
    AddNotification,
    AddPermissionGrant,
    AddProjectRoleActor,
    AddScreenTab,
    AddScreenTabField,
    AddSecurityLevel,
    AddSecurityLevelMember,
    AdoptAutomationRule,
    AdoptComponent,
    AdoptPriority,
    AdoptProjectRole,
    AdoptResolution,
    AdoptVersion,
    AdoptWorkflow,
    AdoptWorkflowScheme,
    Change,
    ClearDefaultSecurityLevel,
    CreateAutomationRule,
    CreateComponent,
    CreateCustomField,
    CreateCustomFieldContext,
    CreateFieldConfiguration,
    CreateFieldConfigurationScheme,
    CreateIssueSecurityScheme,
    CreateIssueType,
    CreateIssueTypeScheme,
    CreateIssueTypeScreenScheme,
    CreateNotificationScheme,
    CreatePermissionScheme,
    CreatePriority,
    CreateProject,
    CreateProjectRole,
    CreateResolution,
    CreateScreen,
    CreateScreenScheme,
    CreateVersion,
    CreateWorkflow,
    CreateWorkflowScheme,
    DeleteAutomationRule,
    DeleteComponent,
    DeleteCustomField,
    DeleteCustomFieldContext,
    DeleteFieldConfiguration,
    DeleteFieldConfigurationScheme,
    DeleteIssueSecurityScheme,
    DeleteIssueType,
    DeleteIssueTypeScheme,
    DeleteIssueTypeScreenScheme,
    DeleteNotificationScheme,
    DeletePermissionScheme,
    DeleteProject,
    DeleteProjectRole,
    DeleteScreen,
    DeleteScreenScheme,
    DeleteVersion,
    DeleteWorkflow,
    DeleteWorkflowScheme,
    DiffResult,
    ReleaseVersion,
    RemoveCustomFieldOption,
    RemoveNotification,
    RemovePermissionGrant,
    RemoveProjectRoleActor,
    RemoveScreenTab,
    RemoveScreenTabField,
    RemoveSecurityLevel,
    RemoveSecurityLevelMember,
    SetAutomationRuleScope,
    SetAutomationRuleState,
    SetCustomFieldContextDefault,
    SetDefaultSecurityLevel,
    SetFieldConfigurationItem,
    SetProjectFieldConfigurationScheme,
    SetProjectIssueSecurityScheme,
    SetProjectIssueTypeScheme,
    SetProjectIssueTypeScreenScheme,
    SetProjectNotificationScheme,
    SetProjectPermissionScheme,
    SetProjectWorkflowScheme,
    UpdateAutomationRule,
    UpdateComponent,
    UpdateCustomField,
    UpdateCustomFieldContext,
    UpdateFieldConfiguration,
    UpdateFieldConfigurationScheme,
    UpdateIssueSecurityScheme,
    UpdateIssueType,
    UpdateIssueTypeScheme,
    UpdateIssueTypeScreenScheme,
    UpdateNotificationScheme,
    UpdatePermissionScheme,
    UpdatePriority,
    UpdateProject,
    UpdateProjectRole,
    UpdateResolution,
    UpdateScreen,
    UpdateScreenScheme,
    UpdateSecurityLevel,
    UpdateVersion,
    UpdateWorkflow,
    UpdateWorkflowScheme,
    WorkflowTransitionSpec,
)
from stint.autogen.diff.components import _diff_components, _diff_versions
from stint.autogen.diff.fields import (
    _diff_custom_fields,
    _diff_fcs,
    _diff_field_configurations,
    _diff_issuetypes,
)
from stint.autogen.diff.notifications import _diff_notification_schemes
from stint.autogen.diff.permissions import (
    _diff_permission_schemes,
    _diff_project_roles,
    _diff_role_objects,
    _live_role_by_name,
    _project_role_id,
    _resolve_grant_parameter,
    _resolve_project_key,
)
from stint.autogen.diff.projects import (
    _diff_its,
    _diff_projects,
)
from stint.autogen.diff.screens import (
    _diff_itss,
    _diff_screen_schemes,
    _diff_screens,
)
from stint.autogen.diff.security import (
    _diff_security_default_level,
    _diff_security_level_members,
    _diff_security_schemes,
    _resolve_declared_security_member,
    _security_level_replacement,
)
from stint.autogen.diff.workflows import (
    _declared_status_properties,
    _declared_transition_specs,
    _diff_workflow_schemes,
    _diff_workflows,
    _mappings_by_alias,
    _maybe_emit_set_workflow_scheme,
    _resolved_scheme_mappings,
    _restrict_comparable,
)


# ── Top-level diff ───────────────────────────────────────────────────
def diff(
    *,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool = False,
    member_params: dict[str, str] | None = None,
) -> DiffResult:
    """Return ordered Change list + warnings. Phase order applied by emit.

    `allow_delete` is required for any destructive op (delete_*, remove_option).
    Destructive ops are silently dropped (with a warning) when False.

    `member_params` (optional) maps declared security level member values to
    their resolved ``holder.parameter`` form (declared user email →
    accountId). The caller resolves them where the dialect is reachable;
    the diff itself stays sync so it can be exercised without HTTP.

    Role actors, permission-scheme grant holders, automation rule actors,
    and automation user refs declared as user emails use the same map.
    Project-role grant holders are resolved against the snapshot's global
    role-name → id map inside the diff (no HTTP needed).
    """
    r = DiffResult()

    _diff_custom_fields(r, desired, snapshot, state, allow_delete)
    _diff_issuetypes(r, desired, snapshot, state, allow_delete)
    _diff_field_configurations(r, desired, snapshot, state, allow_delete)
    _diff_screens(r, desired, snapshot, state, allow_delete)
    _diff_screen_schemes(r, desired, snapshot, state, allow_delete)
    _diff_its(r, desired, snapshot, state, allow_delete)
    _diff_itss(r, desired, snapshot, state, allow_delete)
    _diff_fcs(r, desired, snapshot, state, allow_delete)
    _diff_projects(r, desired, snapshot, state, allow_delete)
    _diff_security_schemes(r, desired, snapshot, state, allow_delete, member_params=member_params)
    _diff_permission_schemes(r, desired, snapshot, state, allow_delete, member_params=member_params)
    _diff_notification_schemes(r, desired, snapshot, state, allow_delete, member_params=member_params)
    _diff_role_objects(r, desired, snapshot, state, allow_delete)
    _diff_priorities(r, desired, snapshot, state, allow_delete)
    _diff_resolutions(r, desired, snapshot, state, allow_delete)
    _diff_project_roles(r, desired, snapshot, state, allow_delete, member_params=member_params)
    _diff_components(r, desired, snapshot, state, allow_delete, member_params=member_params)
    _diff_versions(r, desired, snapshot, state, allow_delete)
    _diff_workflows(r, desired, snapshot, state, allow_delete, member_params=member_params)
    _diff_workflow_schemes(r, desired, snapshot, state, allow_delete)
    _diff_automation_rules(r, desired, snapshot, state, allow_delete, member_params=member_params)
    return r


__all__ = [
    "AddCustomFieldOption",
    "AddNotification",
    "AddPermissionGrant",
    "AddProjectRoleActor",
    "AddScreenTab",
    "AddScreenTabField",
    "AddSecurityLevel",
    "AddSecurityLevelMember",
    "AdoptAutomationRule",
    "AdoptComponent",
    "AdoptPriority",
    "AdoptProjectRole",
    "AdoptResolution",
    "AdoptVersion",
    "AdoptWorkflow",
    "AdoptWorkflowScheme",
    "Change",
    "ClearDefaultSecurityLevel",
    "CreateAutomationRule",
    "CreateComponent",
    "CreateCustomField",
    "CreateCustomFieldContext",
    "CreateFieldConfiguration",
    "CreateFieldConfigurationScheme",
    "CreateIssueSecurityScheme",
    "CreateIssueType",
    "CreateIssueTypeScheme",
    "CreateIssueTypeScreenScheme",
    "CreateNotificationScheme",
    "CreatePermissionScheme",
    "CreatePriority",
    "CreateProject",
    "CreateProjectRole",
    "CreateResolution",
    "CreateScreen",
    "CreateScreenScheme",
    "CreateVersion",
    "CreateWorkflow",
    "CreateWorkflowScheme",
    "DeleteAutomationRule",
    "DeleteComponent",
    "DeleteCustomField",
    "DeleteCustomFieldContext",
    "DeleteFieldConfiguration",
    "DeleteFieldConfigurationScheme",
    "DeleteIssueSecurityScheme",
    "DeleteIssueType",
    "DeleteIssueTypeScheme",
    "DeleteIssueTypeScreenScheme",
    "DeleteNotificationScheme",
    "DeletePermissionScheme",
    "DeleteProject",
    "DeleteProjectRole",
    "DeleteScreen",
    "DeleteScreenScheme",
    "DeleteVersion",
    "DeleteWorkflow",
    "DeleteWorkflowScheme",
    "DiffResult",
    "ReleaseVersion",
    "RemoveCustomFieldOption",
    "RemoveNotification",
    "RemovePermissionGrant",
    "RemoveProjectRoleActor",
    "RemoveScreenTab",
    "RemoveScreenTabField",
    "RemoveSecurityLevel",
    "RemoveSecurityLevelMember",
    "SetAutomationRuleScope",
    "SetAutomationRuleState",
    "SetCustomFieldContextDefault",
    "SetDefaultSecurityLevel",
    "SetFieldConfigurationItem",
    "SetProjectFieldConfigurationScheme",
    "SetProjectIssueSecurityScheme",
    "SetProjectIssueTypeScheme",
    "SetProjectIssueTypeScreenScheme",
    "SetProjectNotificationScheme",
    "SetProjectPermissionScheme",
    "SetProjectWorkflowScheme",
    "UpdateAutomationRule",
    "UpdateComponent",
    "UpdateCustomField",
    "UpdateCustomFieldContext",
    "UpdateFieldConfiguration",
    "UpdateFieldConfigurationScheme",
    "UpdateIssueSecurityScheme",
    "UpdateIssueType",
    "UpdateIssueTypeScheme",
    "UpdateIssueTypeScreenScheme",
    "UpdateNotificationScheme",
    "UpdatePermissionScheme",
    "UpdatePriority",
    "UpdateProject",
    "UpdateProjectRole",
    "UpdateResolution",
    "UpdateScreen",
    "UpdateScreenScheme",
    "UpdateSecurityLevel",
    "UpdateVersion",
    "UpdateWorkflow",
    "UpdateWorkflowScheme",
    "WorkflowTransitionSpec",
    "_actor_drift",
    "_alias_by_custom_field_id",
    "_declared_status_properties",
    "_declared_transition_specs",
    "_desired_scope_projects",
    "_diff_automation_rules",
    "_diff_components",
    "_diff_custom_fields",
    "_diff_fcs",
    "_diff_field_configurations",
    "_diff_issuetypes",
    "_diff_its",
    "_diff_itss",
    "_diff_notification_schemes",
    "_diff_permission_schemes",
    "_diff_priorities",
    "_diff_project_roles",
    "_diff_projects",
    "_diff_resolutions",
    "_diff_resolve_refs",
    "_diff_role_objects",
    "_diff_screen_schemes",
    "_diff_screens",
    "_diff_security_default_level",
    "_diff_security_level_members",
    "_diff_security_schemes",
    "_diff_versions",
    "_diff_workflow_schemes",
    "_diff_workflows",
    "_emit_remembered_unhides",
    "_fc_field_key",
    "_fcs_mappings_changed",
    "_find_project_by_id",
    "_index_fc_items",
    "_itss_mappings_changed",
    "_live_role_by_name",
    "_mappings_by_alias",
    "_maybe_emit_set_scheme",
    "_maybe_emit_set_workflow_scheme",
    "_missing_screen_fields",
    "_project_role_id",
    "_resolve_declared_security_member",
    "_resolve_grant_parameter",
    "_resolve_project_key",
    "_resolved_scheme_mappings",
    "_restrict_comparable",
    "_rule_payload_comparable",
    "_scope_apis",
    "_screen_field_key",
    "_screen_field_key_from_live",
    "_screen_field_keys",
    "_security_level_replacement",
    "_warn_orphans",
    "diff",
    "field_configuration_item_changes",
]
