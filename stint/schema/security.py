"""Schema-plane declarations for issue security schemes.

``SecurityScheme``/``SecurityLevel``/``SecurityLevelMember`` are declaration
dataclasses registered with the ``Registry`` when they are constructed inside
user schema code. They are distinct from the reflection snapshots in
``stint.state.snapshot`` (same field shape, different lifecycle: declarations
register themselves; snapshots are built per reflect run and never touch the
registry — a dataclass ``__post_init__`` on the snapshot type would pollute
the registry from inside ``parse_issue_security_scheme``).

Fields mirror the reflected snapshots one-to-one so declarations read like
the reflection payload (see ``examples/company_managed/security_scheme.py``):
``SecurityLevel.id``/``name`` double as the member-facing designation used in
``SecurityScheme.default_level``, and ``SecurityLevelMember.name`` carries
the holder parameter (group name, user email/accountId, project role name,
application key). Parameterless holders (``reporter``, ``assignee``,
``projectLead``) leave ``name`` empty.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from stint.exceptions import RegistryError
from stint.registry import registry

# Canonical ``holder.type`` strings. Reads come back as PermissionHolder
# types (``projectRole``, not the security-member bean's ``projectrole``
# example). Writes send this same set so a reflected member matches the
# declaration without a case-churn add/remove.
_CANONICAL_MEMBER_TYPES: dict[str, str] = {
    "user": "user",
    "group": "group",
    "projectrole": "projectRole",
    "applicationrole": "applicationRole",
    "reporter": "reporter",
    "assignee": "assignee",
    "projectlead": "projectLead",
}

# Holders whose parameter may be empty. ``applicationRole`` with no name
# means any logged-in user, matching permission-scheme grants.
_OPTIONAL_PARAMETER_TYPES: frozenset[str] = frozenset({"applicationRole", "reporter", "assignee", "projectLead"})

MANAGED_SECURITY_MEMBER_TYPES: frozenset[str] = frozenset(_CANONICAL_MEMBER_TYPES.values())


def canonical_security_member_type(raw: str) -> str | None:
    """Map a declared or reflected holder type to the canonical form.

    Returns None for types the schema cannot round-trip (``groupCustomField``,
    ``userCustomField``, ``anyone``, and anything else). Those stay unmanaged:
    shrink never removes a holder the next revision could not put back.
    """
    return _CANONICAL_MEMBER_TYPES.get(raw.strip().lower())


def security_member_requires_value(member_type: str) -> bool:
    """Whether ``name`` must be non-empty for this canonical type."""
    canonical = canonical_security_member_type(member_type) or member_type
    return canonical not in _OPTIONAL_PARAMETER_TYPES


@dataclass
class SecurityLevelMember:
    """One holder of a security level.

    ``type`` is a Jira holder type the schema can round-trip:

    - ``user`` — email or raw accountId (emails resolve at apply time)
    - ``group`` — group name
    - ``projectRole`` — project role *name* (resolved to the role id at apply)
    - ``applicationRole`` — application key, or empty for any logged-in user
    - ``reporter`` / ``assignee`` / ``projectLead`` — no parameter

    ``name`` is the declared parameter. ``id`` is an optional designation
    only — Jira assigns member ids. Custom-field holders (``groupCustomField``,
    ``userCustomField``) are not declarable; live ones are reported and left
    in place.
    """

    id: str = ""
    type: str = "group"
    name: str = ""

    def __post_init__(self) -> None:
        # dataclasses-generated __init__ calls this; _declaring_module walks
        # past the dataclasses module frame and attributes the declaration to
        # the user module (M5 pattern). Levels only need the member values;
        # members do not register individually.
        self.name = self.name.strip()
        canonical = canonical_security_member_type(self.type)
        if canonical is None:
            raise RegistryError(
                f"SecurityLevelMember {self.name!r}: unknown type {self.type!r}; "
                f"expected one of {', '.join(sorted(MANAGED_SECURITY_MEMBER_TYPES))}. "
                f"Custom-field holders (groupCustomField, userCustomField) are not "
                f"declarable and are left in place on apply."
            )
        self.type = canonical
        if security_member_requires_value(canonical) and not self.name:
            raise RegistryError(
                f"SecurityLevelMember type {canonical!r} requires a name "
                f"(group name, user email/accountId, or project role name)"
            )


@dataclass
class SecurityLevel:
    """A security level inside a ``SecurityScheme``.

    ``id`` is the designation used by ``SecurityScheme.default_level`` and by
    ops; the Jira-assigned level id is recorded in the state file at apply
    time. ``name`` must be unique within the scheme (Jira enforces it).
    """

    id: str = ""  # designation; alias
    name: str = ""  # Jira level name
    description: str = ""
    is_default: bool = False
    members: list[SecurityLevelMember] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.name and not self.id:
            self.id = self.name  # undeclared designations default to the name


@dataclass
class SecurityScheme:
    """An issue security scheme plus its levels, bound to a ``Project``.

    Registering fields:

    - ``alias``: stable identifier across tenants (state-file key).
    - ``levels``: ordered ``SecurityLevel`` declarations; ``is_default=True``
      and ``default_level=`` are two spellings of the same choice — both work.
    - ``project``: optional project key hint. The *authoritative* linkage is
      ``Project.__security_scheme__``; a ``project`` value that no declared
      Project (by key) references emits a revision diff warning.

    Auto-generated write ops: create/delete scheme, update header, add/update
    level, add/remove member, associate to project. Level and member removals
    are destructive and emit only with ``--allow-delete``. A level that
    issues still use is not deleted unless ``level_replacements`` names the
    level those issues move to (Jira's ``replaceWith``).
    """

    alias: str
    name: str = ""
    description: str = ""
    levels: list[SecurityLevel] = field(default_factory=list)
    default_level: str | None = None  # a level's id or name
    project: str | None = None  # project key hint (non-authoritative)
    # Removed level (alias or name) -> remaining level (alias or name).
    # The value is stored as the remaining level's designation so apply can
    # resolve it through state after that level exists.
    level_replacements: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.alias:
            raise RegistryError("SecurityScheme declaration requires a non-empty alias")
        seen: set[str] = set()
        for level in self.levels:
            designation = level.id or level.name
            if not level.name:
                raise RegistryError(f"SecurityScheme {self.alias!r}: a SecurityLevel has no name")
            if designation in seen:
                raise RegistryError(
                    f"SecurityScheme {self.alias!r}: duplicate level designation {designation!r} "
                    f"(id and name must uniquely identify a level within the scheme)"
                )
            seen.add(designation)
            member_keys: set[tuple[str, str]] = set()
            for member in level.members:
                key = (member.type, member.name)
                if key in member_keys:
                    raise RegistryError(
                        f"SecurityScheme {self.alias!r}: level {level.name!r} declares "
                        f"{member.type} {member.name!r} twice"
                    )
                member_keys.add(key)
        replacements: dict[str, str] = {}
        for raw_key, raw_value in self.level_replacements.items():
            key = raw_key.strip()
            if not key:
                raise RegistryError(f"SecurityScheme {self.alias!r}: level_replacements has an empty key")
            if _resolve_level_designation(key, self.levels) is not None:
                raise RegistryError(
                    f"SecurityScheme {self.alias!r}: level_replacements key {key!r} names a "
                    f"level still in the scheme. Replacements are for levels being removed."
                )
            target = _resolve_level_designation(raw_value, self.levels)
            if target is None:
                raise RegistryError(
                    f"SecurityScheme {self.alias!r}: level_replacements[{key!r}] = {raw_value!r} "
                    f"matches no remaining SecurityLevel (looked for a level id or name among: "
                    f"{sorted((lv.id or lv.name) for lv in self.levels)})"
                )
            replacements[key] = target.id or target.name
        self.level_replacements = replacements
        if self.default_level is not None and not _resolve_level_designation(self.default_level, self.levels):
            raise RegistryError(
                f"SecurityScheme {self.alias!r}: default_level {self.default_level!r} matches no "
                f"SecurityLevel (looked for a level id or name among: "
                f"{sorted((lv.id or lv.name) for lv in self.levels)}; comparisons are case-insensitive)"
            )
        registry.register_security_scheme(self)

    @property
    def default_level_designation(self) -> str | None:
        """Canonical default-level designation (the level's ``id``), or inline
        ``is_default=True`` honored first."""
        for level in self.levels:
            if level.is_default:
                return level.id
        if self.default_level:
            resolved = _resolve_level_designation(self.default_level, self.levels)
            return resolved.id if resolved else None
        return None


def _resolve_level_designation(ref: str, levels: list[Any]) -> Any:
    """Find a declared level by id or name, exact first, case-insensitive fallback."""
    for level in levels:
        if level.id and level.id == ref:
            return level
        if level.name == ref:
            return level
    lowered = ref.lower()
    for level in levels:
        if (level.id.lower() if level.id else "") == lowered:
            return level
        if level.name.lower() == lowered:
            return level
    return None
