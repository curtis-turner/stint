"""Live coverage for team-managed required flags and field order.

Creates a throwaway team-managed project, applies a schema that declares
two fields in a fixed order with one required, reflects the layout, and
deletes every object this test created. Automation rules are not used.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from stint import APITokenAuth, create_tmp_engine
from stint.engine import Engine
from tests.integration.credentials import JiraCredentials
from tests.integration.retry import install_live_429_retry
from tests.integration.throwaway import (
    TMP_TEMPLATE,
    cleanup_project,
    cleanup_tmp_objects,
    cli_connection_args,
    new_throwaway,
    resolve_lead_account_id,
    run_stint,
)

pytestmark = pytest.mark.integration


def _schema_source(*, key: str, project_name: str, marker: str, first_name: str, second_name: str) -> str:
    return f'''"""Throwaway team-managed schema for required flags and field order."""

from typing import Annotated, ClassVar

from stint import CustomField, FieldConfiguration, IssueType, Project, TextField

first_field = CustomField(
    alias="it_first_{marker}",
    name={first_name!r},
    type=TextField,
)
second_field = CustomField(
    alias="it_second_{marker}",
    name={second_name!r},
    type=TextField,
)
task_fields = FieldConfiguration(
    alias="it_task_fields_{marker}",
    name="stint it task fields {marker}",
    required=[second_field],
)


class ThrowawayType(IssueType):
    __alias__ = "task"
    __title__ = "Task"
    __field_configuration__ = task_fields

    summary: str
    second: Annotated[str | None, second_field] = None
    first: Annotated[str | None, first_field] = None


class ThrowawayProject(Project):
    __key__ = {key!r}
    __title__ = {project_name!r}
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [ThrowawayType]
'''


async def test_tmp_required_and_declared_order(
    engine: Engine, jira_credentials: JiraCredentials, tmp_path: Path
) -> None:
    ids = new_throwaway(style="team-managed")
    first_name = f"stint it first {ids.marker}"
    second_name = f"stint it second {ids.marker}"
    schema = tmp_path / "tmp_required_schema.py"
    state = tmp_path / "state.yaml"
    schema.write_text(
        _schema_source(
            key=ids.key,
            project_name=ids.project_name,
            marker=ids.marker,
            first_name=first_name,
            second_name=second_name,
        )
    )
    project_id: str | None = None
    connection = cli_connection_args(jira_credentials, tmp=True)
    try:
        lead = await resolve_lead_account_id(engine)
        project_id = await engine.dialect.create_project(
            key=ids.key,
            name=ids.project_name,
            project_type_key="software",
            lead=lead,
            description="stint integration throwaway team-managed required/order project",
            project_template_key=TMP_TEMPLATE,
        )
        run_stint(
            [
                "apply",
                "--schema",
                str(schema),
                "--project-key",
                ids.key,
                "--env",
                "integration",
                "--state",
                str(state),
                "--auto-approve",
                *connection,
            ],
            credentials=jira_credentials,
        )
        tmp_engine = create_tmp_engine(
            jira_credentials.tmp_engine_url,
            auth=APITokenAuth(email=jira_credentials.email, token=jira_credentials.token),
        )
        install_live_429_retry(tmp_engine)
        async with tmp_engine:
            snapshot = await tmp_engine.reflect(project_key=ids.key)
        names = {field.name: field.id for field in snapshot.snapshot.custom_fields.values()}
        first_id = names[first_name]
        second_id = names[second_name]
        task = next(wt for wt in snapshot.snapshot.issuetypes.values() if wt.name == "Task")
        layout = snapshot.layouts[task.id]
        managed = [item for item in layout.items if item.custom and not item.global_]
        managed_ids = [item.field_id for item in managed if item.field_id in {first_id, second_id}]
        assert managed_ids == [second_id, first_id]
        by_id = {item.field_id: item for item in managed}
        assert by_id[second_id].required is True
        assert by_id[first_id].required is False
        run_stint(
            [
                "check",
                "--schema",
                str(schema),
                "--project-key",
                ids.key,
                "--state",
                str(state),
                *connection,
            ],
            credentials=jira_credentials,
        )
    finally:
        await cleanup_tmp_objects(engine, ids, state_path=state)
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)
