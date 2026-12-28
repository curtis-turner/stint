"""Offline checks for the live Jira integration credential gate."""

import pytest

from tests.integration.create_fields import default_create_value
from tests.integration.credentials import (
    credentials_configured,
    load_credentials,
    missing_required_env,
)


def test_credentials_are_absent_when_required_variables_are_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("STINT_JIRA_URL", "STINT_JIRA_EMAIL", "STINT_JIRA_TOKEN", "STINT_JIRA_PROJECT"):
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
    monkeypatch.setenv("STINT_JIRA_PROJECT", " plat ")
    creds = load_credentials()
    assert creds.url == "https://example.atlassian.net"
    assert creds.email == "bot@example.com"
    assert creds.token == "secret-token"
    assert creds.project == "plat"
    assert creds.engine_url == "jira_cloud+https://example.atlassian.net"
    assert "secret-token" not in repr(creds)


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
    monkeypatch.delenv("STINT_JIRA_PROJECT", raising=False)
    creds = load_credentials()
    assert creds.engine_url == "jira_cloud+https://example.atlassian.net"
    assert creds.project is None
