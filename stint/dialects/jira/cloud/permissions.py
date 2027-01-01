"""Permission schemes and grants."""

from __future__ import annotations

import asyncio
import warnings
from typing import Any

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import (
    _body,
    _expect_id,
    _transport_body,
)
from stint.exceptions import (
    BadRequestError,
    ConfigurationError,
    NotFoundError,
    ReflectionError,
)
from stint.holders import HolderKind, is_holder_kind
from stint.state.snapshot import (
    PermissionSchemeSnapshot,
)


def _warn_skipped_404_permission_scheme_walks(kind: str, skipped: list[str]) -> None:
    """One summary when a project permission-scheme binding 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


class PermissionsMixin(CloudDialectBase):
    """Mixin: Permission schemes and grants."""

    async def projects_using_permission_scheme(self, scheme_id: str) -> list[tuple[str, str]]:
        """``(project_id, key)`` for classic projects bound to this permission scheme.

        There is no bulk "projects for scheme" endpoint, so this is a project
        search plus one scheme GET per classic project. Lockout checks call
        it: a grant removal applies to every bound project, including ones
        the schema does not manage.
        """
        projects = await self.list_company_managed_projects()
        if not projects:
            return []
        bindings = await self._reflect_project_permission_scheme_bindings([pid for pid, _ in projects])
        return [(pid, key) for pid, key in projects if bindings.get(pid) == scheme_id]

    async def _reflect_project_permission_scheme_bindings(
        self,
        project_ids: list[str],
    ) -> dict[str, str]:
        """project_id → permission-scheme id map.

        There is no bulk endpoint: one GET per project of
        ``/project/{id}/permissionscheme`` (which always answers — every
        project carries a scheme, Jira's default included). IDs come back as
        ints; stringify for snapshot parity.
        """
        missing = [project_id for project_id in project_ids if project_id not in self._permission_scheme_bindings_cache]
        if missing:
            # No bulk endpoint: one GET per project. Independent calls, so
            # they fan out. Cached per project for later lockout guards.
            # return_exceptions keeps one vanished project from failing the
            # whole reflect; any other error still raises. A 404 means the
            # project disappeared after the project listing. Skip without
            # caching so a later direct read still raises 404.
            payloads = await asyncio.gather(
                *(
                    self.client.get_json(f"{self.api_root}/project/{project_id}/permissionscheme")
                    for project_id in missing
                ),
                return_exceptions=True,
            )
            skipped_projects: list[str] = []
            for project_id, payload in zip(missing, payloads, strict=True):
                if isinstance(payload, BaseException):
                    if isinstance(payload, NotFoundError):
                        skipped_projects.append(project_id)
                        continue
                    raise payload
                if isinstance(payload, dict) and payload.get("id") is not None:
                    self._permission_scheme_bindings_cache[project_id] = str(payload["id"])
                else:
                    self._permission_scheme_bindings_cache[project_id] = None
            _warn_skipped_404_permission_scheme_walks("project permission-scheme binding(s)", skipped_projects)
        return {
            project_id: scheme_id
            for project_id in project_ids
            if (scheme_id := self._permission_scheme_bindings_cache.get(project_id)) is not None
        }

    async def _reflect_permission_schemes(self) -> dict[str, PermissionSchemeSnapshot]:
        """Reflect all permission schemes with their grants.

        ``GET /permissionscheme`` answers a bare
        ``{"permissionSchemes": [...]}`` envelope with no pagination keys, so
        like ``/issuesecurityschemes`` it must not go through
        ``common.paginate``. Grants are only included with
        ``expand=permissions``; without it every scheme would reflect
        grant-less and all declared grants would diff as phantom drift.
        """
        payload = await self.client.get_json(
            f"{self.api_root}/permissionscheme",
            params={"expand": "permissions"},
        )
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/permissionscheme returned "
                f"{type(payload).__name__} instead of a permissionSchemes envelope"
            )
        result: dict[str, PermissionSchemeSnapshot] = {}
        for entry in payload.get("permissionSchemes") or []:
            if not isinstance(entry, dict):
                raise ReflectionError(
                    f"GET {self.api_root}/permissionscheme included a non-object scheme entry: {str(entry)[:200]!r}"
                )
            scheme = common.parse_permission_scheme(entry)
            result[scheme.id] = scheme
        return result

    async def resolve_permission_holder(self, holder_type: str, holder_parameter: str) -> str:
        """Resolve a declared grant holder value to Jira's ``holder.parameter``
        form: user emails via user search; project role names via the global
        role listing. Groups and parameterless holders pass through."""
        if is_holder_kind(holder_type, HolderKind.USER):
            return await self.resolve_user(holder_parameter) if holder_parameter else ""
        if is_holder_kind(holder_type, HolderKind.PROJECT_ROLE):
            if not holder_parameter:
                raise ConfigurationError("projectRole grant holder requires a role name")
            return await self.get_global_role_id(holder_parameter)
        return holder_parameter

    # ── Permission schemes ───────────────────────────────────────────

    async def create_permission_scheme(
        self,
        *,
        name: str,
        description: str = "",
        permissions: list[dict[str, Any]] | None = None,
    ) -> str:
        """Create a permission scheme, optionally with inline grants.

        ``permissions`` entries: ``{"permission": <key>, "holder":
        {"type": <type>, "parameter": <param?>}}``. User holders must carry
        resolved accountIds; projectRole holders must carry resolved role
        ids (resolve both before calling).

        **Permissions required:** *Administer Jira* global permission.
        """
        body: dict[str, Any] = {"name": name, "description": description}
        if permissions:
            body["permissions"] = permissions
        result = await self.client.post_json(f"{self.api_root}/permissionscheme", json=body)
        return _expect_id(result, f"POST {self.api_root}/permissionscheme")

    async def update_permission_scheme(
        self,
        scheme_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        """Update a permission scheme's name/description only.

        The PUT endpoint *replaces all grants* when a permissions list is
        present, so this method never sends one — grant changes go through
        ``add_permission_grant`` / ``remove_permission_grant``.
        """
        body = _body(name=name, description=description)
        if not body:
            return
        await self.client.put_json(f"{self.api_root}/permissionscheme/{scheme_id}", json=body)

    async def delete_permission_scheme(self, scheme_id: str) -> None:
        """Delete a permission scheme. Jira refuses while a project uses it;
        the emitted delete order unbinds projects first."""
        await self.client.delete(f"{self.api_root}/permissionscheme/{scheme_id}")

    async def get_permission_scheme(self, scheme_id: str) -> PermissionSchemeSnapshot:
        """One permission scheme with its grants (``expand=permissions``).

        Read for op bookkeeping: grant ids are needed for removals and are
        not returned by the grant POST.
        """
        payload = await self.client.get_json(
            f"{self.api_root}/permissionscheme/{scheme_id}",
            params={"expand": "permissions"},
        )
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/permissionscheme/{scheme_id} returned "
                f"{type(payload).__name__} instead of a scheme payload"
            )
        return common.parse_permission_scheme(payload)

    async def find_permission_scheme_id_by_name(self, name: str) -> str | None:
        """Match an existing scheme by name (``copy_from`` resolution)."""
        payload = await self.client.get_json(f"{self.api_root}/permissionscheme")
        if not isinstance(payload, dict):
            return None
        for entry in payload.get("permissionSchemes") or []:
            if isinstance(entry, dict) and str(entry.get("name", "")).lower() == name.lower():
                return str(entry["id"])
        return None

    async def add_permission_grant(
        self,
        scheme_id: str,
        *,
        permission: str,
        holder_type: str,
        holder_parameter: str = "",
    ) -> str:
        """Add one grant to a permission scheme; returns the new grant id.

        Re-adding an identical grant 400s ("already exists"); that is the
        idempotent re-run case and is treated as done (the existing grant id
        is then resolved by the caller when needed).
        """
        holder: dict[str, str] = {"type": holder_type}
        if holder_parameter:
            holder["parameter"] = holder_parameter
        try:
            result = await self.client.post_json(
                f"{self.api_root}/permissionscheme/{scheme_id}/permission",
                json={"permission": permission, "holder": holder},
            )
        except BadRequestError as exc:
            if "already" in _transport_body(exc).lower():
                return ""
            raise
        return _expect_id(result, f"POST {self.api_root}/permissionscheme/{scheme_id}/permission")

    async def remove_permission_grant(self, scheme_id: str, grant_id: str) -> None:
        """Delete one grant by id. A 404 is treated as already-removed."""
        try:
            await self.client.delete(f"{self.api_root}/permissionscheme/{scheme_id}/permission/{grant_id}")
        except NotFoundError:
            return

    async def assign_permission_scheme(self, *, project_id: str, scheme_id: str) -> None:
        """Bind a permission scheme to a project. Synchronous (unlike the
        issue-security-scheme association, there is no task to poll)."""
        await self.client.put_json(
            f"{self.api_root}/project/{project_id}/permissionscheme",
            json={"id": scheme_id},
        )
        self._permission_scheme_bindings_cache.pop(project_id, None)

    async def get_project_permission_scheme_id(self, project_id: str) -> str | None:
        """The id of the scheme bound to a project (always exists in Jira)."""
        if project_id in self._permission_scheme_bindings_cache:
            return self._permission_scheme_bindings_cache[project_id]
        payload = await self.client.get_json(f"{self.api_root}/project/{project_id}/permissionscheme")
        scheme_id = str(payload["id"]) if isinstance(payload, dict) and payload.get("id") is not None else None
        self._permission_scheme_bindings_cache[project_id] = scheme_id
        return scheme_id
