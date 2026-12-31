"""Live read-only coverage for priority and resolution catalogs.

GET /priority and GET /resolution need permission to access Jira. The
suite does not create, update, or delete catalog entries. Priority
schemes are Premium and out of scope.
"""

from __future__ import annotations

import pytest

from stint.engine import Engine
from stint.exceptions import PermissionError, StintError
from tests.integration.capabilities import note_limit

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
