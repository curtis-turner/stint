"""Live Jira Cloud checks against the configured service account.

These tests talk to a real tenant. They stay read-only unless
``STINT_JIRA_PROJECT`` names a project the account can create, edit, and
delete issues in. They never enable or execute automation rules.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from stint import APITokenAuth, AuthenticationError, NotFoundError, create_engine
from stint.engine import Engine
from tests.integration.create_fields import required_create_fields
from tests.integration.credentials import JiraCredentials

pytestmark = pytest.mark.integration

_PREFERRED_ISSUE_TYPES = ("Task", "Bug", "Story", "Ticket")


def _issue_types(project: dict[str, Any]) -> list[dict[str, Any]]:
    raw = project.get("issueTypes")
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def _pick_issue_type(project: dict[str, Any]) -> dict[str, Any]:
    candidates = [entry for entry in _issue_types(project) if not entry.get("subtask")]
    by_name = {str(entry.get("name")): entry for entry in candidates if entry.get("name")}
    for name in _PREFERRED_ISSUE_TYPES:
        if name in by_name:
            return by_name[name]
    if not candidates:
        pytest.skip("project has no standard issue type the integration test can create")
    return candidates[0]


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


async def test_project_search_returns_a_page(engine: Engine, jira_credentials: JiraCredentials) -> None:
    payload = await engine.client.get_json("/rest/api/3/project/search", params={"maxResults": 50})
    assert isinstance(payload, dict)
    values = payload.get("values")
    assert isinstance(values, list)
    if jira_credentials.project:
        keys = {entry.get("key") for entry in values if isinstance(entry, dict)}
        if jira_credentials.project not in keys:
            project = await engine.dialect.get_project(jira_credentials.project)
            assert project.get("key") == jira_credentials.project


async def test_jql_search_returns_an_issues_list(engine: Engine, jira_credentials: JiraCredentials) -> None:
    jql = (
        f"project = {jira_credentials.project} ORDER BY created DESC"
        if jira_credentials.project
        else "created >= -30d ORDER BY created DESC"
    )
    issues = [issue async for issue in engine.dialect.search(jql=jql, fields=["summary"], page_size=1)]
    assert isinstance(issues, list)
    if issues:
        assert issues[0].get("key")


async def test_get_project_when_project_key_is_set(engine: Engine, jira_credentials: JiraCredentials) -> None:
    if not jira_credentials.project:
        pytest.skip("STINT_JIRA_PROJECT is not set")
    project = await engine.dialect.get_project(jira_credentials.project)
    assert project.get("key") == jira_credentials.project
    assert project.get("id")


async def test_issue_create_read_update_delete(engine: Engine, jira_credentials: JiraCredentials) -> None:
    if not jira_credentials.project:
        pytest.skip("STINT_JIRA_PROJECT is not set")

    project = await engine.dialect.get_project(jira_credentials.project)
    issue_type = _pick_issue_type(project)
    type_id = issue_type.get("id")
    assert type_id, "chosen issue type has no id"

    marker = uuid.uuid4().hex[:12]
    summary = f"stint integration {marker}"
    extra = await required_create_fields(engine, jira_credentials.project, str(type_id))
    created_key: str | None = None
    try:
        created = await engine.dialect.create_issue(
            {
                "fields": {
                    "project": {"key": jira_credentials.project},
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
    finally:
        if created_key:
            await engine.dialect.delete_issue(created_key)

    if created_key:
        with pytest.raises(NotFoundError):
            await engine.dialect.get_issue(created_key, fields=["summary"])
