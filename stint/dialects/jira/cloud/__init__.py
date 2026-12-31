"""Jira Cloud dialect for company-managed projects.

Team-managed writes live in the separate ``stint.dialects.jira.tmp`` dialect.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, ClassVar, cast

from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import AutomationRuleClient
from stint.dialects.jira.cloud._helpers import (
    _anonymous_credentials_problem,
    _as_api_int,
    _failed_field_rows,
    _field_scheme_required,
    _is_duplicate_member_400,
    _is_retired_field_configuration_error,
    _maybe_wrap_retired_field_configuration,
    _ReflectedTenant,
    _transport_body,
    _unassociated_fields_as_hidden,
)
from stint.dialects.jira.cloud.catalogs import CatalogsMixin
from stint.dialects.jira.cloud.components import ComponentsMixin
from stint.dialects.jira.cloud.data_plane import DataPlaneMixin
from stint.dialects.jira.cloud.fields_v2 import FieldsV2Mixin
from stint.dialects.jira.cloud.notifications import NotificationsMixin
from stint.dialects.jira.cloud.permissions import PermissionsMixin
from stint.dialects.jira.cloud.projects import ProjectsMixin
from stint.dialects.jira.cloud.reflect_scope import build_reflection_scope
from stint.dialects.jira.cloud.screens import ScreensMixin
from stint.dialects.jira.cloud.security import SecurityMixin
from stint.dialects.jira.cloud.workflows import WorkflowsMixin
from stint.exceptions import ReflectionError
from stint.registry import registry
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    PrioritySnapshot,
    ResolutionSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile


class JiraCloudDialect(
    FieldsV2Mixin,
    ScreensMixin,
    ProjectsMixin,
    CatalogsMixin,
    ComponentsMixin,
    SecurityMixin,
    PermissionsMixin,
    NotificationsMixin,
    WorkflowsMixin,
    DataPlaneMixin,
    AutomationRuleClient,
):
    """Jira Cloud dialect. Company-managed and team-managed projects alike
    share this surface; team-managed writes live in a separate dialect
    (see ``stint.dialects.jira.tmp``). Automation rule-management endpoints
    (a different host) come from the ``AutomationRuleClient`` mixin.
    """

    name: ClassVar[str] = "jira_cloud"
    api_root: ClassVar[str] = "/rest/api/3"
    expected_deployment_type: ClassVar[str] = "Cloud"
    field_config_items_segment: ClassVar[str] = "fields"
    user_search_param: ClassVar[str] = "query"
    user_search_id_field: ClassVar[str] = "accountId"
    # Attachment upload CSRF guard: Jira 403s the multipart POST without it.
    ATTACHMENT_TOKEN: ClassVar[str] = "no-check"

    # Field configuration API generations. Atlassian retired classic field
    # configurations on Jira Cloud in May 2026 and replaced them with the
    # Field Schemes API. The rollout was progressive, so two Cloud tenants on
    # the same stint version can legitimately need different calls; the
    # dialect probes once per engine instance and routes accordingly.
    FIELD_CONFIG_API_V1: ClassVar[str] = "v1"
    FIELD_CONFIG_API_V2: ClassVar[str] = "v2"
    FIELD_SCHEMES_SEGMENT: ClassVar[str] = "config/fieldschemes"
    # The v2 bulk endpoints cap each request at 100 top-level field ids.
    FIELD_SCHEME_BATCH_SIZE: ClassVar[int] = 100
    # Jira caps custom-field option creates at 1000 per POST.
    OPTION_CREATE_BATCH_SIZE: ClassVar[int] = 1000
    # Endpoints taking a repeated ``projectId`` query filter cap it around
    # 100 ids per request; beyond that they 400 (all reflection fails) or
    # silently truncate (missing bindings fabricate scheme drift). (M10)
    PROJECT_FILTER_BATCH_SIZE: ClassVar[int] = 50

    def __init__(self, client: JiraHTTPClient) -> None:
        self.client = client
        self._lead_cache: dict[str, str] = {}
        self._user_cache: dict[str, str] = {}
        self._field_config_api_cache: str | None = None
        self._all_field_ids_cache: frozenset[str] | None = None
        self._all_field_ids_task: asyncio.Task[frozenset[str]] | None = None
        self._work_type_ids_cache: frozenset[str] | None = None
        # Lockout-guard facts, cached for the life of the dialect instance.
        self._my_account_id_cache: str | None = None
        self._user_groups_cache: dict[str, frozenset[str]] = {}
        self._role_membership_cache: dict[tuple[str, str], set[str]] = {}
        self._global_roles_cache: dict[str, str] | None = None
        self._global_roles_folded: dict[str, str] | None = None
        self._project_roles_cache: dict[str, dict[str, str]] = {}
        self._project_roles_folded: dict[str, dict[str, str]] = {}
        # Classic project list and scheme bindings, reused by lockout guards
        # for the life of the dialect instance. Writes that change either
        # drop the matching cache.
        self._company_managed_projects_cache: tuple[tuple[str, str], ...] | None = None
        self._permission_scheme_bindings_cache: dict[str, str | None] = {}
        self._notification_scheme_bindings_cache: dict[str, str | None] = {}
        self._security_scheme_bindings_cache: dict[str, str | None] = {}
        # Default field-context ids, reused by option reads and writes for
        # the life of the dialect instance. Field delete drops the entry.
        self._default_context_id_cache: dict[str, str | None] = {}
        # Automation rule-management client state (mixin attributes).
        self._cloud_id_cache: str | None = None
        self._automation_actor_cache: str | None = None

    # ── Detection ────────────────────────────────────────────────────
    async def detect(self) -> bool:
        info = await self._server_info()
        if info.deployment_type != self.expected_deployment_type:
            return False
        # Warm the per-tenant field-configuration API choice now that we know
        # this is a Cloud tenant. Cached for the life of the dialect instance.
        await self.field_config_api()
        return True

    async def _server_info(self) -> ServerInfoSnapshot:
        payload = await self.client.get_json(f"{self.api_root}/serverInfo")
        if not isinstance(payload, dict):
            # An empty body or a non-object payload (proxy, captive portal)
            # must raise a StintError, not an AttributeError. (M16)
            raise ReflectionError(
                f"{self.api_root}/serverInfo returned {type(payload).__name__} instead of a JSON object"
            )
        return ServerInfoSnapshot(
            deployment_type=str(payload.get("deploymentType", "")),
            version=str(payload.get("version", "")),
            base_url=str(payload.get("baseUrl", self.client.base_url)),
        )

    async def server_info(self) -> ServerInfoSnapshot:
        """Public read of the server identity (``stint doctor``'s first line)."""
        return await self._server_info()

    async def get_project(self, project_key: str) -> dict[str, Any]:
        """``GET /project/{key}`` — existence + browsability probe.

        Documented requirement: Browse projects project permission (no
        admin). ``stint doctor`` uses it to verify a declared project is
        readable before checking permissions on it; 404/403 surface as
        the client's NotFoundError/PermissionError."""
        payload = await self.client.get_json(f"{self.api_root}/project/{project_key}")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"{self.api_root}/project/{project_key} returned {type(payload).__name__} instead of a JSON object"
            )
        return payload

    # ── Full reflection ──────────────────────────────────────────────
    async def reflect(self, *, state: StateFile | None = None) -> Snapshot:
        # The stages are independent tenant-wide listings, so they run
        # concurrently: startup check pays this whole snapshot, and the
        # serial baseline measured 96 s on a small tenant (2026-12-04,
        # scripts/bench_reflect.py) with per-entity sub-fetches inside
        # each stage dominating. The client's in-flight limiter bounds
        # the fan-out, so 429 pressure stays capped.
        #
        # Nested reads (field contexts/options, screen tabs, project
        # roles, permission bindings, security members) run only for
        # state ids and declared names when a schema or state file is
        # in play. Catalog listings stay tenant-wide so stamp can still
        # match by name. ``stint reflect`` loads neither and dumps the
        # whole tenant.
        scope = build_reflection_scope(state)
        # The capability probe is awaited first, not gathered: several
        # stages consult its cached result, and probing once up front
        # keeps them reading the cache instead of double-probing.
        await self.field_config_api()
        # The stages are independent tenant-wide listings, so they run
        # concurrently (see the comment on _ReflectedTenant for why the
        # unpacking is cast).
        gathered = cast(
            "_ReflectedTenant",
            await asyncio.gather(
                self._server_info(),
                self._reflect_custom_fields(scope),
                self._reflect_issuetypes(),
                self._reflect_projects(scope),
                self._reflect_screens(scope),
                self._reflect_screen_schemes(),
                self._reflect_issuetype_schemes(),
                self._reflect_issuetype_screen_schemes(),
                self._reflect_field_configurations(),
                self._reflect_field_configuration_schemes(),
                self._reflect_issue_security_schemes(scope),
                self._reflect_permission_schemes(),
                self._reflect_notification_schemes(),
                self._reflect_global_project_roles(),
                self._reflect_workflows(),
                self._reflect_workflow_schemes(),
            ),
        )
        (
            info,
            custom_fields,
            issuetypes,
            projects,
            screens,
            screen_schemes,
            its,
            itss,
            field_configurations,
            fcs,
            security_schemes,
            permission_schemes,
            notification_schemes,
            role_bundle,
            statuses_and_workflows,
            workflow_schemes,
        ) = gathered
        statuses, workflows = statuses_and_workflows
        project_roles, project_role_descriptions = role_bundle
        # Automation rules reflect only when the schema declares any: the
        # rule-management API lives on another host and costs one GET per
        # rule, and a schema without rules never reads them (undeclared
        # rules are unmanaged either way).
        automation_rules: dict[str, AutomationRuleSnapshot] = {}
        if registry.automation_rules or registry.automation_rule_schemes:
            automation_rules = await self.reflect_automation_rules()
        components, versions = await self._reflect_components_and_versions(projects, scope, state)
        priorities: dict[str, PrioritySnapshot] = await self.reflect_priorities()
        resolutions: dict[str, ResolutionSnapshot] = await self.reflect_resolutions()
        return Snapshot(
            server_info=info,
            custom_fields=custom_fields,
            issuetypes=issuetypes,
            projects=projects,
            screens=screens,
            screen_schemes=screen_schemes,
            issuetype_schemes=its,
            issuetype_screen_schemes=itss,
            field_configurations=field_configurations,
            field_configuration_schemes=fcs,
            security_schemes=security_schemes,
            permission_schemes=permission_schemes,
            notification_schemes=notification_schemes,
            project_roles=project_roles,
            project_role_descriptions=project_role_descriptions,
            statuses=statuses,
            workflows=workflows,
            workflow_schemes=workflow_schemes,
            automation_rules=automation_rules,
            components=components,
            versions=versions,
            priorities=priorities,
            resolutions=resolutions,
        )


__all__ = [
    "JiraCloudDialect",
    "_anonymous_credentials_problem",
    "_as_api_int",
    "_failed_field_rows",
    "_field_scheme_required",
    "_is_duplicate_member_400",
    "_is_retired_field_configuration_error",
    "_maybe_wrap_retired_field_configuration",
    "_transport_body",
    "_unassociated_fields_as_hidden",
]
