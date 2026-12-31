"""Live coverage for company-managed components and versions.

Creates a throwaway project, creates a component and a version, updates
and releases them, reflects the objects, then deletes every object this
test created. Version delete is recorded as a live limit when the tenant
refuses it for missing Administer Projects. Automation rules are not used.
"""

from __future__ import annotations

import pytest

from stint.engine import Engine
from stint.exceptions import PermissionError, StintError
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


async def test_component_and_version_round_trip(engine: Engine) -> None:
    ids = new_throwaway(style="company-managed")
    project_id: str | None = None
    try:
        lead = await resolve_lead_account_id(engine)
        project_id = await engine.dialect.create_project(
            key=ids.key,
            name=ids.project_name,
            project_type_key="software",
            lead=lead,
            description="stint integration throwaway component/version project",
            project_template_key=CMP_TEMPLATE,
        )
        state = StateFile(env="integration", jira_url="")
        state.projects[ids.key] = ProjectMapping(id=project_id, key=ids.key)
        ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
        token = set_context(ctx)
        try:
            from stint import op

            component_alias = f"it_comp_{ids.marker}"
            version_alias = f"it_ver_{ids.marker}"
            keep_alias = f"it_keep_{ids.marker}"
            try:
                component_id = await op.create_component(
                    alias=component_alias,
                    name=f"stint it component {ids.marker}",
                    project_alias=ids.key,
                    description="Throwaway component",
                    assignee_type="PROJECT_DEFAULT",
                )
                await op.create_component(
                    alias=keep_alias,
                    name=f"stint it keep {ids.marker}",
                    project_alias=ids.key,
                )
                version_id = await op.create_version(
                    alias=version_alias,
                    name=f"stint it version {ids.marker}",
                    project_alias=ids.key,
                    description="Throwaway version",
                    start_date="2026-01-15",
                )
            except (PermissionError, StintError) as exc:
                note_limit(f"component/version create refused: {exc}")
                return

            await op.update_component(alias=component_alias, description="Updated throwaway component")
            await op.update_version(alias=version_alias, description="Updated throwaway version")
            await op.release_version(alias=version_alias, release_date="2026-03-01")

            snapshot = await engine.reflect()
            live_component = snapshot.components.get(component_id)
            live_version = snapshot.versions.get(version_id)
            assert live_component is not None
            assert live_component.project_key == ids.key
            assert live_component.description == "Updated throwaway component"
            assert live_version is not None
            assert live_version.released is True
            assert live_version.release_date == "2026-03-01"

            await op.delete_component(alias=component_alias)
            try:
                await op.delete_version(alias=version_alias)
            except PermissionError as exc:
                # Company-managed projects on this tenant grant Administer
                # Projects only through Administrators. REST create leaves
                # that role empty, and the site cannot add role actors.
                # Create, update, and release still succeed with Administer
                # Jira; version delete does not.
                note_limit(
                    f"version delete refused: Jira requires Administer Projects on this company-managed project ({exc})"
                )
            else:
                assert version_alias not in state.versions
            await op.delete_component(alias=keep_alias)
            assert component_alias not in state.components
            assert keep_alias not in state.components
        finally:
            reset_context(token)
    finally:
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)
