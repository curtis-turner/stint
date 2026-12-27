"""Shared attributes and cross-mixin method stubs for Jira Cloud mixins."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, ClassVar

from stint.client.http import JiraHTTPClient

if TYPE_CHECKING:
    from stint.state.snapshot import (
        FieldConfigurationSchemeSnapshot,
        FieldConfigurationSnapshot,
    )


class CloudDialectBase:
    """Host attributes every Cloud mixin reads from ``JiraCloudDialect``."""

    client: JiraHTTPClient
    api_root: ClassVar[str]
    ATTACHMENT_TOKEN: ClassVar[str]
    field_config_items_segment: ClassVar[str]
    user_search_param: ClassVar[str]
    user_search_id_field: ClassVar[str]
    FIELD_CONFIG_API_V1: ClassVar[str]
    FIELD_CONFIG_API_V2: ClassVar[str]
    FIELD_SCHEMES_SEGMENT: ClassVar[str]
    FIELD_SCHEME_BATCH_SIZE: ClassVar[int]
    PROJECT_FILTER_BATCH_SIZE: ClassVar[int]

    _lead_cache: dict[str, str]
    _user_cache: dict[str, str]
    _field_config_api_cache: str | None
    _all_field_ids_cache: frozenset[str] | None
    _all_field_ids_task: asyncio.Task[frozenset[str]] | None
    _work_type_ids_cache: frozenset[str] | None
    _my_account_id_cache: str | None
    _user_groups_cache: dict[str, frozenset[str]]
    _role_membership_cache: dict[tuple[str, str], set[str]]
    _global_roles_cache: dict[str, str] | None

    if TYPE_CHECKING:

        @staticmethod
        def _chunked_ids(project_ids: list[str], size: int) -> list[list[str]]: ...

        async def field_config_api(self, *, force: bool = False) -> str: ...

        async def _field_config_api_is_v2(self) -> bool: ...

        def _iter_custom_field_payloads(self) -> AsyncIterator[dict[str, Any]]: ...

        async def _reflect_field_configurations(self) -> dict[str, FieldConfigurationSnapshot]: ...

        async def _reflect_field_configuration_schemes(
            self,
        ) -> dict[str, FieldConfigurationSchemeSnapshot]: ...

        async def _reflect_project_scheme_bindings(
            self,
            path: str,
            *,
            project_ids: list[str],
            scheme_key: str,
        ) -> dict[str, str]: ...

        async def _reflect_project_permission_scheme_bindings(
            self,
            project_ids: list[str],
        ) -> dict[str, str]: ...

        async def _reflect_project_issue_security_bindings(
            self,
            project_ids: list[str],
        ) -> dict[str, str]: ...

        async def list_company_managed_projects(self) -> list[tuple[str, str]]: ...

        async def resolve_user(self, value: str) -> str: ...

        async def resolve_permission_holder(self, holder_type: str, holder_parameter: str) -> str: ...

        async def get_global_role_id(self, name: str) -> str: ...

        def search(
            self,
            *,
            jql: str,
            fields: list[str],
            page_size: int = 50,
        ) -> AsyncIterator[dict[str, Any]]: ...
