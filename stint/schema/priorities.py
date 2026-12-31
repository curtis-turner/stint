"""Tenant-global priority and resolution catalog declarations.

These names are read-only in this slice: ``stint check`` verifies each
declared name exists on the tenant. Create and update ops are not
included. Priority schemes (Jira Premium) are a separate surface and
are not managed here; check uses the global ``GET /priority`` catalog.

```python
from stint import Priority, Resolution

Priority(name="High")
Resolution(name="Fixed")
```
"""

from __future__ import annotations

from dataclasses import dataclass, field

from stint.exceptions import RegistryError
from stint.registry import registry


def _require_name(kind: str, name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise RegistryError(f"{kind} declaration requires a non-empty name")
    return name


@dataclass
class Priority:
    """A Jira priority name the schema depends on.

    ``stint check`` errors when the tenant catalog has no priority with
    this exact name. stint does not create, update, or delete priorities.
    """

    name: str
    alias: str = ""
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.name = _require_name("Priority", self.name)
        self.alias = (self.alias or self.name).strip()
        if not self.alias:
            raise RegistryError("Priority declaration requires a non-empty alias")
        registry.register_priority(self)


@dataclass
class Resolution:
    """A Jira resolution name the schema depends on.

    ``stint check`` errors when the tenant catalog has no resolution with
    this exact name. stint does not create, update, or delete resolutions.
    """

    name: str
    alias: str = ""
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.name = _require_name("Resolution", self.name)
        self.alias = (self.alias or self.name).strip()
        if not self.alias:
            raise RegistryError("Resolution declaration requires a non-empty alias")
        registry.register_resolution(self)
