"""Tenant-global priority and resolution catalogs."""

from __future__ import annotations

from typing import Any, TypeVar

from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.exceptions import ReflectionError
from stint.state.snapshot import PrioritySnapshot, ResolutionSnapshot

_CatalogSnapshot = TypeVar("_CatalogSnapshot", PrioritySnapshot, ResolutionSnapshot)


def _parse_named_catalog(
    raw: Any,
    *,
    path: str,
    snapshot_cls: type[_CatalogSnapshot],
) -> dict[str, _CatalogSnapshot]:
    if not isinstance(raw, list):
        raise ReflectionError(f"{path} returned non-list: {type(raw)}")
    result: dict[str, _CatalogSnapshot] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        item_id = str(entry.get("id") or "")
        name = str(entry.get("name") or "")
        if not item_id or not name:
            continue
        result[item_id] = snapshot_cls(
            id=item_id,
            name=name,
            description=str(entry.get("description") or ""),
        )
    return result


class CatalogsMixin(CloudDialectBase):
    """Mixin: read-only priority and resolution catalogs."""

    async def reflect_priorities(self) -> dict[str, PrioritySnapshot]:
        """``GET /rest/api/3/priority`` — the tenant priority catalog."""
        path = f"{self.api_root}/priority"
        raw = await self.client.get_json(path)
        return _parse_named_catalog(raw, path=path, snapshot_cls=PrioritySnapshot)

    async def reflect_resolutions(self) -> dict[str, ResolutionSnapshot]:
        """``GET /rest/api/3/resolution`` — the tenant resolution catalog."""
        path = f"{self.api_root}/resolution"
        raw = await self.client.get_json(path)
        return _parse_named_catalog(raw, path=path, snapshot_cls=ResolutionSnapshot)
