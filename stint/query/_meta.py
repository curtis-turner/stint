"""Shared Pydantic field-info lookup for the query plane.

``Annotated[T, <CustomField instance>]`` carries the custom-field declaration
in the attribute's metadata; every consumer (payload emission, hydration,
JQL compilation, session user resolution) needs the same lookup, so it lives
here once instead of being re-copied per module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from stint.fields import CustomField


def custom_field_meta(field_info: Any) -> CustomField | None:
    """The ``CustomField`` instance declared in ``Annotated[T, cf]`` metadata."""
    from stint.fields import CustomField

    return next(
        (m for m in field_info.metadata if isinstance(m, CustomField)),
        None,
    )
