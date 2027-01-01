"""`stint revision`: emit a new migration file.

Three modes:
  - default: empty skeleton with current head as parent
  - --merge: merge migration joining the listed heads
  - --autogenerate: reflect target, diff against schema, emit ops (M3 autogen)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any, Literal

from cyclopts import Parameter

from stint.autogen.emit import new_filename, new_revision_id, render_empty, render_merge
from stint.cli.app import app
from stint.cli.cmd_reflect import _build_auth
from stint.cli.env_config import (
    DEFAULT_MIGRATIONS_DIR,
    default_state_path,
    require_resolved_connection,
    resolve_connection,
)
from stint.holders import HolderKind, holder_kind_key, is_holder_kind
from stint.lockout import AccountFacts
from stint.migrations.exceptions import MigrationGraphError
from stint.migrations.loader import load_migrations

AuthMode = Literal["pat", "basic", "api-token"]
DialectName = Literal["jira_cloud", "jira_cloud_tmp"]


@app.command
def revision(
    *,
    migrations_dir: Annotated[str, Parameter(help="Path to the migrations directory.")] = DEFAULT_MIGRATIONS_DIR,
    message: Annotated[str, Parameter(name=("--message", "-m"), help="Migration description.")],
    merge: Annotated[
        list[str] | None,
        Parameter(
            consume_multiple=True,
            negative_iterable=(),
            help="Create a merge migration joining the named heads (space-separated revisions).",
        ),
    ] = None,
    autogenerate: Annotated[
        bool,
        Parameter(negative=(), help="Reflect target env, diff against schema, emit ops."),
    ] = False,
    schema: Annotated[
        str | None,
        Parameter(help="Python module path to load schema from (autogen)."),
    ] = None,
    state: Annotated[str | None, Parameter(help="State file path (autogen).")] = None,
    url: Annotated[
        str | None,
        Parameter(help="Jira URL (autogen). Read from env config if omitted."),
    ] = None,
    dialect: Annotated[DialectName | None, Parameter()] = None,
    auth: Annotated[
        AuthMode | None,
        Parameter(help="Auth scheme. Read from env config if omitted."),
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
    env: Annotated[
        str | None,
        Parameter(
            help="Env name (autogen). Recorded in the state file; reads connection params from env config if set."
        ),
    ] = None,
    allow_delete: Annotated[
        bool,
        Parameter(
            negative=(),
            help="Permit autogenerate to emit destructive ops (delete_*, remove_custom_field_option).",
        ),
    ] = False,
    allow_lockout: Annotated[
        bool,
        Parameter(
            negative=(),
            help="Permit changes that would leave the authenticated account without "
            "its required permissions (lockout guard escape).",
        ),
    ] = False,
    required_permissions: Annotated[
        str | None,
        Parameter(
            help="Comma-separated permission keys the authenticated account must retain "
            "(lockout guard). Defaults to BROWSE_PROJECTS,ADMINISTER_PROJECTS for role "
            "removals, plus EDIT_ISSUES,TRANSITION_ISSUES,CREATE_ISSUES for grant changes.",
        ),
    ] = None,
    force: Annotated[
        bool,
        Parameter(
            negative=(),
            help="Autogenerate even when unapplied migrations are pending (stacks a duplicate-prone migration).",
        ),
    ] = False,
) -> int:
    """Create a new migration file."""
    if autogenerate and merge:
        print("ERROR: --autogenerate and --merge are mutually exclusive")
        return 2
    if autogenerate:
        return _run_autogenerate(
            migrations_dir=migrations_dir,
            message=message,
            schema=schema,
            state=state,
            url=url,
            dialect=dialect,
            auth=auth,
            token_env=token_env,
            user_env=user_env,
            no_verify_ssl=no_verify_ssl,
            env=env,
            allow_delete=allow_delete,
            allow_lockout=allow_lockout,
            required_permissions=required_permissions,
            force=force,
        )
    if merge:
        return _run_merge(migrations_dir=migrations_dir, message=message, merge=merge)
    return _run_empty(migrations_dir=migrations_dir, message=message)


def _run_empty(*, migrations_dir: str, message: str) -> int:
    mig_dir = Path(migrations_dir)
    parents = _current_head_parents(mig_dir)
    revision_id = new_revision_id()
    source = render_empty(message, parents=parents, revision=revision_id)
    return _write_migration(mig_dir, message, source, revision_id)


def _run_merge(*, migrations_dir: str, message: str, merge: list[str]) -> int:
    if len(merge) < 2:
        print("ERROR: --merge requires at least two revision ids")
        return 2
    mig_dir = Path(migrations_dir)
    graph = load_migrations(mig_dir)
    head_revs = {h.revision for h in graph.heads()}
    missing = [r for r in merge if r not in graph.by_revision]
    if missing:
        print(f"ERROR: revisions not found in graph: {missing}")
        return 2
    non_heads = [r for r in merge if r not in head_revs]
    if non_heads:
        print(f"ERROR: revisions are not current heads: {non_heads}. Current heads: {sorted(head_revs)}")
        return 2
    revision_id = new_revision_id()
    source = render_merge(message, parents=tuple(merge), revision=revision_id)
    return _write_migration(mig_dir, message, source, revision_id)


def _run_autogenerate(
    *,
    migrations_dir: str,
    message: str,
    schema: str | None,
    state: str | None,
    url: str | None,
    dialect: DialectName | None,
    auth: AuthMode | None,
    token_env: str | None,
    user_env: str | None,
    no_verify_ssl: bool,
    env: str | None,
    allow_delete: bool,
    allow_lockout: bool = False,
    required_permissions: str | None = None,
    force: bool = False,
) -> int:
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import diff
    from stint.autogen.emit import render_autogenerated
    from stint.autogen.loader import load_schema_module
    from stint.engine import base_url_of, create_engine
    from stint.state.file import StateFile

    for name, value in (("schema", schema), ("env", env)):
        if not value:
            print(f"ERROR: --autogenerate requires --{name}")
            return 2
    # Narrow for the type checker; the loop above already guaranteed each is set.
    assert schema is not None
    assert env is not None
    # The state file defaults to the repo convention (state/<env>.yaml) when
    # --state was not given; autogenerate both reads it (revision pinning)
    # and rewrites it after the diff.
    state = default_state_path(state, env)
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

    mig_dir = Path(migrations_dir)
    state_path = Path(state)  # checked above
    if state_path.exists():
        state_file = StateFile.load(state_path)
        # Refuse a tenant/env mismatch (M7): a migration generated from the
        # wrong tenant's reflect fabricates ops for objects another tenant
        # never had.
        state_file.validate_target(env=env, jira_url=url, state_path=state_path)
    else:
        state_file = StateFile(env=env, jira_url=base_url_of(url))

    # Guard against stacking duplicates (#6): autogenerate diffs against the
    # state file, which only advances on `stint upgrade`/`stamp`. If migrations
    # are already written but not applied, the tenant is unchanged and the diff
    # repeats them. Refuse unless --force. Checked before reflect so it fails
    # fast with no network call.
    pending = _pending_migrations(mig_dir, state_file.applied_heads())
    if pending and not force:
        head = pending[-1].revision
        recorded = state_file.applied_heads()
        if not recorded:
            at = "base"
        elif len(recorded) == 1:
            at = recorded[0][:8]
        else:
            at = " ".join(head[:8] for head in recorded)
        print(
            f"ERROR: {len(pending)} pending migration(s) not yet applied "
            f"(head {head[:8]}, state at {at}). They likely already create "
            f"these objects. Apply them with `stint upgrade` first, or pass "
            f"--force to stack anyway."
        )
        return 1

    schema_module = load_schema_module(schema)
    desired = build_desired_snapshot(project_module=schema_module.__name__)
    if not desired.projects:
        print(
            f"warning: schema module {schema_module.__name__!r} defines no Project classes; "
            "the generated migration will manage no projects"
        )
    parents = _current_head_parents(mig_dir)
    revision_id = new_revision_id()

    async def reflect_and_resolve() -> tuple[Any, dict[str, str]]:
        auth_obj = _build_auth(auth, token_env, user_env)
        engine = create_engine(url, auth=auth_obj, dialect=dialect, verify_ssl=not no_verify_ssl)
        try:
            snapshot = await engine.reflect(state=state_file)
            # User members are declared as emails (schema convention), but
            # both the state file and reflection carry the resolved
            # accountId. Resolving here — while the engine is open and the
            # cache is warm — lets the diff compare like with like instead
            # of re-emitting every email member as a phantom add each
            # revision (which Jira then rejects as "already exists").
            # Security-level members, project role actors, permission
            # grant holders, automation rule actors, and automation user
            # refs all share the same convention and resolution.
            resolved: dict[str, str] = {}
            for scheme in desired.security_schemes.values():
                for level in scheme.levels:
                    for member in level.members:
                        if not is_holder_kind(member.type, HolderKind.USER) or "@" not in member.value:
                            continue
                        if member.value not in resolved:
                            resolved[member.value] = await engine.dialect.resolve_security_level_member(
                                member_type="user",
                                member_value=member.value,
                            )
            for project in desired.projects.values():
                for role in project.roles:
                    for actor_type, actor_value in role.actors:
                        if not is_holder_kind(actor_type, HolderKind.USER) or "@" not in actor_value:
                            continue
                        if actor_value not in resolved:
                            resolved[actor_value] = await engine.dialect.resolve_user(actor_value)
            for scheme in desired.permission_schemes.values():
                for grant in scheme.grants:
                    if not is_holder_kind(grant.holder_type, HolderKind.USER) or "@" not in grant.holder_parameter:
                        continue
                    if grant.holder_parameter not in resolved:
                        resolved[grant.holder_parameter] = await engine.dialect.resolve_user(grant.holder_parameter)
            from stint.schema.notifications import notification_type_key

            for scheme in desired.notification_schemes.values():
                for _event_id, notification_type, parameter in scheme.notifications:
                    if notification_type_key(notification_type) != "user" or "@" not in parameter:
                        continue
                    if parameter not in resolved:
                        resolved[parameter] = await engine.dialect.resolve_user(parameter)
            for rule in desired.automation_rules.values():
                declared_users: list[str] = []
                if rule.actor and "@" in rule.actor:
                    declared_users.append(rule.actor)
                for _name, kind, declared in rule.refs:
                    if kind == "user" and "@" in declared:
                        declared_users.append(declared)
                for email in declared_users:
                    if email not in resolved:
                        resolved[email] = await engine.dialect.resolve_user(email)
            for component in desired.components.values():
                if component.lead and "@" in component.lead and component.lead not in resolved:
                    resolved[component.lead] = await engine.dialect.resolve_user(component.lead)
            return snapshot, resolved
        finally:
            await engine.close()

    snapshot, member_params = asyncio.run(reflect_and_resolve())
    result = diff(
        desired=desired,
        snapshot=snapshot,
        state=state_file,
        allow_delete=allow_delete,
        member_params=member_params,
    )
    for w in result.warnings:
        print(f"warning: {w}")
    if not result.changes:
        print("no changes detected; schema and Jira are in sync")
        return 0

    if not allow_lockout:
        rc = asyncio.run(
            _enforce_lockout_guard(
                url=url,
                auth=auth,
                dialect=dialect,
                token_env=token_env,
                user_env=user_env,
                no_verify_ssl=no_verify_ssl,
                desired=desired,
                snapshot=snapshot,
                state_file=state_file,
                changes=result.changes,
                required_override=required_permissions,
            )
        )
        if rc != 0:
            return rc

    # L19: `parents` was captured *before* the slow network reflect above.
    # A concurrent autogenerate that finished in the meantime could have
    # added a new head; re-check the graph state now, immediately before
    # writing, so two racing runs don't both parent to the same head (which
    # used to leave a branched graph chain_from refuses to walk).
    parents = _current_head_parents(mig_dir)

    # Say prominently which projects the migration reaches before writing it:
    # a schema author reusing objects from a sibling module must see at a
    # glance whether the migration escapes the module they pointed --schema at.
    print(f"  migration covers project(s): {', '.join(sorted(desired.projects)) or '(none)'}")
    source = render_autogenerated(
        message,
        parents=parents,
        revision=revision_id,
        changes=result.changes,
        allow_lockout=allow_lockout,
    )
    rc = _write_migration(mig_dir, message, source, revision_id)
    if rc == 0:
        print(f"  {len(result.changes)} operation(s) emitted")
    return rc


async def _enforce_lockout_guard(
    *,
    url: str,
    auth: Any,
    dialect: str | None,
    token_env: Any,
    user_env: Any,
    no_verify_ssl: bool,
    desired: Any,
    snapshot: Any,
    state_file: Any,
    changes: list[Any],
    required_override: str | None,
) -> int:
    """Plan-time lockout guard: simulate every role-actor and permission-grant
    removal and refuse when the authenticated account would lose a required
    permission (escape: --allow-lockout).

    Read-only: two cheap HTTP calls (myself, user groups) — everything else
    comes from the snapshot the diff already reflected.
    """
    from stint.autogen.diff import RemovePermissionGrant, RemoveProjectRoleActor, RemoveSecurityLevelMember
    from stint.cli.cmd_reflect import _build_auth
    from stint.engine import create_engine
    from stint.lockout import (
        DEFAULT_ROLE_GUARD_PERMISSIONS,
        DEFAULT_SCHEME_GUARD_PERMISSIONS,
        account_sees_security_level,
        missing_permissions,
    )
    from stint.schema.security import canonical_security_member_type

    removal_role_changes = [c for c in changes if isinstance(c, RemoveProjectRoleActor)]
    removal_grant_changes = [c for c in changes if isinstance(c, RemovePermissionGrant)]
    removal_member_changes = [c for c in changes if isinstance(c, RemoveSecurityLevelMember)]
    if not removal_role_changes and not removal_grant_changes and not removal_member_changes:
        return 0
    if required_override:
        required = [p.strip() for p in required_override.split(",") if p.strip()]
    elif removal_grant_changes:
        required = list(DEFAULT_SCHEME_GUARD_PERMISSIONS)
    elif removal_role_changes:
        required = list(DEFAULT_ROLE_GUARD_PERMISSIONS)
    else:
        required = []

    auth_obj = _build_auth(auth, token_env, user_env)
    engine = create_engine(url, auth=auth_obj, dialect=dialect, verify_ssl=not no_verify_ssl)
    try:
        facts = await AccountFacts.load(engine.dialect)
        account_id = facts.account_id
        account_groups = facts.groups
    finally:
        await engine.close()

    # state alias -> Jira id, to map a project's bound scheme id back to the
    # managed scheme alias a RemovePermissionGrant names.
    scheme_alias_by_id = {m.id: alias for alias, m in state_file.permission_schemes.items()}
    problems: list[str] = []
    evaluated_project_ids: set[str] = set()
    project_aliases = sorted(set(state_file.projects) | {c.project_alias for c in removal_role_changes})
    for alias in project_aliases:
        project_key = state_file.projects[alias].key if alias in state_file.projects else alias
        proj_snap = snapshot.projects.get(project_key or alias)
        if proj_snap is None:
            continue
        evaluated_project_ids.add(proj_snap.id)
        # Account's current role memberships in the project (names).
        group_names = {name.casefold() for name in account_groups}
        account_roles = {
            role_name
            for role_name, actors in (proj_snap.roles or {}).items()
            if any(
                (is_holder_kind(a.type, HolderKind.USER) and a.parameter == account_id)
                or (is_holder_kind(a.type, HolderKind.GROUP) and a.parameter.casefold() in group_names)
                for a in actors
            )
        }
        # Simulate planned role removals that touch the account (directly,
        # or through a group it belongs to).
        for change in removal_role_changes:
            if change.project_alias != alias:
                continue
            removes_account = (
                is_holder_kind(change.actor_type, HolderKind.USER) and change.actor_parameter == account_id
            )
            removes_account = removes_account or (
                is_holder_kind(change.actor_type, HolderKind.GROUP)
                and change.actor_parameter.casefold() in {name.casefold() for name in account_groups}
            )
            if removes_account:
                from stint.roles import live_role_name

                removed = live_role_name(
                    change.role_name,
                    live_roles=getattr(snapshot, "project_roles", None) or {},
                    state_roles=getattr(state_file, "project_roles", None),
                    declared_roles=getattr(desired, "project_roles", None),
                ).casefold()
                account_roles = {name for name in account_roles if name.casefold() != removed}
        # Grant removals for this project: the scheme(s) it is bound to (live
        # id → managed alias) plus the scheme the schema rebinds it to.
        applicable_scheme_aliases: set[str] = set()
        if proj_snap.permission_scheme_id:
            bound_alias = scheme_alias_by_id.get(proj_snap.permission_scheme_id)
            if bound_alias:
                applicable_scheme_aliases.add(bound_alias)
        desired_project = desired.projects.get(alias)
        if desired_project is not None and desired_project.permission_scheme:
            applicable_scheme_aliases.add(desired_project.permission_scheme)
        grant_map: dict[str, list[tuple[str, str]]] = {}
        for scheme_alias in applicable_scheme_aliases:
            scheme_snap = snapshot.permission_schemes.get(
                state_file.permission_schemes[scheme_alias].id if scheme_alias in state_file.permission_schemes else ""
            )
            if scheme_snap is None:
                continue
            for g in scheme_snap.grants:
                grant_map.setdefault(g.permission, []).append((g.holder_type, g.holder_parameter))
        for change in removal_grant_changes:
            if change.scheme_alias not in applicable_scheme_aliases:
                continue
            holders = grant_map.get(change.permission, [])
            grant_map[change.permission] = [
                (t, p) for (t, p) in holders if (t, p) != (change.holder_type, change.holder_parameter)
            ]
        missing = missing_permissions(
            required,
            grant_map,
            account_id=account_id,
            account_role_names=account_roles,
            account_groups=account_groups,
            project_lead_id=None,
            role_name_to_id=snapshot.project_roles or {},
        )
        if missing:
            problems.append(f"{alias!r}: would lose {', '.join(missing)}")
    if removal_grant_changes and required:
        problems.extend(
            _unmanaged_grant_lockout_problems(
                removal_grant_changes,
                snapshot=snapshot,
                scheme_alias_by_id=scheme_alias_by_id,
                evaluated_project_ids=evaluated_project_ids,
                account_id=account_id,
                account_groups=account_groups,
                required=required,
                missing_permissions=missing_permissions,
            )
        )
    problems.extend(
        _security_member_lockout_problems(
            removal_member_changes,
            snapshot=snapshot,
            state_file=state_file,
            account_id=account_id,
            account_groups=account_groups,
            account_sees_security_level=account_sees_security_level,
            canonical_security_member_type=canonical_security_member_type,
        )
    )
    if problems:
        print("ERROR: this plan would lock the authenticated account out of a project:")
        for problem in problems:
            print(f"  - project {problem}")
        print("Re-run with --allow-lockout to force it.")
        return 1
    return 0


def _unmanaged_grant_lockout_problems(
    changes: list[Any],
    *,
    snapshot: Any,
    scheme_alias_by_id: dict[str, str],
    evaluated_project_ids: set[str],
    account_id: str,
    account_groups: Any,
    required: list[str],
    missing_permissions: Any,
) -> list[str]:
    """Permission-grant removals against projects the schema does not manage.

    The snapshot already lists every reflected project and the scheme it
    is bound to. A shared scheme's grant removal applies there too. The
    managed-project loop has already evaluated ``evaluated_project_ids``.
    """
    affected_ids = {
        scheme_id
        for scheme_id, alias in scheme_alias_by_id.items()
        if any(change.scheme_alias == alias for change in changes)
    }
    if not affected_ids:
        return []
    problems: list[str] = []
    role_name_to_id = getattr(snapshot, "project_roles", None) or {}
    for proj in snapshot.projects.values():
        if proj.id in evaluated_project_ids:
            continue
        if not proj.permission_scheme_id or proj.permission_scheme_id not in affected_ids:
            continue
        scheme_alias = scheme_alias_by_id[proj.permission_scheme_id]
        scheme_snap = snapshot.permission_schemes.get(proj.permission_scheme_id)
        if scheme_snap is None:
            continue
        grant_map: dict[str, list[tuple[str, str]]] = {}
        for grant in scheme_snap.grants:
            grant_map.setdefault(grant.permission, []).append((grant.holder_type, grant.holder_parameter))
        for change in changes:
            if change.scheme_alias != scheme_alias:
                continue
            holders = grant_map.get(change.permission, [])
            grant_map[change.permission] = [
                (holder_type, parameter)
                for holder_type, parameter in holders
                if (holder_type, parameter) != (change.holder_type, change.holder_parameter)
            ]
        group_names = {name.casefold() for name in account_groups}
        account_roles = {
            role_name
            for role_name, actors in (proj.roles or {}).items()
            if any(
                (is_holder_kind(actor.type, HolderKind.USER) and actor.parameter == account_id)
                or (is_holder_kind(actor.type, HolderKind.GROUP) and actor.parameter.casefold() in group_names)
                for actor in actors
            )
        }
        missing = missing_permissions(
            required,
            grant_map,
            account_id=account_id,
            account_role_names=account_roles,
            account_groups=account_groups,
            project_lead_id=None,
            role_name_to_id=role_name_to_id,
        )
        if missing:
            problems.append(f"{proj.key!r} (not in this schema): would lose {', '.join(missing)}")
    return problems


def _security_member_lockout_problems(
    changes: list[Any],
    *,
    snapshot: Any,
    state_file: Any,
    account_id: str,
    account_groups: Any,
    account_sees_security_level: Any,
    canonical_security_member_type: Any,
) -> list[str]:
    """Plan-time: a member removal must not hide a level from the account.

    Uses the snapshot the diff already reflected. Project lead is not on
    the snapshot as an accountId, so a level whose only remaining match is
    ``projectLead`` does not count as retention here. That false refusal is
    the conservative direction; ``--allow-lockout`` is the escape, and the
    op-time guard re-checks with the lead's accountId.
    """
    if not changes:
        return []
    by_level: dict[tuple[str, str], list[Any]] = {}
    for change in changes:
        by_level.setdefault((change.scheme_alias, change.level_id or change.level_alias), []).append(change)
    problems: list[str] = []
    role_name_to_id = getattr(snapshot, "project_roles", None) or {}
    for (scheme_alias, _level_key), grouped in by_level.items():
        mapping = state_file.security_schemes.get(scheme_alias)
        scheme_snap = snapshot.security_schemes.get(mapping.id) if mapping is not None else None
        if scheme_snap is None:
            continue
        level = next(
            (lv for lv in scheme_snap.levels if lv.id == grouped[0].level_id or lv.name == grouped[0].level_alias),
            None,
        )
        if level is None:
            continue
        removed = {
            (
                holder_kind_key(canonical_security_member_type(change.member_type) or change.member_type),
                change.member_value or "",
            )
            for change in grouped
        }
        current = [(member.type, member.parameter or "") for member in level.members]
        surviving = [
            pair
            for pair in current
            if (holder_kind_key(canonical_security_member_type(pair[0]) or pair[0]), pair[1]) not in removed
        ]
        bound = [proj for proj in snapshot.projects.values() if proj.issue_security_scheme_id == scheme_snap.id]
        contexts: list[tuple[str, set[str]]] = []
        if bound:
            for proj in bound:
                roles = {
                    role_name
                    for role_name, actors in (proj.roles or {}).items()
                    if any(actor.type == "user" and actor.parameter == account_id for actor in actors)
                }
                contexts.append((proj.key or proj.id, roles))
        else:
            contexts.append(("(unbound)", set()))
        for label, roles in contexts:
            facts = dict(
                account_id=account_id,
                account_role_names=roles,
                account_groups=account_groups,
                project_lead_id=None,
                role_name_to_id=role_name_to_id,
            )
            before = account_sees_security_level(current, **facts)
            after = account_sees_security_level(surviving, **facts)
            if before and not after:
                problems.append(
                    f"{label}: would lose visibility of security level {level.name!r} on scheme {scheme_alias!r}"
                )
    return problems


def _pending_migrations(mig_dir: Path, applied_heads: tuple[str, ...]) -> list:
    """Migrations written but not yet applied, in apply order. Empty when the
    state's revision is already at head or there are no migrations."""
    if not mig_dir.exists() or not any(mig_dir.glob("*.py")):
        return []
    graph = load_migrations(mig_dir)
    return graph.chain_from_heads(applied_heads)


def _current_head_parents(mig_dir: Path) -> tuple[str, ...] | None:
    """Return (head_revision,) or None if there are no migrations yet."""
    if not mig_dir.exists() or not any(mig_dir.glob("*.py")):
        return None
    try:
        graph = load_migrations(mig_dir)
    except MigrationGraphError:
        raise
    heads = graph.heads()
    if not heads:
        return None
    if len(heads) > 1:
        raise MigrationGraphError(
            f"multiple heads exist: {sorted(h.revision for h in heads)}. Run `stint revision --merge ...` first."
        )
    return (heads[0].revision,)


def _write_migration(mig_dir: Path, message: str, source: str, revision: str) -> int:
    mig_dir.mkdir(parents=True, exist_ok=True)
    path = mig_dir / new_filename(message)
    if path.exists():
        print(f"ERROR: target file already exists: {path}")
        return 1
    path.write_text(source, encoding="utf-8")
    print(f"wrote {path}")
    print(f"  revision={revision}")
    return 0
