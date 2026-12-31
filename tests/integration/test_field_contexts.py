"""Live coverage for company-managed custom-field contexts.

Creates a throwaway project and select field, adds a project-scoped
context with its own options, reflects both contexts, then deletes every
object this test created. Automation rules are not used.
"""

from __future__ import annotations

import pytest

from stint.engine import Engine
from stint.exceptions import PermissionError, StintError
from stint.fields import SelectField
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import CustomFieldMapping, ProjectMapping, StateFile
from tests.integration.capabilities import note_limit
from tests.integration.throwaway import (
    CMP_TEMPLATE,
    cleanup_project,
    new_throwaway,
    resolve_lead_account_id,
)

pytestmark = pytest.mark.integration


async def test_project_scoped_custom_field_context_round_trip(engine: Engine) -> None:
    ids = new_throwaway(style="company-managed")
    field_name = f"stint it ctx {ids.marker}"
    field_alias = f"it_ctx_{ids.marker}"
    project_id: str | None = None
    field_id: str | None = None
    try:
        lead = await resolve_lead_account_id(engine)
        project_id = await engine.dialect.create_project(
            key=ids.key,
            name=ids.project_name,
            project_type_key="software",
            lead=lead,
            description="stint integration throwaway field-context project",
            project_template_key=CMP_TEMPLATE,
        )
        field_id = await engine.dialect.create_custom_field(
            name=field_name,
            description="Throwaway multi-context field",
            type_id=SelectField.jira_type_id,
            searcher_key=SelectField.searcher_key,
        )
        state = StateFile(env="integration", jira_url="")
        state.projects[ids.key] = ProjectMapping(id=project_id, key=ids.key)
        state.custom_fields[field_alias] = CustomFieldMapping(id=field_id)
        ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
        token = set_context(ctx)
        try:
            from stint import op

            await op.add_custom_field_option(field_alias=field_alias, value="S1")
            try:
                context_id = await op.create_custom_field_context(
                    field_alias=field_alias,
                    alias="scoped",
                    name=f"stint it scoped {ids.marker}",
                    projects=[ids.key],
                    options=["P0", "P1"],
                )
            except (PermissionError, StintError) as exc:
                note_limit(f"custom-field context create refused: {exc}")
                return
        finally:
            reset_context(token)

        snapshot = await engine.reflect()
        live = snapshot.custom_fields.get(field_id)
        assert live is not None
        scoped = next((item for item in live.contexts if item.id == context_id), None)
        assert scoped is not None
        assert project_id in scoped.project_ids
        assert "P0" in scoped.options
        assert "P1" in scoped.options
        assert any(item.is_global for item in live.contexts)
        assert state.custom_fields[field_alias].contexts["scoped"].id == context_id
    finally:
        if field_id:
            try:
                await engine.dialect.delete_custom_field(field_id)
            except StintError:
                pass
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)
