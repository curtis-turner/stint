"""Schema-plane declarations for permission schemes (``PermissionScheme``).

``PermissionScheme`` is a declaration dataclass registered with the
``Registry`` when constructed inside user schema code (same lifecycle as
``SecurityScheme``). A project binds it with ``Project.__permission_scheme__``.

Holder types a grant list accepts:

- ``ProjectRole("alias")`` — members of a declared project role, keyed by
  the ``Role`` alias. A role the schema does not declare uses its Jira
  name. Membership is managed with ``Project.__roles__``.
- ``Group("name")`` / ``User("email-or-accountId")`` — shared value types
  from ``stint.schema.roles``.
- ``ApplicationRole("jira-software")`` — users with access to an
  application; ``ApplicationRole()`` with no name means any logged-in user.
- ``Reporter()``, ``Assignee()``, ``ProjectLead()`` — dynamic per-issue
  holders with no parameter.

Grant policy: declared grants are always managed (added when missing).
Live grants that are *not* declared are removed only when the scheme has no
``copy_from`` (strict/exact policy, gated behind ``--allow-delete``); with
``copy_from`` they are left as-is and reported by ``engine.check``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from stint.exceptions import RegistryError
from stint.holders import HolderKind
from stint.registry import registry
from stint.schema.roles import Group, User

__all__ = [
    "KNOWN_PERMISSION_KEYS",
    "ApplicationRole",
    "Assignee",
    "PermissionScheme",
    "ProjectLead",
    "ProjectRole",
    "Reporter",
    "is_permission_key",
]


# The built-in Jira permission keys a permission scheme can grant
# (https://developer.atlassian.com/cloud/jira/platform/rest/v3/ —
# "Get all permissions"). Global keys such as ADMINISTER stay out: a
# project permission scheme cannot grant them. App-defined keys use
# Atlassian's ``appKey__permission`` form (live catalog example:
# ``com.atlassian.atlas.jira__jira-townsquare-link-unconnected-issue-glance-view-permission``).
KNOWN_PERMISSION_KEYS: frozenset[str] = frozenset(
    {
        # Administration
        "ADMINISTER_PROJECTS",
        "EDIT_WORKFLOW",
        "EDIT_ISSUE_LAYOUT",
        # Project
        "ARCHIVE_ISSUES",
        "BROWSE_PROJECTS",
        "MANAGE_SPRINTS_PERMISSION",
        "MANAGE_VERSIONS",
        "SERVICEDESK_AGENT",
        "UNARCHIVE_ISSUES",
        "VIEW_AGGREGATED_DATA",
        "VIEW_DEV_TOOLS",
        "VIEW_READONLY_WORKFLOW",
        # Issue
        "ASSIGNABLE_USER",
        "ASSIGN_ISSUES",
        "CLOSE_ISSUES",
        "CREATE_ISSUES",
        "DELETE_ISSUES",
        "EDIT_ISSUES",
        "LINK_ISSUES",
        "MODIFY_REPORTER",
        "MOVE_ISSUES",
        "RESOLVE_ISSUES",
        "SCHEDULE_ISSUES",
        "SET_ISSUE_SECURITY",
        "TRANSITION_ISSUES",
        # Voters and watchers
        "MANAGE_WATCHERS",
        "VIEW_VOTERS_AND_WATCHERS",
        # Comments
        "ADD_COMMENTS",
        "DELETE_ALL_COMMENTS",
        "DELETE_OWN_COMMENTS",
        "EDIT_ALL_COMMENTS",
        "EDIT_OWN_COMMENTS",
        # Attachments
        "CREATE_ATTACHMENTS",
        "DELETE_ALL_ATTACHMENTS",
        "DELETE_OWN_ATTACHMENTS",
        # Time tracking
        "DELETE_ALL_WORKLOGS",
        "DELETE_OWN_WORKLOGS",
        "EDIT_ALL_WORKLOGS",
        "EDIT_OWN_WORKLOGS",
        "WORK_ON_ISSUES",
    }
)

# App-defined project permissions: ``<appKey>__<permission>``.
_APP_PERMISSION_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*__[A-Za-z0-9][A-Za-z0-9._-]*$")


def is_permission_key(key: str) -> bool:
    """True when ``key`` is a built-in project permission or an app-defined key."""
    return key in KNOWN_PERMISSION_KEYS or bool(_APP_PERMISSION_KEY.fullmatch(key))


# Holder types with no ``parameter`` (dynamic, per-issue or all-user grants).
_PARAMETERLESS_HOLDER_TYPES: frozenset[str] = frozenset(
    {HolderKind.REPORTER.value, HolderKind.ASSIGNEE.value, HolderKind.PROJECT_LEAD.value}
)


@dataclass(frozen=True)
class ProjectRole:
    """Grant holder: members of a project role.

    When the schema declares a ``Role``, pass that role's alias so a later
    rename follows the tracked id. A role the schema does not declare is
    named by its Jira name. Apply resolves either form to the role id the
    permission-scheme API uses.
    """

    name: str

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ProjectRole requires a non-empty role name")


@dataclass(frozen=True)
class ApplicationRole:
    """Grant holder: users with access to an application (any logged-in
    user when no application name is given)."""

    name: str = ""

    def __post_init__(self) -> None:
        pass  # parameterless form is valid


@dataclass(frozen=True)
class Reporter:
    """Grant holder: the user who reported the issue."""

    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class Assignee:
    """Grant holder: the user currently assigned to the issue."""

    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class ProjectLead:
    """Grant holder: the project lead."""

    def __post_init__(self) -> None:
        pass


PermissionGrantHolder = ProjectRole | Group | User | ApplicationRole | Reporter | Assignee | ProjectLead


def holder_jira_type(holder: PermissionGrantHolder) -> str:
    """Map a declared holder to Jira's canonical ``holder.type`` string."""
    if isinstance(holder, ProjectRole):
        return HolderKind.PROJECT_ROLE.value
    if isinstance(holder, Group):
        return HolderKind.GROUP.value
    if isinstance(holder, User):
        return HolderKind.USER.value
    if isinstance(holder, ApplicationRole):
        return HolderKind.APPLICATION_ROLE.value
    if isinstance(holder, Reporter):
        return HolderKind.REPORTER.value
    if isinstance(holder, Assignee):
        return HolderKind.ASSIGNEE.value
    if isinstance(holder, ProjectLead):
        return HolderKind.PROJECT_LEAD.value
    raise RegistryError(f"Unsupported permission grant holder {holder!r}")


def holder_parameter(holder: PermissionGrantHolder) -> str:
    """The declared ``holder.parameter`` value ("" for parameterless types).

    ProjectRole holders carry the role *name* here; ops resolve it to Jira's
    role id at apply time. User holders carry an email or raw accountId.
    """
    if isinstance(holder, ProjectRole):
        return holder.name
    if isinstance(holder, Group):
        return holder.name
    if isinstance(holder, User):
        return holder.value
    if isinstance(holder, ApplicationRole):
        return holder.name
    if isinstance(holder, (Reporter, Assignee, ProjectLead)):
        return ""
    raise RegistryError(f"Unsupported permission grant holder {holder!r}")


def _holder_type_name(holder: object) -> str:
    return type(holder).__name__


@dataclass
class PermissionScheme:
    """A Jira permission scheme plus its grants, bound to a ``Project``.

    Registering fields:

    - ``alias``: stable identifier across tenants (state-file key).
    - ``name``: Jira display name; defaults to the alias.
    - ``grants``: permission key → list of holders. Keys must be built-in
      Jira project permission keys (see ``KNOWN_PERMISSION_KEYS``) or
      app-defined ``appKey__permission`` keys; unknown keys raise at
      declaration time. ``stint check`` also rejects a declared key the
      live ``GET /permissions`` catalog does not list.
    - ``copy_from``: optional *name* of an existing Jira permission scheme
      whose grants seed a newly created scheme. Declared grants are then
      added on top; grants inherited from the source scheme are NOT managed
      (they stay even when undeclared, and ``engine.check`` reports them as
      unmanaged). Without ``copy_from`` the scheme is exactly what is
      declared: undeclared live grants are drift and get removed with
      ``--allow-delete``.

    The binding is ``Project.__permission_scheme__`` (authoritative);
    ``project`` is an optional project key hint like ``SecurityScheme``'s.
    """

    alias: str
    name: str = ""
    description: str = ""
    copy_from: str | None = None
    grants: dict[str, list[PermissionGrantHolder]] = field(default_factory=dict)
    project: str | None = None  # project key hint (non-authoritative)

    def __post_init__(self) -> None:
        if not self.alias:
            raise RegistryError("PermissionScheme declaration requires a non-empty alias")
        if not self.name:
            self.name = self.alias
        if self.copy_from is not None and not self.copy_from.strip():
            raise RegistryError(f"PermissionScheme {self.alias!r}: copy_from must name an existing scheme")
        for permission, holders in self.grants.items():
            if not is_permission_key(permission):
                raise RegistryError(
                    f"PermissionScheme {self.alias!r}: unknown permission key {permission!r}. "
                    f"Use a built-in Jira permission key or an app-defined "
                    f"'appKey__permission' key, e.g. one of: "
                    f"{', '.join(sorted(KNOWN_PERMISSION_KEYS))}."
                )
            if not holders:
                raise RegistryError(
                    f"PermissionScheme {self.alias!r}: permission {permission!r} has an empty holder list"
                )
            for holder in holders:
                jira_type = holder_jira_type(holder)
                parameter = holder_parameter(holder)
                if jira_type not in _PARAMETERLESS_HOLDER_TYPES and not parameter:
                    raise RegistryError(
                        f"PermissionScheme {self.alias!r}: permission {permission!r} has a "
                        f"{_holder_type_name(holder)} holder with no value"
                    )
        registry.register_permission_scheme(self)

    def declared_grants(self) -> list[tuple[str, str, str]]:
        """(permission, jira holder type, declared parameter) triples in
        declaration order. The declared parameter is the *schema-plane*
        value: role name for projectRole holders, email for user holders —
        ops resolve both at apply time."""
        out: list[tuple[str, str, str]] = []
        for permission, holders in self.grants.items():
            for holder in holders:
                out.append((permission, holder_jira_type(holder), holder_parameter(holder)))
        return out
