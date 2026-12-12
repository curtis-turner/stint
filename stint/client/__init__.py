"""HTTP transport for Jira backends.

``APITokenAuth`` (email + API token) is the supported Jira Cloud
connection; ``PATAuth`` and ``BasicAuth`` are generic legacy primitives.
"""

from stint.client.auth import APITokenAuth, Auth, BasicAuth, PATAuth
from stint.client.http import JiraHTTPClient

__all__ = ["APITokenAuth", "Auth", "BasicAuth", "JiraHTTPClient", "PATAuth"]
