"""Offline checks for the live Jira integration credential gate."""

import inspect
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from stint import PATAuth, create_engine
from stint.engine import Engine
from stint.exceptions import PartialCommitError, PermissionError, TransportError
from tests.integration import test_jira_cloud
from tests.integration.create_fields import default_create_value
from tests.integration.credentials import (
    credentials_configured,
    load_credentials,
    missing_required_env,
)
from tests.integration.orm import is_delete_permission_failure
from tests.integration.throwaway import (
    delete_named,
    new_throwaway,
    project_key_for,
    write_cmp_schema,
    write_tmp_schema,
)

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def test_credentials_are_absent_when_required_variables_are_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("STINT_JIRA_URL", "STINT_JIRA_EMAIL", "STINT_JIRA_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert credentials_configured() is False
    assert missing_required_env() == ("STINT_JIRA_URL", "STINT_JIRA_EMAIL", "STINT_JIRA_TOKEN")
    with pytest.raises(RuntimeError, match="STINT_JIRA_URL"):
        load_credentials()


def test_blank_required_variables_count_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STINT_JIRA_URL", "https://example.atlassian.net")
    monkeypatch.setenv("STINT_JIRA_EMAIL", "  ")
    monkeypatch.setenv("STINT_JIRA_TOKEN", "token")
    assert credentials_configured() is False
    assert missing_required_env() == ("STINT_JIRA_EMAIL",)


def test_load_credentials_strips_values_and_hides_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STINT_JIRA_URL", " https://example.atlassian.net/ ")
    monkeypatch.setenv("STINT_JIRA_EMAIL", " bot@example.com ")
    monkeypatch.setenv("STINT_JIRA_TOKEN", " secret-token ")
    creds = load_credentials()
    assert creds.url == "https://example.atlassian.net"
    assert creds.email == "bot@example.com"
    assert creds.token == "secret-token"
    assert creds.engine_url == "jira_cloud+https://example.atlassian.net"
    assert creds.tmp_engine_url == "jira_cloud_tmp+https://example.atlassian.net"
    assert "secret-token" not in repr(creds)
    assert not hasattr(creds, "project")


def test_default_create_value_prefers_allowed_option_ids() -> None:
    assert default_create_value({"allowedValues": [{"id": "10165", "value": "S1"}]}) == {"id": "10165"}
    assert default_create_value({"allowedValues": [{"value": "S1"}]}) == {"value": "S1"}
    assert default_create_value({"allowedValues": [{"name": "Bug"}]}) == {"name": "Bug"}
    assert default_create_value({"schema": {"type": "string"}}) == "stint integration"
    assert default_create_value({"schema": {"type": "number"}}) == 1
    assert default_create_value({"schema": {"type": "array"}}) == []
    assert default_create_value({"schema": {"type": "user"}}) is None


def test_engine_url_keeps_an_existing_dialect_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STINT_JIRA_URL", "jira_cloud+https://example.atlassian.net")
    monkeypatch.setenv("STINT_JIRA_EMAIL", "bot@example.com")
    monkeypatch.setenv("STINT_JIRA_TOKEN", "secret-token")
    creds = load_credentials()
    assert creds.url == "https://example.atlassian.net"
    assert creds.engine_url == "jira_cloud+https://example.atlassian.net"
    assert creds.tmp_engine_url == "jira_cloud_tmp+https://example.atlassian.net"


def test_live_tenant_lock_round_trip_does_not_force_unlock() -> None:
    source = inspect.getsource(test_jira_cloud.test_tenant_lock_round_trip)
    assert "force_unlock=True" not in source


def test_orm_delete_permission_failure_accepts_partial_commit() -> None:
    denied = PermissionError("You do not have permission to delete issues in this project.")
    partial = PartialCommitError([SimpleNamespace(success=False, operation="delete", error=denied, instance=object())])
    mixed = PartialCommitError([SimpleNamespace(success=False, operation="update", error=denied, instance=object())])
    assert is_delete_permission_failure(denied)
    assert is_delete_permission_failure(partial)
    assert not is_delete_permission_failure(mixed)
    assert not is_delete_permission_failure(RuntimeError("boom"))


def test_project_key_is_a_jira_cloud_key() -> None:
    key = project_key_for("ab12cd34ef")
    assert key == "SAB12CD34E"
    assert key[0].isalpha()
    assert key.isalnum()
    assert len(key) <= 10


def test_throwaway_schema_files_use_unique_names(tmp_path: Path) -> None:
    cmp_ids = new_throwaway(style="company-managed")
    tmp_ids = new_throwaway(style="team-managed")
    cmp_schema = tmp_path / "cmp.py"
    tmp_schema = tmp_path / "tmp.py"
    write_cmp_schema(cmp_schema, cmp_ids, lead="bot@example.com")
    write_tmp_schema(tmp_schema, tmp_ids)
    cmp_text = cmp_schema.read_text()
    tmp_text = tmp_schema.read_text()
    assert cmp_ids.key in cmp_text
    assert cmp_ids.field_name in cmp_text
    assert "company-managed" in cmp_text
    assert "bot@example.com" in cmp_text
    assert "ScreenScheme" in cmp_text
    assert "FieldConfiguration" in cmp_text
    assert '"Assignee"' in cmp_text
    assert 'required=["Summary", "Reporter", "Issue Type"]' in cmp_text
    assert "SelectField" in cmp_text
    assert "CascadingSelectField" in cmp_text
    assert "PermissionScheme" in cmp_text
    assert "SecurityScheme" in cmp_text
    assert "WorkflowScheme" in cmp_text
    assert "ControlFieldGuard" in cmp_text
    assert "FieldChanged" in cmp_text
    assert "throwaway_typed" in cmp_text
    assert "enabled=False" in cmp_text
    assert "Role" in cmp_text
    assert tmp_ids.key in tmp_text
    assert tmp_ids.field_name in tmp_text
    assert "team-managed" in tmp_text
    assert "'Task'" in tmp_text
    assert "SelectField" in tmp_text
    assert cmp_ids.key != tmp_ids.key
    write_tmp_schema(tmp_schema, tmp_ids, automation=True, lead="bot@example.com")
    tmp_auto = tmp_schema.read_text()
    assert "FieldChanged" in tmp_auto
    assert "tmp_typed" in tmp_auto


def _cloud_engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _field_search(fields: list[dict[str, str]]) -> dict[str, object]:
    return {"values": fields, "isLast": True, "startAt": 0, "maxResults": 50}


@respx.mock
async def test_delete_named_removes_every_throwaway_when_names_collide() -> None:
    engine = _cloud_engine()
    deleted: list[str] = []
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_field_search(
                [
                    {"id": "customfield_1", "name": "stint it note abc"},
                    {"id": "customfield_2", "name": "stint it note abc"},
                    {"id": "customfield_3", "name": "other"},
                ]
            ),
        )
    )

    def _record(request: httpx.Request) -> httpx.Response:
        deleted.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(204)

    respx.delete(url__regex=rf"^{CLOUD_ROOT}/field/customfield_\d+$").mock(side_effect=_record)
    try:
        await delete_named(engine, "custom_field", "stint it note abc", engine.dialect.delete_custom_field)
    finally:
        await engine.close()
    assert deleted == ["customfield_1", "customfield_2"]


@respx.mock
async def test_delete_named_raises_when_lookup_fails() -> None:
    engine = _cloud_engine()
    respx.get(f"{CLOUD_ROOT}/field/search").mock(return_value=httpx.Response(500, json={"errorMessages": ["boom"]}))
    delete = respx.delete(url__regex=rf"^{CLOUD_ROOT}/field/customfield_\d+$").mock(return_value=httpx.Response(204))
    try:
        with pytest.raises(TransportError):
            await delete_named(engine, "custom_field", "stint it note abc", engine.dialect.delete_custom_field)
    finally:
        await engine.close()
    assert delete.call_count == 0


@respx.mock
async def test_delete_named_removes_the_one_live_match() -> None:
    engine = _cloud_engine()
    deleted: list[str] = []
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_field_search(
                [
                    {"id": "customfield_9", "name": "stint it note abc"},
                    {"id": "customfield_3", "name": "other"},
                ]
            ),
        )
    )

    def _record(request: httpx.Request) -> httpx.Response:
        deleted.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(204)

    respx.delete(url__regex=rf"^{CLOUD_ROOT}/field/customfield_\d+$").mock(side_effect=_record)
    try:
        await delete_named(engine, "custom_field", "stint it note abc", engine.dialect.delete_custom_field)
    finally:
        await engine.close()
    assert deleted == ["customfield_9"]
