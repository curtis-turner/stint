"""Live Jira Cloud checks against the configured service account.

These tests talk to a real tenant. They create throwaway company-managed
and team-managed projects, exercise schema and issues, and delete every
object they created, including after a failure. They never enable or
execute automation rules.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from stint import APITokenAuth, AuthenticationError, NotFoundError, PermissionError, create_engine, create_tmp_engine
from stint.engine import Engine
from tests.integration.create_fields import required_create_fields
from tests.integration.credentials import JiraCredentials
from tests.integration.throwaway import (
    TMP_TEMPLATE,
    cleanup_cmp_objects,
    cleanup_project,
    cli_connection_args,
    new_throwaway,
    pick_issue_type,
    resolve_lead_account_id,
    run_stint,
    write_cmp_schema,
    write_tmp_schema,
)

pytestmark = pytest.mark.integration


async def test_detect_reports_jira_cloud(engine: Engine) -> None:
    assert await engine.detect() is True
    info = await engine.client.get_json("/rest/api/3/serverInfo")
    assert isinstance(info, dict)
    assert info.get("deploymentType") == "Cloud"
    assert info.get("baseUrl")


async def test_myself_returns_the_service_account(engine: Engine) -> None:
    payload = await engine.client.get_json("/rest/api/3/myself")
    assert isinstance(payload, dict)
    assert payload.get("accountId")
    assert payload.get("active") is True


async def test_rejected_token_raises_authentication_error(jira_credentials: JiraCredentials) -> None:
    engine = create_engine(
        jira_credentials.engine_url,
        auth=APITokenAuth(email=jira_credentials.email, token="stint-integration-invalid-token"),
    )
    async with engine:
        with pytest.raises(AuthenticationError):
            await engine.client.get_json("/rest/api/3/myself")


async def test_project_search_returns_a_page(engine: Engine) -> None:
    payload = await engine.client.get_json("/rest/api/3/project/search", params={"maxResults": 50})
    assert isinstance(payload, dict)
    values = payload.get("values")
    assert isinstance(values, list)


async def test_jql_search_returns_an_issues_list(engine: Engine) -> None:
    issues = [
        issue
        async for issue in engine.dialect.search(
            jql="created >= -30d ORDER BY created DESC", fields=["summary"], page_size=1
        )
    ]
    assert isinstance(issues, list)
    if issues:
        assert issues[0].get("key")


async def _exercise_issue(
    engine: Engine,
    project_key: str,
    *,
    preferred_type: str | None = None,
    require_delete: bool = True,
) -> str | None:
    """Create, read, update, and delete one throwaway issue.

    Returns the issue key when Jira refused the delete and the caller must
    remove the issue by deleting the project. Company-managed projects on
    this tenant grant ``DELETE_ISSUES`` only through the Administrators
    role, REST project create leaves that role empty, and the site cannot
    add role actors.
    """
    project = await engine.dialect.get_project(project_key)
    issue_type = pick_issue_type(project, preferred_name=preferred_type)
    type_id = issue_type.get("id")
    assert type_id, "chosen issue type has no id"

    marker = uuid.uuid4().hex[:12]
    summary = f"stint integration {marker}"
    extra = await required_create_fields(engine, project_key, str(type_id))
    created_key: str | None = None
    deleted = False
    try:
        created = await engine.dialect.create_issue(
            {
                "fields": {
                    "project": {"key": project_key},
                    "issuetype": {"id": str(type_id)},
                    "summary": summary,
                    **extra,
                }
            }
        )
        created_key = str(created.get("key") or "")
        assert created_key

        fetched = await engine.dialect.get_issue(created_key, fields=["summary"])
        fields = fetched.get("fields")
        assert isinstance(fields, dict)
        assert fields.get("summary") == summary

        updated = f"{summary} updated"
        await engine.dialect.update_issue(created_key, {"fields": {"summary": updated}})
        reread = await engine.dialect.get_issue(created_key, fields=["summary"])
        reread_fields = reread.get("fields")
        assert isinstance(reread_fields, dict)
        assert reread_fields.get("summary") == updated
        try:
            await engine.dialect.delete_issue(created_key)
            deleted = True
        except NotFoundError:
            deleted = True
        except PermissionError:
            if require_delete:
                raise
    finally:
        if created_key and not deleted:
            try:
                await engine.dialect.delete_issue(created_key)
                deleted = True
            except (NotFoundError, PermissionError):
                pass

    if created_key and deleted:
        with pytest.raises(NotFoundError):
            await engine.dialect.get_issue(created_key, fields=["summary"])
        return None
    return created_key


async def test_company_managed_project_end_to_end(
    engine: Engine, jira_credentials: JiraCredentials, tmp_path: Path
) -> None:
    ids = new_throwaway(style="company-managed")
    schema = tmp_path / "cmp_schema.py"
    migrations = tmp_path / "migrations"
    state = tmp_path / "state.yaml"
    migrations.mkdir()
    write_cmp_schema(schema, ids, lead=jira_credentials.email)
    connection = cli_connection_args(jira_credentials)
    project_id: str | None = None
    leftover_issue: str | None = None
    try:
        run_stint(
            [
                "revision",
                "--autogenerate",
                "--schema",
                str(schema),
                "--env",
                "integration",
                "--state",
                str(state),
                "--migrations-dir",
                str(migrations),
                "-m",
                f"create throwaway {ids.key}",
                *connection,
            ],
            credentials=jira_credentials,
        )
        run_stint(
            [
                "upgrade",
                "--env",
                "integration",
                "--state",
                str(state),
                "--migrations-dir",
                str(migrations),
                *connection,
            ],
            credentials=jira_credentials,
        )

        project = await engine.dialect.get_project(ids.key)
        assert project.get("key") == ids.key
        project_id = str(project.get("id") or "")
        assert project_id
        assert project.get("simplified") is not True
        assert await engine.dialect.find_named_id("custom_field", ids.field_name)
        assert await engine.dialect.find_issuetype_id_by_name(ids.issue_type_name)

        leftover_issue = await _exercise_issue(
            engine, ids.key, preferred_type=ids.issue_type_name, require_delete=False
        )
    finally:
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)
        await cleanup_cmp_objects(engine, ids, state_path=state)

    with pytest.raises(NotFoundError):
        await engine.dialect.get_project(ids.key)
    if leftover_issue:
        with pytest.raises(NotFoundError):
            await engine.dialect.get_issue(leftover_issue, fields=["summary"])
    assert await engine.dialect.find_named_id("custom_field", ids.field_name) is None


async def test_team_managed_project_end_to_end(
    engine: Engine, jira_credentials: JiraCredentials, tmp_path: Path
) -> None:
    ids = new_throwaway(style="team-managed")
    schema = tmp_path / "tmp_schema.py"
    state = tmp_path / "state.yaml"
    write_tmp_schema(schema, ids)
    project_id: str | None = None
    try:
        lead = await resolve_lead_account_id(engine)
        project_id = await engine.dialect.create_project(
            key=ids.key,
            name=ids.project_name,
            project_type_key="software",
            lead=lead,
            description="stint integration throwaway team-managed project",
            project_template_key=TMP_TEMPLATE,
        )
        project = await engine.dialect.get_project(ids.key)
        assert project.get("key") == ids.key
        assert project.get("simplified") is True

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
                *cli_connection_args(jira_credentials, tmp=True),
            ],
            credentials=jira_credentials,
        )

        tmp_engine = create_tmp_engine(
            jira_credentials.tmp_engine_url,
            auth=APITokenAuth(email=jira_credentials.email, token=jira_credentials.token),
        )
        async with tmp_engine:
            snapshot = await tmp_engine.reflect(project_key=ids.key)
        field_names = {field.name for field in snapshot.snapshot.custom_fields.values()}
        type_names = {issue_type.name for issue_type in snapshot.snapshot.issuetypes.values()}
        assert ids.field_name in field_names
        assert ids.issue_type_name in type_names

        await _exercise_issue(engine, ids.key, preferred_type=ids.issue_type_name)
    finally:
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)

    with pytest.raises(NotFoundError):
        await engine.dialect.get_project(ids.key)
