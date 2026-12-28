"""Shared test configuration.

httpx2/respx interop: respx 0.23 has no native httpx2 support (its mock
targets and isinstance checks are httpx-only), so we route it through the
``pytest-httpx2`` plugin, which registers an ``httpcore2`` mocker with
respx. Importing ``pytest_httpx2`` performs that registration; bumping
``respx.mocks.DEFAULT_MOCKER`` redirects every bare ``@respx.mock``
decorator and ``with respx.mock:`` block — the idioms already used across
the suite — to it. When respx ships native httpx2 support, drop this file's
body and the pytest-httpx2 dev dependency.

Note: at the mock layer these are still plain ``httpx.Response`` /
``httpx.Request`` objects (respx asserts isinstance-Response). Objects do
already flow from httpx2's transport, so the difference is invisible to
callsites — except for exceptions raised in ``side_effect`` callbacks,
which must use ``httpx2.*`` types so stint's retry/error mapping sees them.
"""

import pytest
import pytest_httpx2  # noqa: F401  (registers the httpcore2 mocker)
from respx import mocks as respx_mocks

from stint.registry import registry
from tests.integration.credentials import credentials_configured, missing_required_env

respx_mocks.DEFAULT_MOCKER = "httpcore2"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip live Jira tests unless the service-account variables are set."""
    if credentials_configured():
        return
    missing = ", ".join(missing_required_env())
    skip = pytest.mark.skip(reason=f"Jira integration credentials not set ({missing})")
    for item in items:
        if item.get_closest_marker("integration"):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _isolate_registry():
    """Each test starts and ends with an empty process-wide registry."""
    registry.reset()
    yield
    registry.reset()


@pytest.fixture(autouse=True)
def _skip_retry_and_poll_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off wall-clock waits.

    Task polls use ``_ASSOCIATE_POLL_DELAY``; HTTP and automation retries
    await a module-local ``_sleep``. Tests that need the real backoff
    schedule monkeypatch that ``_sleep`` themselves and record the delays.
    """
    monkeypatch.setattr("stint.migrations.op._ASSOCIATE_POLL_DELAY", 0)

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("stint.client.http._sleep", _no_sleep)
    monkeypatch.setattr("stint.dialects.jira.automation._sleep", _no_sleep)
