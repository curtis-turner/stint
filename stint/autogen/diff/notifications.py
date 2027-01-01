"""Diff declared notification schemes against state and the live snapshot."""

from __future__ import annotations

from stint.autogen.desired import DesiredSnapshot
from stint.autogen.diff._helpers import _warn_orphans
from stint.autogen.diff.changes import (
    AddNotification,
    CreateNotificationScheme,
    DeleteNotificationScheme,
    DiffResult,
    RemoveNotification,
    UpdateNotificationScheme,
)
from stint.schema.notifications import (
    is_managed_notification,
    notification_type_key,
)
from stint.state.file import StateFile
from stint.state.snapshot import NotificationSchemeSnapshot, Snapshot


def _resolved_parameter(
    notification_type: str,
    parameter: str,
    snapshot: Snapshot,
    member_params: dict[str, str] | None,
    desired: DesiredSnapshot | None = None,
    state: StateFile | None = None,
) -> str | None:
    """Live parameter for a declared recipient, or None when it cannot be resolved.

    Users resolve through ``member_params`` (email -> accountId) and fall
    back to the declared value. Project roles resolve by alias through the
    tracked id, then by Jira name. Groups and parameterless types pass
    through.
    """
    from stint.roles import resolve_declared_role_id

    key = notification_type_key(notification_type)
    if key == "user":
        if member_params and parameter in member_params:
            return member_params[parameter]
        return parameter
    if key == "projectrole":
        return resolve_declared_role_id(
            parameter,
            live_roles=snapshot.project_roles or {},
            state_roles=getattr(state, "project_roles", None) if state is not None else None,
            declared_roles=desired.project_roles if desired is not None else None,
        )
    return parameter


def _live_keys(scheme: NotificationSchemeSnapshot) -> set[tuple[str, str, str]]:
    return {
        (item.event_id, notification_type_key(item.notification_type), item.parameter) for item in scheme.notifications
    }


def _diff_notification_schemes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    member_params: dict[str, str] | None = None,
) -> None:
    """Create, update, add, remove, and delete notification schemes."""
    for alias, scheme in desired.notification_schemes.items():
        mapping = state.notification_schemes.get(alias)
        if mapping is None or not mapping.id:
            r.changes.append(
                CreateNotificationScheme(
                    alias=alias,
                    name=scheme.name,
                    description=scheme.description,
                    notifications=tuple(scheme.notifications),
                )
            )
            continue
        live = snapshot.notification_schemes.get(mapping.id)
        if live is None:
            r.warnings.append(f"notification scheme {alias!r} (id {mapping.id}) is in state but was not reflected")
            continue
        if live.name != scheme.name or live.description != scheme.description:
            r.changes.append(
                UpdateNotificationScheme(
                    alias=alias,
                    name=scheme.name if live.name != scheme.name else None,
                    description=scheme.description if live.description != scheme.description else None,
                )
            )
        live_keys = _live_keys(live)
        desired_keys: set[tuple[str, str, str]] = set()
        unresolved_events: set[str] = set()
        for event_id, notification_type, parameter in scheme.notifications:
            resolved = _resolved_parameter(notification_type, parameter, snapshot, member_params, desired, state)
            if resolved is None:
                r.warnings.append(
                    f"notification scheme {alias!r} project role {parameter!r} is not on the tenant; "
                    f"event {event_id} role recipients are left unchanged"
                )
                unresolved_events.add(event_id)
                continue
            key = (event_id, notification_type_key(notification_type), resolved)
            desired_keys.add(key)
            if key not in live_keys:
                r.changes.append(
                    AddNotification(
                        scheme=alias,
                        event=event_id,
                        notification_type=notification_type,
                        parameter=parameter,
                    )
                )
        for item in live.notifications:
            if not is_managed_notification(event_id=item.event_id, notification_type=item.notification_type):
                r.warnings.append(
                    f"notification scheme {alias!r} keeps unmanaged notification "
                    f"{item.notification_type} on event {item.event_id}"
                )
                continue
            if notification_type_key(item.notification_type) == "projectrole" and item.event_id in unresolved_events:
                continue
            key = (item.event_id, notification_type_key(item.notification_type), item.parameter)
            if key in desired_keys:
                continue
            if allow_delete:
                r.changes.append(
                    RemoveNotification(
                        scheme=alias,
                        event=item.event_id,
                        notification_type=item.notification_type,
                        parameter=item.parameter,
                    )
                )
            else:
                r.warnings.append(
                    f"notification scheme {alias!r} has undeclared notification "
                    f"{item.notification_type} on event {item.event_id}; pass --allow-delete to remove it"
                )

    if allow_delete:
        for alias in sorted(state.notification_schemes):
            if alias not in desired.notification_schemes:
                r.changes.append(DeleteNotificationScheme(alias=alias))
    else:
        _warn_orphans(r, "notification_scheme", state.notification_schemes, desired.notification_schemes)


def live_notification_uses_role(snapshot: Snapshot, role_id: str) -> bool:
    """True when a reflected notification scheme still names this role id."""
    for scheme in (snapshot.notification_schemes or {}).values():
        for item in scheme.notifications:
            if notification_type_key(item.notification_type) == "projectrole" and item.parameter == role_id:
                return True
    return False
