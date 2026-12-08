"""Guard-actor precheck for the team-managed apply path (least-privilege plan, option a).

``stint check`` refuses team-managed projects, so nothing verified the
guard actor's permissions before ``stint apply`` created the rules — and
a guard whose actor cannot reach the issues is a silent no-op the rule
API reports as healthy (measured live 2026-12-01, both failure modes
surfaced only in the rule's audit log). This precheck runs inside the
apply flow (plan, ``--dry-run``, and the real apply) and verifies, per
declared guard, the same permission set the company-managed runtime
check (``engine.check``) verifies:

- ``BROWSE_PROJECTS`` / ``EDIT_ISSUES`` — the actor must see and edit the
  issues it is supposed to revert; without them the guard never fires.
- ``ADMINISTER_PROJECTS`` — the generated restore runs with
  notifications off, and Jira only lets a project admin suppress them;
  without it every revert pages the watchers.

Issue-level security is NOT checked: team-managed projects cannot carry
issue security levels.

The read is ``POST /permissions/check`` for ANOTHER account; it is
usable only by a caller holding the ``ADMINISTER`` global permission.
When it is not usable, the finding degrades to "could not be verified"
and does not block the apply (the caller may not be an admin — the rule
API's own probe in the rule cores still gates the write). Probed live
2026-12-07 (see notes/automation_api_research.md): the endpoint works
for team-managed projects and accepts the "Automation for Jira" app
account on both project styles.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from stint.exceptions import ConfigurationError, StintError

# The permission set the company-managed guard check verifies; the
# team-managed apply precheck reuses it verbatim (plan item 1).
GUARD_ACTOR_PERMISSIONS = ("BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS")


@dataclass(frozen=True)
class GuardActorFinding:
    """One guard-actor precheck verdict, ready to print."""

    severity: str  # "ok" | "warning" | "error" | "unverified" | "unresolvable"
    message: str


async def precheck_guard_actors(
    dialect: Any,
    project_id: str,
    guards: Iterable[Any],
) -> list[GuardActorFinding]:
    """Can each declared guard's actor actually reach the bound project?

    ``guards`` are the ``DesiredAutomationRule`` records a team-managed
    apply is about to create or update (``is_guard=True``; a multi-field
    guard is several records sharing one actor, deduped here — one
    permission read per distinct actor, one finding per verdict).
    Resolution of a declared actor that cannot be resolved degrades to
    an "unresolvable" note, never a crash: apply is gated by the rule
    cores' own probes, this check adds the actor-visibility verdict the
    rule API cannot report.
    """
    findings: list[GuardActorFinding] = []
    aliases_by_actor: dict[str, list[str]] = defaultdict(list)
    unresolvable: list[tuple[str, str]] = []  # (alias, reason)
    for rule in guards:
        alias = rule.alias
        if rule.actor:
            try:
                actor_id = await dialect.resolve_user(rule.actor)
            except (ConfigurationError, StintError) as exc:
                unresolvable.append((alias, str(exc)))
                continue
        else:
            try:
                actor_id = await dialect.find_automation_actor_id()
            except StintError as exc:
                unresolvable.append((alias, str(exc)))
                continue
        aliases_by_actor[actor_id].append(alias)

    perms_by_actor: dict[str, dict[str, bool] | None] = {}
    for actor_id in aliases_by_actor:
        perms_by_actor[actor_id] = await dialect.user_project_permissions(
            actor_id, project_id, list(GUARD_ACTOR_PERMISSIONS)
        )

    for alias, reason in unresolvable:
        findings.append(
            GuardActorFinding(
                "unresolvable",
                f"guard {alias!r}: cannot resolve the rule actor ({reason}) — the actor's "
                f"permissions could not be verified before applying.",
            )
        )
    for actor_id, aliases in aliases_by_actor.items():
        names = ", ".join(repr(a) for a in aliases)
        perms = perms_by_actor[actor_id]
        if perms is None:
            findings.append(
                GuardActorFinding(
                    "unverified",
                    f"guard(s) {names}: actor ({actor_id}) permissions could not be verified — "
                    f"POST /permissions/check needs the ADMINISTER global permission. "
                    f"Verify manually or re-run as an admin.",
                )
            )
            continue
        missing = [key for key in GUARD_ACTOR_PERMISSIONS if not perms.get(key)]
        browse_edit = [m for m in missing if m in ("BROWSE_PROJECTS", "EDIT_ISSUES")]
        if browse_edit:
            findings.append(
                GuardActorFinding(
                    "error",
                    f"guard(s) {names}: actor ({actor_id}) lacks {browse_edit} on the project — "
                    f"it cannot see or edit the issues, so the guard never restores. Give the "
                    f"actor those project permissions, or pass --allow-lockout to force the apply.",
                )
            )
        elif "ADMINISTER_PROJECTS" in missing:
            findings.append(
                GuardActorFinding(
                    "warning",
                    f"guard(s) {names}: actor ({actor_id}) lacks ADMINISTER_PROJECTS — the "
                    f"generated restore runs with notifications off, and Jira only lets a "
                    f"project admin suppress them, so every revert pages the watchers. Give "
                    f"the actor project admin or accept the notifications.",
                )
            )
        else:
            findings.append(
                GuardActorFinding(
                    "ok",
                    f"guard(s) {names}: actor ({actor_id}) holds BROWSE_PROJECTS, EDIT_ISSUES "
                    f"and ADMINISTER_PROJECTS on the project.",
                )
            )
    return findings
