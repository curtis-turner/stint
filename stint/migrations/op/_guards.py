"""Lockout guards used by migration operations."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import Any

from stint.dialects.base import CmpDialect
from stint.exceptions import StintError
from stint.holders import HolderKind, is_holder_kind
from stint.lockout import (
    AccountFacts,
    account_sees_security_level,
    missing_permissions,
    restrict_rule_parameters,
)
from stint.migrations.exceptions import MigrationError
from stint.roles import held_role_ids
from stint.state.file import (
    PermissionSchemeMapping,
)


async def _resolved_group_ids(dialect: CmpDialect, account_groups: Iterable[str]) -> dict[str, str]:
    """Group name → id, or empty when the account has no groups."""
    names = sorted(account_groups)
    if not names:
        return {}
    return await dialect.resolve_group_ids(names)


async def _bound_project_facts(
    dialect: CmpDialect,
    bound: list[tuple[str, str, str | None]],
    account_id: str,
) -> dict[str, tuple[set[str], dict[str, str], str | None]]:
    """Memberships, roles, and lead for each bound project, fetched together."""
    unique_ids = list(dict.fromkeys(project_id for project_id, _label, _alias in bound))
    if not unique_ids:
        return {}

    async def _one(project_id: str) -> tuple[str, tuple[set[str], dict[str, str], str | None]]:
        memberships, roles, lead_id = await asyncio.gather(
            dialect.project_role_memberships(project_id, account_id),
            dialect.get_project_roles(project_id),
            dialect.get_project_lead_account_id(project_id),
        )
        return project_id, (memberships, roles, lead_id)

    return dict(await asyncio.gather(*(_one(project_id) for project_id in unique_ids)))


async def _guard_role_removal(
    dialect: CmpDialect,
    *,
    project_id: str,
    role_name: str,
    actor_type: str,
    actor_parameter: str,
    required: list[str],
) -> None:
    """Op-time lockout guard for role-actor removals (see ``stint.lockout``).

    Simulates the removal against the project's live permission-scheme
    grants and raises before any write when a required permission would be
    lost.
    """
    facts = await AccountFacts.load(dialect)
    account_id = facts.account_id
    groups = facts.groups
    touches_account = (is_holder_kind(actor_type, HolderKind.USER) and actor_parameter == account_id) or (
        is_holder_kind(actor_type, HolderKind.GROUP)
        and actor_parameter.casefold() in {name.casefold() for name in groups}
    )
    if not touches_account:
        return  # removing someone else's membership cannot lock us out
    scheme_id = await dialect.get_project_permission_scheme_id(project_id)
    if scheme_id is None:
        return
    memberships, scheme, roles_map, lead_id = await asyncio.gather(
        dialect.project_role_memberships(project_id, account_id),
        dialect.get_permission_scheme(scheme_id),
        dialect.get_project_roles(project_id),
        dialect.get_project_lead_account_id(project_id),
    )
    # The removal resolves role_name case-insensitively, so simulate it the same way.
    surviving_roles = {name for name in memberships if name.casefold() != role_name.casefold()}
    grants = {(g.permission, g.holder_type, g.holder_parameter) for g in scheme.grants}
    missing = missing_permissions(
        required,
        {
            permission: [(t, p) for (perm, t, p) in grants if perm == permission]
            for permission in {g[0] for g in grants}
        },
        account_id=account_id,
        account_role_names=surviving_roles,
        account_groups=groups,
        project_lead_id=lead_id,
        role_name_to_id=roles_map,
    )
    if missing:
        raise MigrationError(
            f"remove_project_role_actor: removing {actor_type} {actor_parameter!r} from role "
            f"{role_name!r} of project {project_id} would leave the authenticated account "
            f"without: {', '.join(missing)} (per the project's permission scheme). "
            f"Pass allow_lockout=True to force it."
        )


async def _bound_projects(
    ctx: Any,
    list_bound: Any,
    scheme_id: str,
) -> list[tuple[str, str, str | None]]:
    """Projects a scheme change actually applies to.

    Returns ``(project_id, label, state_alias or None)``. The listing is
    every classic project Jira has bound to the scheme, not the projects
    in state. A state project the search missed is confirmed with a
    direct binding read so a managed project is never skipped. The label
    names an unmanaged project as such, so the refusal says which project
    the schema does not own.
    """
    dialect = ctx.engine.dialect
    try:
        listed = await list_bound(scheme_id)
    except StintError as exc:
        raise MigrationError(
            "lockout guard could not list projects bound to this scheme, so the "
            f"change was refused rather than applied blind ({exc}). Retry, or pass "
            "allow_lockout=True if you accept the risk."
        ) from exc
    state_by_id = {
        project.id: alias
        for alias, project in ctx.state.projects.items()
        if getattr(project, "style", "company-managed") != "team-managed"
    }
    out: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    for project_id, key in listed:
        seen.add(project_id)
        alias = state_by_id.get(project_id)
        if alias is not None:
            out.append((project_id, alias, alias))
        else:
            out.append((project_id, f"{key} (not in this schema)", None))
    missed = [(project_id, alias) for project_id, alias in state_by_id.items() if project_id not in seen]
    if missed:
        missed_ids = [project_id for project_id, _alias in missed]
        if list_bound is dialect.projects_using_permission_scheme:
            lives = await asyncio.gather(
                *(dialect.get_project_permission_scheme_id(project_id) for project_id in missed_ids)
            )
        else:
            bindings = await dialect.project_security_scheme_bindings(missed_ids)
            lives = [bindings.get(project_id) for project_id in missed_ids]
        for (project_id, alias), live in zip(missed, lives, strict=True):
            if live == scheme_id:
                out.append((project_id, alias, alias))
    return out


async def _guard_security_member_removal(
    ctx: Any,
    mapping: Any,
    *,
    level_id: str,
    member_type: str,
    member_value: str,
) -> None:
    """Refuse a member removal that would hide this level from the account.

    Evaluated for every classic project bound to the scheme, including
    projects the schema does not manage. A shared scheme's member list is
    tenant-wide: dropping the account's only membership hides the level
    on those projects too. With no bound project at all, the check still
    runs against the account's groups and user id so a direct self-removal
    is not skipped.
    """
    dialect = ctx.engine.dialect
    facts, live_members, bound = await asyncio.gather(
        AccountFacts.load(dialect),
        dialect.get_issue_security_level_members(mapping.id, level_id),
        _bound_projects(ctx, dialect.projects_using_security_scheme, mapping.id),
    )
    account_id = facts.account_id
    groups = facts.groups
    current = [(member.type, member.parameter) for member in live_members]
    surviving = [
        (member_type_, parameter)
        for member_type_, parameter in current
        if not (member_type_.lower() == member_type.lower() and (parameter or "") == (member_value or ""))
    ]
    role_map: dict[str, str] = {}
    problems: list[str] = []

    async def _sees(role_names: set[str], lead_id: str | None) -> tuple[bool, bool]:
        before = account_sees_security_level(
            current,
            account_id=account_id,
            account_role_names=role_names,
            account_groups=groups,
            project_lead_id=lead_id,
            role_name_to_id=role_map,
        )
        after = account_sees_security_level(
            surviving,
            account_id=account_id,
            account_role_names=role_names,
            account_groups=groups,
            project_lead_id=lead_id,
            role_name_to_id=role_map,
        )
        return before, after

    if not bound:
        before, after = await _sees(set(), None)
        if before and not after:
            problems.append("no project is bound; the account would lose this level")
    project_facts = await _bound_project_facts(dialect, bound, account_id)
    for project_id, label, _alias in bound:
        memberships, roles, lead_id = project_facts[project_id]
        role_map.update(roles)
        before, after = await _sees(memberships, lead_id)
        if before and not after:
            problems.append(f"project {label!r}")
    if problems:
        raise MigrationError(
            "this security-level member removal would hide the level from the authenticated account ("
            + "; ".join(problems)
            + "). Pass allow_lockout=True to force it."
        )


async def _guard_grant_change(
    ctx: Any,
    mapping: PermissionSchemeMapping,
    *,
    required: list[str],
    removed: tuple[str, str, str],
) -> None:
    """Op-time lockout guard for permission-scheme grant removals.

    Evaluated for every classic project bound to the scheme, including
    projects the schema does not manage. A grant removal applies to all
    of them. Skipping the unmanaged ones is how a shared scheme locks
    the account out of a project the repo never mentions.
    """
    dialect = ctx.engine.dialect
    scheme, facts, bound = await asyncio.gather(
        dialect.get_permission_scheme(mapping.id),
        AccountFacts.load(dialect),
        _bound_projects(ctx, dialect.projects_using_permission_scheme, mapping.id),
    )
    surviving = [
        (g.permission, g.holder_type, g.holder_parameter)
        for g in scheme.grants
        if (g.permission, g.holder_type, g.holder_parameter) != removed
    ]
    grant_map: dict[str, list[tuple[str, str]]] = {}
    for perm, htype, hparam in surviving:
        grant_map.setdefault(perm, []).append((htype, hparam))
    account_id = facts.account_id
    groups = facts.groups
    roles_map: dict[str, str] = {}
    problems: list[str] = []
    project_facts = await _bound_project_facts(dialect, bound, account_id)
    for project_id, label, _alias in bound:
        memberships, roles, lead_id = project_facts[project_id]
        roles_map.update(roles)
        missing = missing_permissions(
            required,
            grant_map,
            account_id=account_id,
            account_role_names=memberships,
            account_groups=groups,
            project_lead_id=lead_id,
            role_name_to_id=roles_map,
        )
        if missing:
            problems.append(f"project {label!r}: {', '.join(missing)}")
    if problems:
        raise MigrationError(
            "this permission-scheme change would leave the authenticated account without "
            + "; ".join(problems)
            + ". Pass allow_lockout=True to force it."
        )


async def _guard_transition_changes(
    dialect: CmpDialect,
    live: Any,
    *,
    workflow_name: str,
    resolved_restrict: Mapping[str, dict[str, Any] | None],
    declared_transition_names: set[str],
    project_id: str | None = None,
) -> None:
    """Op-time transition lockout guard for workflow updates.

    Simulates the declared transition set against the live one via
    ``stint.lockout.lost_transitions``. Group/account holders are always
    verifiable; role ids (the account's project-role memberships) and
    permission keys (``GET /mypermissions``) are verifiable only with
    ``project_id`` — scheme-switch ops supply it, bare workflow updates
    degrade to group/account verification (documented conservative
    direction: unprovable holders never produce a violation)."""
    from stint.lockout import lost_transitions

    facts = await AccountFacts.load(dialect)
    account_id = facts.account_id
    account_groups = facts.groups
    group_ids = await _resolved_group_ids(dialect, account_groups)
    role_ids: set[str] = set()
    held_permissions: set[str] = set()
    if project_id is not None:
        memberships, global_roles = await asyncio.gather(
            dialect.project_role_memberships(project_id, account_id),
            dialect.global_project_role_ids(),
        )
        role_ids = held_role_ids(memberships, global_roles)
        permission_keys = sorted(
            {
                key.strip()
                for params in list(resolved_restrict.values())
                for key in str((params or {}).get("permissionKeys", "")).split(",")
                if key.strip()
            }
        )
        if permission_keys:
            have = await dialect.my_project_permissions(project_id, permission_keys)
            held_permissions = {key for key, ok in have.items() if ok}
    before: dict[str, dict[str, str] | None] = {}
    for t in live.transitions:
        before[f"{workflow_name}:{t.name}"] = restrict_rule_parameters(t.conditions)
    after: dict[str, dict[str, str] | None] = dict(before)
    # The INITIAL Create transition is always preserved.
    for name, params in resolved_restrict.items():
        key = f"{workflow_name}:{name}"
        after[key] = dict(params) if params is not None else None
    # Undeclared live transitions ride along in the payload unchanged.
    for t in live.transitions:
        key = f"{workflow_name}:{t.name}"
        if t.name not in declared_transition_names:
            after[key] = before.get(key)
    lost = lost_transitions(
        before,
        after,
        account_id=account_id,
        account_role_ids=role_ids,
        account_group_ids=set(group_ids.values()),
        held_permission_keys=held_permissions,
    )
    if lost:
        raise MigrationError(
            f"update_workflow: the authenticated account would lose the ability to use "
            f"transition(s) {sorted(lost)} on workflow {workflow_name!r}. Pass "
            f"allow_lockout=True to force it."
        )


async def _guard_project_scheme_switch(
    dialect: CmpDialect,
    *,
    project_id: str,
    current_scheme_id: str,
    target_scheme_id: str,
) -> None:
    """Transition lockout guard for scheme switches (full verification).

    Reads the current and target schemes' workflows live, extracts every
    transition's restrict parameters, and evaluates which transitions the
    authenticated account provably loses (roles via its project
    memberships, groups via group-id resolution, permissions via
    ``GET /mypermissions``). Raises listing the lost transitions."""
    from stint.lockout import lost_transitions

    facts = await AccountFacts.load(dialect)
    account_id = facts.account_id
    account_groups = facts.groups
    group_ids, memberships, global_roles, before, after = await asyncio.gather(
        _resolved_group_ids(dialect, account_groups),
        dialect.project_role_memberships(project_id, account_id),
        dialect.global_project_role_ids(),
        _scheme_transition_parameters(dialect, current_scheme_id),
        _scheme_transition_parameters(dialect, target_scheme_id),
    )
    role_ids = held_role_ids(memberships, global_roles)
    before_params, before_keys = before
    after_params, after_keys = after
    permission_keys = sorted(before_keys | after_keys)
    held: set[str] = set()
    if permission_keys:
        have = await dialect.my_project_permissions(project_id, permission_keys)
        held = {key for key, ok in have.items() if ok}
    lost = lost_transitions(
        before_params,
        after_params,
        account_id=account_id,
        account_role_ids=role_ids,
        account_group_ids=set(group_ids.values()),
        held_permission_keys=held,
    )
    if lost:
        raise MigrationError(
            f"set_project_workflow_scheme: switching the scheme of project {project_id} "
            f"would take away the authenticated account's ability to use transition(s) "
            f"{sorted(lost)}. Pass allow_lockout=True to force it."
        )


async def _scheme_transition_parameters(
    dialect: CmpDialect,
    scheme_id: str,
) -> tuple[dict[str, dict[str, str] | None], set[str]]:
    """Restrict parameters (and the union of permission keys involved) for
    every transition of every workflow referenced by a scheme."""
    from stint.lockout import restrict_rule_parameters

    params_by_key: dict[str, dict[str, str] | None] = {}
    permission_keys: set[str] = set()
    if not scheme_id:
        return params_by_key, permission_keys
    scheme = await dialect.get_workflow_scheme(scheme_id)
    workflow_names = {scheme.default_workflow} | set(scheme.mappings.values())
    workflow_names.discard("")
    ordered_names = sorted(workflow_names)
    workflows = await asyncio.gather(*(dialect.read_workflow_by_name(wf_name) for wf_name in ordered_names))
    for wf_name, workflow in zip(ordered_names, workflows, strict=True):
        if workflow is None:
            continue
        for t in workflow.transitions:
            params = restrict_rule_parameters(t.conditions)
            params_by_key[f"{wf_name}:{t.name}"] = params
            if params:
                permission_keys.update(k.strip() for k in str(params.get("permissionKeys", "")).split(",") if k.strip())
    return params_by_key, permission_keys


async def _guard_account_exempt(
    dialect: CmpDialect,
    account_id: str,
    writer_specs: list[tuple[str, str]],
    *,
    scope_projects: Iterable[str] = (),
    state: Any = None,
) -> bool:
    """Is this account exempt from the guard's condition (an allowed writer)?

    The same allow-list semantics as the lockout guard and
    ``allowed_writer_checker``: direct accountIds, group membership, and
    (roles) project memberships once the bound project's id is known.
    ProjectRole entries are checked against the bound project's id
    resolved from state (a guard's scope is its scheme's bound projects;
    the ids exist there by the time a rule op runs). When no project id
    is resolvable yet, the role entries cannot be verified — they never
    exempt, so the conservative direction always protects the service.
    """
    for kind, declared in writer_specs:
        if kind == "user":
            value = await dialect.resolve_user(declared) if "@" in declared else declared
            if value == account_id:
                return True
    account_groups = await dialect.user_groups(account_id)
    for kind, declared in writer_specs:
        if kind == "group" and declared in account_groups:
            return True
    role_names = [declared for kind, declared in writer_specs if kind == "role"]
    if role_names and state is not None:
        for key in scope_projects:
            mapping = state.projects.get(key) if hasattr(state, "projects") else None
            if mapping is not None and getattr(mapping, "id", ""):
                memberships = await dialect.project_role_memberships(mapping.id, account_id)
                held = {name.casefold() for name in memberships}
                from stint.roles import live_role_name, tracked_role_id

                state_roles = getattr(state, "project_roles", None)
                roles: dict[str, str] = {}
                if any(tracked_role_id(declared, state_roles) for declared in role_names):
                    getter = getattr(dialect, "global_project_role_ids", None)
                    if getter is not None:
                        roles = await getter()
                live_names = [
                    live_role_name(
                        declared,
                        live_roles=roles,
                        state_roles=state_roles,
                    )
                    for declared in role_names
                ]
                if held & {name.casefold() for name in live_names}:
                    return True
                break  # the first resolvable bound project is authoritative
    return False


async def _guard_allowed_writer_check(
    dialect: CmpDialect,
    rule_alias: str,
    writer_specs: list[tuple[str, str]],
    *,
    allow_lockout: bool,
    scope_projects: Iterable[str] = (),
    state: Any = None,
    actor: str | None = None,
) -> None:
    """Refuse a guard that would fight the identities it must protect.

    Two checks, both skipped by ``allow_lockout`` (the escape hatch for
    everything):

    - **The declared actor is an allowed writer** (the never-fight-the-
      service invariant): the guard reverts writes its own actor makes —
      when the schema shares that actor with other automation, those
      writes get reverted. A fresh MigrationError.
    - **The authenticated account** — the historical operator lockout
      check. The operator is NOT assumed to be the service: an admin
      managing rules on the service's behalf is a real setup, and an
      operator's own edits being reverted is by design. So the check is
      advisory in direction: without ``--allow-lockout`` it still errors
      (the common case is the same token applying and writing at
      runtime), but passing the flag once records the choice on the
      rule's state mapping, and ``engine.check`` then reports the
      operator's exclusion as an info instead of drift.

    The recorded choice lives only in state (``AutomationRuleMapping
    .allow_lockout``); re-applying without the flag re-runs this check
    and re-records the flag, so state always mirrors the last apply.
    """
    if allow_lockout:
        return
    if actor:
        actor_id = await dialect.resolve_user(actor)
        if not await _guard_account_exempt(dialect, actor_id, writer_specs, scope_projects=scope_projects, state=state):
            raise MigrationError(
                f"ControlFieldGuard {rule_alias!r}: the rule's actor ({actor_id}) is not "
                f"among the guard's allowed writers {writer_specs} — the guard would "
                f"revert writes made as its own actor. Add the actor to allowed_writers, "
                f"or pass allow_lockout=True to force it."
            )
    account_id = await dialect.my_account_id()
    if await _guard_account_exempt(dialect, account_id, writer_specs, scope_projects=scope_projects, state=state):
        return
    role_names = [declared for kind, declared in writer_specs if kind == "role"]
    if role_names:
        raise MigrationError(
            f"ControlFieldGuard {rule_alias!r}: the authenticated account ({account_id}) is not "
            f"among the guard's allowed writers {writer_specs}. If this account also writes "
            f"the guarded fields at runtime, the guard would revert its own writes — add it "
            f"as a User in allowed_writers, or pass allow_lockout=True when an admin manages "
            f"the guard on the service's behalf (the choice is recorded in state, so later "
            f"applies and check runs stop flagging it). (ProjectRole entries only exempt "
            f"the account when its membership in that role on the bound project is "
            f"verifiable — no bound project id was resolvable here.)"
        )
    raise MigrationError(
        f"ControlFieldGuard {rule_alias!r}: the authenticated account ({account_id}) is not "
        f"among the guard's allowed writers {writer_specs}. If this account also writes "
        f"the guarded fields at runtime, the guard would revert its own writes — add it "
        f"as a User in allowed_writers, or pass allow_lockout=True when an admin manages "
        f"the guard on the service's behalf (the choice is recorded in state, so later "
        f"applies and check runs stop flagging it)."
    )


__all__ = [
    "_bound_projects",
    "_guard_account_exempt",
    "_guard_allowed_writer_check",
    "_guard_grant_change",
    "_guard_project_scheme_switch",
    "_guard_role_removal",
    "_guard_security_member_removal",
    "_guard_transition_changes",
    "_scheme_transition_parameters",
]
