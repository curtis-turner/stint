"""TMP op set: full-replacement operations against a TmpDialect + TmpState.

Deliberately not ``stint.migrations.op``: CMP's op vocabulary is built for
incremental deltas (``AddCustomFieldOption``, granular scheme-mapping
changes) rendered into migration source files via ``autogen/emit.py``. TMP's
wire behavior is full-replacement (``editCustomField`` replaces the whole
options array, ``write_layout`` PUTs the entire item list), which doesn't fit
that per-Change-type model. These functions operate directly against a
``TmpDialect`` + ``TmpState`` -- not ``stint.migrations.context.
MigrationContext`` -- so this stays fully inside ``stint/dialects/jira/tmp/``
with zero coupling to core migration machinery for the project-scoped
surface (fields, work types, layouts).

The one deliberate exception: automation rules. They are tenant objects
whose wire behavior is identical for both project styles, so the TMP apply
reuses ``migrations.op``'s context-free cores (create/update/delete) rather
than forking that logic -- a fix to the shared payload shapes lands on both
paths at once.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from stint.autogen.desired import DesiredAutomationRule
from stint.dialects.base import CmpDialect
from stint.dialects.jira.tmp.desired import TmpDesired, TmpDesiredField, TmpDesiredWorkType
from stint.dialects.jira.tmp.dialect import TmpDialect
from stint.dialects.jira.tmp.models import (
    TmpFieldOption,
    TmpLayout,
    TmpLayoutItem,
    TmpLayoutOwner,
    TmpProjectContext,
    TmpSnapshot,
)
from stint.dialects.jira.tmp.state import TmpState
from stint.exceptions import ConfigurationError, NotFoundError, StintError, TmpApiError
from stint.migrations.op import (
    _automation_create_core,
    _automation_delete_core,
    _automation_update_core,
    _scope_apis_for_keys,
)
from stint.state.file import AutomationRuleMapping, StateFile
from stint.state.snapshot import AutomationRuleSnapshot

if TYPE_CHECKING:
    from stint.dialects.jira.tmp.reconcile import UpsertAutomationRule


@dataclass
class TmpApplyContext:
    """Everything an op needs: the dialect, the resolved project, and state.

    ``on_state_changed`` is an optional sink the CLI passes in to checkpoint
    the state file after each successful state mutation -- the same
    fix-forward pattern ``stint.migrations.context.MigrationContext.persist``
    uses. Ops call ``ctx.persist()`` once their state mutation is committed,
    so a mid-plan failure leaves everything that already succeeded recorded
    on disk: a retry sees them, and ``--allow-delete`` can target anything
    orphaned from a previous run. Fields orphaned *before* this checkpoint
    existed are recovered by ``plan_tmp``'s adopt-by-name branch instead.
    ``None`` (the unit-test default) means "don't checkpoint" -- tests can
    observe final state without I/O.
    """

    dialect: TmpDialect
    project: TmpProjectContext
    state: TmpState
    on_state_changed: Callable[[], None] | None = None
    # The shared state file (not the project-scoped TmpState): automation
    # rules are tenant objects, so their alias->uuid mappings live at the
    # file root next to the project ids their scopes resolve from.
    file_state: StateFile | None = None
    # The guard lockout escape hatch, threaded from the CLI's
    # ``--allow-lockout`` (the CMP upgrade/revision paths have the same
    # flag). Hardcoded False here meant a team-managed apply could deadlock:
    # an admin operator managing rules on the service's behalf is not an
    # allowed writer, the service account cannot call the rule API, and no
    # account was left able to apply the guard (reported live 2026-12-04).
    allow_lockout: bool = False

    def persist(self) -> None:
        """Invoke the checkpoint sink if one was provided. No-op otherwise.

        Each op calls this once its state mutation has been committed, so a
        mid-plan failure leaves everything that already succeeded recorded
        on disk -- same fix-forward contract as
        ``MigrationContext.persist``, just routed through a callable so the
        TMP CLI can keep the ``tmp_projects`` mapping in one place.
        """
        if self.on_state_changed is not None:
            self.on_state_changed()


async def tmp_upsert_field(
    ctx: TmpApplyContext,
    desired: TmpDesiredField,
    *,
    current_field_id: str | None,
    current_options: Mapping[str, str] | None = None,
) -> None:
    """Create the field if unseen; otherwise send the full-replacement edit.

    ``current_options`` (value -> existing optionId, from the reflected
    ``CustomFieldSnapshot``) lets already-existing option values keep their
    id instead of being recreated -- only genuinely new values get
    ``option_id=None`` (and so a fresh id from the API).
    """
    existing = current_options or {}
    options = [TmpFieldOption(value=v, option_id=existing.get(v)) for v in desired.options]
    if current_field_id is None:
        result = await ctx.dialect.create_field(
            cloud_id=ctx.project.cloud_id,
            project_id=ctx.project.project_id,
            type_key=desired.type_key,
            name=desired.name,
            description=desired.description,
            options=options,
        )
    else:
        result = await ctx.dialect.edit_field(
            cloud_id=ctx.project.cloud_id,
            project_id=ctx.project.project_id,
            field_id=current_field_id,
            name=desired.name,
            description=desired.description,
            options=options,
        )
    ctx.state.fields[desired.alias] = result.field_id
    ctx.persist()


async def tmp_delete_field(ctx: TmpApplyContext, alias: str) -> None:
    field_id = ctx.state.fields.get(alias)
    if field_id is None:
        return
    await ctx.dialect.delete_field(cloud_id=ctx.project.cloud_id, project_id=ctx.project.project_id, field_id=field_id)
    del ctx.state.fields[alias]
    ctx.persist()


async def tmp_upsert_worktype(ctx: TmpApplyContext, desired: TmpDesiredWorkType) -> None:
    """Create the work type if unseen; adopt an untracked same-name work
    type otherwise.

    Two recovery paths keep a lost create from duplicating (M19):
    - ``externalUuid`` is derived deterministically from
      ``(project_uuid, alias)``, so a re-run after a lost response re-sends
      the same id, which the server dedups (a fresh random UUID per call
      defeated that).
    - Before creating, this project's work types are scanned for an exact
      name match and adopted: covers work types created before ids were
      deterministic, or a crash between the wire call and ``ctx.persist()``.
    No update branch: there is no work-type update endpoint (see
    ``TmpDialect.create_worktype``'s docstring) -- renaming happens through
    ``tmp_set_layout``'s owner data instead.

    A mapping whose id is no longer in the project is stale (the work
    type was deleted by hand). Fall through and re-adopt or create,
    overwriting the dead id.
    """
    live = await ctx.dialect.list_worktypes(project_id=ctx.project.project_id)
    mapped_id = ctx.state.worktypes.get(desired.alias)
    if mapped_id is not None and any(wt.id == mapped_id for wt in live):
        return
    for wt in live:
        if wt.name == desired.name:
            ctx.state.worktypes[desired.alias] = wt.id
            ctx.persist()
            return
    create_kwargs: dict[str, Any] = {
        "project_id": ctx.project.project_id,
        "project_uuid": ctx.project.project_uuid,
        "name": desired.name,
        "description": desired.description,
        "external_uuid": _worktype_external_uuid(ctx.project.project_uuid, desired.alias),
    }
    if desired.avatar_id is not None:
        create_kwargs["avatar_id"] = int(desired.avatar_id)
    result = await ctx.dialect.create_worktype(**create_kwargs)
    ctx.state.worktypes[desired.alias] = result.id
    ctx.persist()


def _worktype_external_uuid(project_uuid: str, alias: str) -> str:
    """Deterministic per (project, work-type alias) creation marker (M19)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"stint:worktype:{project_uuid}:{alias}"))


async def tmp_delete_worktype(ctx: TmpApplyContext, alias: str) -> None:
    worktype_id = ctx.state.worktypes.get(alias)
    if worktype_id is None:
        return
    await ctx.dialect.delete_worktype(project_id=ctx.project.project_id, worktype_id=worktype_id)
    del ctx.state.worktypes[alias]
    ctx.state.layout_ids.pop(alias, None)
    ctx.persist()


async def tmp_set_layout(
    ctx: TmpApplyContext,
    worktype_alias: str,
    desired: TmpDesiredWorkType,
    current: TmpLayout,
    *,
    snapshot: TmpSnapshot | None = None,
    desired_all: TmpDesired | None = None,
) -> None:
    """Full-replacement layout write: resync the owner's name/description,
    prune custom fields no longer declared for this work type, and add
    items for newly-declared custom fields that don't already appear on
    ``current.items``.

    Adding items for new fields is the critical part for brand-new work
    types: a freshly-created work type's layout has zero custom items
    (confirmed live), and ``write_layout`` is full-replacement -- so
    without the add branch, declaring a new ``IssueType`` together with its
    fields in the same schema produces a work type whose edit screen shows
    none of the declared fields. ``apply`` would silently report full
    success.

    Where new items come from, in order:

    1. **Other layouts in the snapshot** -- the cheap, always-tried path.
       For every declared custom field, look for any existing work type's
       layout item in the snapshot whose ``field_id`` matches. Copying
       that item preserves Jira-controlled fields (operations, provider,
       externalUuid, section) and rewrites position and required: those
       belong to the source work type.

    2. **A fresh ``read_layout`` of a sibling work type** -- when the
       snapshot doesn't carry the field (the field was created earlier in
       this same apply run, or the snapshot was reflected before a recent
       layout edit). Try any other work type the apply run knows about;
       the first one with the field wins.

    3. **Minimal synthesis** -- always-available fallback. We know the
       field id, name, and type from ``desired_all.fields`` (or the
       derived state). Synthesizing an item with those plus
       ``custom=True``, ``section="primary"``, a fresh UUID, and the
       operations/provider maps Jira Cloud requires on a layout PUT.
       Empty maps are rejected with 400 Invalid request payload.

    ``snapshot`` and ``desired_all`` are optional; when omitted, step 1
    uses only ``current.items`` (so a unit test that builds a ``TmpLayout``
    by hand still exercises the kept-items path), and step 2 is skipped
    entirely. Step 3 (synthesis) is always available regardless -- a
    schema-only call with no snapshot at all still produces a working
    layout.

    Declared field order is the IssueType attribute order. Project-scoped
    custom items occupy the same layout slots they already hold; those
    slots are refilled in declared order, and the position values already
    used by those items are reassigned so ``write_layout``'s position sort
    emits the declared sequence. System and GLOBAL items keep their
    positions.

    Required flags: when the work type binds a FieldConfiguration, each
    item whose operations allow ``canModifyRequired`` is set from that
    required list. Fields Jira will not let the client change (Summary,
    for example) keep the live flag. When no FieldConfiguration is bound,
    existing required flags stay as they are and new items are written
    not-required.

    GLOBAL-scope custom items (``custom=True, global_=True`` -- e.g. Team,
    Start date, Sprint, tenant-wide fields) are unmanaged, like system
    fields: a TMP schema cannot declare a GLOBAL field, so ``desired_field_ids``
    can never contain one, and dropping them would strip Jira-template fields
    from every imported work type on a full-replacement write. They are kept
    unchanged and in place.
    """
    desired_field_ids = {ctx.state.fields[a] for a in desired.field_aliases if a in ctx.state.fields}
    kept_items = tuple(
        item for item in current.items if not item.custom or item.global_ or item.field_id in desired_field_ids
    )
    kept_field_ids = {item.field_id for item in kept_items if item.custom}

    next_position = max((item.position for item in kept_items), default=0) + 100
    new_items: list[TmpLayoutItem] = list(kept_items)
    required_aliases = set(desired.required_aliases or ())
    for alias in desired.field_aliases:
        field_id = ctx.state.fields.get(alias)
        if field_id is None or field_id in kept_field_ids:
            continue
        template = _find_template_in_snapshot(field_id, snapshot)
        if template is None:
            template = await _find_template_remote(ctx, field_id, skip_worktype_alias=worktype_alias)
        df = desired_all.fields.get(alias) if desired_all is not None else None
        want_required = desired.required_aliases is not None and alias in required_aliases
        if template is not None:
            # The sibling's position and required flag belong to that work
            # type. Position is rewritten below; required comes from this
            # work type's declaration, or stays false when required is unmanaged.
            new_items.append(dataclasses.replace(template, position=next_position, required=want_required))
        else:
            new_items.append(_synthesize_template_item(field_id, alias, df, next_position, required=want_required))
        kept_field_ids.add(field_id)
        next_position += 100

    ordered_items = _order_managed_items(new_items, desired, ctx.state.fields)
    configured_items = tuple(_apply_required(item, desired, ctx.state.fields) for item in ordered_items)

    new_layout = TmpLayout(
        layout_id=current.layout_id,
        owner=TmpLayoutOwner(
            id=current.owner.id,
            name=desired.name,
            description=desired.description,
            avatar_id=desired.avatar_id if desired.avatar_id is not None else current.owner.avatar_id,
            icon_url=current.owner.icon_url,
        ),
        items=configured_items,
    )
    written = await ctx.dialect.write_layout(
        project_id=ctx.project.project_id,
        issuetype_id=int(ctx.state.worktypes[worktype_alias]),
        layout=new_layout,
    )
    ctx.state.layout_ids[worktype_alias] = written.layout_id
    ctx.persist()


def _find_template_in_snapshot(field_id: str, snapshot: TmpSnapshot | None) -> TmpLayoutItem | None:
    """Step 1 of the template hunt: scan the snapshot for any layout
    containing ``field_id``. Pure dict scan, no I/O."""
    if snapshot is None:
        return None
    for layout in snapshot.layouts.values():
        for item in layout.items:
            if item.field_id == field_id:
                return item
    return None


async def _find_template_remote(
    ctx: TmpApplyContext,
    field_id: str,
    *,
    skip_worktype_alias: str,
) -> TmpLayoutItem | None:
    """Step 2 of the template hunt: fresh-read any other work type the
    apply run knows about, looking for ``field_id``.

    Used when the snapshot doesn't carry the field (the field was created
    earlier in this same apply run, or the snapshot was reflected before
    a recent layout edit). Reads every other work type the apply run
    knows about together, then walks ``state.worktypes`` in order so the
    first sibling that has the field still wins.
    """
    siblings = [
        (other_alias, other_id)
        for other_alias, other_id in ctx.state.worktypes.items()
        if other_alias != skip_worktype_alias
    ]
    if not siblings:
        return None
    results = await asyncio.gather(
        *(
            ctx.dialect.read_layout(project_id=ctx.project.project_id, issuetype_id=int(other_id))
            for _, other_id in siblings
        ),
        return_exceptions=True,
    )
    for (other_alias, _), result in zip(siblings, results, strict=True):
        if isinstance(result, (TmpApiError, NotFoundError)):
            # This sibling simply has no readable layout (e.g. the work type
            # cannot host the field) — move on to the next candidate.
            continue
        if isinstance(result, StintError):
            # L25: re-raise anything we didn't specifically decide to skip —
            # a dead token, 5xx, or rate limit previously degraded the whole
            # run to a synthesized template item (made-up externalUuid)
            # while error after error accumulated.
            raise TmpApiError(
                f"reading layout of sibling work type {other_alias!r} while hunting "
                f"for a template item failed: {result}"
            ) from result
        if isinstance(result, BaseException):
            raise result
        for item in result.items:
            if item.field_id == field_id:
                return item
    return None


# Live Jira Cloud rejects a layout PUT whose new custom item carries empty
# operations/provider maps (400 Invalid request payload). These are the maps
# a project-scoped custom field carries after Jira rehydrates the write.
# Copying a sibling item's maps also works, but a brand-new work type has no
# sibling item to copy from.
_SYNTHESIZED_OPERATIONS: dict[str, object] = {
    "canAssociateInSettings": True,
    "canModifyDefaultValue": True,
    "canModifyOptions": True,
    "canModifyPropertyConfiguration": True,
    "canModifyRequired": True,
    "categoriesWhitelist": [],
    "deletable": True,
    "editable": True,
    "removable": True,
}
_SYNTHESIZED_PROVIDER: dict[str, str] = {"key": "jira-platform", "name": "Jira"}


def _is_managed_custom(item: TmpLayoutItem) -> bool:
    return item.custom and not item.global_


def _order_managed_items(
    items: list[TmpLayoutItem],
    desired: TmpDesiredWorkType,
    field_ids: dict[str, str],
) -> list[TmpLayoutItem]:
    """Refill project-scoped custom slots in declared attribute order."""
    managed_indexes = [index for index, item in enumerate(items) if _is_managed_custom(item)]
    if not managed_indexes:
        return items
    by_id = {item.field_id: item for item in items if _is_managed_custom(item)}
    ordered: list[TmpLayoutItem] = []
    seen: set[str] = set()
    for alias in desired.field_aliases:
        field_id = field_ids.get(alias)
        if field_id is None or field_id not in by_id or field_id in seen:
            continue
        ordered.append(by_id[field_id])
        seen.add(field_id)
    for item in items:
        if _is_managed_custom(item) and item.field_id not in seen:
            ordered.append(item)
            seen.add(item.field_id)
    positions = sorted(items[index].position for index in managed_indexes)
    reordered = list(items)
    for index, item, position in zip(managed_indexes, ordered, positions, strict=True):
        reordered[index] = dataclasses.replace(item, position=position)
    return reordered


def _required_wanted(item: TmpLayoutItem, desired: TmpDesiredWorkType, field_ids: dict[str, str]) -> bool:
    required_ids = {field_ids[alias] for alias in desired.required_aliases or () if alias in field_ids}
    if item.field_id in required_ids or item.key in required_ids:
        return True
    wanted_system = {name.casefold() for name in desired.required_system}
    return item.key.casefold() in wanted_system or item.name.casefold() in wanted_system


def _apply_required(
    item: TmpLayoutItem,
    desired: TmpDesiredWorkType,
    field_ids: dict[str, str],
) -> TmpLayoutItem:
    if desired.required_aliases is None:
        return item
    if item.operations.get("canModifyRequired") is False:
        return item
    return dataclasses.replace(item, required=_required_wanted(item, desired, field_ids))


def _synthesize_template_item(
    field_id: str,
    alias: str,
    desired_field: TmpDesiredField | None,
    position: int,
    *,
    required: bool = False,
) -> TmpLayoutItem:
    """Minimal ``TmpLayoutItem`` for a field with no source template.

    Used as the always-available fallback in ``tmp_set_layout``. Wire
    shape matches what a freshly-created field's Jira-side layout entry
    carries: ``custom=True``, ``global_=False``, ``section="primary"``,
    a fresh ``externalUuid``, and the operations and provider maps Jira
    Cloud requires on PUT. Jira rehydrates the response with the
    canonical item shape.
    """
    name = desired_field.name if desired_field is not None else alias
    type_key = desired_field.type_key if desired_field is not None else ""
    description = desired_field.description if desired_field is not None else ""
    return TmpLayoutItem(
        field_id=field_id,
        key=field_id,
        name=name,
        type_key=type_key,
        custom=True,
        global_=False,
        required=required,
        section="primary",
        position=position,
        external_uuid=str(uuid.uuid4()),
        description=description,
        operations=dict(_SYNTHESIZED_OPERATIONS),
        provider=dict(_SYNTHESIZED_PROVIDER),
    )


async def tmp_upsert_automation_rule(
    ctx: TmpApplyContext,
    change: UpsertAutomationRule,
    wanted: Mapping[str, DesiredAutomationRule],
    reflected: Mapping[str, AutomationRuleSnapshot],
) -> None:
    """Reconcile one declared automation rule (create / adopt / update).

    Thin delegation to the context-free cores in ``stint.migrations.op`` --
    the wire behavior (complete create payload, guard lockout check,
    apply-time ref resolution, scope ARIs, state) is shared with the
    company-managed path. Requires ``ctx.file_state``: the alias->uuid
    mappings and the project ids the scope ARIs resolve from live at the
    state-file root, not in the project-scoped ``TmpState``.
    """
    if ctx.file_state is None:
        raise ConfigurationError(
            "automation rules need the shared state file on TmpApplyContext (file_state); "
            "their alias->uuid mappings live there, not in tmp_projects."
        )
    want = wanted[change.alias]
    kwargs: dict[str, Any] = dict(
        alias=want.alias,
        name=want.name,
        description=want.description,
        payload=want.payload,
        scope_projects=list(want.scope_projects),
        refs=[{"ref": ref_name, "kind": kind, "value": declared} for ref_name, kind, declared in want.refs],
        enabled=want.enabled,
        is_guard=want.is_guard,
        allowed_writers=[{"kind": kind, "value": declared} for kind, declared in want.allowed_writers],
        actor=want.actor,
        tmp_fields=dict(ctx.state.fields),
    )
    if change.action == "create":
        await _automation_create_core(
            cast(CmpDialect, ctx.dialect), ctx.file_state, ctx.persist, allow_lockout=ctx.allow_lockout, **kwargs
        )
        return
    if change.action == "adopt":
        live_uuid = await ctx.dialect.find_rule_uuid_by_name(want.name)
        if live_uuid is None:
            # Adopted plans are advisory (the reflect snapshot could have
            # aged a few seconds); a create resolves it just as well.
            await _automation_create_core(
                cast(CmpDialect, ctx.dialect), ctx.file_state, ctx.persist, allow_lockout=ctx.allow_lockout, **kwargs
            )
            return
        ctx.file_state.automation_rules[change.alias] = AutomationRuleMapping(
            id=live_uuid,
            name=want.name,
            scope_projects=list(want.scope_projects),
        )
        ctx.persist()
        # The adopted (hand-built) rule keeps its content, but the declared
        # scope still pins it to the bound project, like the CMP adopt.
        if want.scope_projects:
            apis = await _scope_apis_for_keys(
                cast(CmpDialect, ctx.dialect),
                ctx.file_state,
                ctx.persist,
                want.scope_projects,
                op_name="adopt_automation_rule",
            )
            await ctx.dialect.set_rule_scope(live_uuid, apis)
        return
    # action == "update": the recorded uuid gets the full declared payload.
    await _automation_update_core(
        cast(CmpDialect, ctx.dialect), ctx.file_state, ctx.persist, allow_lockout=ctx.allow_lockout, **kwargs
    )


async def tmp_delete_automation_rule(ctx: TmpApplyContext, alias: str) -> None:
    """Disable + delete a state-tracked rule that is no longer declared."""
    if ctx.file_state is None:
        raise ConfigurationError(
            "automation rules need the shared state file on TmpApplyContext (file_state); "
            "their alias->uuid mappings live there, not in tmp_projects."
        )
    await _automation_delete_core(cast(CmpDialect, ctx.dialect), ctx.file_state, ctx.persist, alias)
