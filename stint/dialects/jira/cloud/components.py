"""Project components and versions."""

from __future__ import annotations

import asyncio
import warnings
from typing import Any

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import _body, _expect_id
from stint.dialects.jira.cloud.reflect_scope import ReflectionScope
from stint.exceptions import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    NotFoundError,
    PermissionError,
    ReflectionError,
)
from stint.registry import registry
from stint.state.snapshot import ComponentSnapshot, ProjectSnapshot, VersionSnapshot


def _warn_skipped_404_project_walks(kind: str, skipped: list[str]) -> None:
    """One summary when a component or version listing 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


def _lead_account_id(payload: dict[str, Any]) -> str:
    lead = payload.get("lead")
    if isinstance(lead, dict):
        account_id = str(lead.get("accountId") or "")
        if account_id:
            return account_id
    elif lead:
        return str(lead)
    return str(payload.get("leadAccountId") or "")


def _parse_component(entry: dict[str, Any], *, project_key: str, project_id: str) -> ComponentSnapshot:
    return ComponentSnapshot(
        id=str(entry.get("id") or ""),
        name=str(entry.get("name") or ""),
        description=str(entry.get("description") or ""),
        project_key=str(entry.get("project") or project_key),
        project_id=str(entry.get("projectId") or project_id),
        lead_account_id=_lead_account_id(entry),
        assignee_type=str(entry.get("assigneeType") or "PROJECT_DEFAULT"),
        issue_count=int(entry.get("issueCount") or 0),
    )


def _parse_version(entry: dict[str, Any], *, project_key: str, project_id: str) -> VersionSnapshot:
    return VersionSnapshot(
        id=str(entry.get("id") or ""),
        name=str(entry.get("name") or ""),
        description=str(entry.get("description") or ""),
        project_key=project_key,
        project_id=str(entry.get("projectId") or project_id),
        start_date=str(entry.get("startDate") or ""),
        release_date=str(entry.get("releaseDate") or ""),
        released=bool(entry.get("released")),
        archived=bool(entry.get("archived")),
        issue_count=int(entry.get("issuesFixedCount") or 0) + int(entry.get("issuesAffectedCount") or 0),
    )


class ComponentsMixin(CloudDialectBase):
    """Mixin: project components and versions."""

    def _should_reflect_components_and_versions(self, state: Any | None) -> bool:
        if registry.components or registry.versions:
            return True
        if state is None:
            return True
        return bool(getattr(state, "components", None) or getattr(state, "versions", None))

    async def _reflect_components_and_versions(
        self,
        projects: dict[str, ProjectSnapshot],
        scope: ReflectionScope | None,
        state: Any | None = None,
    ) -> tuple[dict[str, ComponentSnapshot], dict[str, VersionSnapshot]]:
        if not projects or not self._should_reflect_components_and_versions(state):
            return {}, {}
        scoped = [proj for proj in projects.values() if scope is None or scope.includes_project(proj.id, proj.key)]
        if not scoped:
            return {}, {}
        # return_exceptions keeps one vanished project from failing the whole
        # reflect; any other error still raises. A 404 on either listing means
        # the project disappeared after the project search.
        component_results, version_results = await asyncio.gather(
            asyncio.gather(
                *(self._reflect_project_components(proj) for proj in scoped),
                return_exceptions=True,
            ),
            asyncio.gather(
                *(self._reflect_project_versions(proj) for proj in scoped),
                return_exceptions=True,
            ),
        )
        components: dict[str, ComponentSnapshot] = {}
        versions: dict[str, VersionSnapshot] = {}
        skipped_projects: list[str] = []
        for proj, component_bundle, version_bundle in zip(scoped, component_results, version_results, strict=True):
            component_missing = isinstance(component_bundle, NotFoundError)
            version_missing = isinstance(version_bundle, NotFoundError)
            if isinstance(component_bundle, BaseException) and not component_missing:
                raise component_bundle
            if isinstance(version_bundle, BaseException) and not version_missing:
                raise version_bundle
            if component_missing or version_missing:
                skipped_projects.append(f"{proj.id} ({proj.key})")
                continue
            components.update(component_bundle)
            versions.update(version_bundle)
        _warn_skipped_404_project_walks("project component or version listing(s)", skipped_projects)
        return components, versions

    async def _reflect_project_components(self, project: ProjectSnapshot) -> dict[str, ComponentSnapshot]:
        found: dict[str, ComponentSnapshot] = {}
        async for entry in common.paginate(
            self.client,
            f"{self.api_root}/project/{project.key}/component",
        ):
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            snap = _parse_component(entry, project_key=project.key, project_id=project.id)
            found[snap.id] = snap
        return found

    async def _reflect_project_versions(self, project: ProjectSnapshot) -> dict[str, VersionSnapshot]:
        found: dict[str, VersionSnapshot] = {}
        async for entry in common.paginate(
            self.client,
            f"{self.api_root}/project/{project.key}/version",
        ):
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            snap = _parse_version(entry, project_key=project.key, project_id=project.id)
            found[snap.id] = snap
        return found

    async def find_project_component_id(self, project_key: str, name: str) -> str | None:
        matches: list[str] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/project/{project_key}/component"):
            if isinstance(entry, dict) and str(entry.get("name") or "") == name and entry.get("id"):
                matches.append(str(entry["id"]))
        if not matches:
            async for entry in common.paginate(self.client, f"{self.api_root}/project/{project_key}/component"):
                if (
                    isinstance(entry, dict)
                    and str(entry.get("name") or "").casefold() == name.casefold()
                    and entry.get("id")
                ):
                    matches.append(str(entry["id"]))
        return _one_named_id("component", project_key, name, matches)

    async def project_has_component_id(self, project_key: str, component_id: str) -> bool:
        async for entry in common.paginate(self.client, f"{self.api_root}/project/{project_key}/component"):
            if isinstance(entry, dict) and str(entry.get("id") or "") == component_id:
                return True
        return False

    async def find_project_version_id(self, project_key: str, name: str) -> str | None:
        matches: list[str] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/project/{project_key}/version"):
            if isinstance(entry, dict) and str(entry.get("name") or "") == name and entry.get("id"):
                matches.append(str(entry["id"]))
        if not matches:
            async for entry in common.paginate(self.client, f"{self.api_root}/project/{project_key}/version"):
                if (
                    isinstance(entry, dict)
                    and str(entry.get("name") or "").casefold() == name.casefold()
                    and entry.get("id")
                ):
                    matches.append(str(entry["id"]))
        return _one_named_id("version", project_key, name, matches)

    async def project_has_version_id(self, project_key: str, version_id: str) -> bool:
        async for entry in common.paginate(self.client, f"{self.api_root}/project/{project_key}/version"):
            if isinstance(entry, dict) and str(entry.get("id") or "") == version_id:
                return True
        return False

    async def create_component(
        self,
        *,
        project_key: str,
        name: str,
        description: str = "",
        lead_account_id: str = "",
        assignee_type: str = "PROJECT_DEFAULT",
    ) -> str:
        result = await self.client.post_json(
            f"{self.api_root}/component",
            json=_body(
                name=name,
                project=project_key,
                description=description or None,
                leadAccountId=lead_account_id or None,
                assigneeType=assignee_type or None,
            ),
        )
        return _expect_id(result, f"POST {self.api_root}/component")

    async def update_component(
        self,
        component_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        lead_account_id: str | None = None,
        assignee_type: str | None = None,
    ) -> None:
        await self.client.put_json(
            f"{self.api_root}/component/{component_id}",
            json=_body(
                name=name,
                description=description,
                leadAccountId=lead_account_id,
                assigneeType=assignee_type,
            ),
        )

    async def component_issue_count(self, component_id: str) -> int:
        payload = await self.client.get_json(f"{self.api_root}/component/{component_id}/relatedIssueCounts")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/component/{component_id}/relatedIssueCounts returned "
                f"{type(payload).__name__} instead of a count payload"
            )
        return int(payload.get("issueCount") or 0)

    async def delete_component(self, component_id: str, *, move_issues_to: str | None = None) -> None:
        params = {"moveIssuesTo": move_issues_to} if move_issues_to else None
        await self.client.delete(f"{self.api_root}/component/{component_id}", params=params)

    async def create_version(
        self,
        *,
        project_key: str,
        name: str,
        description: str = "",
        start_date: str = "",
        release_date: str = "",
        released: bool = False,
        archived: bool = False,
    ) -> str:
        result = await self.client.post_json(
            f"{self.api_root}/version",
            json=_body(
                name=name,
                project=project_key,
                description=description or None,
                startDate=start_date or None,
                releaseDate=release_date or None,
                released=released,
                archived=archived,
            ),
        )
        return _expect_id(result, f"POST {self.api_root}/version")

    async def update_version(
        self,
        version_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        start_date: str | None = None,
        release_date: str | None = None,
        released: bool | None = None,
        archived: bool | None = None,
    ) -> None:
        await self.client.put_json(
            f"{self.api_root}/version/{version_id}",
            json=_body(
                name=name,
                description=description,
                startDate=start_date,
                releaseDate=release_date,
                released=released,
                archived=archived,
            ),
        )

    async def version_issue_count(self, version_id: str) -> int:
        payload = await self.client.get_json(f"{self.api_root}/version/{version_id}/relatedIssueCounts")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/version/{version_id}/relatedIssueCounts returned "
                f"{type(payload).__name__} instead of a count payload"
            )
        return int(payload.get("issuesFixedCount") or 0) + int(payload.get("issuesAffectedCount") or 0)

    async def delete_version(self, version_id: str, *, move_issues_to: str | None = None) -> None:
        body: dict[str, int] = {}
        if move_issues_to:
            try:
                target = int(move_issues_to)
            except ValueError as exc:
                raise ConfigurationError(
                    f"delete_version: replacement id {move_issues_to!r} is not a Jira version id"
                ) from exc
            body = {"moveFixIssuesTo": target, "moveAffectedIssuesTo": target}
        try:
            await self.client.post_json(
                f"{self.api_root}/version/{version_id}/removeAndSwap",
                json=body,
            )
        except (AuthenticationError, BadRequestError) as exc:
            # Cloud answers version delete with 400 or 401 and this body when
            # the caller lacks Administer Projects. Site admin is not enough.
            if "does not have permission" in str(exc).lower():
                raise PermissionError(
                    f"version delete refused for {version_id}: {exc}. "
                    "Jira requires Administer Projects on the project that contains the version."
                ) from exc
            raise


def _one_named_id(kind: str, project_key: str, name: str, matches: list[str]) -> str | None:
    unique = list(dict.fromkeys(matches))
    if not unique:
        return None
    if len(unique) > 1:
        raise ConfigurationError(
            f"{kind} name {name!r} on project {project_key!r} matches multiple Jira objects "
            f"({', '.join(unique)}); refusing to guess"
        )
    return unique[0]
