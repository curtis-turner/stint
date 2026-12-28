"""Live Jira credentials for the integration suite.

Reads ``STINT_JIRA_URL``, ``STINT_JIRA_EMAIL``, and ``STINT_JIRA_TOKEN``.
``STINT_JIRA_PROJECT`` is optional and gates the issue write round-trip.
Secret values are never included in skip reasons or assertion messages.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

REQUIRED_ENV = ("STINT_JIRA_URL", "STINT_JIRA_EMAIL", "STINT_JIRA_TOKEN")
PROJECT_ENV = "STINT_JIRA_PROJECT"


@dataclass(frozen=True)
class JiraCredentials:
    """Service-account connection details for a Jira Cloud site."""

    url: str
    email: str
    token: str = field(repr=False)
    project: str | None = None

    @property
    def engine_url(self) -> str:
        """``create_engine`` URL with the Cloud dialect prefix."""
        if self.url.startswith("jira_cloud+"):
            return self.url
        return f"jira_cloud+{self.url}"


def _clean(value: str | None) -> str:
    return (value or "").strip()


def missing_required_env() -> tuple[str, ...]:
    """Names of required variables that are unset or blank."""
    return tuple(name for name in REQUIRED_ENV if not _clean(os.environ.get(name)))


def credentials_configured() -> bool:
    """True when every required integration variable is present."""
    return not missing_required_env()


def load_credentials() -> JiraCredentials:
    """Return the configured credentials.

    Raises ``RuntimeError`` when a required variable is missing. Callers
    that want a skip should check ``credentials_configured()`` first.
    """
    missing = missing_required_env()
    if missing:
        raise RuntimeError("missing Jira integration credentials: " + ", ".join(missing))
    url = _clean(os.environ.get("STINT_JIRA_URL")).rstrip("/")
    project = _clean(os.environ.get(PROJECT_ENV)) or None
    return JiraCredentials(
        url=url,
        email=_clean(os.environ.get("STINT_JIRA_EMAIL")),
        token=_clean(os.environ.get("STINT_JIRA_TOKEN")),
        project=project,
    )
