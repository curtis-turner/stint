"""Shared helpers for migration operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from typing import Any

from stint.dialects.base import CmpDialect
from stint.exceptions import ConfigurationError, NotFoundError
from stint.migrations.context import MigrationContext
from stint.migrations.exceptions import UnsupportedDowngradeError
from stint.state.file import (
    PendingCreate,
)


# ── Escape hatch ─────────────────────────────────────────────────────
def unsupported(reason: str) -> None:
    """Signal that the surrounding migration cannot run safely.

    Use in downgrade() bodies for ops that would destroy data. Raises
    UnsupportedDowngradeError so the runner aborts cleanly.
    """
    raise UnsupportedDowngradeError(reason)


# ── Internal helpers ─────────────────────────────────────────────────
def _require_alias(alias: str, op_name: str) -> None:
    if not alias:
        raise ConfigurationError(f"{op_name} requires a non-empty alias")


def _existing_id_or_none(table: Mapping[str, Any], alias: str) -> str | None:
    """Return the existing id if alias is in state, else None. Used by
    create ops for idempotent re-run support."""
    mapping = table.get(alias)
    return mapping.id if mapping is not None else None


def _pending_key(kind: str, alias: str) -> str:
    return f"{kind}:{alias}"


def _pending_marker(state: Any, kind: str, alias: str) -> PendingCreate | None:
    """Marker already in state at the start of this create, else None."""
    return state.pending_creates.get(_pending_key(kind, alias))


def _write_pending(state: Any, persist: Any, kind: str, alias: str, name: str, token: str = "") -> PendingCreate:
    """Record the create attempt before the Jira POST."""
    key = _pending_key(kind, alias)
    marker = state.pending_creates.get(key)
    if marker is None:
        marker = PendingCreate(kind=kind, alias=alias, name=name, token=token)
        state.pending_creates[key] = marker
        persist()
        return marker
    if token and marker.token != token:
        marker.token = token
        persist()
    return marker


def _clear_pending(state: Any, kind: str, alias: str) -> None:
    state.pending_creates.pop(_pending_key(kind, alias), None)


async def _delete_tolerate_404(delete_call: Any) -> None:
    """Run a dialect delete. A 404 means the object is already gone."""
    try:
        await delete_call
    except NotFoundError:
        return


async def _delete_tracked(
    table: MutableMapping[str, Any],
    alias: str,
    persist: Callable[[], None],
    delete_for: Callable[[Any], Awaitable[None]],
    *,
    tolerate_404: bool = True,
) -> None:
    """Delete a tracked object and drop its state mapping.

    An alias already absent from ``table`` is a no-op. When
    ``tolerate_404`` is true, a Jira 404 counts as already done and the
    mapping is still dropped.
    """
    mapping = table.get(alias)
    if mapping is None:
        return
    call = delete_for(mapping)
    if tolerate_404:
        await _delete_tolerate_404(call)
    else:
        await call
    del table[alias]
    persist()


async def _resume_automation_uuid(dialect: CmpDialect, marker: PendingCreate, name: str) -> str | None:
    """Live rule uuid for a pending create, preferring the minted token."""
    if marker.token:
        getter = getattr(dialect, "get_rule", None)
        if getter is not None:
            try:
                await getter(marker.token)
            except NotFoundError:
                pass
            else:
                return marker.token
    finder = getattr(dialect, "find_rule_uuid_by_name", None)
    if finder is None:
        return None
    found = await finder(name)
    return str(found) if found else None


async def _adopt_named(ctx: MigrationContext, kind: str, name: str) -> str | None:
    """Live id for ``name`` when the dialect can look it up, else None.

    Callers adopt only when a pending marker for this create was already
    in state. A first attempt must not bind a pre-existing same-named object.
    """
    finder = getattr(ctx.engine.dialect, "find_named_id", None)
    if finder is None:
        return None
    found = await finder(kind, name)
    return str(found) if found else None


async def _resume_named(ctx: MigrationContext, kind: str, alias: str, name: str) -> str | None:
    """Adopt by name only when a pending marker was already present.

    A first attempt writes the marker and returns None so the caller POSTs.
    A resume looks up the live name and returns that id when Jira has it.
    """
    if _pending_marker(ctx.state, kind, alias) is not None:
        return await _adopt_named(ctx, kind, name)
    _write_pending(ctx.state, ctx.persist, kind, alias, name)
    return None


async def _live_role_id(ctx: MigrationContext, name: str) -> str | None:
    getter = getattr(ctx.engine.dialect, "get_global_role_id", None)
    if getter is None:
        return None
    try:
        found = await getter(name)
    except ConfigurationError:
        return None
    return str(found) if found else None


async def resolve_apply_role_id(
    ctx: MigrationContext,
    declared: str,
    *,
    project_id: str | None = None,
) -> str:
    """Role id for a declared alias or brownfield name at apply time.

    ``stint upgrade`` does not load the schema, so a tracked alias resolves
    through state. An undeclared role still looks up by Jira name.
    """
    from stint.roles import tracked_role_id

    tracked = tracked_role_id(declared, ctx.state.project_roles)
    if tracked:
        return tracked
    if project_id is not None:
        return await ctx.engine.dialect.resolve_project_role_id(project_id, declared)
    return await ctx.engine.dialect.get_global_role_id(declared)


async def live_apply_role_name(
    ctx: MigrationContext,
    declared: str,
    *,
    project_id: str | None = None,
) -> str:
    """Current Jira name for a declared alias, or ``declared`` when untracked."""
    from stint.roles import tracked_role_id

    tracked = tracked_role_id(declared, ctx.state.project_roles)
    if not tracked:
        return declared
    if project_id is not None:
        roles = await ctx.engine.dialect.get_project_roles(project_id)
    else:
        roles = await ctx.engine.dialect.global_project_role_ids()
    for name, role_id in roles.items():
        if str(role_id) == tracked:
            return name
    return declared


def _refuse_tmp(
    project: Any,
    project_alias: str,
    op_name: str,
    jira_url: str,
) -> None:
    """Raise UnsupportedTMPOpError if the target project is team-managed.

    Many CMP-style ops (scheme binding, screen scheme assignment) have no
    REST equivalent on TMP — Atlassian gates them to the project's "settings"
    UI. We surface that with a deep link so the user can finish manually.
    """
    from stint.exceptions import UnsupportedTMPOpError

    if getattr(project, "style", "company-managed") != "team-managed":
        return
    key = getattr(project, "key", "") or project_alias
    deep_link = f"{jira_url.rstrip('/')}/jira/software/projects/{key}/settings/details"
    raise UnsupportedTMPOpError(
        f"{op_name}: project {project_alias!r} is team-managed. CMP-style "
        f"scheme bindings have no REST equivalent on TMP. Complete this "
        f"change in the Jira UI: {deep_link}"
    )


def _require_existing(op_name: str, alias: str, table: Mapping[str, Any]) -> Any:
    mapping = table.get(alias)
    if mapping is None:
        raise ConfigurationError(f"{op_name}: alias {alias!r} not present in state. Known: {sorted(table)}")
    return mapping


def _resolve_scheme_mappings(
    ctx: Any,
    op_name: str,
    mappings: Mapping[str, str],
    *,
    scheme_table: Mapping[str, Any],
    scheme_key: str,
) -> list[dict[str, str]]:
    """Translate alias→alias mappings into Jira's [{issueTypeId, <key>: id}] shape.

    "default" (the literal string) is reserved as an issuetype alias and is
    passed through unchanged; other issuetype aliases must already be in state.
    """
    out: list[dict[str, str]] = []
    for it_alias, scheme_alias in mappings.items():
        if it_alias == "default":
            it_id = "default"
        else:
            it = _require_existing(op_name, it_alias, ctx.state.issuetypes)
            it_id = it.id
        scheme = _require_existing(op_name, scheme_alias, scheme_table)
        out.append({"issueTypeId": it_id, scheme_key: scheme.id})
    return out


__all__ = [
    "_adopt_named",
    "_clear_pending",
    "_delete_tolerate_404",
    "_delete_tracked",
    "_existing_id_or_none",
    "_live_role_id",
    "_pending_key",
    "_pending_marker",
    "_refuse_tmp",
    "_require_alias",
    "_require_existing",
    "_resolve_scheme_mappings",
    "_resume_automation_uuid",
    "_resume_named",
    "_write_pending",
    "live_apply_role_name",
    "resolve_apply_role_id",
    "unsupported",
]
