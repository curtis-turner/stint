"""TMP reconcile: (desired, reflected, state) -> a small op plan, then apply.

Mirrors the shape of ``stint.autogen.diff``/``stint.autogen.emit`` (a pure
planning step producing typed Change records, then something that executes
them) without reusing any of it: CMP's ``Change`` vocabulary and phase-sort
are built for granular, incremental deltas rendered into migration source
files. TMP writes are full-replacement, so its plan is coarser (a handful of
Change kinds, no separate "render to Python source" step) and executes
directly against ``TmpDialect``/``TmpState`` rather than through
``stint.migrations``. See ``ops.py``'s module docstring for the full
rationale.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from dataclasses import dataclass

from stint.autogen.desired import DesiredAutomationRule
from stint.dialects.jira.tmp.desired import TmpDesired, TmpDesiredField, TmpDesiredWorkType
from stint.dialects.jira.tmp.models import TmpLayout, TmpSnapshot
from stint.dialects.jira.tmp.ops import (
    TmpApplyContext,
    tmp_delete_automation_rule,
    tmp_delete_field,
    tmp_delete_worktype,
    tmp_set_layout,
    tmp_upsert_automation_rule,
    tmp_upsert_field,
    tmp_upsert_worktype,
)
from stint.dialects.jira.tmp.state import TmpState
from stint.exceptions import ConfigurationError
from stint.schema.automation import normalized_rule_payload, ref_placeholder, substitute_refs, unresolved_refs
from stint.state.file import StateFile
from stint.state.snapshot import AutomationRuleSnapshot, CustomFieldSnapshot


@dataclass(frozen=True)
class CreateField:
    alias: str


@dataclass(frozen=True)
class AdoptField:
    """Bind a desired alias to an existing, untracked project-scoped field.

    Emitted instead of ``CreateField`` when reflect sees a field whose name
    and type match a declared field that has no alias->id mapping in state
    yet. This is the recovery path for a field that exists in Jira but not
    in state -- an orphan left by a pre-fix partial apply, or a field created
    by hand. Adopting it makes it visible to the normal delete-reconciliation
    path (``--allow-delete``) and prevents a duplicate create.
    """

    alias: str
    field_id: str


@dataclass(frozen=True)
class UpdateField:
    alias: str


@dataclass(frozen=True)
class DeleteField:
    alias: str


@dataclass(frozen=True)
class DropFieldMapping:
    """Remove only the stale alias->id mapping (bookkeeping, no wire call).

    Emitted instead of ``DeleteField`` when ``--allow-delete`` would remove
    a field whose mapped id is already gone from Jira (hand-deleted in the
    UI): a real DELETE against the stale id aborts identically on every
    run (M17)."""

    alias: str


@dataclass(frozen=True)
class CreateWorkType:
    alias: str


@dataclass(frozen=True)
class DeleteWorkType:
    alias: str


@dataclass(frozen=True)
class DropWorkTypeMapping:
    """Remove only the stale alias->id mapping (bookkeeping, no wire call).

    Emitted instead of ``DeleteWorkType`` when ``--allow-delete`` would
    remove a work type whose mapped id is already gone from Jira
    (hand-deleted in the UI): a real DELETE against the stale id aborts
    identically on every run.
    """

    alias: str


@dataclass(frozen=True)
class SetLayout:
    alias: str  # work-type alias


@dataclass(frozen=True)
class UpsertAutomationRule:
    """Reconcile one declared automation rule in place.

    ``action`` says what the plan decided: ``create`` (nothing in state),
    ``adopt`` (an existing rule matches the declared name — recorded, then
    scoped), or ``update`` (the recorded rule drifted from the declared
    payload/enabled/scope). The wire calls happen in
    ``tmp_upsert_automation_rule``; the rule payloads carry the scope and
    enabled state, so no separate state/scope kinds exist."""

    alias: str
    action: str


@dataclass(frozen=True)
class DeleteAutomationRule:
    """Remove a state-tracked rule no longer declared (``--allow-delete``)."""

    alias: str


TmpChange = (
    CreateField
    | AdoptField
    | UpdateField
    | DeleteField
    | DropFieldMapping
    | CreateWorkType
    | DeleteWorkType
    | DropWorkTypeMapping
    | SetLayout
    | UpsertAutomationRule
    | DeleteAutomationRule
)


@dataclass(frozen=True)
class UntrackedField:
    """A project-scoped field reflect saw but neither state nor schema owns.

    Reported by ``find_untracked_fields`` so ``stint apply`` can tell the user
    it exists instead of leaving it permanently invisible to the schema-driven
    delete path.
    """

    field_id: str
    name: str
    type_id: str


class TmpAmbiguousFieldError(ConfigurationError):
    """More than one untracked field matches a declared field's name and type.

    Adopting either one would be a guess, and creating a third field would
    duplicate existing data. The user has to disambiguate first (rename one
    of the Jira fields, or delete one by hand).
    """


# Apply order: fields before the work types/layouts that reference them,
# worktypes before their layouts, deletes last (mirrors autogen/emit.py's
# phase-sort convention, adapted to TMP's smaller op set). AdoptField shares
# CreateField's phase and, when emitted, precedes that alias's UpdateField so
# the update sees the newly-adopted id in state. Automation rules come after
# the layouts: their payloads reference the project's field ids, which only
# exist once the field ops (phase 0) have persisted the alias->id map.
_APPLY_PHASE: dict[type, int] = {
    CreateField: 0,
    AdoptField: 0,
    UpdateField: 0,
    CreateWorkType: 1,
    SetLayout: 2,
    UpsertAutomationRule: 3,
    DeleteWorkType: 3,
    DeleteAutomationRule: 4,
    DeleteField: 4,
    DropFieldMapping: 4,
    DropWorkTypeMapping: 4,
}


def sort_tmp_changes(changes: list[TmpChange]) -> list[TmpChange]:
    return sorted(changes, key=lambda c: _APPLY_PHASE[type(c)])


def plan_tmp_automation(
    desired_rules: dict[str, DesiredAutomationRule],
    reflected: dict[str, AutomationRuleSnapshot],
    file_state: StateFile,
    tmp_fields: Mapping[str, str],
    *,
    allow_delete: bool = False,
) -> tuple[list[TmpChange], list[str]]:
    """Pure: reconcile plan for the declared automation rules.

    Mirrors the CMP automation diff (``autogen.diff._diff_automation_rules``)
    on the same shared state mapping (``StateFile.automation_rules``):
    adoption matches an existing rule by exact name on first application,
    the payload comparison normalizes both sides and resolves refs offline
    from the TMP field map plus the refs a previous apply recorded, and
    undeclared rules are left unmanaged unless ``--allow-delete`` removes
    state-tracked ones. Returns (changes, warnings).
    """
    changes: list[TmpChange] = []
    warnings: list[str] = []
    for alias, want in desired_rules.items():
        if alias not in file_state.automation_rules:
            existing = next(
                (rule for rule in reflected.values() if rule.name.lower() == want.name.lower()),
                None,
            )
            if existing is not None:
                changes.append(UpsertAutomationRule(alias=alias, action="adopt"))
            else:
                changes.append(UpsertAutomationRule(alias=alias, action="create"))
            continue

        mapping = file_state.automation_rules[alias]
        actual = reflected.get(mapping.id)
        if actual is None:
            warnings.append(
                f"automation_rule {alias!r}: state references uuid {mapping.id!r} but the rule "
                f"is not present in Jira (out-of-band delete?)"
            )
            continue

        comparison = _tmp_rule_payload_comparable(want, actual, file_state, tmp_fields)
        payload_drift = comparison is False
        state_drift = mapping.enabled != want.enabled
        scope_drift = list(mapping.scope_projects or ()) != list(want.scope_projects)
        if payload_drift or state_drift or scope_drift:
            changes.append(UpsertAutomationRule(alias=alias, action="update"))
        elif comparison is None:
            warnings.append(
                f"automation_rule {alias!r}: payload not comparable offline (a ref is "
                f"unresolved and no previous apply recorded its value); the next apply "
                f"rewrites the rule."
            )
            changes.append(UpsertAutomationRule(alias=alias, action="update"))

    if allow_delete:
        for alias in file_state.automation_rules:
            if alias not in desired_rules:
                changes.append(DeleteAutomationRule(alias))

    return sort_tmp_changes(changes), warnings


def _tmp_rule_payload_comparable(
    want: DesiredAutomationRule,
    actual: AutomationRuleSnapshot,
    file_state: StateFile,
    tmp_fields: Mapping[str, str],
) -> bool | None:
    """Three-way payload comparison (True equal / False drift / None unknown).

    Mirrors ``autogen.diff._rule_payload_comparable`` with the field refs
    resolved through the team-managed project's alias→fieldId map; anything
    else (users, groups, roles) falls back to the refs a previous apply
    recorded in state. None when neither source resolves every ref: the
    apply-time resolution is authoritative, the plan degrades to a rewrite.
    """
    resolved: dict[str, str] = {}
    for ref_name, kind, declared in want.refs:
        placeholder = ref_placeholder(kind, ref_name)
        if kind == "field":
            field_mapping = file_state.custom_fields.get(declared)
            if field_mapping is not None:
                resolved[placeholder] = field_mapping.id
            elif declared in tmp_fields:
                resolved[placeholder] = tmp_fields[declared]
        elif kind == "system":
            resolved[placeholder] = declared
    mapping_refs = file_state.automation_rules[want.alias].refs if want.alias in file_state.automation_rules else {}
    for ref_name, kind, _declared in want.refs:
        placeholder = ref_placeholder(kind, ref_name)
        if placeholder not in resolved and mapping_refs.get(ref_name):
            resolved[placeholder] = mapping_refs[ref_name]
    if any(ref_placeholder(kind, ref_name) not in resolved for ref_name, kind, _declared in want.refs):
        return None
    declared = substitute_refs(json.loads(json.dumps(want.payload)), resolved)
    if unresolved_refs(declared):
        return None
    if normalized_rule_payload(declared, is_guard=want.is_guard) != normalized_rule_payload(
        actual.payload, is_guard=want.is_guard
    ):
        return False
    return True


def _field_drifted(
    current: CustomFieldSnapshot,
    desired_options: tuple[str, ...],
    desired_name: str,
    *,
    desired_description: str = "",
) -> bool:
    if current.name != desired_name:
        return True
    if current.description != desired_description:
        return True
    return set(current.options) != set(desired_options)


def _untracked_fields_by_name(snapshot: TmpSnapshot, state: TmpState) -> dict[str, list[CustomFieldSnapshot]]:
    """Index reflected project-scoped fields that state does not own by name.

    ``Snapshot.custom_fields`` only contains ``scope == "PROJECT"`` fields for
    the TMP reflect path, so this cannot pick up tenant-wide fields. Fields
    already mapped to an alias are excluded: they are tracked, not adoptable.
    """
    tracked_ids = set(state.fields.values())
    by_name: dict[str, list[CustomFieldSnapshot]] = {}
    for field_id, field in snapshot.snapshot.custom_fields.items():
        if field_id in tracked_ids:
            continue
        by_name.setdefault(field.name, []).append(field)
    return by_name


def _adoption_candidate(
    desired: TmpDesiredField,
    by_name: dict[str, list[CustomFieldSnapshot]],
    claimed_ids: set[str],
) -> CustomFieldSnapshot | None:
    """Return the one untracked field matching ``desired``'s name and type.

    Returns ``None`` when nothing matches (caller creates a new field).
    Raises when more than one field matches: silently picking one would
    bind the schema to an arbitrary Jira object, and creating a new field
    would leave duplicates behind.
    """
    candidates = [f for f in by_name.get(desired.name, []) if f.id not in claimed_ids]
    matching = [f for f in candidates if f.type_id == desired.type_key]
    if len(matching) > 1:
        ids = ", ".join(sorted(f.id for f in matching))
        raise TmpAmbiguousFieldError(
            f"custom field {desired.name!r} (alias {desired.alias!r}) matches "
            f"{len(matching)} untracked project fields: {ids}. Rename or delete "
            f"the extra field(s) in Jira, then re-run apply."
        )
    return matching[0] if matching else None


def find_untracked_fields(desired: TmpDesired, snapshot: TmpSnapshot, state: TmpState) -> tuple[UntrackedField, ...]:
    """Project-scoped fields reflect sees that neither state nor schema owns.

    These are the fields that ``plan_tmp`` cannot delete, because it only
    diffs state against desired: they have no alias->id mapping, so
    ``--allow-delete`` cannot see them either. Surfacing them is the
    recovery path the draft calls out -- and adoption (see ``AdoptField``)
    is how a user can bring one back under management without hand-editing
    state or querying Jira's internal GraphQL API.

    Fields that ``plan_tmp`` would adopt are not reported: they are about to
    become tracked.
    """
    by_name = _untracked_fields_by_name(snapshot, state)
    claimed_ids: set[str] = set()
    for alias, df in desired.fields.items():
        if alias in state.fields:
            continue
        try:
            candidate = _adoption_candidate(df, by_name, claimed_ids)
        except TmpAmbiguousFieldError:
            # plan_tmp raises on this before apply writes anything; report the
            # ambiguous fields as untracked so the plan output is still useful.
            continue
        if candidate is not None:
            claimed_ids.add(candidate.id)

    tracked_ids = set(state.fields.values())
    leftovers = (
        UntrackedField(field_id=field.id, name=field.name, type_id=field.type_id)
        for field in snapshot.snapshot.custom_fields.values()
        if field.id not in tracked_ids and field.id not in claimed_ids
    )
    return tuple(sorted(leftovers, key=lambda f: (f.name, f.field_id)))


def _worktype_present(snapshot: TmpSnapshot, worktype_id: str) -> bool:
    """True when reflect still saw this work type.

    Reflect records every live work type in ``snapshot.issuetypes`` and
    reads its layout into ``snapshot.layouts``. Either record is enough:
    some callers build a layout-only snapshot. A hand-deleted work type
    is in neither.
    """
    return worktype_id in snapshot.layouts or worktype_id in snapshot.snapshot.issuetypes


def _layout_drifted(
    current: TmpLayout,
    desired: TmpDesiredWorkType,
    desired_field_ids: set[str],
    *,
    field_ids: dict[str, str] | None = None,
) -> bool:
    if current.owner.name != desired.name or current.owner.description != desired.description:
        return True
    if desired.avatar_id is not None and str(current.owner.avatar_id) != str(desired.avatar_id):
        return True
    # Only project-scope custom items are managed: GLOBAL custom fields
    # (custom=True, global_=True -- e.g. Team, Start date, Sprint) cannot be
    # declared by a TMP schema, so counting them as "current but not desired"
    # would report drift -- and plan a full-replacement SetLayout that strips
    # them -- on every run, forever. Same treatment as system fields.
    current_custom_ids = {i.field_id for i in current.items if i.custom and not i.global_}
    if current_custom_ids != desired_field_ids:
        return True
    mapped = field_ids or {}
    declared_order = tuple(mapped[alias] for alias in desired.field_aliases if mapped.get(alias) in desired_field_ids)
    live_order = tuple(
        item.field_id
        for item in current.items
        if item.custom and not item.global_ and item.field_id in desired_field_ids
    )
    if declared_order and live_order != declared_order:
        return True
    if desired.required_aliases is None:
        return False
    required_ids = {mapped[alias] for alias in desired.required_aliases if alias in mapped}
    wanted_system = {name.casefold() for name in desired.required_system}
    for item in current.items:
        if item.operations.get("canModifyRequired") is False:
            continue
        wanted = (
            item.field_id in required_ids
            or item.key in required_ids
            or item.key.casefold() in wanted_system
            or item.name.casefold() in wanted_system
        )
        if item.required != wanted:
            return True
    return False


def _patch_renamed_items(layout: TmpLayout, renamed: dict[str, str]) -> TmpLayout:
    """Patch layout items carrying a name renamed earlier in the same apply
    run (L26): ``tmp_set_layout`` builds a full-replacement PUT and the
    server echoes ``data.name`` back, so a pre-rename item name would
    reinstate the old display name in the layout UI."""
    if not renamed:
        return layout
    patched = tuple(
        dataclasses.replace(item, name=renamed[item.field_id]) if item.field_id in renamed else item
        for item in layout.items
    )
    return dataclasses.replace(layout, items=patched)


def plan_tmp(
    desired: TmpDesired,
    snapshot: TmpSnapshot,
    state: TmpState,
    *,
    allow_delete: bool = False,
) -> list[TmpChange]:
    """Pure: no I/O. Compares desired schema against reflected state + the
    alias->id map, returns the ops needed to reconcile them.

    A desired field with no alias->id mapping is matched against reflected
    project-scoped fields by name *and* type first: a single match is adopted
    (``AdoptField``) instead of re-created. That keeps retries idempotent when
    state was lost or a pre-per-op-persist run left an orphan behind, and it
    brings the field under management so a later ``--allow-delete`` can reach
    it. No match creates a new field; more than one match raises
    ``TmpAmbiguousFieldError`` rather than guessing.

    A tracked mapping whose id is no longer in Jira (the field was
    hand-deleted in the UI) is an equally recoverable dead end (M17): the
    alias re-binds via the same adoption scan or creates fresh, so an
    ``UpdateField`` against the stale id can no longer abort every run.

    A tracked work type whose id is gone is the same dead end: the plan
    emits ``CreateWorkType``, and apply re-adopts a same-name work type
    or creates a fresh one. ``--allow-delete`` on a dead work-type
    mapping drops only the bookkeeping.

    Deletions are opt-in (``allow_delete``, mirroring ``autogen.diff``'s same
    safety default) since TMP writes have no undo.
    """
    changes: list[TmpChange] = []
    untracked_by_name = _untracked_fields_by_name(snapshot, state)
    claimed_ids: set[str] = set()

    for alias, df in desired.fields.items():
        if alias not in state.fields:
            candidate = _adoption_candidate(df, untracked_by_name, claimed_ids)
            if candidate is None:
                changes.append(CreateField(alias))
                continue
            claimed_ids.add(candidate.id)
            changes.append(AdoptField(alias, candidate.id))
            # Adopted fields can still have drifted (renamed, options changed
            # since the orphan was created); let the normal update path fix it.
            if _field_drifted(candidate, df.options, df.name, desired_description=df.description):
                changes.append(UpdateField(alias))
            continue
        current = snapshot.snapshot.custom_fields.get(state.fields[alias])
        if current is not None and current.type_id != df.type_key:
            # A field's type cannot be edited in place; reusing the mapping
            # would edit the wrong kind of field or 400. A type change under
            # the same alias is a new field, and aliasing it to the old one
            # would silently keep the old object. Recover the same way the
            # adoption path does when the id has vanished: the user deletes
            # or renames the Jira field, then apply re-binds or creates. (M18)
            raise ConfigurationError(
                f"custom field {alias!r}: mapped Jira field {current.id!r} has type "
                f"{current.type_id!r} but the schema declares {df.type_key!r}. "
                f"Jira cannot change a field's type in place; delete or rename the "
                f"Jira field (or the schema), then re-run apply to re-bind or create."
            )
        if current is None:
            # The tracked id is gone from Jira (hand-deleted in the UI) (M17).
            # Emitting UpdateField against the stale id aborts identically on
            # every run, and --allow-delete can't reach a mapping whose id
            # Jira doesn't know either. Check for a same-name field to
            # re-bind (the adoption scan), else create fresh; either way the
            # stale mapping is overwritten at apply time.
            candidate = _adoption_candidate(df, untracked_by_name, claimed_ids)
            if candidate is None:
                changes.append(CreateField(alias))
            else:
                claimed_ids.add(candidate.id)
                changes.append(AdoptField(alias, candidate.id))
                if _field_drifted(candidate, df.options, df.name, desired_description=df.description):
                    changes.append(UpdateField(alias))
            continue
        if _field_drifted(current, df.options, df.name, desired_description=df.description):
            changes.append(UpdateField(alias))

    if allow_delete:
        for alias in state.fields:
            if alias not in desired.fields:
                if state.fields[alias] in snapshot.snapshot.custom_fields:
                    changes.append(DeleteField(alias))
                else:
                    # The mapped id is already gone from Jira: the reconciliation
                    # goal is met; only the stale bookkeeping remains. A real
                    # DELETE would abort against the dead id on every run (M17).
                    changes.append(DropFieldMapping(alias))

    for alias, dw in desired.worktypes.items():
        mapped_id = state.worktypes.get(alias)
        if mapped_id is None or not _worktype_present(snapshot, mapped_id):
            # Unmapped, or the tracked id is gone from Jira (hand-deleted).
            # SetLayout against the stale id re-reads that layout and aborts
            # every run. CreateWorkType re-adopts a same-name work type or
            # creates a fresh one, then SetLayout writes the declared fields.
            changes.append(CreateWorkType(alias))
            changes.append(SetLayout(alias))
            continue

        # If any declared field for this worktype is itself being created in
        # this same pass, its id isn't in `state` yet -- can't diff precisely,
        # so resync unconditionally rather than risk under-detecting drift.
        if any(a not in state.fields for a in dw.field_aliases):
            changes.append(SetLayout(alias))
            continue

        worktype_id = state.worktypes[alias]
        current_layout = snapshot.layouts.get(worktype_id)
        desired_field_ids = {state.fields[a] for a in dw.field_aliases}
        if current_layout is None or _layout_drifted(current_layout, dw, desired_field_ids, field_ids=state.fields):
            changes.append(SetLayout(alias))

    if allow_delete:
        for alias in state.worktypes:
            if alias not in desired.worktypes:
                if _worktype_present(snapshot, state.worktypes[alias]):
                    changes.append(DeleteWorkType(alias))
                else:
                    # The mapped id is already gone from Jira. A real DELETE
                    # would abort against the dead id on every run.
                    changes.append(DropWorkTypeMapping(alias))

    return sort_tmp_changes(changes)


async def apply_tmp_plan(
    ctx: TmpApplyContext,
    changes: list[TmpChange],
    desired: TmpDesired,
    snapshot: TmpSnapshot,
    reflected_rules: Mapping[str, AutomationRuleSnapshot] | None = None,
) -> None:
    """Execute a plan produced by ``plan_tmp``, in a safe (already-sorted) order."""
    renamed: dict[str, str] = {}  # field_id -> post-rename name (L26)
    for change in changes:
        if isinstance(change, CreateField):
            await tmp_upsert_field(ctx, desired.fields[change.alias], current_field_id=None)
        elif isinstance(change, AdoptField):
            # No wire call: the field already exists. Record the mapping and
            # checkpoint immediately, exactly like a create, so the adopted
            # field is on disk before the next op can fail.
            ctx.state.fields[change.alias] = change.field_id
            ctx.persist()
        elif isinstance(change, UpdateField):
            current_id = ctx.state.fields[change.alias]
            current = snapshot.snapshot.custom_fields.get(current_id)
            await tmp_upsert_field(
                ctx,
                desired.fields[change.alias],
                current_field_id=current_id,
                current_options=current.options if current else None,
            )
            # L26: remember the rename so the SetLayout written below (phase
            # 2) does not push the *pre-rename* item name — a stale
            # ``data.name`` the server would echo back, making the rename
            # self-defeating in the layout.
            renamed[current_id] = desired.fields[change.alias].name
        elif isinstance(change, DeleteField):
            await tmp_delete_field(ctx, change.alias)
        elif isinstance(change, DropFieldMapping):
            # No wire call: the mapped id is already absent from Jira.
            ctx.state.fields.pop(change.alias, None)
            ctx.persist()
        elif isinstance(change, CreateWorkType):
            await tmp_upsert_worktype(ctx, desired.worktypes[change.alias])
        elif isinstance(change, DeleteWorkType):
            await tmp_delete_worktype(ctx, change.alias)
        elif isinstance(change, DropWorkTypeMapping):
            # No wire call: the mapped id is already absent from Jira.
            ctx.state.worktypes.pop(change.alias, None)
            ctx.state.layout_ids.pop(change.alias, None)
            ctx.persist()
        elif isinstance(change, UpsertAutomationRule):
            await tmp_upsert_automation_rule(ctx, change, desired.automation_rules, reflected_rules or {})
        elif isinstance(change, DeleteAutomationRule):
            await tmp_delete_automation_rule(ctx, change.alias)
        elif isinstance(change, SetLayout):
            worktype_id = ctx.state.worktypes[change.alias]
            current_layout = snapshot.layouts.get(worktype_id)
            if current_layout is None:
                current_layout = await ctx.dialect.read_layout(
                    project_id=ctx.project.project_id, issuetype_id=int(worktype_id)
                )
            await tmp_set_layout(
                ctx,
                change.alias,
                desired.worktypes[change.alias],
                _patch_renamed_items(current_layout, renamed),
                snapshot=snapshot,
                desired_all=desired,
            )
