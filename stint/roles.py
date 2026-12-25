"""Casefolded project-role lookup.

Jira role names are unique without regard to case. Diff, check, and apply
share this index so a declared ``administrators`` matches live
``Administrators``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TypeVar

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
