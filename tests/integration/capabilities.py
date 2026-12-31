"""Probe which schema-plane surfaces this Jira tenant can support.

Live tests start from the richest throwaway schema the probes allow, then
drop a surface if autogenerate/upgrade still cannot apply it. Limits are
recorded as warnings so CI logs show what the tenant refused.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, replace
from typing import Any

from stint.engine import Engine
from stint.exceptions import PermissionError, StintError, TransportError


@dataclass(frozen=True)
class CmpFeatures:
    """Optional company-managed surfaces for one throwaway schema."""

    extra_fields: bool = True
    workflow: bool = True
    permissions: bool = True
    security: bool = True
    roles: bool = True
    automation: bool = True

    def drop(self, name: str) -> CmpFeatures:
        """Return a copy with one optional surface turned off."""
        return replace(self, **{name: False})

    def enabled(self) -> tuple[str, ...]:
        """Names of optional surfaces this schema still declares."""
        return tuple(name for name in DROP_ORDER if getattr(self, name))


DROP_ORDER = ("security", "automation", "roles", "workflow", "permissions", "extra_fields")

_SURFACE_MARKERS = (
    ("issuesecurity", "security"),
    ("securityscheme", "security"),
    ("automation", "automation"),
    ("/rest/api/3/role", "roles"),
    ("workflows/create", "workflow"),
    ("workflowscheme", "workflow"),
    ("permissionscheme", "permissions"),
    ("customfield", "extra_fields"),
)


def note_limit(message: str) -> None:
    """Record a tenant or plan limit without failing the live suite."""
    warnings.warn(f"LIVE LIMIT: {message}", stacklevel=2)
    print(f"LIVE LIMIT: {message}", flush=True)


def cli_error_excerpt(text: str, *, limit: int = 1200) -> str:
    """Keep Jira ERROR lines so a LIVE LIMIT is not just a leading warning."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("ERROR:") or line.lower().startswith("error:"):
            lines.append(line)
    excerpt = " | ".join(lines) if lines else text.strip()
    return excerpt[:limit]


def surface_from_error(error: str, features: CmpFeatures) -> str | None:
    """Name the optional surface a CLI/Jira error is about, if it is still on."""
    lowered = error.lower()
    for marker, name in _SURFACE_MARKERS:
        if marker in lowered and getattr(features, name):
            return name
    return None


def next_features(features: CmpFeatures, error: str) -> CmpFeatures | None:
    """Drop the surface the error names, otherwise the next remaining one."""
    named = surface_from_error(error, features)
    if named is not None:
        return features.drop(named)
    enabled = features.enabled()
    if not enabled:
        return None
    return features.drop(enabled[0])


def feature_ladder(start: CmpFeatures) -> list[CmpFeatures]:
    """Richest schema first, then drop one optional surface at a time."""
    current = start
    ladder = [current]
    for name in DROP_ORDER:
        if getattr(current, name):
            current = current.drop(name)
            ladder.append(current)
    return ladder


async def probe_cmp_features(engine: Engine) -> CmpFeatures:
    """Read-only probes for surfaces that depend on plan or admin rights."""
    security = await _can_read(engine, "/rest/api/3/issuesecurityschemes")
    if not security:
        note_limit("issue security schemes are not readable on this tenant or plan")
    automation = await _can_manage_rules(engine)
    if not automation:
        note_limit("automation rule management is not available to this account")
    roles = await _can_read(engine, "/rest/api/3/role")
    if not roles:
        note_limit("project roles are not readable on this tenant")
    return CmpFeatures(security=security, automation=automation, roles=roles)


async def probe_tmp_automation(engine: Engine) -> bool:
    """True when the account can manage automation rules for a TMP guard."""
    available = await _can_manage_rules(engine)
    if not available:
        note_limit("team-managed automation is not available to this account")
    return available


async def _can_read(engine: Any, path: str) -> bool:
    try:
        await engine.client.get_json(path)
    except TransportError as exc:
        if exc.status_code == 429:
            raise
        return False
    except (PermissionError, StintError):
        return False
    return True


async def _can_manage_rules(engine: Any) -> bool:
    probe = getattr(engine.dialect, "probe_rule_management", None)
    if probe is None:
        return False
    try:
        await probe()
    except TransportError as exc:
        if exc.status_code == 429:
            raise
        return False
    except (PermissionError, StintError):
        return False
    return True
