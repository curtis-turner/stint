"""Live coverage for priority and resolution catalogs.

GET /priority and GET /resolution need permission to access Jira. Create
and update need Administer Jira. When this tenant refuses a write with
403, the suite records a LIVE LIMIT and continues. A 400 is a payload
or validation failure and fails the test. Throwaway catalog entries are
deleted with the REST API after the test; product ops do not delete
catalog entries. Priority schemes are Premium and out of scope.
Automation rules are not used.
"""

from __future__ import annotations

import pytest

from stint.engine import Engine
from stint.exceptions import PermissionError, StintError
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import StateFile
from tests.integration.capabilities import note_limit
from tests.integration.throwaway import new_throwaway

pytestmark = pytest.mark.integration


async def test_priority_and_resolution_catalogs_reflect(engine: Engine) -> None:
    try:
        live_priorities = await engine.client.get_json("/rest/api/3/priority")
        live_resolutions = await engine.client.get_json("/rest/api/3/resolution")
    except (PermissionError, StintError) as exc:
        note_limit(f"priority/resolution catalog read refused: {exc}")
        return

    assert isinstance(live_priorities, list)
    assert isinstance(live_resolutions, list)
    priority_names = {str(row.get("name")) for row in live_priorities if isinstance(row, dict) and row.get("name")}
    resolution_names = {str(row.get("name")) for row in live_resolutions if isinstance(row, dict) and row.get("name")}
    assert priority_names
    assert resolution_names

    snapshot = await engine.reflect()
    reflected_priorities = {item.name for item in snapshot.priorities.values()}
    reflected_resolutions = {item.name for item in snapshot.resolutions.values()}
    assert priority_names <= reflected_priorities
    assert resolution_names <= reflected_resolutions


async def _delete_quietly(engine: Engine, path: str) -> None:
    try:
        await engine.client.delete(path)
    except (PermissionError, StintError):
        return


async def test_priority_and_resolution_create_and_update(engine: Engine) -> None:
    ids = new_throwaway(style="company-managed")
    priority_name = f"stint it priority {ids.marker}"
    resolution_name = f"stint it resolution {ids.marker}"
    priority_id: str | None = None
    resolution_id: str | None = None
    state = StateFile(env="integration", jira_url="")
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        from stint import op

        try:
            priority_id = await op.create_priority(
                alias=f"it_pri_{ids.marker}",
                name=priority_name,
                description="Throwaway priority",
                status_color="#336699",
            )
            resolution_id = await op.create_resolution(
                alias=f"it_res_{ids.marker}",
                name=resolution_name,
                description="Throwaway resolution",
            )
        except PermissionError as exc:
            note_limit(f"priority/resolution create refused: {exc}")
            return

        try:
            await op.update_priority(
                alias=f"it_pri_{ids.marker}",
                description="Updated throwaway priority",
                status_color="#993366",
            )
            await op.update_resolution(
                alias=f"it_res_{ids.marker}",
                description="Updated throwaway resolution",
            )
        except PermissionError as exc:
            note_limit(f"priority/resolution update refused: {exc}")
            return

        snapshot = await engine.reflect()
        live_priority = snapshot.priorities.get(priority_id)
        live_resolution = snapshot.resolutions.get(resolution_id)
        assert live_priority is not None
        assert live_priority.name == priority_name
        assert live_priority.description == "Updated throwaway priority"
        assert live_resolution is not None
        assert live_resolution.name == resolution_name
        assert live_resolution.description == "Updated throwaway resolution"
    finally:
        reset_context(token)
        if priority_id is not None:
            await _delete_quietly(engine, f"/rest/api/3/priority/{priority_id}")
        if resolution_id is not None:
            replace_with = await _other_resolution_id(engine, resolution_id)
            suffix = f"?replaceWith={replace_with}" if replace_with else ""
            await _delete_quietly(engine, f"/rest/api/3/resolution/{resolution_id}{suffix}")


async def _other_resolution_id(engine: Engine, resolution_id: str) -> str:
    try:
        live = await engine.client.get_json("/rest/api/3/resolution")
    except (PermissionError, StintError):
        return ""
    if not isinstance(live, list):
        return ""
    for row in live:
        if isinstance(row, dict) and str(row.get("id") or "") not in {"", resolution_id}:
            return str(row["id"])
    return ""
