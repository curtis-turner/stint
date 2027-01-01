"""Migration ops for notification schemes and project bindings."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from stint.migrations.context import get_context
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tracked,
    _existing_id_or_none,
    _refuse_tmp,
    _require_alias,
    _require_existing,
    _resume_named,
)
from stint.migrations.op._tasks import _await_notification_task
from stint.schema.notifications import canonical_notification_type, notification_type_key
from stint.state.file import NotificationSchemeMapping
from stint.state.snapshot import NotificationSchemeSnapshot


def _notification_key(event_id: str, notification_type: str, parameter: str) -> str:
    """State key for one recipient: ``event|type|parameter``."""
    return f"{event_id}|{notification_type_key(notification_type)}|{parameter}"


def _live_notification_ids(scheme: NotificationSchemeSnapshot) -> dict[str, str]:
    """Live notification id keyed by event, type, and parameter."""
    return {
        _notification_key(item.event_id, item.notification_type, item.parameter): item.id
        for item in scheme.notifications
        if item.id
    }


def _notification_is_live(
    scheme: NotificationSchemeSnapshot, *, event_id: str, notification_type: str, parameter: str
) -> bool:
    wanted = _notification_key(event_id, notification_type, parameter)
    return any(
        _notification_key(item.event_id, item.notification_type, item.parameter) == wanted
        for item in scheme.notifications
    )


async def _resolve_notification_recipient(dialect: Any, notification_type: str, parameter: str) -> str:
    if notification_type_key(notification_type) == "projectrole" and parameter:
        from stint.migrations.op._helpers import resolve_apply_role_id

        return await resolve_apply_role_id(get_context(), parameter)
    return await dialect.resolve_notification_recipient(notification_type, parameter)


def _record_notification(
    mapping: NotificationSchemeMapping,
    *,
    event_id: str,
    notification_type: str,
    parameter: str,
    notification_id: str,
) -> None:
    entry = {"event": event_id, "type": notification_type, "parameter": parameter}
    key = _notification_key(event_id, notification_type, parameter)
    already = any(
        _notification_key(str(item.get("event", "")), str(item.get("type", "")), str(item.get("parameter", ""))) == key
        for item in mapping.notifications
    )
    if not already:
        mapping.notifications.append(entry)
    if notification_id:
        mapping.notification_ids[key] = notification_id


async def _capture_notification_ids(mapping: NotificationSchemeMapping) -> None:
    """Re-read the scheme and record every live recipient and its id."""
    ctx = get_context()
    scheme = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    for item in scheme.notifications:
        _record_notification(
            mapping,
            event_id=item.event_id,
            notification_type=item.notification_type,
            parameter=item.parameter,
            notification_id=item.id,
        )


async def _events_payload(declared: list[dict[str, str]]) -> list[dict[str, Any]]:
    ctx = get_context()
    grouped: dict[str, list[dict[str, str]]] = {}
    for item in declared:
        notification_type = canonical_notification_type(item["type"])
        parameter = await _resolve_notification_recipient(
            ctx.engine.dialect, notification_type, item.get("parameter", "")
        )
        notification: dict[str, str] = {"notificationType": notification_type}
        if parameter:
            notification["parameter"] = parameter
        grouped.setdefault(item["event"], []).append(notification)
    return [{"event": {"id": event_id}, "notifications": recipients} for event_id, recipients in grouped.items()]


async def _record_declared(mapping: NotificationSchemeMapping, declared: list[dict[str, str]]) -> None:
    """Resolve declared recipients and record the live ids Jira assigned."""
    ctx = get_context()
    scheme = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    live = _live_notification_ids(scheme)
    for item in declared:
        notification_type = canonical_notification_type(item["type"])
        parameter = await _resolve_notification_recipient(
            ctx.engine.dialect, notification_type, item.get("parameter", "")
        )
        _record_notification(
            mapping,
            event_id=item["event"],
            notification_type=notification_type,
            parameter=parameter,
            notification_id=live.get(_notification_key(item["event"], notification_type, parameter), ""),
        )


async def _fill_missing_notifications(
    alias: str,
    mapping: NotificationSchemeMapping,
    notifications: list[dict[str, str]],
) -> None:
    """Add declared notifications the live scheme does not already have."""
    ctx = get_context()
    scheme = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    for item in notifications:
        notification_type = canonical_notification_type(item["type"])
        parameter = await _resolve_notification_recipient(
            ctx.engine.dialect, notification_type, item.get("parameter", "")
        )
        if _notification_is_live(
            scheme, event_id=item["event"], notification_type=notification_type, parameter=parameter
        ):
            continue
        await add_notification(
            scheme=alias,
            event=item["event"],
            notification_type=notification_type,
            parameter=item.get("parameter", ""),
        )
        scheme = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    await _record_declared(mapping, notifications)


async def create_notification_scheme(
    *,
    alias: str,
    name: str,
    description: str = "",
    notifications: Iterable[Mapping[str, str]] | None = None,
) -> str:
    """Create a notification scheme, or adopt one a previous attempt already made.

    ``notifications`` is a list of ``{"event", "type", "parameter"}`` with
    declared parameters. Apply resolves users and project roles.
    """
    ctx = get_context()
    _require_alias(alias, "create_notification_scheme")
    declared = [dict(item) for item in (notifications or [])]
    existing = _existing_id_or_none(ctx.state.notification_schemes, alias)
    if existing is not None:
        mapping = ctx.state.notification_schemes[alias]
        await _fill_missing_notifications(alias, mapping, declared)
        ctx.persist()
        return existing

    resumed = await _resume_named(ctx, "notification_scheme", alias, name)
    if resumed is not None:
        mapping = NotificationSchemeMapping(id=resumed)
        ctx.state.notification_schemes[alias] = mapping
        _clear_pending(ctx.state, "notification_scheme", alias)
        ctx.persist()
        await _capture_notification_ids(mapping)
        await _fill_missing_notifications(alias, mapping, declared)
        ctx.persist()
        return resumed

    resolved_events = await _events_payload(declared)
    scheme_id = await ctx.engine.dialect.create_notification_scheme(
        name=name,
        description=description,
        notification_scheme_events=resolved_events or None,
    )
    mapping = NotificationSchemeMapping(id=scheme_id)
    ctx.state.notification_schemes[alias] = mapping
    _clear_pending(ctx.state, "notification_scheme", alias)
    ctx.persist()
    await _record_declared(mapping, declared)
    ctx.persist()
    return scheme_id


async def update_notification_scheme(*, alias: str, name: str | None = None, description: str | None = None) -> None:
    """Update a notification scheme's name and/or description."""
    ctx = get_context()
    mapping = _require_existing("update_notification_scheme", alias, ctx.state.notification_schemes)
    await ctx.engine.dialect.update_notification_scheme(mapping.id, name=name, description=description)


async def add_notification(
    *,
    scheme: str,
    event: str,
    notification_type: str,
    parameter: str = "",
) -> None:
    """Add one recipient to a scheme event. Re-adding a live recipient is a no-op."""
    ctx = get_context()
    mapping = _require_existing("add_notification", scheme, ctx.state.notification_schemes)
    notification_type = canonical_notification_type(notification_type)
    resolved = await _resolve_notification_recipient(ctx.engine.dialect, notification_type, parameter)
    key = _notification_key(event, notification_type, resolved)
    live = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    if _notification_is_live(live, event_id=event, notification_type=notification_type, parameter=resolved):
        _record_notification(
            mapping,
            event_id=event,
            notification_type=notification_type,
            parameter=resolved,
            notification_id=_live_notification_ids(live).get(key, ""),
        )
        ctx.persist()
        return
    await ctx.engine.dialect.add_notification(
        mapping.id, event_id=event, notification_type=notification_type, parameter=resolved
    )
    live = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    _record_notification(
        mapping,
        event_id=event,
        notification_type=notification_type,
        parameter=resolved,
        notification_id=_live_notification_ids(live).get(key, ""),
    )
    ctx.persist()


async def remove_notification(
    *,
    scheme: str,
    event: str,
    notification_type: str,
    parameter: str = "",
) -> None:
    """Remove one recipient. Missing live and missing state are both done.

    ``parameter`` is the resolved value from reflection.
    """
    ctx = get_context()
    mapping = _require_existing("remove_notification", scheme, ctx.state.notification_schemes)
    key = _notification_key(event, notification_type, parameter)
    live = await ctx.engine.dialect.get_notification_scheme(mapping.id)
    notification_id = _live_notification_ids(live).get(key) or mapping.notification_ids.get(key, "")
    if notification_id:
        await ctx.engine.dialect.remove_notification(mapping.id, notification_id)
    mapping.notifications = [
        item
        for item in mapping.notifications
        if _notification_key(str(item.get("event", "")), str(item.get("type", "")), str(item.get("parameter", "")))
        != key
    ]
    mapping.notification_ids.pop(key, None)
    ctx.persist()


async def delete_notification_scheme(*, alias: str) -> None:
    """Delete a notification scheme. A missing scheme is already done."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.notification_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_notification_scheme(mapping.id),
    )


async def set_project_notification_scheme(*, project_alias: str, scheme_alias: str) -> None:
    """Bind a notification scheme to a company-managed project.

    Team-managed projects have no classic notification scheme. The project
    PUT may return the project or a task; only a task is polled.
    """
    ctx = get_context()
    project = _require_existing("set_project_notification_scheme", project_alias, ctx.state.projects)
    _refuse_tmp(project, project_alias, "set_project_notification_scheme", ctx.state.jira_url)
    scheme = _require_existing("set_project_notification_scheme", scheme_alias, ctx.state.notification_schemes)
    result = await ctx.engine.dialect.assign_project_notification_scheme(project_id=project.id, scheme_id=scheme.id)
    await _await_notification_task(ctx.engine.dialect, result)
    ctx.persist()


__all__ = [
    "add_notification",
    "create_notification_scheme",
    "delete_notification_scheme",
    "remove_notification",
    "set_project_notification_scheme",
    "update_notification_scheme",
]
