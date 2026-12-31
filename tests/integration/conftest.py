"""Fixtures for live Jira Cloud integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from stint import APITokenAuth, create_engine
from stint.engine import Engine
from tests.integration.credentials import (
    JiraCredentials,
    credentials_configured,
    load_credentials,
    missing_required_env,
)
from tests.integration.retry import install_live_429_retry


@pytest.fixture
def jira_credentials() -> JiraCredentials:
    if not credentials_configured():
        pytest.skip("Jira integration credentials not set (" + ", ".join(missing_required_env()) + ")")
    return load_credentials()


@pytest.fixture
async def engine(jira_credentials: JiraCredentials) -> AsyncIterator[Engine]:
    eng = create_engine(
        jira_credentials.engine_url,
        auth=APITokenAuth(email=jira_credentials.email, token=jira_credentials.token),
    )
    install_live_429_retry(eng)
    async with eng:
        yield eng
