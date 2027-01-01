"""Casefolded project-role lookup, plus declared-holder resolution.

Jira role names are unique without regard to case. Diff, check, and apply
share this index so a declared ``administrators`` matches live
``Administrators``.

A holder may name a declared ``Role`` by alias. That alias follows the
tracked id across a rename. The current declared name still matches, so
existing schemas keep working until they rename. A role the schema does
not declare is looked up by Jira name.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, TypeVar

T = TypeVar("T")


def casefold_role_index(roles: Mapping[str, T]) -> dict[str, T]:
    """``casefold(name) -> value`` for a role-name map."""
    return {name.casefold(): value for name, value in roles.items()}


def role_named(roles: Mapping[str, T], name: str) -> T | None:
    """Value stored under a role name, matching without regard to case."""
    direct = roles.get(name)
    if direct is not None:
        return direct
    return casefold_role_index(roles).get(name.casefold())


def held_role_ids(memberships: Iterable[str], roles: Mapping[str, str]) -> set[str]:
    """Role ids for memberships, matching global role names without regard to case."""
    index = casefold_role_index(roles)
    return {index[name.casefold()] for name in memberships if name.casefold() in index}


def mapping_named(mapping: Mapping[str, T], key: str) -> T | None:
    """Value stored under ``key``, matching without regard to case."""
    if not key:
        return None
    direct = mapping.get(key)
    if direct is not None:
        return direct
    folded = key.casefold()
    for existing, value in mapping.items():
        if existing.casefold() == folded:
            return value
    return None


def declared_role_for(declared: str, declared_roles: Mapping[str, Any] | None) -> Any | None:
    """Declared ``Role`` / ``DesiredRole`` matching alias, then current name."""
    if not declared or not declared_roles:
        return None
    found = mapping_named(declared_roles, declared)
    if found is not None:
        return found
    folded = declared.casefold()
    for role in declared_roles.values():
        name = str(getattr(role, "name", "") or "")
        if name and name.casefold() == folded:
            return role
    return None


def tracked_role_id(declared: str, state_roles: Mapping[str, Any] | None) -> str | None:
    """Tracked Jira id when ``declared`` is a state alias."""
    mapping = mapping_named(state_roles or {}, declared)
    if mapping is None:
        return None
    role_id = getattr(mapping, "id", None)
    return str(role_id) if role_id else None


def role_ids_by_declared(
    live_roles: Mapping[str, str] | None,
    *,
    state_roles: Mapping[str, Any] | None = None,
    declared_roles: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Lookup map: live names, declared names, and tracked aliases → role id.

    Aliases overwrite a colliding live name so a declared holder follows
    the tracked id. Brownfield names stay on the live map.
    """
    out = {str(name): str(role_id) for name, role_id in (live_roles or {}).items() if name and role_id}
    if declared_roles:
        for alias, role in declared_roles.items():
            name = str(getattr(role, "name", "") or "")
            role_id = tracked_role_id(str(alias), state_roles)
            if role_id is None and name:
                found = role_named(out, name)
                role_id = str(found) if found else None
            if role_id:
                out[str(alias)] = role_id
                if name:
                    out[name] = role_id
    if state_roles:
        for alias, mapping in state_roles.items():
            role_id = getattr(mapping, "id", None)
            if alias and role_id:
                out[str(alias)] = str(role_id)
    return out


def resolve_declared_role_id(
    declared: str,
    *,
    live_roles: Mapping[str, str] | None = None,
    state_roles: Mapping[str, Any] | None = None,
    declared_roles: Mapping[str, Any] | None = None,
) -> str | None:
    """Role id for a declared holder string, or None when it does not resolve."""
    if not declared:
        return None
    found = role_named(
        role_ids_by_declared(live_roles, state_roles=state_roles, declared_roles=declared_roles),
        declared,
    )
    return str(found) if found else None


def live_role_name(
    declared: str,
    *,
    live_roles: Mapping[str, str] | None = None,
    state_roles: Mapping[str, Any] | None = None,
    declared_roles: Mapping[str, Any] | None = None,
) -> str:
    """Current Jira name for a declared holder, or ``declared`` when unknown."""
    role_id = resolve_declared_role_id(
        declared,
        live_roles=live_roles,
        state_roles=state_roles,
        declared_roles=declared_roles,
    )
    if role_id and live_roles:
        for name, live_id in live_roles.items():
            if str(live_id) == role_id:
                return name
    role = declared_role_for(declared, declared_roles)
    if role is not None:
        name = str(getattr(role, "name", "") or "")
        if name:
            return name
    return declared


def declared_holder_keys(
    role_keys: Iterable[str],
    declared_roles: Mapping[str, Any] | None = None,
) -> set[str]:
    """Casefolded aliases, declared names, and ``__roles__`` keys."""
    keys = {str(name).lower() for name in role_keys if str(name).strip()}
    for alias, role in (declared_roles or {}).items():
        if alias:
            keys.add(str(alias).lower())
        name = str(getattr(role, "name", "") or "")
        if name:
            keys.add(name.lower())
    return keys
