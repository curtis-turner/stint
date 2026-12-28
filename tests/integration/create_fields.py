"""Helpers that fill required Jira create fields for the live issue round-trip."""

from __future__ import annotations

from typing import Any

import pytest

from stint.engine import Engine

_SKIP_REQUIRED = frozenset({"project", "issuetype", "summary", "reporter", ""})


def default_create_value(field: dict[str, Any]) -> Any | None:
    """A Jira create value for a required field, or None if we cannot invent one."""
    allowed = field.get("allowedValues")
    if isinstance(allowed, list) and allowed:
        first = allowed[0]
        if isinstance(first, dict):
            if first.get("id") is not None:
                return {"id": str(first["id"])}
            if first.get("value") is not None:
                return {"value": first["value"]}
            if first.get("name") is not None:
                return {"name": first["name"]}
    schema = field.get("schema")
    typ = schema.get("type") if isinstance(schema, dict) else None
    if typ == "string":
        return "stint integration"
    if typ == "number":
        return 1
    if typ == "array":
        return []
    return None


async def required_create_fields(engine: Engine, project_key: str, issue_type_id: str) -> dict[str, Any]:
    """Fill required create fields other than project, issuetype, summary, and reporter."""
    filled: dict[str, Any] = {}
    start = 0
    while True:
        page = await engine.client.get_json(
            f"/rest/api/3/issue/createmeta/{project_key}/issuetypes/{issue_type_id}",
            params={"startAt": start, "maxResults": 50},
        )
        if not isinstance(page, dict):
            pytest.skip("createmeta returned a non-object payload")
        entries = page.get("fields")
        if not isinstance(entries, list):
            pytest.skip("createmeta returned no fields list")
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("required"):
                continue
            key = str(entry.get("key") or entry.get("fieldId") or "")
            if key in _SKIP_REQUIRED:
                continue
            value = default_create_value(entry)
            if value is None:
                pytest.skip(f"cannot auto-fill required create field {key}")
            filled[key] = value
        start += len(entries)
        total = int(page.get("total") or 0)
        if not entries or start >= total:
            return filled
