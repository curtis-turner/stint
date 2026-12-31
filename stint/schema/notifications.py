"""Schema-plane declarations for notification schemes (``NotificationScheme``).

``NotificationScheme`` is a declaration dataclass registered with the
``Registry`` when constructed inside user schema code (same lifecycle as
``PermissionScheme``). A project binds it with ``Project.__notification_scheme__``.

Each standard Jira event maps to a list of recipients:

- ``User("email-or-accountId")`` / ``Group("name")`` / ``ProjectRole("Name")``
- ``Reporter()`` / ``ProjectLead()`` — shared with permission schemes
- ``CurrentAssignee()``, ``CurrentUser()``, ``ComponentLead()``, ``AllWatchers()``

Notification changes do not lock the write path, so there is no lockout
guard. Declared notifications are added when missing. Live notifications
whose type stint manages are removed only with ``--allow-delete``. Custom
events and recipient types stint does not declare (email addresses, custom
fields) are reflected and left in place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from stint.exceptions import RegistryError
from stint.registry import registry
from stint.schema.permissions import ProjectLead, ProjectRole, Reporter
from stint.schema.roles import Group, User

# System event name -> Jira event id. Custom events start at id 18 and are
# not declarable; reflect keeps them and the diff leaves them alone.
STANDARD_NOTIFICATION_EVENTS: dict[str, str] = {
    "IssueCreated": "1",
    "IssueUpdated": "2",
    "IssueAssigned": "3",
    "IssueResolved": "4",
    "IssueClosed": "5",
    "IssueCommented": "6",
    "IssueCommentEdited": "7",
    "IssueReopened": "8",
    "IssueDeleted": "9",
    "IssueMoved": "10",
    "WorkLogged": "11",
    "WorkStarted": "12",
    "WorkStopped": "13",
    "WorklogUpdated": "14",
    "WorklogDeleted": "15",
    "GenericEvent": "16",
    "CommentDeleted": "17",
}

STANDARD_EVENT_IDS: frozenset[str] = frozenset(STANDARD_NOTIFICATION_EVENTS.values())

# Wire types stint will add and, with --allow-delete, remove. EmailAddress is
# deprecated on Cloud and is not declarable. Custom-field recipients stay
# unmanaged for the same reason.
_CANONICAL_TYPES: dict[str, str] = {
    "currentassignee": "CurrentAssignee",
    "reporter": "Reporter",
    "currentuser": "CurrentUser",
    "projectlead": "ProjectLead",
    "componentlead": "ComponentLead",
    "user": "User",
    "group": "Group",
    "projectrole": "ProjectRole",
    "allwatchers": "AllWatchers",
}

MANAGED_NOTIFICATION_TYPES: frozenset[str] = frozenset(_CANONICAL_TYPES)

_PARAMETER_TYPES: frozenset[str] = frozenset({"user", "group", "projectrole"})


def canonical_notification_type(value: str) -> str:
    """Jira's PascalCase notification type, or the original string if unknown."""
    return _CANONICAL_TYPES.get(value.casefold(), value)


def notification_type_key(value: str) -> str:
    """Case-insensitive comparison key for a notification type."""
    return canonical_notification_type(value).casefold()


def is_managed_notification(*, event_id: str, notification_type: str) -> bool:
    """True when stint owns this event and recipient type."""
    return event_id in STANDARD_EVENT_IDS and notification_type_key(notification_type) in MANAGED_NOTIFICATION_TYPES


@dataclass(frozen=True)
class CurrentAssignee:
    """The issue's current assignee. Jira's wire type is ``CurrentAssignee``."""


@dataclass(frozen=True)
class CurrentUser:
    """The user who triggered the event."""


@dataclass(frozen=True)
class ComponentLead:
    """The lead of the issue's component."""


@dataclass(frozen=True)
class AllWatchers:
    """Everyone watching the issue."""


NotificationRecipient = (
    User | Group | ProjectRole | Reporter | ProjectLead | CurrentAssignee | CurrentUser | ComponentLead | AllWatchers
)


def recipient_type_and_parameter(holder: Any) -> tuple[str, str]:
    """Map a declared recipient to ``(notificationType, parameter)``.

    Parameter is the declared value (email, group name, or role name).
    Parameterless recipients use an empty parameter.
    """
    if isinstance(holder, CurrentAssignee):
        return "CurrentAssignee", ""
    if isinstance(holder, Reporter):
        return "Reporter", ""
    if isinstance(holder, CurrentUser):
        return "CurrentUser", ""
    if isinstance(holder, ProjectLead):
        return "ProjectLead", ""
    if isinstance(holder, ComponentLead):
        return "ComponentLead", ""
    if isinstance(holder, AllWatchers):
        return "AllWatchers", ""
    if isinstance(holder, User):
        return "User", holder.value
    if isinstance(holder, Group):
        return "Group", holder.name
    if isinstance(holder, ProjectRole):
        return "ProjectRole", holder.name
    raise RegistryError(
        f"notification recipient {holder!r} is not a User, Group, ProjectRole, "
        "Reporter, ProjectLead, CurrentAssignee, CurrentUser, ComponentLead, or AllWatchers"
    )


@dataclass
class NotificationScheme:
    """A notification scheme: standard events and the recipients of each.

    ``alias`` is the state-file key. ``name`` defaults to the alias.
    ``events`` maps a standard event name (``IssueCreated``, ``IssueUpdated``,
    ...) to the recipients notified for that event.
    """

    alias: str
    name: str = ""
    description: str = ""
    events: dict[str, list[Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.alias:
            raise RegistryError("NotificationScheme requires a non-empty alias")
        if not self.name:
            self.name = self.alias
        for event_name, recipients in self.events.items():
            if event_name not in STANDARD_NOTIFICATION_EVENTS:
                known = ", ".join(STANDARD_NOTIFICATION_EVENTS)
                raise RegistryError(
                    f"NotificationScheme {self.alias!r} event {event_name!r} is not a standard Jira event ({known})"
                )
            if not isinstance(recipients, list) or not recipients:
                raise RegistryError(
                    f"NotificationScheme {self.alias!r} event {event_name!r} needs a non-empty list of recipients"
                )
            for holder in recipients:
                notification_type, parameter = recipient_type_and_parameter(holder)
                if notification_type_key(notification_type) in _PARAMETER_TYPES and not parameter.strip():
                    raise RegistryError(
                        f"NotificationScheme {self.alias!r} event {event_name!r} "
                        f"{notification_type} recipient needs a parameter"
                    )
        registry.register_notification_scheme(self)

    def declared_notifications(self) -> list[tuple[str, str, str]]:
        """``(event_id, notification_type, declared_parameter)`` for each recipient.

        Duplicate recipients on the same event are kept once, in declaration
        order. Parameters are still the declared values; apply resolves them.
        """
        seen: set[tuple[str, str, str]] = set()
        declared: list[tuple[str, str, str]] = []
        for event_name, recipients in self.events.items():
            event_id = STANDARD_NOTIFICATION_EVENTS[event_name]
            for holder in recipients:
                notification_type, parameter = recipient_type_and_parameter(holder)
                key = (event_id, notification_type_key(notification_type), parameter)
                if key in seen:
                    continue
                seen.add(key)
                declared.append((event_id, notification_type, parameter))
        return declared
