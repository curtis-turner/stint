"""Live coverage for notification schemes.

Reflects existing schemes first. When the tenant allows it, the test
creates a throwaway scheme, adds a recipient, binds it to a throwaway
company-managed project, reflects the result, then deletes every object
it created. A 400 or 403 is inspected before it is recorded as a live
limit. Automation rules are not used.
"""

from __future__ import annotations

import uuid

import pytest

from stint.engine import Engine
from stint.exceptions import BadRequestError, PermissionError, StintError
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import ProjectMapping, StateFile
from tests.integration.capabilities import note_limit
from tests.integration.throwaway import (
    CMP_TEMPLATE,
    cleanup_project,
    new_throwaway,
    resolve_lead_account_id,
)

pytestmark = pytest.mark.integration

_PLAN_MARKERS = (
    "not available",
    "not allowed",
    "permission",
    "forbidden",
    "plan",
    "license",
    "upgrade",
    "administrat",
)


def _error_text(exc: BaseException) -> str:
    body = getattr(exc, "body", None)
    if isinstance(body, str) and body:
        return f"{exc} {body}"
    return str(exc)


def _looks_like_limit(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    text = _error_text(exc).lower()
    return any(marker in text for marker in _PLAN_MARKERS)


async def test_notification_scheme_reflect_and_round_trip(engine: Engine) -> None:
    snapshot = await engine.reflect()
    assert isinstance(snapshot.notification_schemes, dict)

    marker = uuid.uuid4().hex[:8]
    scheme_name = f"stint it notifications {marker}"
    scheme_id: str | None = None
    project_id: str | None = None
    ids = new_throwaway(style="company-managed")
    state = StateFile(env="integration", jira_url="")
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        from stint import op

        try:
            scheme_id = await op.create_notification_scheme(
                alias="notes",
                name=scheme_name,
                description="stint integration throwaway notification scheme",
                notifications=[{"event": "1", "type": "CurrentAssignee", "parameter": ""}],
            )
        except (PermissionError, BadRequestError, StintError) as exc:
            if _looks_like_limit(exc):
                note_limit(f"notification scheme create refused: {_error_text(exc)}")
                return
            raise

        await op.add_notification(scheme="notes", event="1", notification_type="Reporter")
        live = await engine.dialect.get_notification_scheme(scheme_id)
        types = {item.notification_type for item in live.notifications if item.event_id == "1"}
        assert "CurrentAssignee" in types
        assert "Reporter" in types

        reflected = await engine.reflect()
        assert scheme_id in reflected.notification_schemes
        assert reflected.notification_schemes[scheme_id].name == scheme_name

        try:
            lead = await resolve_lead_account_id(engine)
            project_id = await engine.dialect.create_project(
                key=ids.key,
                name=ids.project_name,
                project_type_key="software",
                lead=lead,
                description="stint integration throwaway notification-scheme project",
                project_template_key=CMP_TEMPLATE,
            )
            state.projects[ids.key] = ProjectMapping(id=project_id, key=ids.key)
            await op.set_project_notification_scheme(project_alias=ids.key, scheme_alias="notes")
        except (PermissionError, BadRequestError, StintError) as exc:
            if _looks_like_limit(exc):
                note_limit(f"notification scheme project bind refused: {_error_text(exc)}")
            else:
                raise
        else:
            bound = await engine.reflect()
            project = bound.projects.get(ids.key)
            assert project is not None
            assert project.notification_scheme_id == scheme_id
    finally:
        reset_context(token)
        if project_id is not None:
            await cleanup_project(engine, project_key=ids.key, project_id=project_id)
        if scheme_id is not None and "notes" in state.notification_schemes:
            token = set_context(MigrationContext(engine=engine, state=state, direction="upgrade"))
            try:
                from stint import op

                try:
                    await op.delete_notification_scheme(alias="notes")
                except (PermissionError, BadRequestError, StintError) as exc:
                    if _looks_like_limit(exc):
                        note_limit(f"notification scheme delete refused: {_error_text(exc)}")
                    else:
                        raise
            finally:
                reset_context(token)
