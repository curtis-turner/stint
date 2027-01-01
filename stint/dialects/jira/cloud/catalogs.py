"""Tenant-global priority and resolution catalogs."""

from __future__ import annotations

from typing import Any, TypeVar

from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import _body, _expect_id
from stint.exceptions import ReflectionError
from stint.schema.priorities import DEFAULT_PRIORITY_STATUS_COLOR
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
        kwargs: dict[str, str] = {
            "id": item_id,
            "name": name,
            "description": str(entry.get("description") or ""),
        }
        if snapshot_cls is PrioritySnapshot:
            kwargs["status_color"] = str(entry.get("statusColor") or "")
        result[item_id] = snapshot_cls(**kwargs)
    return result


def _named_catalog_payload(payload: Any, *, path: str) -> tuple[str, str, str]:
    if not isinstance(payload, dict):
        raise ReflectionError(f"{path} returned {type(payload).__name__}")
    return (
        str(payload.get("name") or ""),
        str(payload.get("description") or ""),
        str(payload.get("statusColor") or ""),
    )


class CatalogsMixin(CloudDialectBase):
    """Mixin: priority and resolution catalog reads and writes."""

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

    async def _system_priority_avatar_id(self) -> int:
        """First system priority avatar. Cloud create requires ``avatarId`` or ``iconUrl``."""
        path = f"{self.api_root}/avatar/priority/system"
        raw = await self.client.get_json(path)
        if not isinstance(raw, dict):
            raise ReflectionError(f"{path} returned {type(raw).__name__}")
        system = raw.get("system")
        if not isinstance(system, list):
            raise ReflectionError(f"{path} returned no system avatar list")
        for entry in system:
            if not isinstance(entry, dict):
                continue
            avatar_id = str(entry.get("id") or "")
            if avatar_id.isdigit():
                return int(avatar_id)
        raise ReflectionError(f"{path} returned no system priority avatar")

    async def create_priority(self, *, name: str, description: str = "", status_color: str = "") -> str:
        """``POST /rest/api/3/priority``. Cloud requires ``statusColor`` and an avatar."""
        path = f"{self.api_root}/priority"
        body: dict[str, str | int] = {
            "name": name,
            "statusColor": status_color or DEFAULT_PRIORITY_STATUS_COLOR,
            "avatarId": await self._system_priority_avatar_id(),
        }
        if description:
            body["description"] = description
        result = await self.client.post_json(path, json=body)
        return _expect_id(result, f"POST {path}")

    async def update_priority(
        self,
        priority_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        status_color: str | None = None,
    ) -> None:
        """``PUT /rest/api/3/priority/{id}``. At least one field is sent."""
        body = _body(name=name, description=description, statusColor=status_color)
        if not body:
            return
        await self.client.put_json(f"{self.api_root}/priority/{priority_id}", json=body)

    async def get_priority(self, priority_id: str) -> tuple[str, str, str]:
        """``(name, description, status_color)`` for one priority."""
        path = f"{self.api_root}/priority/{priority_id}"
        payload = await self.client.get_json(path)
        return _named_catalog_payload(payload, path=path)

    async def create_resolution(self, *, name: str, description: str = "") -> str:
        """``POST /rest/api/3/resolution``."""
        path = f"{self.api_root}/resolution"
        body: dict[str, str] = {"name": name}
        if description:
            body["description"] = description
        result = await self.client.post_json(path, json=body)
        return _expect_id(result, f"POST {path}")

    async def update_resolution(
        self,
        resolution_id: str,
        *,
        name: str,
        description: str | None = None,
    ) -> None:
        """``PUT /rest/api/3/resolution/{id}``. Cloud requires ``name``."""
        body = _body(name=name, description=description)
        await self.client.put_json(f"{self.api_root}/resolution/{resolution_id}", json=body)

    async def get_resolution(self, resolution_id: str) -> tuple[str, str]:
        """``(name, description)`` for one resolution."""
        path = f"{self.api_root}/resolution/{resolution_id}"
        payload = await self.client.get_json(path)
        name, description, _color = _named_catalog_payload(payload, path=path)
        return name, description
