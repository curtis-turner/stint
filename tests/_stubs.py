"""Shared respx stub helpers for the Jira admin endpoints newer features read.

Kept out of conftest.py so tests import it explicitly and the mock set stays
visible at each callsite.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
import respx


def paginated(values: list[Any]) -> dict[str, Any]:
    """Single-page PageBean shape used by Jira admin endpoints."""
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def stub_project_roles_and_permission_schemes(mock: respx.MockRouter, root: str) -> None:
    """Empty stubs for the role-actor and permission-scheme reflect reads.

    - ``GET /role`` (global role map) → empty page
    - ``GET /project/{id}`` → minimal project (lead fetch)
    - ``GET /project/{id}/role`` → empty role-name → URL map
    - ``GET /project/{id}/role/{roleId}`` → role with no actors
    - ``GET /project/{id}/permissionscheme`` → the default scheme
    - ``GET /permissionscheme`` (and ``?expand=permissions``) → empty list
    """
    esc = re.escape(root)
    mock.get(f"{root}/role").mock(return_value=httpx.Response(200, json=paginated([])))
    mock.get(url__regex=rf"^{esc}/project/[^/]+$").mock(
        return_value=httpx.Response(200, json={"id": "10000", "key": "P", "name": "P"})
    )
    mock.get(url__regex=rf"^{esc}/project/[^/]+/role$").mock(return_value=httpx.Response(200, json={}))
    mock.get(url__regex=rf"^{esc}/project/[^/]+/role/[^/]+$").mock(
        return_value=httpx.Response(200, json={"actors": []})
    )
    mock.get(url__regex=rf"^{esc}/project/[^/]+/permissionscheme$").mock(
        return_value=httpx.Response(200, json={"id": "10000", "name": "Default Permission Scheme"})
    )
    mock.get(url__regex=rf"^{esc}/permissionscheme($|\?)").mock(
        return_value=httpx.Response(200, json={"permissionSchemes": []})
    )
    stub_project_components_and_versions(mock, root)
    stub_priority_and_resolution_catalogs(mock, root)
    stub_notification_schemes(mock, root)


def stub_field_context_nested_reads(mock: respx.MockRouter, root: str) -> None:
    """Empty stubs for per-field context mapping and default-value reads.

    Reflect now lists every context on a scoped custom field, then reads
    project mappings, issue-type mappings, and defaults. Tests that stub a
    field's ``/context`` listing still need these nested reads.
    """
    esc = re.escape(root)
    empty = httpx.Response(200, json=paginated([]))
    mock.get(url__regex=rf"^{esc}/field/[^/]+/context/projectmapping($|\?)").mock(return_value=empty)
    mock.get(url__regex=rf"^{esc}/field/[^/]+/context/issuetypemapping($|\?)").mock(return_value=empty)
    mock.get(url__regex=rf"^{esc}/field/[^/]+/context/defaultValues($|\?)").mock(return_value=empty)
    mock.get(url__regex=rf"^{esc}/field/[^/]+/context/defaultValue($|\?)").mock(return_value=empty)


def stub_project_components_and_versions(mock: respx.MockRouter, root: str) -> None:
    """Empty stubs for per-project component and version reflect reads."""
    esc = re.escape(root)
    empty = httpx.Response(200, json=paginated([]))
    mock.get(url__regex=rf"^{esc}/project/[^/]+/component($|\?)").mock(return_value=empty)
    mock.get(url__regex=rf"^{esc}/project/[^/]+/version($|\?)").mock(return_value=empty)
    stub_priority_and_resolution_catalogs(mock, root)


def stub_priority_and_resolution_catalogs(mock: respx.MockRouter, root: str) -> None:
    """Empty stubs for the tenant priority and resolution catalogs."""
    mock.get(f"{root}/priority").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{root}/resolution").mock(return_value=httpx.Response(200, json=[]))
    stub_notification_schemes(mock, root)


def stub_notification_schemes(mock: respx.MockRouter, root: str) -> None:
    """Empty stubs for notification-scheme reflect reads.

    - ``GET /notificationscheme`` (paginated, expand optional) → empty page
    - ``GET /notificationscheme/project`` → empty page
    """
    esc = re.escape(root)
    empty = httpx.Response(200, json=paginated([]))
    mock.get(url__regex=rf"^{esc}/notificationscheme($|\?)").mock(return_value=empty)
    mock.get(url__regex=rf"^{esc}/notificationscheme/project($|\?)").mock(return_value=empty)


def stub_workflows(mock: respx.MockRouter, root: str) -> None:
    """Empty stubs for the workflow-family reflect reads.

    - ``GET /workflows/search`` → single page, no workflows, no statuses
    - ``GET /workflowscheme`` → empty page
    - ``GET /workflowscheme/project`` → empty page (projects on the default
      scheme, which has no id)
    """
    mock.get(f"{root}/workflows/search").mock(
        return_value=httpx.Response(200, json={"values": [], "statuses": [], "isLast": True})
    )
    mock.get(f"{root}/workflowscheme").mock(return_value=httpx.Response(200, json=paginated([])))
    mock.get(f"{root}/workflowscheme/project").mock(return_value=httpx.Response(200, json=paginated([])))
    stub_priority_and_resolution_catalogs(mock, root)
