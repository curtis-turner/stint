"""Tenant-global priority and resolution catalog declarations.

Declare the names the schema depends on. Apply creates a missing name,
adopts a live name that already exists, and updates description (and a
priority's ``status_color``) when those fields are declared. Dropping a
declaration does not delete the catalog entry. Priority schemes (Jira
Premium) are a separate surface and are not managed here.

```python
from stint import Priority, Resolution

Priority(name="High")
Resolution(name="Fixed")
```
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from stint.exceptions import RegistryError
from stint.registry import registry

# Jira Cloud requires statusColor on create. Used only when the
# declaration leaves status_color empty.
DEFAULT_PRIORITY_STATUS_COLOR = "#808080"

_STATUS_COLOR = re.compile(r"^#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$")


def _require_name(kind: str, name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise RegistryError(f"{kind} declaration requires a non-empty name")
    return name


def _normalize_status_color(alias: str, status_color: str) -> str:
    color = (status_color or "").strip()
    if not color:
        return ""
    if not _STATUS_COLOR.fullmatch(color):
        raise RegistryError(f"Priority {alias!r} has invalid status_color {status_color!r}; expected #RGB or #RRGGBB")
    return color


@dataclass
class Priority:
    """A Jira priority stint creates, adopts, or updates.

    ``stint check`` errors when the tenant catalog has no priority with
    this exact name. An empty ``description`` or ``status_color`` means
    do not manage that field, so adopting a seeded priority does not
    rewrite Jira's text or color. Create sends ``status_color`` or
    ``#808080`` because Cloud requires a color, and a system priority
    ``avatarId`` because Cloud requires an avatar. Dropping the
    declaration leaves the live priority in place.
    """

    name: str
    alias: str = ""
    description: str = ""
    status_color: str = ""
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.name = _require_name("Priority", self.name)
        self.alias = (self.alias or self.name).strip()
        if not self.alias:
            raise RegistryError("Priority declaration requires a non-empty alias")
        self.description = (self.description or "").strip()
        self.status_color = _normalize_status_color(self.alias, self.status_color)
        registry.register_priority(self)


@dataclass
class Resolution:
    """A Jira resolution stint creates, adopts, or updates.

    ``stint check`` errors when the tenant catalog has no resolution with
    this exact name. An empty ``description`` means do not manage the
    description. Dropping the declaration leaves the live resolution in
    place.
    """

    name: str
    alias: str = ""
    description: str = ""
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.name = _require_name("Resolution", self.name)
        self.alias = (self.alias or self.name).strip()
        if not self.alias:
            raise RegistryError("Resolution declaration requires a non-empty alias")
        self.description = (self.description or "").strip()
        registry.register_resolution(self)
