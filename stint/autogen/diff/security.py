"""Diff issue security schemes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    AddSecurityLevel,
    AddSecurityLevelMember,
    ClearDefaultSecurityLevel,
    CreateIssueSecurityScheme,
    DeleteIssueSecurityScheme,
    DiffResult,
    RemoveSecurityLevel,
    RemoveSecurityLevelMember,
    SetDefaultSecurityLevel,
    UpdateIssueSecurityScheme,
    UpdateSecurityLevel,
)
from stint.autogen.diff.permissions import (
    _project_role_id,
)
from stint.holders import HolderKind, holder_kind_key, is_holder_kind


# ── Issue security schemes ───────────────────────────────────────────
def _diff_security_schemes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    member_params: dict[str, str] | None = None,
) -> None:
    for alias, want in desired.security_schemes.items():
        if want.project is not None and want.project not in desired.projects:
            r.warnings.append(
                f"security_scheme {alias!r}: link target project {want.project!r} "
                f"is not a declared Project key; the associate op will fail until "
                f"the schema declares it (Project alias is authoritative)."
            )
        if alias not in state.security_schemes:
            r.changes.append(
                CreateIssueSecurityScheme(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    levels=tuple((lv.alias, lv.name, lv.description) for lv in want.levels),
                    default_level=want.default_level,
                )
            )
            # The create endpoint takes no member list (emails resolve
            # per-member at apply time), so declared members ride along as
            # phase-45 AddSecurityLevelMember ops: after the create captures
            # level ids (42), before the project binding (62). Without these,
            # the first migration creates member-less levels — a project whose
            # default level has no members hides every new issue from
            # everyone, including the creating token, until a second
            # revision/upgrade runs.
            for level in want.levels:
                for member in level.members:
                    r.changes.append(
                        AddSecurityLevelMember(
                            scheme_alias=alias,
                            level_alias=level.alias,
                            member_type=member.type,
                            member_value=member.value,
                        )
                    )
            # The binding for an existing project fires on the project side
            # (`_diff_projects` → _maybe_emit_set_scheme), which covers both
            # a pending scheme (phase-ordered create → bind) and a drifted
            # one; a newly-created project binds on its own create path.
            continue
        mapping = state.security_schemes[alias]
        actual = snapshot.security_schemes.get(mapping.id)
        if actual is None:
            r.warnings.append(
                f"security_scheme {alias!r}: state references id {mapping.id!r} "
                f"but it's not present in Jira (out-of-band delete?)"
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(UpdateIssueSecurityScheme(alias=alias, name=name_change, description=desc_change))
        # Level diff. Adds are always emitted. Removals (a level the schema
        # dropped, a member the schema dropped) are destructive and follow
        # the permission-grant rule: warn unless allow_delete, then emit.
        # Holder types the schema cannot declare are never removed.
        actual_by_id = {lv.id: lv for lv in actual.levels}
        actual_by_name = {lv.name: lv for lv in actual.levels}
        matched_ids: set[str] = set()
        for level in want.levels:
            want_id = mapping.level_ids.get(level.alias)
            found = actual_by_id.get(want_id) if want_id else None
            if found is None:
                # State has no stored id (fresh create) or it drifted: match
                # by name, which Jira keeps unique within a scheme.
                found = actual_by_name.get(level.name)
            if found is None:
                r.changes.append(
                    AddSecurityLevel(
                        scheme_alias=alias,
                        level_alias=level.alias,
                        level_name=level.name,
                        description=level.description,
                        is_default=level.is_default,
                    )
                )
                continue
            matched_ids.add(found.id)
            name_change = level.name if found.name != level.name else None
            desc_change = level.description if found.description != level.description else None
            if name_change is not None or desc_change is not None:
                r.changes.append(
                    UpdateSecurityLevel(
                        scheme_alias=alias,
                        level_alias=level.alias,
                        name=name_change,
                        description=desc_change,
                    )
                )
            _diff_security_level_members(
                r,
                scheme_alias=alias,
                level_alias=level.alias,
                level_name=found.name,
                declared=level.members,
                live=found.members,
                allow_delete=allow_delete,
                member_params=member_params,
                snapshot=snapshot,
                desired=desired,
                state=state,
            )
        project_keys = tuple(
            sorted(
                proj.key
                for proj in snapshot.projects.values()
                if proj.issue_security_scheme_id == mapping.id and proj.key
            )
        )
        alias_by_level_id = {level_id: level_alias for level_alias, level_id in mapping.level_ids.items()}
        for live in actual.levels:
            if live.id in matched_ids:
                continue
            state_alias = alias_by_level_id.get(live.id)
            replace_with = _security_level_replacement(want.level_replacements, live, state_alias)
            if allow_delete:
                r.changes.append(
                    RemoveSecurityLevel(
                        scheme_alias=alias,
                        level_alias=state_alias or live.name,
                        level_id=live.id,
                        level_name=live.name,
                        replace_with=replace_with,
                        project_keys=project_keys,
                    )
                )
                if not replace_with:
                    r.warnings.append(
                        f"security_scheme {alias!r}: removing level {live.name!r} ({live.id}) "
                        f"with no level_replacements entry. Apply deletes it only when no issue "
                        f"uses it; otherwise the migration fails. Set "
                        f"level_replacements[{live.name!r}] to a remaining level so issues move."
                    )
            else:
                r.warnings.append(
                    f"security_scheme {alias!r}: level {live.name!r} ({live.id}) is in Jira but "
                    f"not in the schema. Re-run with --allow-delete to remove it. If issues use "
                    f"it, set level_replacements[{live.name!r}] to a remaining level so they move "
                    f"instead of blocking the delete."
                )
        # Default-level drift on an existing scheme.
        _diff_security_default_level(r, want, actual, mapping)

    if allow_delete:
        for alias in sorted(state.security_schemes):
            if alias not in desired.security_schemes:
                r.changes.append(DeleteIssueSecurityScheme(alias=alias))
    else:
        _warn_orphans(r, "security_scheme", state.security_schemes, desired.security_schemes)


def _security_level_replacement(replacements: Mapping[str, str], live: Any, state_alias: str | None) -> str:
    """Remaining-level designation for a live level the schema dropped."""
    if not replacements:
        return ""
    lowered = {key.lower(): value for key, value in replacements.items()}
    for key in (state_alias, getattr(live, "name", ""), getattr(live, "id", "")):
        if not key:
            continue
        if key in replacements:
            return replacements[key]
        found = lowered.get(key.lower())
        if found:
            return found
    return ""


def _resolve_declared_security_member(
    member: Any,
    member_params: dict[str, str] | None,
    snapshot: Snapshot,
    desired: DesiredSnapshot | None = None,
    state: StateFile | None = None,
) -> tuple[str, str, bool]:
    """Return ``(canonical type, resolved parameter, resolved)``.

    ``resolved`` is False when a user email or project-role name could not
    be turned into the form reflection carries. Shrink must not remove live
    members of that type in that case: the declared holder might be the
    live one, and a wrong remove strips access the schema meant to keep.
    """
    from stint.schema.security import canonical_security_member_type

    canonical = canonical_security_member_type(member.type) or member.type
    value = member.value
    if is_holder_kind(canonical, HolderKind.USER) and "@" in value:
        resolved = (member_params or {}).get(value)
        if not resolved:
            return canonical, value, False
        return canonical, resolved, True
    if is_holder_kind(canonical, HolderKind.PROJECT_ROLE) and value:
        role_id = _project_role_id(snapshot, value, desired=desired, state=state)
        if not role_id:
            return canonical, value, False
        return canonical, role_id, True
    return canonical, value, True


def _diff_security_level_members(
    r: DiffResult,
    *,
    scheme_alias: str,
    level_alias: str,
    level_name: str,
    declared: Any,
    live: Any,
    allow_delete: bool,
    member_params: dict[str, str] | None,
    snapshot: Snapshot,
    desired: DesiredSnapshot | None = None,
    state: StateFile | None = None,
) -> None:
    """Add missing declared members; remove extra managed members.

    Comparison is on ``(type, parameter)``, the pair Jira's "already exists"
    dedupe keys on. A parameter-only match lets a ``projectRoles`` member
    mask a declared user. Presence is decided from the live level, not from
    ``member_values`` recorded in state.
    """
    from stint.schema.security import canonical_security_member_type

    declared_keys: set[tuple[str, str]] = set()
    unresolved_types: set[str] = set()
    for member in declared:
        canonical, parameter, resolved = _resolve_declared_security_member(
            member, member_params, snapshot, desired, state
        )
        if not resolved:
            unresolved_types.add(canonical)
            r.warnings.append(
                f"security_scheme {scheme_alias!r}: level {level_name!r} member "
                f"{canonical} {member.value!r} could not be resolved, so live {canonical} "
                f"members are not removed (a wrong remove would strip the wrong holder)."
            )
        else:
            declared_keys.add((holder_kind_key(canonical), parameter))
        live_keys = {(m.parameter, holder_kind_key(canonical_security_member_type(m.type) or m.type)) for m in live}
        if (parameter, holder_kind_key(canonical)) in live_keys or (
            member.value,
            holder_kind_key(canonical),
        ) in live_keys:
            continue
        r.changes.append(
            AddSecurityLevelMember(
                scheme_alias=scheme_alias,
                level_alias=level_alias,
                member_type=canonical,
                member_value=member.value,
            )
        )

    for member in live:
        canonical = canonical_security_member_type(member.type)
        if canonical is None:
            r.warnings.append(
                f"security_scheme {scheme_alias!r}: level {level_name!r} member type "
                f"{member.type!r} ({member.parameter!r}) is not declarable "
                f"(custom-field holders and unknown types stay). Left in place."
            )
            continue
        if (holder_kind_key(canonical), member.parameter) in declared_keys:
            continue
        if canonical in unresolved_types:
            continue
        if allow_delete:
            r.changes.append(
                RemoveSecurityLevelMember(
                    scheme_alias=scheme_alias,
                    level_alias=level_alias,
                    member_type=canonical,
                    member_value=member.parameter,
                    member_id=member.id,
                )
            )
        else:
            shown = member.parameter or canonical
            r.warnings.append(
                f"security_scheme {scheme_alias!r}: level {level_name!r} member "
                f"{canonical} {shown!r} is in Jira but not in the schema. "
                f"Re-run with --allow-delete to remove it."
            )


def _diff_security_default_level(
    r: DiffResult,
    want: Any,
    actual: Any,
    mapping: Any,
) -> None:
    """Emit Set/ClearDefaultSecurityLevel when the default drifts.

    The desired designation resolves through stored level ids first (exact
    once-applied reality), then through the reflected scheme's level names —
    a fresh scheme's ids aren't in state until the create op captures them,
    and name matching (unique per scheme) substitutes safely.

    ``default_level=None`` means "no default": new issues get no security
    level and are visible to anyone who can browse the project. A live
    default left behind from an earlier schema (or set in the Jira UI) must
    be cleared explicitly — leaving it makes every issue the data plane
    creates invisible to JQL and to ``GET /issue`` (live tenant, 2026-11).
    """
    if not actual.levels:
        return
    if want.default_level is None:
        if actual.default_security_level_id is not None:
            r.changes.append(ClearDefaultSecurityLevel(scheme_alias=want.alias))
        return
    want_level_id = mapping.level_ids.get(want.default_level)
    if want_level_id is None:
        match = next((lv for lv in actual.levels if lv.name.lower() == want.default_level.lower()), None)
        want_level_id = match.id if match else None
    if not want_level_id or actual.default_security_level_id == want_level_id:
        return
    r.changes.append(SetDefaultSecurityLevel(scheme_alias=want.alias, level_alias=want.default_level))


__all__ = [
    "_diff_security_default_level",
    "_diff_security_level_members",
    "_diff_security_schemes",
    "_resolve_declared_security_member",
    "_security_level_replacement",
]
