"""Typed Jira holder kinds for permission grants, security members, and restricts.

Jira spells the same holder several ways (``projectRole``, ``projectrole``,
``ApplicationRole``). Comparisons go through ``HolderKind`` so a case miss
cannot treat a live grant as a different holder.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

HolderType = Literal[
    "user",
    "group",
    "projectRole",
    "applicationRole",
    "reporter",
    "assignee",
    "projectLead",
    "permission",
    "anyone",
]


class HolderKind(StrEnum):
    """Canonical Jira ``holder.type`` values stint compares."""

    USER = "user"
    GROUP = "group"
    PROJECT_ROLE = "projectRole"
    APPLICATION_ROLE = "applicationRole"
    REPORTER = "reporter"
    ASSIGNEE = "assignee"
    PROJECT_LEAD = "projectLead"
    PERMISSION = "permission"
    ANYONE = "anyone"


_KIND_BY_FOLD: dict[str, HolderKind] = {kind.value.casefold(): kind for kind in HolderKind}

# Security-level members the schema can declare. ``permission`` and
# ``anyone`` are grant/lockout kinds, not security holders.
SECURITY_HOLDER_KINDS: frozenset[HolderKind] = frozenset(
    {
        HolderKind.USER,
        HolderKind.GROUP,
        HolderKind.PROJECT_ROLE,
        HolderKind.APPLICATION_ROLE,
        HolderKind.REPORTER,
        HolderKind.ASSIGNEE,
        HolderKind.PROJECT_LEAD,
    }
)


def canonical_holder_kind(raw: str) -> HolderKind | None:
    """Map a declared or reflected holder type to its canonical kind.

    Returns None for types the schema cannot round-trip (``groupCustomField``,
    ``userCustomField``, and anything else).
    """
    return _KIND_BY_FOLD.get(raw.strip().casefold())


def holder_kind_key(raw: str) -> str:
    """Comparison key for a holder type.

    Known kinds become the canonical wire value (``projectRole``). Unknown
    types casefold so two spellings of an unmanaged holder still match.
    """
    kind = canonical_holder_kind(raw)
    if kind is not None:
        return kind.value
    return raw.strip().casefold()


def is_holder_kind(raw: str, kind: HolderKind) -> bool:
    """Whether ``raw`` names ``kind``, ignoring case and surrounding space."""
    return canonical_holder_kind(raw) is kind
