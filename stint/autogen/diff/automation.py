"""Diff automation rules."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from stint.autogen.desired import (
    DesiredAutomationRule,
    DesiredSnapshot,
)
from stint.schema.automation import (
    normalized_rule_payload,
    ref_placeholder,
    substitute_refs,
    unresolved_refs,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    AdoptAutomationRule,
    CreateAutomationRule,
    DeleteAutomationRule,
    DiffResult,
    SetAutomationRuleScope,
    SetAutomationRuleState,
    UpdateAutomationRule,
)
from stint.autogen.diff.permissions import (
    _project_role_id,
)


def _diff_automation_rules(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    member_params: dict[str, str] | None = None,
) -> None:
    """Diff declared automation rules against reflection (keyed by uuid from
    state; adoption matches an existing rule by exact name on first
    application).

    The payload comparison normalizes both sides (server-generated ids,
    timestamps, tags, and rule metadata dropped) and substitutes declared
    refs into the declared payload — a re-run with no schema change
    compares equal and reports no changes. Scope and enabled state diff
    separately (they have their own endpoints). Undeclared rules are left
    unmanaged, so adopting stint on a project with hand-built rules never
    touches them.
    """
    for alias, want in desired.automation_rules.items():
        desired_scope = _desired_scope_projects(want)
        if alias not in state.automation_rules:
            existing = next(
                (rule for rule in snapshot.automation_rules.values() if rule.name.lower() == want.name.lower()),
                None,
            )
            if existing is not None:
                r.changes.append(AdoptAutomationRule(alias=alias, name=want.name))
                if desired_scope:
                    r.changes.append(SetAutomationRuleScope(alias=alias, scope_projects=desired_scope))
                continue
            r.changes.append(
                CreateAutomationRule(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    payload=want.payload,
                    scope_projects=desired_scope,
                    refs=want.refs,
                    enabled=want.enabled,
                    is_guard=want.is_guard,
                    allowed_writers=want.allowed_writers,
                    actor=want.actor,
                )
            )
            if desired_scope:
                r.changes.append(SetAutomationRuleScope(alias=alias, scope_projects=desired_scope))
            else:
                r.warnings.append(
                    f"automation_rule {alias!r}: no project is bound to the scheme, so the "
                    f"rule is created site-scoped — bind projects to narrow it."
                )
            continue

        mapping = state.automation_rules[alias]
        actual = snapshot.automation_rules.get(mapping.id)
        if actual is None:
            r.warnings.append(
                f"automation_rule {alias!r}: state references uuid {mapping.id!r} but the rule "
                f"is not present in Jira (out-of-band delete?)"
            )
            continue
        if actual.unreadable:
            r.warnings.append(
                f"automation_rule {alias!r}: rule body for uuid {mapping.id!r} could not be "
                f"read, so the payload, state, and scope are left unchanged."
            )
            continue

        comparison = _rule_payload_comparable(want, actual, state, member_params, snapshot, desired)
        # The payload's name is dropped by the normalization (the op's name
        # parameter owns it), so a declared rename is detected here.
        name_drift = mapping.name != want.name
        # The actor is payload-level noise to the normalizer (the ops send
        # it from the declaration), so a declared actor change is invisible
        # without an explicit comparison against the reflected actor id.
        actor_drift = _actor_drift(want, actual, member_params)
        if comparison is False or name_drift or actor_drift:
            r.changes.append(
                UpdateAutomationRule(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    payload=want.payload,
                    scope_projects=desired_scope or (),
                    refs=want.refs,
                    enabled=want.enabled,
                    is_guard=want.is_guard,
                    allowed_writers=want.allowed_writers,
                    actor=want.actor,
                )
            )
        elif comparison is None:
            r.warnings.append(
                f"automation_rule {alias!r}: payload comparison skipped — a ref or the "
                f"cloudId needed to resolve the declared payload is not resolvable yet "
                f"(created in this same migration?); engine.check reports drift once it is."
            )
        if want.enabled != (actual.state != "DISABLED"):
            r.changes.append(SetAutomationRuleState(alias=alias, enabled=want.enabled))
        if desired_scope and sorted(actual.scope_apis) != _scope_apis(desired_scope, state):
            r.changes.append(SetAutomationRuleScope(alias=alias, scope_projects=desired_scope))

    if allow_delete:
        for alias in sorted(state.automation_rules):
            if alias not in desired.automation_rules:
                r.changes.append(DeleteAutomationRule(alias=alias))
    else:
        _warn_orphans(r, "automation_rule", state.automation_rules, desired.automation_rules)


def _desired_scope_projects(want: DesiredAutomationRule) -> tuple[str, ...]:
    """The declared scope as project keys (empty = site-scoped default).

    The scheme's bound projects come through ``want.scope_projects``; the
    create/scope ops resolve their Jira ids at apply, after project
    creates run. Create carries the scope too — the API refuses a create
    without it.
    """
    return tuple(want.scope_projects)


def _scope_apis(scope_projects: tuple[str, ...], state: StateFile) -> list[str]:
    """Project keys → ruleScopeARIs, from the state file's ids + cloudId.

    Callers only compare scopes when every project id and the cloudId are
    recorded (``_desired_scope_projects`` gates the greenfield path; the
    comparison path checks state coverage before calling).
    """
    cloud_id = state.cloud_id
    apis: list[str] = []
    for key in scope_projects:
        project_id = state.projects[key].id if key in state.projects else ""
        if project_id and cloud_id:
            apis.append(f"ari:cloud:jira:{cloud_id}:project/{project_id}")
    return sorted(apis)


def _actor_drift(
    want: DesiredAutomationRule,
    actual: Any,
    member_params: dict[str, str] | None,
) -> bool | None:
    """Does the reflected rule run as someone other than the declared actor?

    The declared actor (email or raw accountId) resolves through
    ``member_params`` like every other email; a rule with no declared
    actor runs as Jira's "Automation for Jira" app account, whose id is
    only resolvable live — the comparison degrades to None (skip) there,
    and the apply-time resolution stays authoritative either way.

    The comparison is explicit because the payload normalizer drops
    ``actor`` (the ops send it from the declaration): without this check a
    declared actor change produced "no changes" and only a hand-written
    migration could re-send it.
    """
    if want.actor is None:
        return None
    declared = want.actor
    if "@" in declared:
        resolved = (member_params or {}).get(declared)
        if not resolved:
            return None  # email not resolvable offline: skip, like group ids
    else:
        resolved = declared
    reflected_actor = (actual.payload or {}).get("actor") or {}
    reflected_id = str(reflected_actor.get("actor", "") or "") if isinstance(reflected_actor, dict) else ""
    if not reflected_id:
        return None  # nothing reflected to compare against
    return resolved != reflected_id


def _rule_payload_comparable(
    want: DesiredAutomationRule,
    actual: Any,
    state: StateFile,
    member_params: dict[str, str] | None,
    snapshot: Snapshot,
    desired: DesiredSnapshot | None = None,
) -> bool | None:
    """Three-way payload comparison (True equal / False drift / None unknown).

    None when a ref cannot be resolved offline (a custom-field alias not yet
    in state, an email absent from ``member_params``, a group name — group
    ids need a live lookup): the apply-time resolution is authoritative, the
    diff degrades to a skip warning like the workflow restrict comparison.
    """
    resolved = _diff_resolve_refs(want.refs, state, member_params, snapshot, desired)
    mapping_refs = state.automation_rules[want.alias].refs if want.alias in state.automation_rules else {}
    if resolved is None and mapping_refs:
        # Fall back to the refs a previous apply resolved (recorded in
        # state, like role actors): a re-diff stays idempotent without
        # re-resolving emails/roles. A group ref forces this fallback, so
        # overlay any user ref the caller has already resolved — otherwise
        # a declared email change stays hidden behind the recorded accountId.
        resolved = {
            ref_placeholder(kind, ref_name): mapping_refs[ref_name]
            for ref_name, kind, _declared in want.refs
            if mapping_refs.get(ref_name)
        }
        for ref_name, kind, declared in want.refs:
            if kind != "user":
                continue
            user_id = (member_params or {}).get(declared)
            if user_id is None and "@" not in declared:
                user_id = declared
            if user_id is not None:
                resolved[ref_placeholder(kind, ref_name)] = user_id
    if resolved is None:
        return None
    declared = substitute_refs(json.loads(json.dumps(want.payload)), resolved)
    if unresolved_refs(declared):
        return None
    if normalized_rule_payload(declared, is_guard=want.is_guard) != normalized_rule_payload(
        actual.payload, is_guard=want.is_guard
    ):
        return False
    return True


def _diff_resolve_refs(
    refs: tuple[tuple[str, str, str], ...],
    state: StateFile,
    member_params: dict[str, str] | None,
    snapshot: Snapshot,
    desired: DesiredSnapshot | None = None,
) -> dict[str, str] | None:
    """Resolve declared refs to substitution values for the diff, or None.

    Fields resolve through state (aliases -> customfield ids), users through
    ``member_params`` (pre-resolved emails; raw accountIds pass through),
    roles through the reflected global role map. Groups are not resolvable
    offline (ids come from a live lookup) and force the None verdict.
    """
    out: dict[str, str] = {}
    for ref_name, kind, declared in refs:
        placeholder = ref_placeholder(kind, ref_name)
        if kind == "field":
            field_mapping = state.custom_fields.get(declared)
            if field_mapping is None:
                return None
            out[placeholder] = field_mapping.id
        elif kind == "system":
            out[placeholder] = declared
        elif kind == "user":
            resolved = (member_params or {}).get(declared)
            if resolved is None and "@" not in declared:
                resolved = declared
            if resolved is None:
                return None
            out[placeholder] = resolved
        elif kind == "role":
            resolved = _project_role_id(snapshot, declared, desired=desired, state=state)
            if resolved is None:
                return None
            out[placeholder] = resolved
        else:  # group: ids need a live lookup
            return None
    return out


__all__ = [
    "_actor_drift",
    "_desired_scope_projects",
    "_diff_automation_rules",
    "_diff_resolve_refs",
    "_rule_payload_comparable",
    "_scope_apis",
]
