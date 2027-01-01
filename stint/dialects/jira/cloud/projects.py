"""Projects, roles, users, issue types, and issue-type schemes."""

from __future__ import annotations

import asyncio
import dataclasses
import warnings
from typing import Any

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import (
    _anonymous_credentials_problem,
    _as_api_int,
    _body,
    _expect_id,
    _transport_body,
)
from stint.dialects.jira.cloud.reflect_scope import ReflectionScope
from stint.exceptions import (
    BadRequestError,
    ConfigurationError,
    NotFoundError,
    PermissionError,
    ReflectionError,
)
from stint.roles import casefold_role_index
from stint.state.snapshot import (
    IssueTypeSchemeSnapshot,
    IssueTypeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
)


def _warn_skipped_404_role_reads(kind: str, skipped: list[str]) -> None:
    """One summary when a role listing or actor GET 404s during reflect or check."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


class ProjectsMixin(CloudDialectBase):
    """Mixin: Projects, roles, users, issue types, and issue-type schemes."""

    # ── Issue types ──────────────────────────────────────────────────
    async def _reflect_issuetypes(self) -> dict[str, IssueTypeSnapshot]:
        raw = await self.client.get_json(f"{self.api_root}/issuetype")
        if not isinstance(raw, list):
            raise ReflectionError(f"{self.api_root}/issuetype returned non-list: {type(raw)}")
        return {it.id: it for it in (common.parse_issuetype(p) for p in raw)}

    # ── Projects ─────────────────────────────────────────────────────
    async def _reflect_projects(self, scope: ReflectionScope | None = None) -> dict[str, ProjectSnapshot]:
        result: dict[str, ProjectSnapshot] = {}
        async for entry in common.paginate(self.client, f"{self.api_root}/project/search"):
            proj = common.parse_project(entry)
            result[proj.key] = proj
        if not result:
            return result

        # Resolve per-project scheme bindings so the diff can detect drift
        # against existing projects (otherwise UpdateProject fires but no
        # SetProject*Scheme — schema-declared schemes go unbound). The
        # binding listings are independent, so they run concurrently; the
        # client's in-flight limiter bounds the fan-out.
        # Permission bindings and role actors are one GET per project (and
        # per role), so a scoped run limits those to state ids and declared
        # keys. The bulk scheme-binding listings stay tenant-wide.
        project_ids = [p.id for p in result.values()]
        scoped_ids = [p.id for p in result.values() if scope is None or scope.includes_project(p.id, p.key)]
        (
            its_map,
            itss_map,
            fcs_map,
            iss_map,
            perm_map,
            wf_scheme_map,
        ) = await asyncio.gather(
            self._reflect_project_scheme_bindings(
                f"{self.api_root}/issuetypescheme/project",
                project_ids=project_ids,
                scheme_key="issueTypeScheme",
            ),
            self._reflect_project_scheme_bindings(
                f"{self.api_root}/issuetypescreenscheme/project",
                project_ids=project_ids,
                scheme_key="issueTypeScreenScheme",
            ),
            self._reflect_project_field_configuration_bindings(project_ids),
            self._reflect_project_issue_security_bindings(project_ids),
            self._reflect_project_permission_scheme_bindings(scoped_ids),
            self._reflect_project_scheme_bindings(
                f"{self.api_root}/workflowscheme/project",
                project_ids=project_ids,
                scheme_key="workflowScheme",
            ),
        )
        notif_map = await self._reflect_project_notification_scheme_bindings(project_ids)
        scoped_projs = [proj for proj in result.values() if proj.id in set(scoped_ids)]
        # Nested role reads stay on scoped projects (state ids + declared
        # keys). return_exceptions keeps one 404 from failing the whole
        # reflect; any other error still raises.
        roles_list = await asyncio.gather(
            *(self._reflect_project_roles(p.id) for p in scoped_projs),
            return_exceptions=True,
        )
        roles_map: dict[str, dict[str, tuple[RoleActorSnapshot, ...]]] = {}
        skipped_projects: list[str] = []
        for proj, roles in zip(scoped_projs, roles_list, strict=True):
            if isinstance(roles, BaseException):
                if isinstance(roles, NotFoundError):
                    skipped_projects.append(f"{proj.id} ({proj.key})")
                    continue
                raise roles
            roles_map[proj.id] = roles
        _warn_skipped_404_role_reads("project role listing(s)", skipped_projects)
        for key, proj in list(result.items()):
            result[key] = dataclasses.replace(
                proj,
                issuetype_scheme_id=its_map.get(proj.id),
                issuetype_screen_scheme_id=itss_map.get(proj.id),
                field_configuration_scheme_id=fcs_map.get(proj.id),
                issue_security_scheme_id=iss_map.get(proj.id),
                permission_scheme_id=perm_map.get(proj.id),
                notification_scheme_id=notif_map.get(proj.id),
                workflow_scheme_id=wf_scheme_map.get(proj.id, ""),
                roles=roles_map.get(proj.id, {}),
            )
        return result

    @staticmethod
    def _chunked_ids(project_ids: list[str], size: int) -> list[list[str]]:
        """Split an id list into request-sized chunks for bulk filters."""
        return [project_ids[i : i + size] for i in range(0, len(project_ids), size)]

    async def _reflect_project_field_configuration_bindings(
        self,
        project_ids: list[str],
    ) -> dict[str, str]:
        """project_id → field-scheme/configuration id map, for whichever API.

        The repeated ``projectId`` filter is chunked (M10): one request with
        every id on the tenant 400s or silently truncates beyond Jira's cap.
        """
        if not project_ids:
            return {}

        async def v1() -> dict[str, str]:
            return await self._reflect_project_scheme_bindings(
                f"{self.api_root}/fieldconfigurationscheme/project",
                project_ids=project_ids,
                scheme_key="fieldConfigurationScheme",
            )

        async def v2() -> dict[str, str]:
            out: dict[str, str] = {}
            for chunk in self._chunked_ids(project_ids, self.PROJECT_FILTER_BATCH_SIZE):
                async for entry in common.paginate(
                    self.client,
                    f"{self.api_root}/{self.FIELD_SCHEMES_SEGMENT}/projects",
                    extra_params={"projectId": [_as_api_int(pid) for pid in chunk]},
                ):
                    project_id = entry.get("projectId")
                    scheme_id = entry.get("schemeId")
                    if project_id is not None and scheme_id is not None:
                        out[str(project_id)] = str(scheme_id)
            return out

        return await self._v1_or_v2(v1, v2)

    async def _reflect_project_scheme_bindings(
        self,
        path: str,
        *,
        project_ids: list[str],
        scheme_key: str,
    ) -> dict[str, str]:
        """Inverts Atlassian's project-scheme listing into a project_id→scheme_id map.

        The endpoint returns ``{values: [{<scheme_key>: {id, ...}, projectIds: [...]}, ...]}``.
        Entries without ``<scheme_key>`` are treated as "no explicit binding" and skipped
        — those projects use Jira's default scheme and the ProjectSnapshot field stays None.

        The repeated ``projectId`` filter is chunked and the per-chunk maps
        merged (M10).
        """
        out: dict[str, str] = {}
        for chunk in self._chunked_ids(project_ids, self.PROJECT_FILTER_BATCH_SIZE):
            async for entry in common.paginate(
                self.client,
                path,
                extra_params={"projectId": chunk},
            ):
                scheme = entry.get(scheme_key)
                if not isinstance(scheme, dict):
                    continue
                scheme_id = scheme.get("id")
                if scheme_id is None:
                    continue
                for pid in entry.get("projectIds") or []:
                    out[str(pid)] = str(scheme_id)
        return out

    async def list_company_managed_projects(self) -> list[tuple[str, str]]:
        """``(id, key)`` for classic projects.

        Team-managed projects are skipped. Classic permission schemes and
        issue-security schemes are not their access model, and a lockout
        check against them would compare the wrong objects. Cached for the
        life of the dialect instance so lockout guards reuse one listing.
        """
        if self._company_managed_projects_cache is not None:
            return list(self._company_managed_projects_cache)
        found: list[tuple[str, str]] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/project/search"):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("style", "classic")) == "next-gen":
                continue
            project_id = str(entry.get("id", ""))
            key = str(entry.get("key", ""))
            if project_id and key:
                found.append((project_id, key))
        self._company_managed_projects_cache = tuple(found)
        return found

    def _invalidate_project_list_cache(self) -> None:
        """Drop the classic-project listing after a create or delete."""
        self._company_managed_projects_cache = None
        self._permission_scheme_bindings_cache.clear()
        self._notification_scheme_bindings_cache.clear()
        self._security_scheme_bindings_cache.clear()

    async def _reflect_project_roles(self, project_id: str) -> dict[str, tuple[RoleActorSnapshot, ...]]:
        """role name → actors for one project.

        ``GET /project/{id}/role`` answers a role-name → URL map; each role's
        actors come from ``GET /project/{id}/role/{roleId}``. Note the two
        meanings of "role" here: this maps the *tenant's* project roles into
        one project, so role sets can differ per project.
        """
        roles = await self.get_project_roles(project_id)
        # One GET per role; they are independent so they fan out (a
        # project with a dozen roles costs one round trip instead of
        # a dozen serial ones). A 404 on one role must not drop the rest.
        role_items = list(roles.items())
        payloads = await asyncio.gather(
            *(
                self.client.get_json(f"{self.api_root}/project/{project_id}/role/{role_id}")
                for _, role_id in role_items
            ),
            return_exceptions=True,
        )
        result: dict[str, tuple[RoleActorSnapshot, ...]] = {}
        skipped_roles: list[str] = []
        for (role_name, role_id), payload in zip(role_items, payloads, strict=True):
            if isinstance(payload, BaseException):
                if isinstance(payload, NotFoundError):
                    skipped_roles.append(f"{project_id}/{role_id} ({role_name!r})")
                    continue
                raise payload
            if not isinstance(payload, dict):
                continue
            result[str(role_name)] = common.parse_role_actors(payload.get("actors") or [])
        _warn_skipped_404_role_reads("project role actor read(s)", skipped_roles)
        return result

    async def _reflect_global_project_roles(self) -> tuple[dict[str, str], dict[str, str]]:
        """Global project-role name → id, and name → description.

        ``GET /rest/api/3/role``. Used to compare permission-scheme grants
        whose holder is a projectRole, and to adopt or create declared
        ``Role`` objects. Returns empty maps when the endpoint is
        unavailable (older/oddball tenants), which degrades grant-holder
        comparison to "cannot verify role holders" instead of inventing
        drift.
        """
        names: dict[str, str] = {}
        descriptions: dict[str, str] = {}
        try:
            async for entry in common.paginate(self.client, f"{self.api_root}/role"):
                if not isinstance(entry, dict):
                    continue
                name, role_id = common.parse_global_role(entry)
                if name and role_id:
                    names[name] = role_id
                    descriptions[name] = str(entry.get("description") or "")
        except NotFoundError:
            return {}, {}
        return names, descriptions

    # ── Issue type schemes ───────────────────────────────────────────
    async def _reflect_issuetype_schemes(self) -> dict[str, IssueTypeSchemeSnapshot]:
        """Reflect global IssueTypeSchemes and their member issuetypes.

        Cloud serves the scheme list at /issuetypescheme and the member
        list at /issuetypescheme/mapping. The mapping endpoint is paginated
        and returns every classic-project row when ``issueTypeSchemeId`` is
        omitted, so reflection pages it once and groups by scheme.
        """
        headers: list[Any] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/issuetypescheme"):
            headers.append(common.parse_issuetype_scheme_header(entry))
        members_by_scheme = await self._reflect_issuetype_scheme_members_by_scheme() if headers else {}
        result: dict[str, IssueTypeSchemeSnapshot] = {}
        for header in headers:
            result[header.id] = IssueTypeSchemeSnapshot(
                id=header.id,
                name=header.name,
                description=header.description,
                issuetype_ids=tuple(members_by_scheme.get(header.id, ())),
                default_issuetype_id=header.default_issuetype_id,
            )
        return result

    async def _reflect_issuetype_scheme_members_by_scheme(self) -> dict[str, list[str]]:
        """One paginated ``GET /issuetypescheme/mapping``, grouped by scheme id."""
        grouped: dict[str, list[str]] = {}
        async for entry in common.paginate(self.client, f"{self.api_root}/issuetypescheme/mapping"):
            row_scheme_id, row_issuetype_id = common.parse_issuetype_scheme_mapping(entry)
            if row_scheme_id and row_issuetype_id:
                grouped.setdefault(row_scheme_id, []).append(row_issuetype_id)
        return grouped

    async def _reflect_issuetype_scheme_members(self, scheme_id: str) -> list[str]:
        """Cloud: list issuetype IDs belonging to a scheme via /issuetypescheme/mapping."""
        out: list[str] = []
        async for entry in common.paginate(
            self.client,
            f"{self.api_root}/issuetypescheme/mapping",
            extra_params={"issueTypeSchemeId": scheme_id},
        ):
            row_scheme_id, row_issuetype_id = common.parse_issuetype_scheme_mapping(entry)
            if row_scheme_id == scheme_id and row_issuetype_id:
                out.append(row_issuetype_id)
        return out

    # ── Issue type schemes ───────────────────────────────────────────
    async def create_issuetype_scheme(
        self,
        *,
        name: str,
        issuetype_ids: list[str],
        default_issuetype_id: str,
        description: str = "",
    ) -> str:
        """Create an IssueTypeScheme. ``issuetype_ids`` must contain at least
        one standard (non-subtask) issuetype id, and ``default_issuetype_id``
        must be in that list. Jira enforces both constraints."""
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "issueTypeIds": list(issuetype_ids),
            "defaultIssueTypeId": default_issuetype_id,
        }
        result = await self.client.post_json(
            f"{self.api_root}/issuetypescheme",
            json=body,
        )
        # Cloud returns {"issueTypeSchemeId": "..."} from this endpoint, unlike
        # most create endpoints which return {"id": ...}.
        if isinstance(result, dict) and "issueTypeSchemeId" in result:
            return str(result["issueTypeSchemeId"])
        return _expect_id(result, f"POST {self.api_root}/issuetypescheme")

    async def update_issuetype_scheme(
        self,
        scheme_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        default_issuetype_id: str | None = None,
    ) -> None:
        body = _body(name=name, description=description, defaultIssueTypeId=default_issuetype_id)
        if not body:
            return
        await self.client.put_json(
            f"{self.api_root}/issuetypescheme/{scheme_id}",
            json=body,
        )

    async def set_issuetype_scheme_issuetypes(
        self,
        scheme_id: str,
        *,
        issuetype_ids: list[str],
    ) -> None:
        """Reconcile the scheme's member issuetype list to ``issuetype_ids``.

        Cloud has no single "replace members" call, so this composes three
        primitives:
          - ``PUT /issuetypescheme/{id}/issuetype`` adds missing members. The
            endpoint appends to the scheme and rejects any id it already
            contains, so only absent ids are sent.
          - ``DELETE /issuetypescheme/{id}/issuetype/{issueTypeId}`` removes
            each surplus member. Jira 400s removals it cannot do (member in
            use by issues, last standard member, members of the global
            default scheme); that surfaces as a BadRequestError rather than
            being swallowed.
          - ``PUT /issuetypescheme/{id}/issuetype/move`` fixes the ordering.
        """
        desired = list(dict.fromkeys(issuetype_ids))
        current = await self._reflect_issuetype_scheme_members(scheme_id)
        to_add = [i for i in desired if i not in set(current)]
        to_remove = [i for i in current if i not in set(desired)]
        if to_add:
            await self.client.put_json(
                f"{self.api_root}/issuetypescheme/{scheme_id}/issuetype",
                json={"issueTypeIds": to_add},
            )
        for issue_type_id in to_remove:
            await self.client.delete(f"{self.api_root}/issuetypescheme/{scheme_id}/issuetype/{issue_type_id}")
        # Expected server order after the mutations: survivors keep their
        # relative order, adds are appended in the order they were sent.
        members = [i for i in current if i not in to_remove] + to_add
        if members == desired:
            return
        await self._reorder_issuetype_scheme_members(scheme_id, members, desired)

    @staticmethod
    def _sim_move(
        members: list[str],
        issue_type_id: str,
        *,
        after: str | None = None,
        position: str | None = None,
    ) -> list[str]:
        """Mirror of the documented effect of one ``/issuetype/move`` call:
        take ``issue_type_id`` out and insert it after ``after`` (or at
        ``position``). Used to decide whether a move is still needed."""
        rest = [i for i in members if i != issue_type_id]
        if position == "First":
            index = 0
        elif position == "Last":
            index = len(rest)
        else:
            index = rest.index(after or "") + 1
        rest.insert(index, issue_type_id)
        return rest

    async def _reorder_issuetype_scheme_members(
        self,
        scheme_id: str,
        current: list[str],
        desired: list[str],
    ) -> None:
        """Issue ``/issuetype/move`` calls until members match ``desired``.

        The move endpoint places the listed ids directly after ``after`` (or
        at ``position``), keeping their relative order. Fix the head with a
        First move, then walk the tail: each out-of-place member moves to
        directly follow its desired predecessor.
        """
        if current[0] != desired[0]:
            await self.client.put_json(
                f"{self.api_root}/issuetypescheme/{scheme_id}/issuetype/move",
                json={"issueTypeIds": [desired[0]], "position": "First"},
            )
            current = self._sim_move(current, desired[0], position="First")
        for i in range(1, len(desired)):
            member = desired[i]
            if i < len(current) and current[i] == member:
                continue
            anchor = desired[i - 1]
            await self.client.put_json(
                f"{self.api_root}/issuetypescheme/{scheme_id}/issuetype/move",
                json={"issueTypeIds": [member], "after": anchor},
            )
            current = self._sim_move(current, member, after=anchor)
        if current != desired:
            raise ReflectionError(
                f"reordering issuetype scheme {scheme_id} did not converge: expected {desired}, computed {current}"
            )

    async def delete_issuetype_scheme(self, scheme_id: str) -> None:
        await self.client.delete(f"{self.api_root}/issuetypescheme/{scheme_id}")

    async def set_project_issuetype_scheme(
        self,
        *,
        project_id: str,
        scheme_id: str,
    ) -> None:
        await self.client.put_json(
            f"{self.api_root}/issuetypescheme/project",
            json={"issueTypeSchemeId": scheme_id, "projectId": project_id},
        )

    # ── Issue types ──────────────────────────────────────────────────
    async def find_issuetype_id_by_name(self, name: str) -> str | None:
        """Return the id of an existing issue type with this exact name, else None.

        Only global issue types are considered. Names are unique among global
        types, but a tenant with team-managed projects also exposes same-named
        project-scoped types in ``/issuetype``; those cannot be managed through
        the global endpoints, so matching one would 400 at apply time. (#8)
        """
        for it in (await self._reflect_issuetypes()).values():
            if it.name == name and not it.project_scoped:
                return it.id
        return None

    async def create_issuetype(
        self,
        *,
        name: str,
        description: str = "",
        subtask: bool = False,
        avatar_id: str | None = None,
    ) -> str:
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "type": "subtask" if subtask else "standard",
        }
        result = await self.client.post_json(f"{self.api_root}/issuetype", json=body)
        # A fresh work type won't be in the cached id list; without this,
        # "visible everywhere except X" restrictions silently exclude it. (M11)
        self._work_type_ids_cache = None
        it_id = _expect_id(result, f"POST {self.api_root}/issuetype")
        # Cloud ignores avatarId on POST /issuetype (live: create always
        # lands on the default 10300). PUT after create is what sticks.
        if avatar_id is not None:
            await self.update_issuetype(it_id, avatar_id=avatar_id)
        return it_id

    async def delete_issuetype(self, issuetype_id: str) -> None:
        await self.client.delete(f"{self.api_root}/issuetype/{issuetype_id}")
        # The cached list still holds the deleted id, which would silently
        # appear in "all except" restrictions. Invalidate, mirroring the
        # field-id cache reset in create_custom_field/delete_custom_field. (M11)
        self._work_type_ids_cache = None

    async def update_issuetype(
        self,
        issuetype_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        avatar_id: str | None = None,
    ) -> None:
        body = _body(name=name, description=description, avatarId=int(avatar_id) if avatar_id is not None else None)
        if not body:
            return
        await self.client.put_json(
            f"{self.api_root}/issuetype/{issuetype_id}",
            json=body,
        )

    # ── Projects ─────────────────────────────────────────────────────
    async def resolve_lead(self, lead: str) -> str:
        """Resolve a project-lead email to the platform user identifier.

        Schemas declare ``__lead__`` as an email; Cloud resolves it to an
        ``accountId``. A value without an ``@`` is assumed already-resolved
        and passed through unchanged, so schemas that still set a raw
        accountId keep working.

        Resolution calls ``GET {api_root}/user/search``, which requires the
        "Browse users and groups" global permission. A 403 there surfaces as
        a ConfigurationError with guidance rather than a raw transport error.
        Results are cached per engine run.
        """
        return await self._resolve_user_id(lead)

    async def resolve_user(self, value: str) -> str:
        """Resolve an email to the platform user id for data-plane fields
        (assignee, reporter, UserField, MultiUserField).

        Same search and selection rules as the lead resolver and the same
        per-engine cache — one lookup per email no matter how many issues
        or fields name the same person. A value without an ``@`` is assumed
        already-resolved and passed through unchanged.
        """
        return await self._resolve_user_id(value)

    async def _resolve_user_id(self, value: str) -> str:
        """Shared user-search core for lead and field resolution."""
        if "@" not in value:
            return value
        cached = self._user_cache.get(value)
        if cached is not None:
            return cached
        try:
            users = await self.client.get_json(
                f"{self.api_root}/user/search",
                params={self.user_search_param: value},
            )
        except PermissionError as exc:
            raise ConfigurationError(
                f"Cannot resolve user {value!r}: the API token lacks the "
                f"'Browse users and groups' permission required for user search. "
                f"Grant it, or set the field to a resolved "
                f"{self.user_search_id_field} directly."
            ) from exc
        if not isinstance(users, list) or not users:
            # An empty search is ambiguous: either the address is wrong/hidden
            # or Jira ran the request ANONYMOUSLY — an expired/revoked API
            # token makes tenant reads come back as-if-unauthenticated
            # instead of 401-ing (GET /project/{key} misses, GET /user/search
            # returns []). Distinguish the cause via /myself before blaming
            # the address (measured live 2026-11-30: the lead migration
            # failed with "No Jira user found" for several rounds before the
            # expired token was found).
            credentials_problem = await _anonymous_credentials_problem(self.client)
            if credentials_problem:
                raise ConfigurationError(
                    f"Cannot resolve user {value!r}: {credentials_problem} "
                    f"(an expired or revoked API token makes Jira Cloud run "
                    f"requests anonymously, so every lookup comes back empty — "
                    f"check the token before the address)."
                )
        resolved = self._pick_user_id(value, users)
        self._user_cache[value] = resolved
        return resolved

    def _pick_user_id(self, value: str, users: Any) -> str:
        """Select the user id for ``value`` from a user-search result list.

        Prefers an exact (case-insensitive) ``emailAddress`` match; falls back
        to the sole result when email is hidden (GDPR strips it on Cloud).
        Raises ConfigurationError when nothing usable is found.
        """
        if not isinstance(users, list) or not users:
            raise ConfigurationError(f"No Jira user found for email {value!r}.")
        matches = [u for u in users if str(u.get("emailAddress", "")).lower() == value.lower()]
        if matches:
            chosen = matches[0]
        elif len(users) == 1:
            chosen = users[0]
        else:
            raise ConfigurationError(
                f"Email {value!r} matched {len(users)} users but none by exact "
                f"email; cannot disambiguate. Set the field to a resolved "
                f"{self.user_search_id_field} directly."
            )
        user_id = chosen.get(self.user_search_id_field)
        if not user_id:
            raise ConfigurationError(f"Jira user for {value!r} has no {self.user_search_id_field}.")
        return str(user_id)

    async def create_project(
        self,
        *,
        key: str,
        name: str,
        project_type_key: str,
        lead: str,
        description: str = "",
        project_template_key: str | None = None,
    ) -> str:
        """Cloud takes ``leadAccountId``, not ``lead`` (username)."""
        body: dict[str, Any] = {
            "key": key,
            "name": name,
            "projectTypeKey": project_type_key,
            "leadAccountId": lead,
            "description": description,
        }
        if project_template_key:
            body["projectTemplateKey"] = project_template_key
        result = await self.client.post_json(f"{self.api_root}/project", json=body)
        self._invalidate_project_list_cache()
        return _expect_id(result, f"POST {self.api_root}/project")

    async def delete_project(self, *, project_id: str, project_key: str) -> None:
        """Cloud's delete-by-id is the safer call."""
        await self.client.delete(f"{self.api_root}/project/{project_id}")
        self._invalidate_project_list_cache()

    async def add_project_role_actor(
        self,
        project_id: str,
        *,
        role_name: str,
        account_id: str,
    ) -> None:
        """Add one user (by accountId) to a project role, resolved by name.

        ``POST /project`` grants the lead no project role; tenants whose
        default permission scheme grants ``BROWSE_PROJECTS`` only through
        roles leave the lead unable to browse the project they own. Jira's
        own UI flow adds the creator to a role; the REST create does not, so
        ``__lead_role__`` reproduces that step (live-tenant observed,
        2026-11: lead had ``CREATE_ISSUES``/``EDIT_ISSUES`` but
        ``BROWSE_PROJECTS: false``).

        Re-adding an actor that is already in the role 400s ("already in");
        that is the idempotent re-run case and is treated as done.
        """
        role_id = await self.resolve_project_role_id(project_id, role_name)
        try:
            await self.client.post_json(
                f"{self.api_root}/project/{project_id}/role/{role_id}",
                json={"user": [account_id]},
            )
        except BadRequestError as exc:
            if "already" in _transport_body(exc).lower():
                self.invalidate_role_memberships()
                return
            raise
        self.invalidate_role_memberships()

    async def resolve_project_role_id(self, project_id: str, role_name: str) -> str:
        """Resolve a project role by name to its id within a project."""
        try:
            roles = await self.get_project_roles(project_id)
        except ReflectionError as exc:
            raise ConfigurationError(
                f"GET /project/{project_id}/role did not return a role-name → URL mapping ({exc})."
            ) from exc
        found = self._project_roles_folded.get(project_id, {}).get(role_name.casefold())
        if found:
            return found
        raise ConfigurationError(
            f"Project {project_id} has no project role named {role_name!r}. Existing roles: {sorted(roles)}."
        )

    async def add_project_role_actors(
        self,
        project_id: str,
        *,
        role_id: str,
        users: list[str] | None = None,
        groups: list[str] | None = None,
    ) -> None:
        """Add users (accountIds) and/or groups (names) to a project role.

        Jira takes them as separate body keys on the same POST. Re-adding an
        actor that is already in the role 400s ("already in"); that is the
        idempotent re-run case and is treated as done.
        """
        body: dict[str, list[str]] = {}
        if users:
            body["user"] = list(users)
        if groups:
            body["group"] = list(groups)
        if not body:
            return
        try:
            await self.client.post_json(
                f"{self.api_root}/project/{project_id}/role/{role_id}",
                json=body,
            )
        except BadRequestError as exc:
            if "already" in _transport_body(exc).lower():
                self.invalidate_role_memberships()
                return
            raise
        self.invalidate_role_memberships()

    async def remove_project_role_actor(
        self,
        project_id: str,
        *,
        role_id: str,
        user: str | None = None,
        group: str | None = None,
    ) -> None:
        """Remove one user (accountId) or group (name) from a project role.

        Jira takes the actor as a query parameter; one actor per request.
        A 404 (role gone, actor gone) is treated as already-removed so
        re-runs stay idempotent.
        """
        params: dict[str, str] = {}
        if user:
            params["user"] = user
        elif group:
            params["group"] = group
        else:
            return
        try:
            await self.client.delete(
                f"{self.api_root}/project/{project_id}/role/{role_id}",
                params=params,
            )
        except NotFoundError:
            self.invalidate_role_memberships()
            return
        self.invalidate_role_memberships()

    async def get_project_roles(self, project_id: str) -> dict[str, str]:
        """Role name → role id for one project (the /role URL map, resolved)."""
        cached = self._project_roles_cache.get(project_id)
        if cached is not None:
            return cached
        roles = await self.client.get_json(f"{self.api_root}/project/{project_id}/role")
        if not isinstance(roles, dict):
            raise ReflectionError(
                f"GET {self.api_root}/project/{project_id}/role did not "
                f"return a role-name → URL mapping (got {type(roles).__name__})."
            )
        parsed = {str(name): str(url).rstrip("/").rsplit("/", 1)[-1] for name, url in roles.items()}
        self._project_roles_cache[project_id] = parsed
        self._project_roles_folded[project_id] = casefold_role_index(parsed)
        return parsed

    async def create_project_role(self, *, name: str, description: str = "") -> str:
        """Create a project role with no default actors.

        ``POST /rest/api/3/role``. A name conflict surfaces to the caller.
        ``create_project_role`` adopts a live role only when a pending
        marker from a prior attempt is already in state.
        """
        result = await self.client.post_json(
            f"{self.api_root}/role",
            json={"name": name, "description": description},
        )
        self._clear_role_caches()
        return _expect_id(result, f"POST {self.api_root}/role")

    async def update_project_role(self, role_id: str, *, name: str, description: str) -> None:
        """Replace a role's name and description. The PUT requires both."""
        await self.client.put_json(
            f"{self.api_root}/role/{role_id}",
            json={"name": name, "description": description},
        )
        # Cached role names and memberships still carry the old name.
        self._clear_role_caches()

    async def get_project_role(self, role_id: str) -> tuple[str, str]:
        """``(name, description)`` for one role. Used to fill a partial update."""
        payload = await self.client.get_json(f"{self.api_root}/role/{role_id}")
        if not isinstance(payload, dict):
            raise ReflectionError(f"GET /role/{role_id} returned {type(payload).__name__}")
        return str(payload.get("name", "")), str(payload.get("description") or "")

    async def delete_project_role(self, role_id: str, *, swap: str | None = None) -> None:
        """Delete a tenant-global role.

        ``swap`` is another role's id (Jira's ``swap`` query). Jira requires
        it when the role is still in use: grants, security members,
        workflow restricts, and actors move onto the replacement.
        """
        params = {"swap": swap} if swap else None
        await self.client.delete(f"{self.api_root}/role/{role_id}", params=params)
        self._clear_role_caches()

    async def get_global_role_id(self, name: str) -> str:
        """Resolve a project role name to its id via the global ``GET /role``
        listing (cached). Role ids are tenant-global, so a permission-scheme
        grant can resolve its holder before any project exists."""
        roles = await self._load_global_roles()
        found = (self._global_roles_folded or {}).get(name.casefold())
        if found:
            return found
        raise ConfigurationError(f"No project role named {name!r} exists in Jira. Known roles: {sorted(roles)}.")

    async def _load_global_roles(self) -> dict[str, str]:
        """Global role name → id, cached with a casefolded index."""
        if self._global_roles_cache is None:
            roles: dict[str, str] = {}
            async for entry in common.paginate(self.client, f"{self.api_root}/role"):
                role_name, role_id = common.parse_global_role(entry)
                if role_name and role_id:
                    roles[role_name] = role_id
            self._global_roles_cache = roles
            self._global_roles_folded = casefold_role_index(roles)
        return self._global_roles_cache

    def _clear_role_caches(self) -> None:
        self._global_roles_cache = None
        self._global_roles_folded = None
        self._project_roles_cache.clear()
        self._project_roles_folded.clear()
        self.invalidate_role_memberships()

    async def get_project_lead_account_id(self, project_id: str) -> str | None:
        """The project lead's accountId (``GET /project/{id}``), or None when
        the payload omits it. Used by the lockout guard."""
        payload = await self.client.get_json(f"{self.api_root}/project/{project_id}")
        lead = (payload or {}).get("lead") or {} if isinstance(payload, dict) else {}
        return str(lead.get("accountId", "")) or None

    async def get_project_role_actors(self, project_id: str, role_id: str) -> tuple[RoleActorSnapshot, ...]:
        """Read one project role's actors (used by the lockout guard)."""
        payload = await self.client.get_json(f"{self.api_root}/project/{project_id}/role/{role_id}")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/project/{project_id}/role/{role_id} returned "
                f"{type(payload).__name__} instead of a role payload"
            )
        return common.parse_role_actors(payload.get("actors") or [])

    async def project_role_memberships(self, project_id: str, account_id: str) -> set[str]:
        """Names of the project roles ``account_id`` is an actor of.

        Used by the lockout guard (plan time and op time) and by
        ``stint check``. Cached per (project, account) for the life of the
        dialect instance. A 404 on the project role listing or on one
        role's actor read means that project or role disappeared mid-walk:
        skip it and warn, matching project-role reflection. Other errors
        still raise.
        """
        cache_key = (project_id, account_id)
        cached = self._role_membership_cache.get(cache_key)
        if cached is not None:
            return cached
        groups = {name.casefold() for name in await self.user_groups(account_id)}
        memberships: set[str] = set()
        try:
            roles = await self.get_project_roles(project_id)
        except NotFoundError:
            _warn_skipped_404_role_reads("project role listing(s)", [project_id])
            self._role_membership_cache[cache_key] = memberships
            return memberships
        role_items = list(roles.items())
        actors_list = await asyncio.gather(
            *(self.get_project_role_actors(project_id, role_id) for _role_name, role_id in role_items),
            return_exceptions=True,
        )
        skipped_roles: list[str] = []
        for (role_name, role_id), actors in zip(role_items, actors_list, strict=True):
            if isinstance(actors, BaseException):
                if isinstance(actors, NotFoundError):
                    skipped_roles.append(f"{project_id}/{role_id} ({role_name!r})")
                    continue
                raise actors
            held = any(a.type == "user" and a.parameter == account_id for a in actors) or any(
                a.type == "group" and a.parameter.casefold() in groups for a in actors
            )
            if held:
                memberships.add(role_name)
        _warn_skipped_404_role_reads("project role actor read(s)", skipped_roles)
        self._role_membership_cache[cache_key] = memberships
        return memberships

    def invalidate_role_memberships(self) -> None:
        """Drop cached project-role memberships after a role write."""
        self._role_membership_cache.clear()
        self._project_roles_cache.clear()
        self._project_roles_folded.clear()

    async def my_account_id(self) -> str:
        """The accountId stint authenticates as (``GET /myself``). Cached."""
        if self._my_account_id_cache is None:
            payload = await self.client.get_json(f"{self.api_root}/myself")
            account_id = (payload or {}).get("accountId") if isinstance(payload, dict) else None
            if not account_id:
                raise ReflectionError("GET /myself returned no accountId")
            self._my_account_id_cache = str(account_id)
        return self._my_account_id_cache

    async def user_groups(self, account_id: str) -> frozenset[str]:
        """Group names the user belongs to (``GET /user?expand=groups``). Cached."""
        cached = self._user_groups_cache.get(account_id)
        if cached is not None:
            return cached
        payload = await self.client.get_json(
            f"{self.api_root}/user",
            params={"accountId": account_id, "expand": "groups"},
        )
        groups = (payload or {}).get("groups") or {}
        items = [item for item in (groups.get("items") or []) if isinstance(item, dict) and item.get("name")]
        size = groups.get("size")
        try:
            total = int(size) if size is not None else len(items)
        except (TypeError, ValueError):
            total = len(items)
        # ``expand=groups`` truncates ``items``. ``size`` is the real count.
        # A truncated list would hide a group the lockout guard relies on.
        if total > len(items):
            listed = await self.client.get_json(
                f"{self.api_root}/user/groups",
                params={"accountId": account_id},
            )
            if isinstance(listed, list):
                items = [item for item in listed if isinstance(item, dict) and item.get("name")]
        names = frozenset(str(item.get("name", "")) for item in items)
        self._user_groups_cache[account_id] = names
        return names

    async def my_project_permissions(self, project_id: str, permissions: list[str]) -> dict[str, bool]:
        """``GET /mypermissions?permissions=...&projectId=...`` as
        permission-key → havePermission. Used by the lockout guard."""
        payload = await self.client.get_json(
            f"{self.api_root}/mypermissions",
            params={"permissions": ",".join(permissions), "projectId": project_id},
        )
        out: dict[str, bool] = {}
        entries = (payload or {}).get("permissions") or {}
        for key, entry in entries.items():
            if isinstance(entry, dict):
                out[str(key)] = bool(entry.get("havePermission", False))
        return out

    async def my_global_permissions(self, permissions: list[str]) -> dict[str, bool]:
        """``GET /mypermissions?permissions=...`` (no project context) as
        permission-key → havePermission, for global keys (ADMINISTER,
        USER_PICKER). Used by ``stint doctor``: the preflight verdicts for
        admin-tier reads and user resolution come from here. The
        endpoint itself needs no permission (any authenticated caller)."""
        payload = await self.client.get_json(
            f"{self.api_root}/mypermissions",
            params={"permissions": ",".join(permissions)},
        )
        out: dict[str, bool] = {key: False for key in permissions}
        entries = (payload or {}).get("permissions") or {}
        for key, entry in entries.items():
            if isinstance(entry, dict) and str(key) in out:
                out[str(key)] = bool(entry.get("havePermission", False))
        return out

    async def my_project_permissions_by_key(self, project_key: str, permissions: list[str]) -> dict[str, bool]:
        """``GET /mypermissions?permissions=...&projectKey=...`` as
        permission-key → havePermission.

        Like ``my_project_permissions`` but keyed by project key: the
        preflight runs before any reflect, so no project id exists yet
        (ids come from state, which ``stint doctor`` does not require).
        The endpoint documents both ``projectId`` and ``projectKey``."""
        payload = await self.client.get_json(
            f"{self.api_root}/mypermissions",
            params={"permissions": ",".join(permissions), "projectKey": project_key},
        )
        out: dict[str, bool] = {key: False for key in permissions}
        entries = (payload or {}).get("permissions") or {}
        for key, entry in entries.items():
            if isinstance(entry, dict) and str(key) in out:
                out[str(key)] = bool(entry.get("havePermission", False))
        return out

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        lead: str | None = None,
        description: str | None = None,
    ) -> None:
        body = _body(name=name, leadAccountId=lead, description=description)
        if not body:
            return
        await self.client.put_json(
            f"{self.api_root}/project/{project_id}",
            json=body,
        )

    async def find_named_id(self, kind: str, name: str) -> str | None:
        """Return the id of the one live object of ``kind`` with this name.

        Used to resume a create that reached Jira and crashed before state
        was saved. Zero matches returns None. More than one match raises:
        adopting an arbitrary duplicate would bind the wrong object.
        """
        named = await self._named_objects(kind)
        matches = [object_id for object_id, object_name in named if object_name == name]
        if not matches:
            # Names are unique for some kinds and merely conventional for
            # others. A case-only difference is still the same object when
            # the exact spelling is absent.
            matches = [object_id for object_id, object_name in named if object_name.casefold() == name.casefold()]
        if not matches:
            return None
        if len(matches) > 1:
            raise ConfigurationError(
                f"find_named_id: {kind} name {name!r} matches multiple Jira objects ({', '.join(matches)}); "
                f"refusing to guess"
            )
        return matches[0]

    async def _named_objects(self, kind: str) -> list[tuple[str, str]]:
        if kind == "custom_field":
            found: list[tuple[str, str]] = []
            async for entry in self._iter_custom_field_payloads():
                if common.is_custom_field(entry):
                    found.append((str(entry.get("id", "")), str(entry.get("name", ""))))
            return found
        if kind == "security_scheme":
            payload = await self.client.get_json(f"{self.api_root}/issuesecurityschemes")
            entries = payload.get("issueSecuritySchemes") if isinstance(payload, dict) else None
            return [
                (str(entry.get("id", "")), str(entry.get("name", "")))
                for entry in (entries or [])
                if isinstance(entry, dict)
            ]
        if kind == "field_configuration":
            reflected = await self._reflect_field_configurations()
            return [(item.id, item.name) for item in reflected.values()]
        if kind == "field_configuration_scheme":
            reflected_schemes = await self._reflect_field_configuration_schemes()
            return [(item.id, item.name) for item in reflected_schemes.values()]
        if kind == "permission_scheme":
            payload = await self.client.get_json(f"{self.api_root}/permissionscheme")
            entries = payload.get("permissionSchemes") if isinstance(payload, dict) else None
            return [
                (str(entry.get("id", "")), str(entry.get("name", "")))
                for entry in (entries or [])
                if isinstance(entry, dict)
            ]
        if kind == "notification_scheme":
            found_schemes: list[tuple[str, str]] = []
            async for entry in common.paginate(self.client, f"{self.api_root}/notificationscheme"):
                if isinstance(entry, dict):
                    found_schemes.append((str(entry.get("id", "")), str(entry.get("name", ""))))
            return found_schemes
        if kind in {"priority", "resolution"}:
            payload = await self.client.get_json(f"{self.api_root}/{kind}")
            if not isinstance(payload, list):
                return []
            return [
                (str(entry.get("id", "")), str(entry.get("name", ""))) for entry in payload if isinstance(entry, dict)
            ]
        paths = {
            "screen": "/screens",
            "screen_scheme": "/screenscheme",
            "issuetype_screen_scheme": "/issuetypescreenscheme",
            "issuetype_scheme": "/issuetypescheme",
        }
        path = paths.get(kind)
        if path is None:
            raise ConfigurationError(f"find_named_id: unknown object kind {kind!r}")
        found = []
        async for entry in common.paginate(self.client, f"{self.api_root}{path}"):
            if isinstance(entry, dict):
                found.append((str(entry.get("id", "")), str(entry.get("name", ""))))
        return found
