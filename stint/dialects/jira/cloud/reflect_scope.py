"""Limit nested reflection reads to state ids and declared names.

Catalog listings stay tenant-wide so stamp and diff can still match by
name. Contexts/options, screen tabs, project roles, permission bindings,
and security-scheme members are fetched only for objects the schema
declares or the state file already tracks. ``stint reflect`` loads neither,
so that command still dumps the whole tenant.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from stint.registry import registry

if TYPE_CHECKING:
    from stint.state.file import StateFile


@dataclass(frozen=True)
class ReflectionScope:
    """Ids and names whose nested details reflection should fetch."""

    field_ids: frozenset[str]
    field_names: frozenset[str]
    screen_ids: frozenset[str]
    screen_names: frozenset[str]
    project_ids: frozenset[str]
    project_keys: frozenset[str]
    security_ids: frozenset[str]
    security_names: frozenset[str]

    def includes_field(self, field_id: str, name: str) -> bool:
        return field_id in self.field_ids or name in self.field_names

    def includes_screen(self, screen_id: str, name: str) -> bool:
        return screen_id in self.screen_ids or name in self.screen_names

    def includes_project(self, project_id: str, key: str) -> bool:
        return project_id in self.project_ids or key in self.project_keys

    def includes_security(self, scheme_id: str, name: str) -> bool:
        return scheme_id in self.security_ids or name in self.security_names


def build_reflection_scope(state: StateFile | None = None) -> ReflectionScope | None:
    """Return a scope from ``state`` and the registry, or None for a full reflect.

    ``None`` means no schema is loaded and no state was passed, which is
    the ``stint reflect`` path. An empty scope (schema loaded, nothing
    declared in these kinds) still skips nested reads.
    """
    field_ids: set[str] = set()
    field_names = {field.name for field in registry.custom_fields.values() if field.name}
    screen_ids: set[str] = set()
    screen_names = {screen.name for screen in registry.screens.values() if screen.name}
    project_ids: set[str] = set()
    project_keys = {key for key in registry.projects if key}
    security_ids: set[str] = set()
    security_names = {(scheme.name or scheme.alias) for scheme in registry.security_schemes.values()}
    security_names.discard("")

    if state is not None:
        field_ids.update(mapping.id for mapping in state.custom_fields.values() if mapping.id)
        screen_ids.update(mapping.id for mapping in state.screens.values() if mapping.id)
        for mapping in state.projects.values():
            if mapping.id:
                project_ids.add(mapping.id)
            if mapping.key:
                project_keys.add(mapping.key)
        security_ids.update(mapping.id for mapping in state.security_schemes.values() if mapping.id)

    declared = bool(field_names or screen_names or project_keys or security_names)
    tracked = bool(field_ids or screen_ids or project_ids or security_ids)
    if state is None and not declared:
        return None
    if not declared and not tracked:
        return None
    return ReflectionScope(
        field_ids=frozenset(field_ids),
        field_names=frozenset(field_names),
        screen_ids=frozenset(screen_ids),
        screen_names=frozenset(screen_names),
        project_ids=frozenset(project_ids),
        project_keys=frozenset(project_keys),
        security_ids=frozenset(security_ids),
        security_names=frozenset(security_names),
    )
