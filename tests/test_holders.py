"""Typed holder kinds: canonical Jira holder types and case-insensitive match."""

from __future__ import annotations

from stint.autogen.desired import DesiredPermissionGrant
from stint.autogen.diff import AddPermissionGrant, diff
from stint.holders import HolderKind, canonical_holder_kind, holder_kind_key, is_holder_kind
from stint.lockout import holder_grants_permission
from stint.schema.permissions import ProjectRole, holder_jira_type
from stint.schema.security import SecurityLevelMember, canonical_security_member_type
from stint.state.file import PermissionSchemeMapping
from stint.state.snapshot import PermissionGrantSnapshot, PermissionSchemeSnapshot
from tests.test_permissions import _desired_scheme, _snapshot_with_project, _state_with_project


def test_canonical_holder_kind_ignores_case_and_space():
    assert canonical_holder_kind("projectRole") is HolderKind.PROJECT_ROLE
    assert canonical_holder_kind("projectrole") is HolderKind.PROJECT_ROLE
    assert canonical_holder_kind(" PROJECTROLE ") is HolderKind.PROJECT_ROLE
    assert canonical_holder_kind("ApplicationRole") is HolderKind.APPLICATION_ROLE
    assert canonical_holder_kind("anyone") is HolderKind.ANYONE
    assert canonical_holder_kind("groupCustomField") is None
    assert holder_kind_key("projectrole") == "projectRole"
    assert holder_kind_key("GroupCustomField") == "groupcustomfield"
    assert is_holder_kind("USER", HolderKind.USER)
    assert not is_holder_kind("group", HolderKind.USER)


def test_declared_holders_and_security_members_use_canonical_kinds():
    assert holder_jira_type(ProjectRole("Viewers")) == HolderKind.PROJECT_ROLE
    assert canonical_security_member_type("projectrole") == "projectRole"
    assert canonical_security_member_type("anyone") is None
    member = SecurityLevelMember(type="projectrole", name="Developers")
    assert member.type == "projectRole"


def test_lockout_matches_holder_kinds_without_regard_to_case():
    assert (
        holder_grants_permission(
            "ApplicationRole",
            "",
            account_id="acct-1",
            account_role_names=["Administrators"],
            account_groups=["staff"],
            project_lead_id="acct-1",
            role_name_to_id={"Administrators": "10002"},
        )
        is True
    )
    assert (
        holder_grants_permission(
            "projectrole",
            "10002",
            account_id="acct-1",
            account_role_names=["Administrators"],
            account_groups=["staff"],
            project_lead_id="acct-1",
            role_name_to_id={"Administrators": "10002"},
        )
        is True
    )
    assert (
        holder_grants_permission(
            "GROUP",
            "Staff",
            account_id="acct-1",
            account_role_names=["Administrators"],
            account_groups=["staff"],
            project_lead_id="acct-1",
            role_name_to_id={"Administrators": "10002"},
        )
        is True
    )
    assert (
        holder_grants_permission(
            "projectrole",
            "999",
            account_id="acct-1",
            account_role_names=["Administrators"],
            account_groups=["staff"],
            project_lead_id="acct-1",
            role_name_to_id={"Administrators": "10002"},
        )
        is False
    )


def test_permission_diff_matches_live_projectrole_casing():
    desired = _desired_scheme(
        grants=(DesiredPermissionGrant("BROWSE_PROJECTS", "projectRole", "Viewers"),),
    )
    state = _state_with_project()
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="20000")
    snapshot = _snapshot_with_project(
        permission_scheme_id="20000",
        permission_schemes={
            "20000": PermissionSchemeSnapshot(
                id="20000",
                name="Perm",
                grants=(
                    PermissionGrantSnapshot(
                        id="g1",
                        permission="BROWSE_PROJECTS",
                        holder_type="projectrole",
                        holder_parameter="10360",
                    ),
                ),
            )
        },
        project_roles={"Viewers": "10360"},
    )
    result = diff(desired=desired, snapshot=snapshot, state=state, allow_delete=False)
    assert not any(isinstance(c, AddPermissionGrant) for c in result.changes)
