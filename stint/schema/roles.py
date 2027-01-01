"""Schema-plane declarations for project role actors (``Project.__roles__``).

``User`` and ``Group`` are lightweight value types a schema author writes in a
``Project.__roles__`` mapping:

```python
class Tracker(Project):
    __roles__ = {
        "admins":  [User("svc-automation@example.com")],
        "viewers": [Group("all-staff")],
    }
```

They double as permission-scheme grant holders (``stint.schema.permissions``):
a grant list may mix ``ProjectRole`` with ``User``/``Group``. Emails resolve
to accountIds at apply time via the same user-search API the project lead and
data-plane user fields use; group names pass through unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from stint.exceptions import RegistryError
from stint.registry import registry


@dataclass(frozen=True)
class User:
    """A user actor/holder: an email address or a raw Jira accountId.

    Emails resolve to accountIds at apply time (``resolve_user``); a value
    without ``@`` is assumed already-resolved and passes through unchanged,
    matching the lead/data-plane convention.
    """

    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.strip():
            raise ValueError("User requires a non-empty email or accountId")

    @property
    def is_email(self) -> bool:
        return "@" in self.value


@dataclass(frozen=True)
class Group:
    """A group actor/holder: a Jira group name."""

    name: str

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("Group requires a non-empty group name")


Actor = User | Group


@dataclass
class Role:
    """A tenant-global project role stint creates or adopts.

    This is not ``ProjectRole``. A grant, a security-level member, or a
    ``__roles__`` entry that names a role does not create it. A typo in a
    grant must not stand up a role every project on the site can use.
    Holders name a declared role by alias so a rename follows the tracked
    id. Name lookup stays for a role the schema does not declare.

    Declare the role explicitly. If a role with that name already exists
    (Jira seeds ``Administrators``), apply adopts it and records the id.
    Create adds no default actors. Membership stays on ``__roles__``, per
    project. Dropping the declaration deletes the role only with
    ``--allow-delete``. A role Jira still uses needs a ``RoleReplacement``
    naming the remaining role that inherits those references.

    An empty ``description`` means "do not manage the description", so
    adopting a seeded role does not clear the text Jira already has.
    """

    alias: str
    name: str = ""
    description: str = ""
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.alias or not self.alias.strip():
            raise RegistryError("Role declaration requires a non-empty alias")
        self.alias = self.alias.strip()
        self.name = (self.name or self.alias).strip()
        if not self.name:
            raise RegistryError(f"Role {self.alias!r} requires a non-empty name")
        self.description = self.description.strip()
        registry.register_role(self)


@dataclass
class RoleReplacement:
    """Migration target for a role the schema drops.

    ``dropped`` is the dropped role's alias or last declared name.
    ``migrate_to`` is a remaining role's alias or name. Autogenerate emits
    ``delete_project_role(..., migrate_to=...)`` so Jira's ``swap`` moves
    grants, security members, workflow restricts, and actors onto that
    role. Without a replacement, revision refuses to delete a role that
    Jira still uses.
    """

    dropped: str
    migrate_to: str
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        self.dropped = (self.dropped or "").strip()
        self.migrate_to = (self.migrate_to or "").strip()
        if not self.dropped:
            raise RegistryError("RoleReplacement requires a non-empty dropped role")
        if not self.migrate_to:
            raise RegistryError(f"RoleReplacement {self.dropped!r} requires a non-empty migrate_to")
        if self.dropped.casefold() == self.migrate_to.casefold():
            raise RegistryError(f"RoleReplacement {self.dropped!r} cannot migrate a role onto itself")
        registry.register_role_replacement(self)
