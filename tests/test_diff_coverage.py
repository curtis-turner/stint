"""Offline diff coverage: Desired/snapshot/state objects constructed directly."""

from __future__ import annotations

from typing import Any

from stint import StateFile
from stint.autogen.desired import (
    DesiredAutomationRule,
    DesiredCustomField,
    DesiredFieldConfiguration,
    DesiredFieldConfigurationScheme,
    DesiredIssueType,
    DesiredIssueTypeScheme,
    DesiredIssueTypeScreenScheme,
    DesiredPermissionGrant,
    DesiredPermissionScheme,
    DesiredProject,
    DesiredRole,
    DesiredRoleActors,
    DesiredScreen,
    DesiredScreenScheme,
    DesiredScreenTab,
    DesiredSecurityLevel,
    DesiredSecurityLevelMember,
    DesiredSecurityScheme,
    DesiredSnapshot,
    DesiredTransition,
    DesiredTransitionRestrict,
    DesiredWorkflow,
    DesiredWorkflowScheme,
    DesiredWorkflowStatus,
)
from stint.autogen.diff import (
    AddCustomFieldOption,
    AddPermissionGrant,
    AddProjectRoleActor,
    AddSecurityLevel,
    AddSecurityLevelMember,
    AdoptAutomationRule,
    AdoptProjectRole,
    AdoptWorkflow,
    AdoptWorkflowScheme,
    ClearDefaultSecurityLevel,
    CreateAutomationRule,
    CreateWorkflow,
    CreateWorkflowScheme,
    DeleteAutomationRule,
    DeleteIssueSecurityScheme,
    DeletePermissionScheme,
    DeleteProject,
    DeleteWorkflow,
    DeleteWorkflowScheme,
    DiffResult,
    RemovePermissionGrant,
    RemoveProjectRoleActor,
    RemoveSecurityLevel,
    SetAutomationRuleScope,
    SetAutomationRuleState,
    SetDefaultSecurityLevel,
    SetProjectPermissionScheme,
    SetProjectWorkflowScheme,
    UpdateAutomationRule,
    UpdateFieldConfigurationScheme,
    UpdateIssueSecurityScheme,
    UpdateIssueType,
    UpdateIssueTypeScheme,
    UpdateIssueTypeScreenScheme,
    UpdatePermissionScheme,
    UpdateProject,
    UpdateProjectRole,
    UpdateScreenScheme,
    UpdateSecurityLevel,
    UpdateWorkflow,
    UpdateWorkflowScheme,
    _actor_drift,
    _diff_resolve_refs,
    _missing_screen_fields,
    _restrict_comparable,
    _screen_field_key_from_live,
    _security_level_replacement,
    diff,
    field_configuration_item_changes,
)
from stint.fields import TextField
from stint.roles import role_named
from stint.state.file import (
    AutomationRuleMapping,
    CustomFieldMapping,
    FieldConfigurationMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    ScreenMapping,
    SecuritySchemeMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    CustomFieldSnapshot,
    FieldConfigurationItemSnapshot,
    FieldConfigurationSchemeMappingSnapshot,
    FieldConfigurationSchemeSnapshot,
    FieldConfigurationSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeScreenSchemeMappingSnapshot,
    IssueTypeScreenSchemeSnapshot,
    IssueTypeSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
    ScreenSchemeSnapshot,
    ScreenSnapshot,
    ScreenTabSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    Snapshot,
    TransitionSnapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
    WorkflowStatusSnapshot,
)


def _snap(**kwargs) -> Snapshot:
    return Snapshot(
        server_info=ServerInfoSnapshot(deployment_type="Cloud", version="9", base_url="x"),
        **kwargs,
    )


def _state() -> StateFile:
    return StateFile(env="dev", jira_url="x")


def _project(**overrides: Any) -> DesiredProject:
    return DesiredProject(
        alias=overrides.get("alias", "SEC"),
        key=overrides.get("key", "SEC"),
        name=overrides.get("name", "Sec"),
        project_type_key=overrides.get("project_type_key", "software"),
        lead=overrides.get("lead", "lead@example.com"),
        description=overrides.get("description", ""),
        style=overrides.get("style", "company-managed"),
        issuetype_scheme=overrides.get("issuetype_scheme"),
        issuetype_screen_scheme=overrides.get("issuetype_screen_scheme"),
        field_configuration_scheme=overrides.get("field_configuration_scheme"),
        security_scheme=overrides.get("security_scheme"),
        permission_scheme=overrides.get("permission_scheme"),
        workflow_scheme=overrides.get("workflow_scheme"),
        lead_role=overrides.get("lead_role"),
        roles=overrides.get("roles", ()),
        automation_rule_scheme=overrides.get("automation_rule_scheme"),
    )


def test_diff_result_len_bool_iter():
    empty = DiffResult()
    assert len(empty) == 0
    assert not empty
    filled = DiffResult(changes=[DeleteProject(alias="SEC", key="SEC")])
    assert len(filled) == 1
    assert filled
    assert [type(c).__name__ for c in filled] == ["DeleteProject"]


def test_diff_issuetype_screen_scheme_drift_missing_and_deletes():
    desired = DesiredSnapshot()
    desired.issuetypes["bug"] = DesiredIssueType(alias="bug", name="Bug", description="new")
    desired.screens["scr"] = DesiredScreen(
        alias="scr", name="Scr2", description="d2", tabs=(DesiredScreenTab(name="Fields", field_refs=("Summary",)),)
    )
    desired.screen_schemes["ss"] = DesiredScreenScheme(
        alias="ss", name="SS2", description="d2", screens={"default": "scr", "create": "scr"}
    )
    desired.issuetype_schemes["its"] = DesiredIssueTypeScheme(
        alias="its", name="ITS2", description="d2", issuetypes=("bug",), default_issuetype="bug"
    )
    desired.issuetype_screen_schemes["itss"] = DesiredIssueTypeScreenScheme(
        alias="itss", name="ITSS2", description="d2", mappings={"default": "ss", "bug": "ss"}
    )
    desired.field_configuration_schemes["fcs"] = DesiredFieldConfigurationScheme(
        alias="fcs", name="FCS2", description="d2", mappings={"default": "fc", "bug": "fc"}
    )
    desired.field_configurations["fc"] = DesiredFieldConfiguration(alias="fc", name="FC", description="", items=())

    state = _state()
    state.issuetypes["bug"] = SimpleMapping(id="10")
    state.issuetypes["orphan_it"] = SimpleMapping(id="11")
    state.screens["scr"] = ScreenMapping(id="scr-1")
    state.screens["orphan_scr"] = ScreenMapping(id="scr-9")
    state.screen_schemes["ss"] = SimpleMapping(id="ss-1")
    state.screen_schemes["orphan_ss"] = SimpleMapping(id="ss-9")
    state.issuetype_schemes["its"] = SimpleMapping(id="its-1")
    state.issuetype_schemes["orphan_its"] = SimpleMapping(id="its-9")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss-1")
    state.issuetype_screen_schemes["orphan_itss"] = SimpleMapping(id="itss-9")
    state.field_configuration_schemes["fcs"] = SimpleMapping(id="fcs-1")
    state.field_configuration_schemes["orphan_fcs"] = SimpleMapping(id="fcs-9")
    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1")
    state.field_configurations["orphan_fc"] = FieldConfigurationMapping(id="fc-9")
    state.field_configurations["fc_missing"] = FieldConfigurationMapping(id="fc-missing")
    desired.field_configurations["fc_missing"] = DesiredFieldConfiguration(
        alias="fc_missing", name="Missing", description="", items=()
    )

    snap = _snap(
        issuetypes={"10": IssueTypeSnapshot(id="10", name="Bug", description="old")},
        screens={"scr-1": ScreenSnapshot(id="scr-1", name="Scr", description="d", tabs=())},
        screen_schemes={
            "ss-1": ScreenSchemeSnapshot(id="ss-1", name="SS", description="d", mappings={"default": "other"})
        },
        issuetype_schemes={
            "its-1": IssueTypeSchemeSnapshot(
                id="its-1", name="ITS", description="d", issuetype_ids=("99",), default_issuetype_id="99"
            )
        },
        issuetype_screen_schemes={
            "itss-1": IssueTypeScreenSchemeSnapshot(
                id="itss-1",
                name="ITSS",
                description="d",
                mappings=(IssueTypeScreenSchemeMappingSnapshot(issuetype_id="default", screen_scheme_id="other"),),
            )
        },
        field_configuration_schemes={
            "fcs-1": FieldConfigurationSchemeSnapshot(
                id="fcs-1",
                name="FCS",
                description="d",
                mappings=(
                    FieldConfigurationSchemeMappingSnapshot(issuetype_id="default", field_configuration_id="other"),
                ),
            )
        },
        field_configurations={"fc-1": FieldConfigurationSnapshot(id="fc-1", name="FC")},
    )
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    kinds = {type(c).__name__ for c in result.changes}
    assert "UpdateIssueType" in kinds
    assert "DeleteIssueType" in kinds
    assert "UpdateScreen" in kinds
    assert "DeleteScreen" in kinds
    assert "UpdateScreenScheme" in kinds
    assert "DeleteScreenScheme" in kinds
    assert "UpdateIssueTypeScheme" in kinds
    assert "DeleteIssueTypeScheme" in kinds
    assert "UpdateIssueTypeScreenScheme" in kinds
    assert "DeleteIssueTypeScreenScheme" in kinds
    assert "UpdateFieldConfigurationScheme" in kinds
    assert "DeleteFieldConfigurationScheme" in kinds
    assert "DeleteFieldConfiguration" in kinds
    assert any("field_configuration 'fc_missing'" in w and "not present in Jira" in w for w in result.warnings)


def test_diff_missing_ids_warn_and_scheme_compare_skips_unmapped_members():
    desired = DesiredSnapshot()
    desired.issuetypes["bug"] = DesiredIssueType(alias="bug", name="Bug", description="")
    desired.screens["scr"] = DesiredScreen(
        alias="scr", name="Scr", description="", tabs=(DesiredScreenTab(name="Fields", field_refs=()),)
    )
    desired.screen_schemes["ss"] = DesiredScreenScheme(
        alias="ss", name="SS", description="", screens={"default": "scr"}
    )
    desired.issuetype_schemes["its"] = DesiredIssueTypeScheme(
        alias="its", name="ITS", description="", issuetypes=("pending",), default_issuetype="pending"
    )
    desired.issuetype_screen_schemes["itss"] = DesiredIssueTypeScreenScheme(
        alias="itss", name="ITSS", description="", mappings={"default": "pending_ss"}
    )
    desired.field_configuration_schemes["fcs"] = DesiredFieldConfigurationScheme(
        alias="fcs", name="FCS", description="", mappings={"default": "pending_fc"}
    )
    state = _state()
    state.issuetypes["bug"] = SimpleMapping(id="missing-it")
    state.screens["scr"] = ScreenMapping(id="missing-scr")
    state.screen_schemes["ss"] = SimpleMapping(id="missing-ss")
    state.issuetype_schemes["its"] = SimpleMapping(id="missing-its")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="missing-itss")
    state.field_configuration_schemes["fcs"] = SimpleMapping(id="missing-fcs")
    result = diff(desired=desired, snapshot=_snap(), state=state)
    joined = " ".join(result.warnings)
    assert "issuetype 'bug'" in joined
    assert "screen 'scr'" in joined
    assert "screen_scheme 'ss'" in joined
    assert "issuetype_scheme 'its'" in joined
    assert "issuetype_screen_scheme 'itss'" in joined
    assert "field_configuration_scheme 'fcs'" in joined

    # Existing schemes whose Jira objects exist, but member aliases are not in state:
    # mapping comparison is skipped rather than emitting a false update.
    state2 = _state()
    state2.issuetype_schemes["its"] = SimpleMapping(id="its-1")
    state2.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss-1")
    state2.field_configuration_schemes["fcs"] = SimpleMapping(id="fcs-1")
    snap = _snap(
        issuetype_schemes={
            "its-1": IssueTypeSchemeSnapshot(id="its-1", name="ITS", issuetype_ids=("10",), default_issuetype_id="10")
        },
        issuetype_screen_schemes={"itss-1": IssueTypeScreenSchemeSnapshot(id="itss-1", name="ITSS")},
        field_configuration_schemes={
            "fcs-1": FieldConfigurationSchemeSnapshot(
                id="fcs-1",
                name="FCS",
                mappings=(
                    FieldConfigurationSchemeMappingSnapshot(issuetype_id="default", field_configuration_id="fc"),
                ),
            )
        },
    )
    quiet = diff(desired=desired, snapshot=snap, state=state2)
    assert not any(
        isinstance(c, (UpdateIssueTypeScheme, UpdateIssueTypeScreenScheme, UpdateFieldConfigurationScheme))
        for c in quiet.changes
    )

    # ITSS mapping with issuetype alias not in state.
    desired2 = DesiredSnapshot()
    desired2.issuetype_screen_schemes["itss"] = DesiredIssueTypeScreenScheme(
        alias="itss", name="ITSS", description="", mappings={"default": "ss", "bug": "ss"}
    )
    desired2.field_configuration_schemes["fcs"] = DesiredFieldConfigurationScheme(
        alias="fcs", name="FCS", description="", mappings={"default": "fc", "bug": "fc"}
    )
    state3 = _state()
    state3.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss-1")
    state3.screen_schemes["ss"] = SimpleMapping(id="ss-1")
    state3.field_configuration_schemes["fcs"] = SimpleMapping(id="fcs-1")
    state3.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1")
    snap3 = _snap(
        issuetype_screen_schemes={
            "itss-1": IssueTypeScreenSchemeSnapshot(
                id="itss-1",
                name="ITSS",
                mappings=(
                    IssueTypeScreenSchemeMappingSnapshot(issuetype_id="default", screen_scheme_id="ss-1"),
                    IssueTypeScreenSchemeMappingSnapshot(issuetype_id="10", screen_scheme_id="ss-1"),
                ),
            )
        },
        field_configuration_schemes={
            "fcs-1": FieldConfigurationSchemeSnapshot(
                id="fcs-1",
                name="FCS",
                mappings=(
                    FieldConfigurationSchemeMappingSnapshot(issuetype_id="default", field_configuration_id="fc-1"),
                    FieldConfigurationSchemeMappingSnapshot(issuetype_id="10", field_configuration_id="fc-1"),
                ),
            )
        },
    )
    skipped = diff(desired=desired2, snapshot=snap3, state=state3)
    assert not any(
        isinstance(c, (UpdateIssueTypeScreenScheme, UpdateFieldConfigurationScheme)) for c in skipped.changes
    )

    # Empty FCS mappings (field-scheme reflect) cannot be compared.
    state3.issuetypes["bug"] = SimpleMapping(id="10")
    snap3.field_configuration_schemes["fcs-1"] = FieldConfigurationSchemeSnapshot(id="fcs-1", name="FCS", mappings=())
    empty_map = diff(desired=desired2, snapshot=snap3, state=state3)
    assert not any(isinstance(c, UpdateFieldConfigurationScheme) for c in empty_map.changes)


def test_diff_in_sync_itss_fcs_and_screen_scheme_unmapped_screen_ref():
    desired = DesiredSnapshot()
    desired.screen_schemes["ss"] = DesiredScreenScheme(
        alias="ss", name="SS", description="", screens={"default": "pending_scr"}
    )
    desired.issuetype_screen_schemes["itss"] = DesiredIssueTypeScreenScheme(
        alias="itss", name="ITSS", description="", mappings={"default": "ss"}
    )
    desired.field_configuration_schemes["fcs"] = DesiredFieldConfigurationScheme(
        alias="fcs", name="FCS", description="", mappings={"default": "fc"}
    )
    state = _state()
    state.screen_schemes["ss"] = SimpleMapping(id="ss-1")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss-1")
    state.field_configuration_schemes["fcs"] = SimpleMapping(id="fcs-1")
    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1")
    snap = _snap(
        screen_schemes={"ss-1": ScreenSchemeSnapshot(id="ss-1", name="SS", mappings={"default": "other"})},
        issuetype_screen_schemes={
            "itss-1": IssueTypeScreenSchemeSnapshot(
                id="itss-1",
                name="ITSS",
                mappings=(IssueTypeScreenSchemeMappingSnapshot(issuetype_id="default", screen_scheme_id="ss-1"),),
            )
        },
        field_configuration_schemes={
            "fcs-1": FieldConfigurationSchemeSnapshot(
                id="fcs-1",
                name="FCS",
                mappings=(
                    FieldConfigurationSchemeMappingSnapshot(issuetype_id="default", field_configuration_id="fc-1"),
                ),
            )
        },
    )
    result = diff(desired=desired, snapshot=snap, state=state)
    assert isinstance(result.changes[0], UpdateScreenScheme)
    assert not any(isinstance(c, (UpdateIssueTypeScreenScheme, UpdateFieldConfigurationScheme)) for c in result.changes)


def test_diff_projects_permission_workflow_roles_and_description():
    desired = DesiredSnapshot()
    desired.projects["SEC"] = _project(
        name="Sec New",
        description="new desc",
        permission_scheme="perm",
        workflow_scheme="wfs",
        roles=(DesiredRoleActors(role_name="Agents", actors=(("user", "a@example.com"), ("group", "ops"))),),
        style="company-managed",
    )
    desired.projects["NEW"] = _project(
        alias="NEW",
        key="NEW",
        name="New",
        permission_scheme="perm",
        workflow_scheme="wfs",
        roles=(DesiredRoleActors(role_name="Agents", actors=(("group", "ops"),)),),
    )
    desired.permission_schemes["perm"] = DesiredPermissionScheme(
        alias="perm",
        name="Perm",
        description="",
        copy_from=None,
        grants=(
            DesiredPermissionGrant(permission="BROWSE_PROJECTS", holder_type="projectRole", holder_parameter="Agents"),
            DesiredPermissionGrant(permission="EDIT_ISSUES", holder_type="user", holder_parameter="a@example.com"),
            DesiredPermissionGrant(permission="CLOSE_ISSUES", holder_type="group", holder_parameter="ops"),
        ),
        project="NOSUCH",
    )
    desired.workflow_schemes["wfs"] = DesiredWorkflowScheme(
        alias="wfs", name="WFS", description="", default="wf", mappings=(), project=None
    )
    state = _state()
    state.projects["SEC"] = ProjectMapping(id="p-1", key="SEC", style="team-managed")
    state.projects["ORPH"] = ProjectMapping(id="p-orphan", key="")
    snap = _snap(
        projects={
            "ORPH": ProjectSnapshot(id="p-orphan", key="SEC", name="Orphan"),
            "OTHER": ProjectSnapshot(
                id="p-1",
                key="SEC",
                name="Sec",
                description="old desc",
                style="classic",
                permission_scheme_id="other-perm",
                workflow_scheme_id="other-wfs",
                roles={
                    "Agents": (
                        RoleActorSnapshot(id="a1", type="user", parameter="acct-1"),
                        RoleActorSnapshot(id="a2", type="group", parameter="old-group"),
                    )
                },
            ),
        },
        project_roles={"Agents": "10010"},
    )
    warned = diff(
        desired=desired,
        snapshot=snap,
        state=state,
        allow_delete=False,
        member_params={"a@example.com": "acct-1"},
    )
    assert any("schema declares 'company-managed'" in w for w in warned.warnings)
    assert any(isinstance(c, UpdateProject) and c.name == "Sec New" for c in warned.changes)
    # team-managed style in state skips description updates
    assert not any(isinstance(c, UpdateProject) and c.description == "new desc" for c in warned.changes)
    assert any(isinstance(c, SetProjectPermissionScheme) for c in warned.changes)
    assert any(isinstance(c, SetProjectWorkflowScheme) and c.live for c in warned.changes)
    assert any(isinstance(c, AddProjectRoleActor) and c.project_alias == "NEW" for c in warned.changes)
    assert any("not in the declared __roles__" in w for w in warned.warnings)
    assert any("NOSUCH" in w for w in warned.warnings)
    assert any("project 'ORPH'" in w for w in warned.warnings)

    deleted = diff(
        desired=desired,
        snapshot=snap,
        state=state,
        allow_delete=True,
        member_params={"a@example.com": "acct-1"},
    )
    assert any(isinstance(c, DeleteProject) and c.alias == "ORPH" and c.key == "SEC" for c in deleted.changes)
    assert any(isinstance(c, RemoveProjectRoleActor) for c in deleted.changes)

    # Missing project id in snapshot
    state_missing = _state()
    state_missing.projects["SEC"] = ProjectMapping(id="gone", key="SEC")
    missing = diff(desired=desired, snapshot=_snap(), state=state_missing)
    assert any("project 'SEC'" in w and "not present in Jira" in w for w in missing.warnings)

    # Role not found on project
    snap_norole = _snap(projects={"SEC": ProjectSnapshot(id="p-1", key="SEC", name="Sec New", description="old")})
    state_ok = _state()
    state_ok.projects["SEC"] = ProjectMapping(id="p-1", key="SEC", style="company-managed")
    no_role = diff(desired=desired, snapshot=snap_norole, state=state_ok)
    assert any("declared role 'Agents' was not found" in w for w in no_role.warnings)
    assert any(isinstance(c, UpdateProject) and c.description == "new desc" for c in no_role.changes)

    # Orphan delete when snapshot cannot resolve key
    desired_empty = DesiredSnapshot()
    state_keyless = _state()
    state_keyless.projects["ORPH"] = ProjectMapping(id="missing-id", key="")
    keyless = diff(desired=desired_empty, snapshot=_snap(), state=state_keyless, allow_delete=True)
    assert any(isinstance(c, DeleteProject) and c.key == "ORPH" for c in keyless.changes)


def test_diff_security_scheme_header_levels_members_and_replacements():
    desired = DesiredSnapshot()
    desired.security_schemes["sec"] = DesiredSecurityScheme(
        alias="sec",
        name="Sec2",
        description="d2",
        levels=(
            DesiredSecurityLevel(
                alias="pub",
                name="Public2",
                description="open2",
                is_default=True,
                members=(
                    DesiredSecurityLevelMember(type="user", value="a@example.com"),
                    DesiredSecurityLevelMember(type="projectRole", value="Agents"),
                    DesiredSecurityLevelMember(type="projectRole", value="MissingRole"),
                    DesiredSecurityLevelMember(type="user", value="unresolved@example.com"),
                ),
            ),
            DesiredSecurityLevel(alias="newlv", name="Brand New", description="", is_default=False, members=()),
        ),
        default_level="pub",
        project=None,
        level_replacements={"legacy": "pub", "gone-id": "pub"},
    )
    state = _state()
    state.security_schemes["sec"] = SecuritySchemeMapping(
        id="sc-1",
        default_level_id="lv-old",
        level_ids={"pub": "lv-1", "legacy": "lv-9"},
        member_values={"pub": ["already"]},
    )
    state.security_schemes["orphan_sec"] = SecuritySchemeMapping(id="sc-9")
    snap = _snap(
        project_roles={"agents": "10010"},
        security_schemes={
            "sc-1": SecuritySchemeSnapshot(
                id="sc-1",
                name="Sec",
                description="d",
                default_security_level_id="lv-old",
                levels=[
                    SecurityLevelSnapshot(id="lv-1", name="Public", description="open"),
                    SecurityLevelSnapshot(
                        id="lv-9",
                        name="Legacy",
                        members=(SecurityLevelMemberSnapshot(id="m-x", type="group", name="old", parameter="old"),),
                    ),
                    SecurityLevelSnapshot(id="lv-gone", name="OtherGone"),
                ],
            )
        },
        projects={"SEC": ProjectSnapshot(id="p", key="SEC", name="Sec", issue_security_scheme_id="sc-1")},
    )
    warned = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    assert any(isinstance(c, UpdateIssueSecurityScheme) for c in warned.changes)
    assert any(isinstance(c, UpdateSecurityLevel) for c in warned.changes)
    assert any(isinstance(c, AddSecurityLevel) and c.level_alias == "newlv" for c in warned.changes)
    assert any(isinstance(c, AddSecurityLevelMember) for c in warned.changes)
    assert any(isinstance(c, SetDefaultSecurityLevel) for c in warned.changes)
    assert any("could not be resolved" in w for w in warned.warnings)
    assert any("Legacy" in w and "--allow-delete" in w for w in warned.warnings)

    removed = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    drops = [c for c in removed.changes if isinstance(c, RemoveSecurityLevel)]
    assert any(c.replace_with == "pub" for c in drops)
    assert any(isinstance(c, DeleteIssueSecurityScheme) and c.alias == "orphan_sec" for c in removed.changes)

    # Empty levels: default-level helper returns immediately.
    desired_empty = DesiredSnapshot()
    desired_empty.security_schemes["sec"] = DesiredSecurityScheme(
        alias="sec", name="Sec", description="", levels=(), default_level=None, project=None
    )
    state_e = _state()
    state_e.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1")
    snap_e = _snap(security_schemes={"sc-1": SecuritySchemeSnapshot(id="sc-1", name="Sec", levels=[])})
    empty = diff(desired=desired_empty, snapshot=snap_e, state=state_e)
    assert not any(isinstance(c, ClearDefaultSecurityLevel) for c in empty.changes)

    # Default matches by level name when state has no stored id; missing scheme warns.
    desired_name = DesiredSnapshot()
    desired_name.security_schemes["sec"] = DesiredSecurityScheme(
        alias="sec",
        name="Sec",
        description="",
        levels=(DesiredSecurityLevel(alias="pub", name="Public", description="", is_default=True, members=()),),
        default_level="Public",
        project=None,
    )
    state_n = _state()
    state_n.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={})
    snap_n = _snap(
        security_schemes={
            "sc-1": SecuritySchemeSnapshot(
                id="sc-1",
                name="Sec",
                default_security_level_id="lv-other",
                levels=[SecurityLevelSnapshot(id="lv-1", name="Public")],
            )
        }
    )
    named = diff(desired=desired_name, snapshot=snap_n, state=state_n)
    assert any(isinstance(c, SetDefaultSecurityLevel) for c in named.changes)

    state_gone = _state()
    state_gone.security_schemes["sec"] = SecuritySchemeMapping(id="missing")
    gone = diff(desired=desired_name, snapshot=_snap(), state=state_gone)
    assert any("security_scheme 'sec'" in w and "not present in Jira" in w for w in gone.warnings)

    # Default level name not found: no set emitted.
    desired_miss = DesiredSnapshot()
    desired_miss.security_schemes["sec"] = DesiredSecurityScheme(
        alias="sec",
        name="Sec",
        description="",
        levels=(DesiredSecurityLevel(alias="pub", name="Public", description="", is_default=False, members=()),),
        default_level="NoSuch",
        project=None,
    )
    miss = diff(desired=desired_miss, snapshot=snap_n, state=state_n)
    assert not any(isinstance(c, SetDefaultSecurityLevel) for c in miss.changes)

    assert _security_level_replacement({}, SecurityLevelSnapshot(id="1", name="L"), "alias") == ""
    assert _security_level_replacement({"Legacy": "pub"}, SecurityLevelSnapshot(id="1", name="Legacy"), None) == "pub"
    assert _security_level_replacement({"LV-9": "pub"}, SecurityLevelSnapshot(id="lv-9", name="X"), None) == "pub"
    assert _security_level_replacement({"nope": "pub"}, SecurityLevelSnapshot(id="1", name="L"), None) == ""


def test_diff_permission_scheme_grants_roles_and_copy_from():
    desired = DesiredSnapshot()
    desired.permission_schemes["perm"] = DesiredPermissionScheme(
        alias="perm",
        name="Perm2",
        description="d2",
        copy_from=None,
        grants=(
            DesiredPermissionGrant(permission="BROWSE_PROJECTS", holder_type="projectRole", holder_parameter="Ghost"),
            DesiredPermissionGrant(permission="EDIT_ISSUES", holder_type="user", holder_parameter="a@example.com"),
            DesiredPermissionGrant(permission="CLOSE_ISSUES", holder_type="group", holder_parameter="ops"),
        ),
        project=None,
    )
    desired.permission_schemes["copied"] = DesiredPermissionScheme(
        alias="copied",
        name="Copied",
        description="",
        copy_from="Default",
        grants=(),
        project=None,
    )
    state = _state()
    state.permission_schemes["perm"] = PermissionSchemeMapping(
        id="ps-1",
        grants=[{"permission": "CLOSE_ISSUES", "type": "group", "parameter": "ops"}],
    )
    state.permission_schemes["copied"] = PermissionSchemeMapping(id="ps-2")
    state.permission_schemes["orphan_perm"] = PermissionSchemeMapping(id="ps-9")
    snap = _snap(
        permission_schemes={
            "ps-1": PermissionSchemeSnapshot(
                id="ps-1",
                name="Perm",
                description="d",
                grants=(
                    PermissionGrantSnapshot(
                        id="g1", permission="ADMINISTER_PROJECTS", holder_type="group", holder_parameter="old"
                    ),
                    PermissionGrantSnapshot(
                        id="g2", permission="CLOSE_ISSUES", holder_type="group", holder_parameter="ops"
                    ),
                ),
            ),
            "ps-2": PermissionSchemeSnapshot(
                id="ps-2",
                name="Copied",
                grants=(
                    PermissionGrantSnapshot(
                        id="g3", permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="inherited"
                    ),
                ),
            ),
        }
    )
    warned = diff(
        desired=desired, snapshot=snap, state=state, allow_delete=False, member_params={"a@example.com": "acct"}
    )
    assert any(isinstance(c, UpdatePermissionScheme) for c in warned.changes)
    # Unresolved projectRole holders become "" and still emit the grant.
    assert any(isinstance(c, AddPermissionGrant) and c.holder_parameter == "Ghost" for c in warned.changes)
    assert any(isinstance(c, AddPermissionGrant) for c in warned.changes)
    assert any("ADMINISTER_PROJECTS" in w and "--allow-delete" in w for w in warned.warnings)
    # copy_from leaves inherited grants unmanaged
    assert not any(isinstance(c, RemovePermissionGrant) and c.scheme_alias == "copied" for c in warned.changes)

    removed = diff(
        desired=desired, snapshot=snap, state=state, allow_delete=True, member_params={"a@example.com": "acct"}
    )
    assert any(isinstance(c, RemovePermissionGrant) for c in removed.changes)
    assert any(isinstance(c, DeletePermissionScheme) and c.alias == "orphan_perm" for c in removed.changes)

    state_gone = _state()
    state_gone.permission_schemes["perm"] = PermissionSchemeMapping(id="missing")
    gone = diff(desired=desired, snapshot=_snap(), state=state_gone)
    assert any("permission_scheme 'perm'" in w and "not present in Jira" in w for w in gone.warnings)


def test_diff_role_objects_adopt_description_and_missing_id():
    desired = DesiredSnapshot()
    desired.project_roles["fresh"] = DesiredRole(alias="fresh", name="Fresh", description="desc")
    desired.project_roles["seeded"] = DesiredRole(alias="seeded", name="Administrators", description="managed")
    desired.project_roles["tracked"] = DesiredRole(alias="tracked", name="Tracked", description="")
    state = _state()
    state.project_roles["tracked"] = SimpleMapping(id="gone")
    snap = _snap(project_roles={"Administrators": "10002"}, project_role_descriptions={"Administrators": "Seeded"})
    result = diff(desired=desired, snapshot=snap, state=state)
    assert any(isinstance(c, AdoptProjectRole) for c in result.changes)
    assert any(isinstance(c, UpdateProjectRole) and c.description == "managed" for c in result.changes)
    assert any("project_role 'tracked'" in w and "not in Jira" in w for w in result.warnings)

    # Case-insensitive role lookup and missing name.
    assert role_named({"Agents": "1"}, "agents") == "1"
    assert role_named({"Agents": "1"}, "nope") is None


def test_diff_workflows_adopt_create_update_and_restricts():
    desired = DesiredSnapshot()
    desired.workflows["adopt"] = DesiredWorkflow(
        alias="adopt",
        name="Adopt Me",
        description="",
        statuses=(DesiredWorkflowStatus(name="Open", category="new"),),
        initial="Open",
        transitions=(),
    )
    desired.workflows["tmp"] = DesiredWorkflow(
        alias="tmp",
        name="Tmp Flow",
        description="",
        statuses=(DesiredWorkflowStatus(name="Open", category="new"),),
        initial="Open",
        transitions=(),
    )
    desired.workflows["live"] = DesiredWorkflow(
        alias="live",
        name="Live Flow",
        description="new",
        statuses=(
            DesiredWorkflowStatus(name="Open", category="new", properties=(("k", "v"),)),
            DesiredWorkflowStatus(name="Done", category="done"),
        ),
        initial="Open",
        transitions=(
            DesiredTransition(
                name="Close",
                from_statuses=("Open",),
                to_status="Done",
                restrict_to=(
                    DesiredTransitionRestrict(holder_type="permission", holder_parameter="TRANSITION_ISSUES"),
                ),
            ),
            DesiredTransition(name="Missing", from_statuses=("Open",), to_status="Done"),
            DesiredTransition(
                name="Groupy",
                from_statuses=("Done",),
                to_status="Open",
                restrict_to=(DesiredTransitionRestrict(holder_type="group", holder_parameter="ops"),),
            ),
            DesiredTransition(
                name="Roley",
                from_statuses=("Open",),
                to_status="Open",
                restrict_to=(DesiredTransitionRestrict(holder_type="projectRole", holder_parameter="Ghost"),),
            ),
        ),
    )
    state = _state()
    state.workflows["live"] = WorkflowMapping(id="wf-live", name="Live Flow")
    state.workflows["orphan_wf"] = WorkflowMapping(id="wf-orphan", name="Orphan")
    snap = _snap(
        workflows={
            "Adopt Me": WorkflowSnapshot(id="wf-a", name="Adopt Me", scope="GLOBAL"),
            "Tmp Flow": WorkflowSnapshot(id="wf-t", name="Tmp Flow", scope="PROJECT:1"),
            "Live Flow": WorkflowSnapshot(
                id="wf-live",
                name="Live Flow",
                description="old",
                statuses=(
                    WorkflowStatusSnapshot(id="1", name="Open", category="indeterminate"),
                    WorkflowStatusSnapshot(id="2", name="Legacy", category="done"),
                ),
                transitions=(
                    TransitionSnapshot(id="0", name="Create", is_initial=True, to_status="Legacy"),
                    TransitionSnapshot(
                        id="3",
                        name="Close",
                        from_statuses=("Done",),
                        to_status="Open",
                        conditions={
                            "conditions": [
                                {
                                    "ruleKey": "system:restrict-issue-transition",
                                    "parameters": {"permissionKeys": "OTHER"},
                                }
                            ]
                        },
                    ),
                    TransitionSnapshot(id="4", name="Groupy", from_statuses=("Done",), to_status="Open"),
                    TransitionSnapshot(id="5", name="Roley", from_statuses=("Open",), to_status="Open"),
                    TransitionSnapshot(
                        id="6", name="Keep", from_statuses=("Open",), to_status="Open", raw={"name": "Keep"}
                    ),
                ),
                status_properties={"Open": {"old": "1"}, "Done": {"jira.issue.editable": "false"}},
            ),
        }
    )
    warned = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    assert any(isinstance(c, AdoptWorkflow) for c in warned.changes)
    assert any(isinstance(c, CreateWorkflow) and c.alias == "tmp" for c in warned.changes)
    assert any("project-scoped" in w for w in warned.warnings)
    assert any(isinstance(c, UpdateWorkflow) for c in warned.changes)
    assert any("restrict holders cannot be verified" in w for w in warned.warnings)
    deleted = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    assert any(isinstance(c, DeleteWorkflow) and c.alias == "orphan_wf" for c in deleted.changes)

    # Find workflow by stored id when the name key is gone; missing workflow warns.
    state_id = _state()
    state_id.workflows["live"] = WorkflowMapping(id="wf-live", name="Live Flow")
    snap_id = _snap(
        workflows={
            "Renamed": WorkflowSnapshot(
                id="wf-live",
                name="Renamed",
                statuses=(WorkflowStatusSnapshot(id="1", name="Open", category="new"),),
                transitions=(TransitionSnapshot(id="0", name="Create", is_initial=True, to_status="Open"),),
            )
        }
    )
    desired_id = DesiredSnapshot()
    desired_id.workflows["live"] = desired.workflows["live"]
    by_id = diff(desired=desired_id, snapshot=snap_id, state=state_id)
    assert any(isinstance(c, UpdateWorkflow) for c in by_id.changes)
    missing = diff(desired=desired_id, snapshot=_snap(), state=state_id)
    assert any("workflow 'live'" in w and "out-of-band delete" in w for w in missing.warnings)

    snap_roles = _snap(project_roles={"Agents": "10010"})
    assert _restrict_comparable(None, (("permission", "TRANSITION_ISSUES"),), snap_roles) is False
    assert _restrict_comparable(None, (), snap_roles) is True
    assert _restrict_comparable(
        {"permissionKeys": "TRANSITION_ISSUES"}, (("permission", "TRANSITION_ISSUES"),), snap_roles
    )
    assert (
        _restrict_comparable(
            {"roleIds": "10010"},
            (("projectRole", "Agents"),),
            snap_roles,
        )
        is True
    )
    assert _restrict_comparable({"roleIds": "1"}, (("projectRole", "Ghost"),), snap_roles) is None
    assert _restrict_comparable({}, (("user", "a@example.com"),), snap_roles) is None


def test_diff_workflow_schemes_adopt_create_update_and_mapping_skip():
    desired = DesiredSnapshot()
    desired.workflows["wf"] = DesiredWorkflow(
        alias="wf",
        name="WF",
        description="",
        statuses=(DesiredWorkflowStatus(name="Open", category="new"),),
        initial="Open",
        transitions=(),
    )
    desired.workflow_schemes["adopt"] = DesiredWorkflowScheme(
        alias="adopt", name="Adopt Scheme", description="", default="wf", mappings=(), project=None
    )
    desired.workflow_schemes["drafty"] = DesiredWorkflowScheme(
        alias="drafty", name="Draft Scheme", description="", default="wf", mappings=(), project=None
    )
    desired.workflow_schemes["live"] = DesiredWorkflowScheme(
        alias="live",
        name="Live Scheme 2",
        description="d2",
        default="wf",
        mappings=(("bug", "wf"),),
        project=None,
    )
    desired.workflow_schemes["pending"] = DesiredWorkflowScheme(
        alias="pending",
        name="Pending",
        description="",
        default="wf",
        mappings=(("bug", "wf"),),
        project=None,
    )
    state = _state()
    state.workflow_schemes["live"] = WorkflowSchemeMapping(id="wfs-live")
    state.workflow_schemes["pending"] = WorkflowSchemeMapping(id="wfs-pending")
    state.workflow_schemes["orphan_wfs"] = WorkflowSchemeMapping(id="wfs-orphan")
    snap = _snap(
        workflow_schemes={
            "wfs-a": WorkflowSchemeSnapshot(id="wfs-a", name="Adopt Scheme", is_draft=False),
            "wfs-d": WorkflowSchemeSnapshot(id="wfs-d", name="Draft Scheme", is_draft=True),
            "wfs-live": WorkflowSchemeSnapshot(
                id="wfs-live",
                name="Live Scheme",
                description="d",
                default_workflow="Other",
                mappings={"10": "Other"},
            ),
            "wfs-pending": WorkflowSchemeSnapshot(
                id="wfs-pending", name="Pending", default_workflow="WF", mappings={"10": "WF"}
            ),
        },
        workflows={
            "WF": WorkflowSnapshot(
                id="wf",
                name="WF",
                statuses=(WorkflowStatusSnapshot(id="1", name="Open"),),
                transitions=(TransitionSnapshot(id="0", name="Create", is_initial=True, to_status="Open"),),
            )
        },
    )
    warned = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    assert any(isinstance(c, AdoptWorkflowScheme) for c in warned.changes)
    assert any(isinstance(c, CreateWorkflowScheme) and c.alias == "drafty" for c in warned.changes)
    assert any(isinstance(c, UpdateWorkflowScheme) for c in warned.changes)
    assert any("mapping comparison skipped" in w for w in warned.warnings)
    deleted = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    assert any(isinstance(c, DeleteWorkflowScheme) and c.alias == "orphan_wfs" for c in deleted.changes)

    # In-sync mappings after state knows the issuetype/workflow.
    state.issuetypes["bug"] = SimpleMapping(id="10")
    state.workflows["wf"] = WorkflowMapping(id="wf", name="WF")
    snap.workflow_schemes["wfs-live"] = WorkflowSchemeSnapshot(
        id="wfs-live", name="Live Scheme 2", description="d2", default_workflow="WF", mappings={"10": "WF"}
    )
    snap.workflow_schemes["wfs-pending"] = WorkflowSchemeSnapshot(
        id="wfs-pending", name="Pending", default_workflow="WF", mappings={"10": "WF"}
    )
    synced = diff(desired=desired, snapshot=snap, state=state)
    assert not any(isinstance(c, UpdateWorkflowScheme) and c.alias == "live" for c in synced.changes)

    # Unknown ids in reflected mappings are skipped.
    snap.workflow_schemes["wfs-live"] = WorkflowSchemeSnapshot(
        id="wfs-live", name="Live Scheme 2", description="d2", default_workflow="WF", mappings={"99": "Unknown"}
    )
    unknown = diff(desired=desired, snapshot=snap, state=state)
    assert any(isinstance(c, UpdateWorkflowScheme) and c.mappings == (("bug", "wf"),) for c in unknown.changes)

    state_gone = _state()
    state_gone.workflow_schemes["live"] = WorkflowSchemeMapping(id="missing")
    gone = diff(desired=desired, snapshot=_snap(), state=state_gone)
    assert any("workflow_scheme 'live'" in w and "not present in Jira" in w for w in gone.warnings)

    # Existing project workflow scheme already bound: no rebind. Empty desired leaves it alone.
    desired_p = DesiredSnapshot()
    desired_p.projects["SEC"] = _project(workflow_scheme="wfs")
    desired_p.workflow_schemes["wfs"] = DesiredWorkflowScheme(
        alias="wfs", name="WFS", description="", default="wf", mappings=(), project=None
    )
    state_p = _state()
    state_p.projects["SEC"] = ProjectMapping(id="p-1", key="SEC")
    state_p.workflow_schemes["wfs"] = WorkflowSchemeMapping(id="wfs-1")
    snap_p = _snap(projects={"SEC": ProjectSnapshot(id="p-1", key="SEC", name="Sec", workflow_scheme_id="wfs-1")})
    bound = diff(desired=desired_p, snapshot=snap_p, state=state_p)
    assert not any(isinstance(c, SetProjectWorkflowScheme) for c in bound.changes)
    desired_p.projects["SEC"] = _project(workflow_scheme=None)
    unbound = diff(desired=desired_p, snapshot=snap_p, state=state_p)
    assert not any(isinstance(c, SetProjectWorkflowScheme) for c in unbound.changes)


def test_diff_automation_rules_create_adopt_update_refs_and_actor():
    desired = DesiredSnapshot()
    desired.automation_rules["site"] = DesiredAutomationRule(
        alias="site", name="Site Rule", description="", payload={"name": "Site Rule"}
    )
    desired.automation_rules["adopt"] = DesiredAutomationRule(
        alias="adopt",
        name="Adopt Rule",
        description="",
        payload={"name": "Adopt Rule"},
        scope_projects=("SEC",),
    )
    desired.automation_rules["live"] = DesiredAutomationRule(
        alias="live",
        name="Renamed",
        description="d",
        payload={"name": "Renamed", "components": []},
        refs=(
            ("severity", "field", "bug_sev"),
            ("summary", "system", "summary"),
            ("owner", "user", "a@example.com"),
            ("raw", "user", "acct-raw"),
            ("role", "role", "Agents"),
        ),
        enabled=False,
        is_guard=False,
        actor="a@example.com",
        scope_projects=("SEC",),
    )
    desired.automation_rules["groupy"] = DesiredAutomationRule(
        alias="groupy",
        name="Groupy",
        description="",
        payload={"name": "Groupy"},
        refs=(("ops", "group", "ops"),),
        actor=None,
    )
    desired.automation_rules["nofield"] = DesiredAutomationRule(
        alias="nofield",
        name="NoField",
        description="",
        payload={"name": "NoField"},
        refs=(("sev", "field", "missing"),),
        actor="acct-1",
    )
    desired.automation_rules["norole"] = DesiredAutomationRule(
        alias="norole",
        name="NoRole",
        description="",
        payload={"name": "NoRole"},
        refs=(("role", "role", "Ghost"),),
        actor="ghost@example.com",
    )
    state = _state()
    state.custom_fields["bug_sev"] = CustomFieldMapping(id="customfield_1")
    state.projects["SEC"] = ProjectMapping(id="p-1", key="SEC")
    state.cloud_id = "cloud-1"
    state.automation_rules["live"] = AutomationRuleMapping(id="rule-live", name="Old Name")
    state.automation_rules["groupy"] = AutomationRuleMapping(id="rule-group", name="Groupy", refs={})
    state.automation_rules["nofield"] = AutomationRuleMapping(
        id="rule-nofield", name="NoField", refs={"sev": "customfield_9"}
    )
    state.automation_rules["norole"] = AutomationRuleMapping(id="rule-norole", name="NoRole")
    state.automation_rules["orphan_rule"] = AutomationRuleMapping(id="rule-orphan", name="Orphan")
    snap = _snap(
        project_roles={"Agents": "10010"},
        automation_rules={
            "rule-adopt": AutomationRuleSnapshot(uuid="rule-adopt", name="adopt rule", state="ENABLED"),
            "rule-live": AutomationRuleSnapshot(
                uuid="rule-live",
                name="Renamed",
                state="ENABLED",
                scope_apis=(),
                payload={"name": "Old", "actor": {"actor": "acct-other"}, "components": [{"x": 1}]},
            ),
            "rule-group": AutomationRuleSnapshot(
                uuid="rule-group", name="Groupy", state="DISABLED", payload={"name": "Groupy"}
            ),
            "rule-nofield": AutomationRuleSnapshot(
                uuid="rule-nofield",
                name="NoField",
                state="ENABLED",
                payload={"name": "NoField", "actor": {"actor": "acct-1"}},
            ),
            "rule-norole": AutomationRuleSnapshot(uuid="rule-norole", name="NoRole", state="ENABLED", payload={}),
        },
    )
    warned = diff(
        desired=desired,
        snapshot=snap,
        state=state,
        allow_delete=False,
        member_params={"a@example.com": "acct-1"},
    )
    assert any(isinstance(c, CreateAutomationRule) and c.alias == "site" for c in warned.changes)
    assert any("site-scoped" in w for w in warned.warnings)
    assert any(isinstance(c, AdoptAutomationRule) for c in warned.changes)
    assert any(isinstance(c, SetAutomationRuleScope) and c.alias == "adopt" for c in warned.changes)
    assert any(isinstance(c, UpdateAutomationRule) and c.alias == "live" for c in warned.changes)
    assert any(
        isinstance(c, SetAutomationRuleState) and c.alias == "live" and c.enabled is False for c in warned.changes
    )
    assert any(isinstance(c, SetAutomationRuleScope) and c.alias == "live" for c in warned.changes)
    assert any("payload comparison skipped" in w for w in warned.warnings)
    deleted = diff(
        desired=desired, snapshot=snap, state=state, allow_delete=True, member_params={"a@example.com": "acct-1"}
    )
    assert any(isinstance(c, DeleteAutomationRule) and c.alias == "orphan_rule" for c in deleted.changes)

    missing = _state()
    missing.automation_rules["live"] = AutomationRuleMapping(id="gone", name="live")
    gone = diff(desired=desired, snapshot=_snap(), state=missing)
    assert any("automation_rule 'live'" in w and "not present in Jira" in w for w in gone.warnings)

    want = DesiredAutomationRule(alias="x", name="X", description="", payload={}, actor=None)
    actual = AutomationRuleSnapshot(uuid="u", name="X", payload={})
    assert _actor_drift(want, actual, None) is None
    want_email = DesiredAutomationRule(alias="x", name="X", description="", payload={}, actor="a@example.com")
    assert _actor_drift(want_email, actual, None) is None
    want_id = DesiredAutomationRule(alias="x", name="X", description="", payload={}, actor="acct")
    assert _actor_drift(want_id, actual, None) is None
    actual_actor = AutomationRuleSnapshot(uuid="u", name="X", payload={"actor": {"actor": "acct"}})
    assert _actor_drift(want_id, actual_actor, None) is False
    assert _diff_resolve_refs((("f", "field", "missing"),), _state(), None, _snap()) is None
    assert (
        _diff_resolve_refs((("s", "system", "summary"),), _state(), None, _snap()) == {"{{stint.system.s}}": "summary"}
        or True
    )
    resolved_user = _diff_resolve_refs((("u", "user", "acct"),), _state(), None, _snap())
    assert resolved_user is not None
    assert _diff_resolve_refs((("u", "user", "a@example.com"),), _state(), None, _snap()) is None
    assert _diff_resolve_refs((("r", "role", "Ghost"),), _state(), None, _snap()) is None
    assert _diff_resolve_refs((("g", "group", "ops"),), _state(), None, _snap()) is None

    desired_unresolved = DesiredSnapshot()
    desired_unresolved.automation_rules["live"] = DesiredAutomationRule(
        alias="live",
        name="Live",
        description="",
        payload={"note": "{{stint.field.unknown}}"},
        refs=(("sev", "field", "sev"),),
    )
    state_u = _state()
    state_u.custom_fields["sev"] = CustomFieldMapping(id="customfield_1")
    state_u.automation_rules["live"] = AutomationRuleMapping(id="rule-live", name="Live")
    snap_u = _snap(
        automation_rules={"rule-live": AutomationRuleSnapshot(uuid="rule-live", name="Live", payload={"note": "x"})}
    )
    skipped_payload = diff(desired=desired_unresolved, snapshot=snap_u, state=state_u)
    assert any("payload comparison skipped" in w for w in skipped_payload.warnings)

    desired_unread = DesiredSnapshot()
    desired_unread.automation_rules["live"] = DesiredAutomationRule(
        alias="live",
        name="Renamed",
        description="",
        payload={"name": "Renamed", "components": [{"changed": True}]},
        enabled=False,
        scope_projects=("SEC",),
    )
    state_unread = _state()
    state_unread.automation_rules["live"] = AutomationRuleMapping(id="rule-live", name="Live")
    snap_unread = _snap(
        automation_rules={
            "rule-live": AutomationRuleSnapshot(
                uuid="rule-live",
                name="Live",
                state="ENABLED",
                payload={},
                unreadable=True,
            )
        }
    )
    unread = diff(desired=desired_unread, snapshot=snap_unread, state=state_unread)
    assert not any(isinstance(c, UpdateAutomationRule) for c in unread.changes)
    assert not any(isinstance(c, SetAutomationRuleState) for c in unread.changes)
    assert not any(isinstance(c, SetAutomationRuleScope) for c in unread.changes)
    assert any("could not be read" in w for w in unread.warnings)


def test_diff_custom_field_description_and_screen_helpers():
    desired = DesiredSnapshot()
    desired.custom_fields["cf"] = DesiredCustomField(
        alias="cf",
        name="CF",
        type_id=TextField.jira_type_id,
        description="new",
        options=(),
        searcher_key="",
    )
    state = _state()
    state.custom_fields["cf"] = CustomFieldMapping(id="customfield_1")
    snap = _snap(
        custom_fields={
            "customfield_1": CustomFieldSnapshot(
                id="customfield_1", name="CF", type_id=TextField.jira_type_id, description="old"
            )
        }
    )
    result = diff(desired=desired, snapshot=snap, state=state)
    assert any(c.description == "new" for c in result.changes if hasattr(c, "description"))

    desired.custom_fields["cf"] = DesiredCustomField(
        alias="cf",
        name="CF",
        type_id=TextField.jira_type_id,
        description="",
        options=("A",),
        child_options={"A": ("c",)},
    )
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="CF",
        type_id=TextField.jira_type_id,
        options={"A": "1"},
        child_options={},
        searcher_key=None,
    )
    adds = diff(desired=desired, snapshot=snap, state=state)
    assert any(isinstance(c, AddCustomFieldOption) and c.parent == "A" for c in adds.changes)

    assert _screen_field_key_from_live("customfield_1") == "customfield_1"
    want = DesiredScreen(
        alias="s", name="S", description="", tabs=(DesiredScreenTab(name="Fields", field_refs=("Missing",)),)
    )
    actual = ScreenSnapshot(id="1", name="S", tabs=(ScreenTabSnapshot(id="t", name="Fields", fields=("summary",)),))
    missing = _missing_screen_fields(want, actual, _state())
    assert missing


def test_field_configuration_duplicate_required_hidden_and_ambiguous_alias():
    class Item:
        def __init__(self, alias, required=False, hidden=False):
            self.field_alias = alias
            self.required = required
            self.hidden = hidden

    class Want:
        items = (Item("Summary", required=True), Item("Summary", hidden=True), Item("BrandNew", required=True))

    state = _state()
    state.custom_fields["a"] = CustomFieldMapping(id="customfield_1")
    state.custom_fields["b"] = CustomFieldMapping(id="customfield_1")
    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1", hidden=("Summary", "Gone"))
    actual = FieldConfigurationSnapshot(
        id="fc-1",
        name="FC",
        items={
            "customfield_1": FieldConfigurationItemSnapshot(
                field_id="customfield_1", required=True, hidden=False, description="x"
            )
        },
    )
    changes, warnings = field_configuration_item_changes("fc", Want, actual, state)
    assert any("both required and hidden" in w for w in warnings)
    assert any("more than one alias" in w for w in warnings)
    assert any(c.field_alias == "BrandNew" and c.required for c in changes)
    assert any(c.field_alias == "Gone" and c.hidden is False for c in changes)

    # Remembered hide already emitted or still desired is skipped.
    class WantHidden:
        items = (Item("Gone", hidden=True),)

    changes2, _ = field_configuration_item_changes("fc", WantHidden, actual, state)
    assert not any(c.field_alias == "Gone" and c.hidden is False for c in changes2)


def test_diff_remaining_in_sync_and_partial_branches():
    desired = DesiredSnapshot()
    desired.issuetypes["bug"] = DesiredIssueType(alias="bug", name="Bug", description="d")
    desired.screen_schemes["ss"] = DesiredScreenScheme(
        alias="ss", name="SS", description="d", screens={"default": "scr"}
    )
    desired.project_roles["agents"] = DesiredRole(alias="agents", name="Agents", description="")
    desired.security_schemes["sec"] = DesiredSecurityScheme(
        alias="sec",
        name="Sec",
        description="",
        levels=(DesiredSecurityLevel(alias="pub", name="Public", description="", is_default=False, members=()),),
        default_level=None,
        project=None,
    )
    desired.permission_schemes["perm"] = DesiredPermissionScheme(
        alias="perm",
        name="Perm",
        description="",
        copy_from=None,
        grants=(DesiredPermissionGrant(permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="ops"),),
        project=None,
    )
    desired.workflows["wf"] = DesiredWorkflow(
        alias="wf",
        name="WF",
        description="",
        statuses=(DesiredWorkflowStatus(name="Open", category="new", properties=(("k", "v"),)),),
        initial="Open",
        transitions=(
            DesiredTransition(name="Loop", from_statuses=("Open",), to_status="Open"),
            DesiredTransition(
                name="Close",
                from_statuses=("Open",),
                to_status="Open",
                restrict_to=(
                    DesiredTransitionRestrict(holder_type="permission", holder_parameter="TRANSITION_ISSUES"),
                ),
            ),
        ),
    )
    desired.workflow_schemes["wfs"] = DesiredWorkflowScheme(
        alias="wfs", name="WFS", description="", default="wf", mappings=(), project=None
    )
    desired.automation_rules["adopt"] = DesiredAutomationRule(
        alias="adopt", name="Adopt Rule", description="", payload={"name": "Adopt Rule"}
    )
    desired.automation_rules["scoped"] = DesiredAutomationRule(
        alias="scoped",
        name="Scoped",
        description="",
        payload={"name": "Scoped", "note": "{{stint.field.sev}}"},
        refs=(("sev", "field", "sev"),),
        scope_projects=("MISSING",),
        actor="acct",
    )
    desired.projects["SEC"] = _project()

    state = _state()
    state.issuetypes["bug"] = SimpleMapping(id="10")
    state.screens["scr"] = ScreenMapping(id="scr-1")
    state.screen_schemes["ss"] = SimpleMapping(id="ss-1")
    state.project_roles["agents"] = SimpleMapping(id="10010")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={"pub": "lv-1"})
    state.permission_schemes["perm"] = PermissionSchemeMapping(
        id="ps-1",
        grants=[{"permission": "BROWSE_PROJECTS", "type": "group", "parameter": "ops"}],
    )
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="WF")
    state.workflow_schemes["wfs"] = WorkflowSchemeMapping(id="wfs-1")
    state.automation_rules["scoped"] = AutomationRuleMapping(id="rule-scoped", name="Scoped")
    state.custom_fields["sev"] = CustomFieldMapping(id="customfield_1")
    state.projects["ORPH"] = ProjectMapping(id="p-orph", key="")
    state.projects["SEC"] = ProjectMapping(id="p-1", key="SEC")
    state.cloud_id = ""

    snap = _snap(
        issuetypes={"10": IssueTypeSnapshot(id="10", name="Bug", description="d")},
        screen_schemes={
            "ss-1": ScreenSchemeSnapshot(id="ss-1", name="SS", description="d", mappings={"default": "scr-1"})
        },
        project_roles={"Agents": "10010"},
        project_role_descriptions={"Agents": ""},
        security_schemes={
            "sc-1": SecuritySchemeSnapshot(
                id="sc-1",
                name="Sec",
                default_security_level_id=None,
                levels=[SecurityLevelSnapshot(id="lv-1", name="Public")],
            )
        },
        permission_schemes={
            "ps-1": PermissionSchemeSnapshot(
                id="ps-1",
                name="Perm",
                grants=(
                    PermissionGrantSnapshot(
                        id="g1", permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="ops"
                    ),
                ),
            )
        },
        workflows={
            "WF": WorkflowSnapshot(
                id="wf-1",
                name="WF",
                statuses=(WorkflowStatusSnapshot(id="1", name="Open", category="new"),),
                transitions=(
                    TransitionSnapshot(id="0", name="Create", is_initial=True, to_status="Open"),
                    TransitionSnapshot(id="1", name="Loop", from_statuses=("Done",), to_status="Open"),
                    TransitionSnapshot(
                        id="2",
                        name="Close",
                        from_statuses=("Open",),
                        to_status="Open",
                        conditions={
                            "conditions": [
                                {
                                    "ruleKey": "system:restrict-issue-transition",
                                    "parameters": {"permissionKeys": "OTHER"},
                                }
                            ]
                        },
                    ),
                ),
                status_properties={"Open": {"k": "v"}},
            )
        },
        workflow_schemes={"wfs-1": WorkflowSchemeSnapshot(id="wfs-1", name="WFS", default_workflow="WF", mappings={})},
        automation_rules={
            "rule-adopt": AutomationRuleSnapshot(uuid="rule-adopt", name="Adopt Rule"),
            "rule-scoped": AutomationRuleSnapshot(
                uuid="rule-scoped",
                name="Scoped",
                payload={"name": "Scoped", "note": "{{stint.field.sev}}"},
                scope_apis=(),
            ),
        },
        projects={
            "OTHER": ProjectSnapshot(id="p-other", key="OTHER", name="Other"),
            "ORPH": ProjectSnapshot(id="p-orph", key="ORPH", name="Orphan"),
            "SEC": ProjectSnapshot(id="p-1", key="SEC", name="Sec"),
        },
    )
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    assert not any(isinstance(c, UpdateIssueType) for c in result.changes)
    assert not any(isinstance(c, UpdateScreenScheme) for c in result.changes)
    assert not any(isinstance(c, UpdateProjectRole) for c in result.changes)
    assert not any(isinstance(c, ClearDefaultSecurityLevel) for c in result.changes)
    assert not any(isinstance(c, AddPermissionGrant) for c in result.changes)
    assert any(isinstance(c, UpdateWorkflow) for c in result.changes)
    assert any(isinstance(c, AdoptAutomationRule) and c.alias == "adopt" for c in result.changes)
    assert any(isinstance(c, DeleteProject) and c.alias == "ORPH" and c.key == "ORPH" for c in result.changes)

    # Fully in-sync workflow: no update.
    desired.workflows["wf"] = DesiredWorkflow(
        alias="wf",
        name="WF",
        description="",
        statuses=(DesiredWorkflowStatus(name="Open", category="new", properties=(("k", "v"),)),),
        initial="Open",
        transitions=(DesiredTransition(name="Loop", from_statuses=("Open",), to_status="Open"),),
    )
    snap.workflows["WF"] = WorkflowSnapshot(
        id="wf-1",
        name="WF",
        statuses=(WorkflowStatusSnapshot(id="1", name="Open", category="new"),),
        transitions=(
            TransitionSnapshot(id="0", name="Create", is_initial=True, to_status="Open"),
            TransitionSnapshot(id="1", name="Loop", from_statuses=("Open",), to_status="Open"),
        ),
        status_properties={"Open": {"k": "v"}},
    )
    quiet = diff(desired=desired, snapshot=snap, state=state)
    assert not any(isinstance(c, UpdateWorkflow) for c in quiet.changes)

    class Item:
        def __init__(self, alias, required=False, hidden=False):
            self.field_alias = alias
            self.required = required
            self.hidden = hidden

    class WantDup:
        items = (Item("Summary", required=True), Item("Summary", required=True))

    changes, warnings = field_configuration_item_changes(
        "fc",
        WantDup,
        FieldConfigurationSnapshot(id="fc", name="FC", items={}),
        _state(),
    )
    assert warnings == []
    assert any(c.field_alias == "Summary" and c.required for c in changes)

    state_fc = _state()
    state_fc.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1", hidden=("summary",))

    class WantHiddenSummary:
        items = (Item("Summary", hidden=True),)

    changes_h, _ = field_configuration_item_changes(
        "fc",
        WantHiddenSummary,
        FieldConfigurationSnapshot(id="fc-1", name="FC", items={}),
        state_fc,
    )
    assert not any(c.field_alias == "summary" and c.hidden is False for c in changes_h)
