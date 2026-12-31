"""Project-scoped component and version declarations.

Components and versions belong to one Jira project. Issue fields still
store names; these objects own the admin lifecycle (create, update,
release, delete).

```python
from stint import Component, Version

Component(alias="api", name="API", project="PLAT", lead="ada@example.com")
Version(alias="v1", name="1.0", project="PLAT", release_date="2026-03-01")
```
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from stint.exceptions import RegistryError
from stint.registry import registry

COMPONENT_ASSIGNEE_TYPES: tuple[str, ...] = (
    "PROJECT_DEFAULT",
    "COMPONENT_LEAD",
    "PROJECT_LEAD",
    "UNASSIGNED",
)


def project_key_of(project: Any) -> str:
    """Project key from a key string or a ``Project`` subclass."""
    if isinstance(project, str):
        key = project.strip()
        if not key:
            raise RegistryError("project requires a non-empty project key")
        return key
    key = getattr(project, "__key__", None)
    if isinstance(key, str) and key.strip():
        return key.strip()
    raise RegistryError(f"project {project!r} is not a project key or Project subclass")


def _require_alias(kind: str, alias: str) -> str:
    alias = (alias or "").strip()
    if not alias:
        raise RegistryError(f"{kind} declaration requires a non-empty alias")
    return alias


def _require_name(kind: str, alias: str, name: str) -> str:
    name = (name or alias).strip()
    if not name:
        raise RegistryError(f"{kind} {alias!r} requires a non-empty name")
    return name


@dataclass
class Component:
    """A Jira project component stint creates, adopts, updates, or deletes.

    ``project`` is the owning project's key or ``Project`` subclass.
    ``lead`` is an email or accountId; empty means do not manage the lead.
    ``assignee_type`` is one of ``PROJECT_DEFAULT``, ``COMPONENT_LEAD``,
    ``PROJECT_LEAD``, or ``UNASSIGNED``. Dropping the declaration deletes
    the component only with ``--allow-delete``. A component that still has
    issues needs a ``ComponentReplacement`` naming the remaining component
    that inherits those issues.
    """

    alias: str
    name: str = ""
    project: Any = ""
    description: str = ""
    lead: str = ""
    assignee_type: str = "PROJECT_DEFAULT"
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.alias = _require_alias("Component", self.alias)
        self.name = _require_name("Component", self.alias, self.name)
        self.project = project_key_of(self.project)
        self.description = (self.description or "").strip()
        self.lead = (self.lead or "").strip()
        self.assignee_type = (self.assignee_type or "PROJECT_DEFAULT").strip().upper()
        if self.assignee_type not in COMPONENT_ASSIGNEE_TYPES:
            raise RegistryError(
                f"Component {self.alias!r} has invalid assignee_type {self.assignee_type!r}; "
                f"expected one of {COMPONENT_ASSIGNEE_TYPES}"
            )
        registry.register_component(self)


@dataclass
class Version:
    """A Jira project version stint creates, adopts, updates, releases, or deletes.

    ``project`` is the owning project's key or ``Project`` subclass.
    Empty ``start_date`` / ``release_date`` means do not manage that date.
    Dates are ``YYYY-MM-DD``. Dropping the declaration deletes the version
    only with ``--allow-delete``. A version that still has issues needs a
    ``VersionReplacement`` naming the remaining version that inherits them.
    """

    alias: str
    name: str = ""
    project: Any = ""
    description: str = ""
    start_date: str = ""
    release_date: str = ""
    released: bool = False
    archived: bool = False
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.alias = _require_alias("Version", self.alias)
        self.name = _require_name("Version", self.alias, self.name)
        self.project = project_key_of(self.project)
        self.description = (self.description or "").strip()
        self.start_date = (self.start_date or "").strip()
        self.release_date = (self.release_date or "").strip()
        self.released = bool(self.released)
        self.archived = bool(self.archived)
        registry.register_version(self)


@dataclass
class ComponentReplacement:
    """Migration target for a component the schema drops.

    ``dropped`` is the dropped component's alias or last declared name.
    ``migrate_to`` is a remaining component's alias or name on the same
    project. Autogenerate emits ``delete_component(..., migrate_to=...)``
    so Jira moves issues onto that component.
    """

    dropped: str
    migrate_to: str
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.dropped = (self.dropped or "").strip()
        self.migrate_to = (self.migrate_to or "").strip()
        if not self.dropped:
            raise RegistryError("ComponentReplacement requires a non-empty dropped component")
        if not self.migrate_to:
            raise RegistryError(f"ComponentReplacement {self.dropped!r} requires a non-empty migrate_to")
        if self.dropped.casefold() == self.migrate_to.casefold():
            raise RegistryError(f"ComponentReplacement {self.dropped!r} cannot migrate a component onto itself")
        registry.register_component_replacement(self)


@dataclass
class VersionReplacement:
    """Migration target for a version the schema drops.

    ``dropped`` is the dropped version's alias or last declared name.
    ``migrate_to`` is a remaining version's alias or name on the same
    project. Autogenerate emits ``delete_version(..., migrate_to=...)``
    so Jira moves fix and affects versions onto that version.
    """

    dropped: str
    migrate_to: str
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.dropped = (self.dropped or "").strip()
        self.migrate_to = (self.migrate_to or "").strip()
        if not self.dropped:
            raise RegistryError("VersionReplacement requires a non-empty dropped version")
        if not self.migrate_to:
            raise RegistryError(f"VersionReplacement {self.dropped!r} requires a non-empty migrate_to")
        if self.dropped.casefold() == self.migrate_to.casefold():
            raise RegistryError(f"VersionReplacement {self.dropped!r} cannot migrate a version onto itself")
        registry.register_version_replacement(self)
