"""Issue security schemes and levels."""

from __future__ import annotations

import asyncio
import dataclasses
import warnings
from typing import Any

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import (
    _body,
    _expect_id,
    _is_duplicate_member_400,
)
from stint.dialects.jira.cloud.reflect_scope import ReflectionScope
from stint.exceptions import (
    BadRequestError,
    NotFoundError,
    ReflectionError,
)
from stint.state.snapshot import (
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
)


def _warn_skipped_404_issue_security_walks(kind: str, skipped: list[str]) -> None:
    """One summary when an issue-security scheme level read 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


def _security_member_snapshot(member: dict[str, Any], page: int) -> tuple[str, SecurityLevelMemberSnapshot]:
    """Parse one level-member row. ``page`` fills in a missing member id."""
    holder = member.get("holder", {})
    if not isinstance(holder, dict):
        holder = {}
    # Members without an "id" (observed on some holder types, e.g.
    # parameterless ones) must not collapse onto one " " key — last
    # one wins would truncate the member list.
    member_id = str(member.get("id", "")) or f"idx-{page}"
    return member_id, SecurityLevelMemberSnapshot(
        id=str(member.get("id", "")),
        type=str(holder.get("type", "unknown")),
        name=str(holder.get("name", "")),
        # holder.parameter is the group name / accountId that member
        # add/remove and diff compare against (H8 follow-up).
        parameter=str(holder.get("parameter", "") or holder.get("name", "")),
    )


class SecurityMixin(CloudDialectBase):
    """Mixin: Issue security schemes and levels."""

    async def _reflect_project_issue_security_bindings(
        self,
        project_ids: list[str],
    ) -> dict[str, str]:
        """project_id → issue-security-scheme id map.

        Entries without ``issueSecuritySchemeId`` are projects on the default
        (no explicit binding) and are skipped. The repeated ``projectId``
        filter is chunked (M10), same as the sibling bindings. IDs come back
        as ints; stringify for snapshot parity.
        """
        missing = [project_id for project_id in project_ids if project_id not in self._security_scheme_bindings_cache]
        if missing:
            fetched: dict[str, str] = {}
            for chunk in self._chunked_ids(missing, self.PROJECT_FILTER_BATCH_SIZE):
                async for entry in common.paginate(
                    self.client,
                    f"{self.api_root}/issuesecurityschemes/project",
                    extra_params={"projectId": chunk},
                ):
                    scheme_id = entry.get("issueSecuritySchemeId")
                    project_id = entry.get("projectId")
                    if scheme_id is not None and project_id is not None:
                        fetched[str(project_id)] = str(scheme_id)
            for project_id in missing:
                self._security_scheme_bindings_cache[project_id] = fetched.get(project_id)
            for project_id, scheme_id in fetched.items():
                self._security_scheme_bindings_cache[project_id] = scheme_id
        return {
            project_id: scheme_id
            for project_id in project_ids
            if (scheme_id := self._security_scheme_bindings_cache.get(project_id))
        }

    async def project_security_scheme_bindings(self, project_ids: list[str]) -> dict[str, str]:
        """project id → issue-security-scheme id for the projects that have one."""
        return await self._reflect_project_issue_security_bindings(project_ids)

    async def projects_using_security_scheme(self, scheme_id: str) -> list[tuple[str, str]]:
        """``(project_id, key)`` for classic projects bound to this issue security scheme."""
        projects = await self.list_company_managed_projects()
        if not projects:
            return []
        bindings = await self.project_security_scheme_bindings([pid for pid, _ in projects])
        return [(pid, key) for pid, key in projects if bindings.get(pid) == scheme_id]

    # ── Issue security schemes ────────────────────────────────────────────

    async def _reflect_issue_security_schemes(
        self, scope: ReflectionScope | None = None
    ) -> dict[str, SecuritySchemeSnapshot]:
        """Reflect all issue security schemes from the Jira instance.

        Returns a dict mapping scheme ID -> SecuritySchemeSnapshot.

        ``GET /issuesecurityschemes`` takes no query parameters and answers a
        bare ``{"issueSecuritySchemes": [...]}`` envelope — no ``startAt``,
        no ``isLast`` — so it must NOT go through ``common.paginate``: the
        page-2 request is silently ignored and returns the same list, a
        non-empty page with no ``isLast``, and reflect hangs forever re-
        reading page 1 (the reported ``revision --autogenerate`` hang, whose
        only output was the synthetic-screens warning one step earlier).
        The endpoint never includes ``levels`` (H8), so each scheme is still
        fetched individually with the single-scheme GET which embeds them;
        without this every reflect produced ``levels=[]`` and any declared
        levels diffed as phantom drift forever.
        """
        payload = await self.client.get_json(f"{self.api_root}/issuesecurityschemes")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/issuesecurityschemes returned "
                f"{type(payload).__name__} instead of an issueSecuritySchemes envelope"
            )
        result: dict[str, SecuritySchemeSnapshot] = {}
        schemes: list[SecuritySchemeSnapshot] = []
        for entry in payload.get("issueSecuritySchemes") or []:
            if not isinstance(entry, dict):
                raise ReflectionError(
                    f"GET {self.api_root}/issuesecurityschemes included a non-object scheme entry: {str(entry)[:200]!r}"
                )
            schemes.append(common.parse_issue_security_scheme(entry))
        # The endpoint never includes ``levels`` (H8), so each scheme is
        # still fetched individually with the single-scheme GET which
        # embeds them; without this every reflect produced ``levels=[]``
        # and any declared levels diffed as phantom drift forever. The
        # per-scheme fetches are independent, so they fan out. A scoped
        # run keeps unmanaged scheme headers and skips their levels and
        # members.
        scoped_schemes = [
            scheme for scheme in schemes if scope is None or scope.includes_security(scheme.id, scheme.name)
        ]
        # return_exceptions keeps one vanished scheme from failing the whole
        # reflect; any other error still raises. A 404 on the level read
        # means the scheme disappeared after the scheme listing.
        levels_list = await asyncio.gather(
            *(self._reflect_issue_security_levels(scheme.id) for scheme in scoped_schemes),
            return_exceptions=True,
        )
        levels_by_id: dict[str, dict[str, SecurityLevelSnapshot]] = {}
        skipped_schemes: list[str] = []
        vanished_ids: set[str] = set()
        for scheme, levels in zip(scoped_schemes, levels_list, strict=True):
            if isinstance(levels, BaseException):
                if isinstance(levels, NotFoundError):
                    skipped_schemes.append(f"{scheme.id} ({scheme.name})" if scheme.name else scheme.id)
                    vanished_ids.add(scheme.id)
                    continue
                raise levels
            levels_by_id[scheme.id] = levels
        _warn_skipped_404_issue_security_walks("issue security scheme level read(s)", skipped_schemes)
        for scheme in schemes:
            if scheme.id in vanished_ids:
                continue
            levels = levels_by_id.get(scheme.id)
            result[scheme.id] = dataclasses.replace(
                scheme,
                levels=list(levels.values()) if levels is not None else [],
            )
        return result

    async def get_issue_security_levels(self, scheme_id: str) -> list[SecurityLevelSnapshot]:
        """Public read for op bookkeeping: one GET of the scheme, returning
        levels with their Jira ids and default flags (no member fetch — the
        security-scheme write endpoints return no level ids, so ops capture
        them here right after create/add; members are tracked in state)."""
        payload = await self.client.get_json(f"{self.api_root}/issuesecurityschemes/{scheme_id}")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/issuesecurityschemes/{scheme_id} returned "
                f"{type(payload).__name__} instead of a scheme payload"
            )
        return [
            SecurityLevelSnapshot(
                id=str(level.get("id", "")),
                name=str(level.get("name", "")),
                description=str(level.get("description", "")),
                is_default=bool(level.get("isDefault", False)),
            )
            for level in payload.get("levels") or []
            if isinstance(level, dict)
        ]

    async def _reflect_issue_security_levels(self, scheme_id: str) -> dict[str, SecurityLevelSnapshot]:
        """Reflect all security levels for a given issue security scheme.

        Returns a dict mapping level ID -> SecurityLevelSnapshot, in the
        order the scheme lists them.

        The list endpoint omits ``levels`` entirely, so this uses the
        single-scheme GET (``GET /issuesecurityschemes/{id}``), whose
        payload embeds them; a level without inline ``members`` falls back
        to one scheme-scoped member listing (H8).
        """
        result: dict[str, SecurityLevelSnapshot] = {}
        payload = await self.client.get_json(f"{self.api_root}/issuesecurityschemes/{scheme_id}")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/issuesecurityschemes/{scheme_id} returned "
                f"{type(payload).__name__} instead of a scheme payload"
            )
        raw_levels = payload.get("levels") or []
        for level_entry in raw_levels:
            if not isinstance(level_entry, dict):
                raise ReflectionError(
                    f"GET {self.api_root}/issuesecurityschemes/{scheme_id} included "
                    f"a non-object level entry: {str(level_entry)[:200]!r}"
                )
        # Levels whose payload strips inline ``members`` fall back to the
        # member endpoint (H8). One paginated call per scheme, grouped by
        # level, replaces a call per level. ``levels_needing_members`` is
        # the set of level ids that still need that fallback.
        levels_needing_members = {
            str(level.get("id", "")) for level in raw_levels if isinstance(level, dict) and not level.get("members")
        }
        members_by_level: dict[str, dict[str, SecurityLevelMemberSnapshot]] = {}
        if levels_needing_members:
            members_by_level = await self._reflect_issue_security_scheme_members(
                scheme_id, fallback_level_ids=levels_needing_members
            )
        for level_entry in raw_levels:
            level_id = str(level_entry.get("id", ""))
            raw_members = level_entry.get("members")
            # Fallback not only when the key is absent but also when it is an
            # empty list: Jira strips inline ``members`` on GETs it computes
            # elsewhere, and treating that as "the level has no members"
            # hides them from the diff, which then re-emits member adds that
            # Jira rejects as duplicates. A genuinely memberless level
            # costs the scheme-wide member GET that returns an empty page.
            if level_id in levels_needing_members:
                members = list(members_by_level.get(level_id, {}).values())
            else:
                members = []
                for m in raw_members or []:
                    holder = m.get("holder", {}) if isinstance(m, dict) else {}
                    members.append(
                        SecurityLevelMemberSnapshot(
                            id=str(m.get("id", "")),
                            type=str(holder.get("type", "unknown")),
                            name=str(holder.get("name", "")),
                            # holder.parameter is the group name / accountId that
                            # member-add and member-diff compare against; fall
                            # back to name for payloads that only carry it.
                            parameter=str(holder.get("parameter", "") or holder.get("name", "")),
                        )
                    )
            result[level_id] = SecurityLevelSnapshot(
                id=level_id,
                name=str(level_entry.get("name", "")),
                description=str(level_entry.get("description", "")),
                is_default=level_entry.get("isDefault", False),
                members=tuple(members),
            )
        return result

    async def _reflect_issue_security_scheme_members(
        self,
        scheme_id: str,
        *,
        fallback_level_ids: set[str],
    ) -> dict[str, dict[str, SecurityLevelMemberSnapshot]]:
        """Reflect every member of one scheme, grouped by level id.

        ``GET /issuesecurityschemes/level/member`` accepts ``schemeId``
        without ``levelId``, so one paginated listing covers every level.
        Rows that omit ``issueSecurityLevelId`` attach to the only level
        that needed the fallback; with several such levels they are skipped
        rather than guessed onto the wrong one.
        """
        grouped: dict[str, dict[str, SecurityLevelMemberSnapshot]] = {level_id: {} for level_id in fallback_level_ids}
        page_by_level: dict[str, int] = {level_id: 0 for level_id in fallback_level_ids}
        sole_fallback = next(iter(fallback_level_ids)) if len(fallback_level_ids) == 1 else ""
        async for member in common.paginate(
            self.client,
            f"{self.api_root}/issuesecurityschemes/level/member",
            extra_params={"schemeId": scheme_id},
        ):
            if not isinstance(member, dict):
                raise ReflectionError(
                    f"security scheme {scheme_id!r} included a non-object member entry: {str(member)[:200]!r}"
                )
            level_id = str(member.get("issueSecurityLevelId", "") or "") or sole_fallback
            if level_id not in grouped:
                continue
            page = page_by_level[level_id]
            page_by_level[level_id] = page + 1
            member_id, snapshot = _security_member_snapshot(member, page)
            grouped[level_id][member_id] = snapshot
        return grouped

    async def _reflect_issue_security_level_members(
        self,
        scheme_id: str,
        level_id: str,
    ) -> dict[str, SecurityLevelMemberSnapshot]:
        """Reflect all members for a given security level.

        Returns a dict mapping member ID -> SecurityLevelMemberSnapshot, keyed
        with a synthetic placeholder for entries that carry no ``id``.

        The member endpoint is a paginated ``PageBeanSecurityLevelMember``, so
        it must go through ``paginate`` — a single page silently truncates and
        the diff invents phantom member adds for everything past the cut.
        """
        result: dict[str, SecurityLevelMemberSnapshot] = {}
        page = 0
        async for member in common.paginate(
            self.client,
            f"{self.api_root}/issuesecurityschemes/level/member",
            extra_params={"schemeId": scheme_id, "levelId": level_id},
        ):
            if not isinstance(member, dict):
                raise ReflectionError(
                    f"security level {level_id!r} of scheme {scheme_id!r} included "
                    f"a non-object member entry: {str(member)[:200]!r}"
                )
            member_id, snapshot = _security_member_snapshot(member, page)
            page += 1
            result[member_id] = snapshot
        return result

    async def create_issue_security_scheme(
        self,
        *,
        name: str,
        description: str = "",
        levels: list[dict[str, Any]] | None = None,
    ) -> str:
        """Create a new issue security scheme.

        Returns the new scheme's ID.

        **Permissions required:** Administer Jira global permission.

        **OAuth scopes:** `manage:jira-configuration`
        """
        body: dict[str, Any] = {"name": name, "description": description}
        if levels:
            body["levels"] = levels
        result = await self.client.post_json(f"{self.api_root}/issuesecurityschemes", json=body)
        # The only create in this dialect that parsed `result["id"]` raw: an
        # empty 2xx body would crash with AttributeError and leave the scheme
        # created but untracked. Use the shared validator (M16).
        return _expect_id(result, f"POST {self.api_root}/issuesecurityschemes")

    async def update_issue_security_scheme(
        self, scheme_id: str, *, name: str | None = None, description: str | None = None
    ) -> None:
        """Update an existing issue security scheme's name and/or description.

        **Permissions required:** Administer Jira global permission.
        """
        body = _body(name=name, description=description)
        if not body:
            # An empty PUT body is rejected by Jira with a 400; a no-op
            # apply must not put a request on the wire at all (like every
            # sibling updater).
            return
        await self.client.put_json(f"{self.api_root}/issuesecurityschemes/{scheme_id}", json=body)

    async def delete_issue_security_scheme(self, scheme_id: str) -> None:
        """Delete an issue security scheme.

        **Permissions required:** Administer Jira global permission.

        The scheme must not be associated with any project, or the call will fail.
        """
        await self.client.delete(f"{self.api_root}/issuesecurityschemes/{scheme_id}")

    async def associate_security_scheme_to_project(
        self,
        *,
        project_id: str,
        scheme_id: str,
        old_to_new_level_mappings: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Associate an issue security scheme with a project.

        This is an asynchronous operation; the response includes a `location` link
        to check task progress.

        **Permissions required:** Administer Jira global permission.

        **OAuth scopes:** `manage:jira-configuration`

        :param project_id: The Jira project ID.
        :param scheme_id: The issue security scheme ID to associate.
        :param old_to_new_level_mappings: Optional mapping of old level IDs to new level IDs
            for remapping existing issues' security levels.
        :return: Task progress dict.
        """
        body: dict[str, Any] = {"projectId": project_id, "schemeId": scheme_id}
        if old_to_new_level_mappings:
            body["oldToNewSecurityLevelMappings"] = old_to_new_level_mappings
        result = await self.client.put_for_task(f"{self.api_root}/issuesecurityschemes/project", json=body)
        self._security_scheme_bindings_cache.pop(str(project_id), None)
        return result if isinstance(result, dict) else {}

    async def disassociate_security_scheme_from_project(self, project_id: str) -> None:
        """Disassociate the issue security scheme from a project, falling back to Jira's default.

        **Permissions required:** Administer Jira global permission.
        """
        await self.client.put_json(
            f"{self.api_root}/issuesecurityschemes/project",
            json={"projectId": project_id},
        )
        self._security_scheme_bindings_cache.pop(str(project_id), None)

    # ── Issue security level member operations ────────────────────────────

    async def add_issue_security_level_member(
        self,
        *,
        scheme_id: str,
        level_id: str,
        member_type: str,  # "user" or "group"
        member_id_or_name: str,  # accountId for user, group name for group
    ) -> None:
        """Add one holder to a security level.

        ``member_type`` is a canonical holder type (``user``, ``group``,
        ``projectRole``, ``applicationRole``, ``reporter``, ``assignee``,
        ``projectLead``). ``member_id_or_name`` is the resolved parameter
        (accountId, group name, role id, application key) and is omitted
        for parameterless holders.

        **Permissions required:** Administer Jira global permission.

        **OAuth scopes:** `manage:jira-configuration`
        """
        entry: dict[str, str] = {"type": member_type}
        if member_id_or_name:
            entry["parameter"] = member_id_or_name
        body = {"members": [entry]}
        try:
            await self.client.put_json(
                f"{self.api_root}/issuesecurityschemes/{scheme_id}/level/{level_id}/member",
                json=body,
            )
        except BadRequestError as exc:
            # A member already in the level (added out-of-band, or by a run
            # that crashed between the PUT and the state persist) makes re-runs
            # 400 with this exact body. That member is present, so swallowing
            # the call turns a mixed-scheme upgrade into a no-op instead of an
            # abort that would repeat forever — state can never record a call
            # that raises, and the diff would re-emit the add each revision.
            if _is_duplicate_member_400(exc):
                return
            raise

    async def remove_issue_security_level_member(
        self,
        *,
        scheme_id: str,
        level_id: str,
        member_id: str,
    ) -> None:
        """Remove a member from a security level.

        A 404 (member already gone) is a no-op so a re-run after a crash
        between the DELETE and the state persist does not abort.

        **Permissions required:** Administer Jira global permission.
        """
        try:
            await self.client.delete(
                f"{self.api_root}/issuesecurityschemes/{scheme_id}/level/{level_id}/member/{member_id}"
            )
        except NotFoundError:
            return

    async def get_issue_security_level_members(
        self, scheme_id: str, level_id: str
    ) -> list[SecurityLevelMemberSnapshot]:
        """Live members of one level, including ids the delete endpoint needs."""
        found = await self._reflect_issue_security_level_members(scheme_id, level_id)
        return list(found.values())

    async def update_issue_security_level(
        self,
        scheme_id: str,
        level_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        """Rename or redescribe a level. An empty body is not sent (Jira 400s)."""
        body = _body(name=name, description=description)
        if not body:
            return
        await self.client.put_json(
            f"{self.api_root}/issuesecurityschemes/{scheme_id}/level/{level_id}",
            json=body,
        )

    async def delete_issue_security_level(
        self,
        scheme_id: str,
        level_id: str,
        *,
        replace_with: str | None = None,
    ) -> dict[str, Any]:
        """Delete a level. Async: 303 with a task bean.

        ``replace_with`` is another level's id (Jira's ``replaceWith`` query
        parameter). Issues on the deleted level move there. A 404 means the
        level is already gone.

        **Permissions required:** Administer Jira global permission.
        """
        params: dict[str, str] = {}
        if replace_with:
            params["replaceWith"] = replace_with
        try:
            result = await self.client.delete_for_task(
                f"{self.api_root}/issuesecurityschemes/{scheme_id}/level/{level_id}",
                params=params or None,
            )
        except NotFoundError:
            return {}
        return result if isinstance(result, dict) else {}

    async def security_level_has_issues(
        self,
        *,
        level_name: str,
        project_keys: tuple[str, ...] = (),
    ) -> bool:
        """Whether any issue currently carries this security level.

        JQL ``level`` matches by name. Project keys scope the search to
        projects bound to the scheme so a same-named level elsewhere does
        not block the delete. With no keys the search is unscoped: refusing
        a delete we cannot prove is unused is the safe direction.
        """
        quoted = level_name.replace("\\", "\\\\").replace('"', '\\"')
        jql = f'level = "{quoted}"'
        if project_keys:
            keys = ", ".join(f'"{key}"' for key in project_keys)
            jql = f"project in ({keys}) AND {jql}"
        async for _issue in self.search(jql=jql, fields=["id"], page_size=1):
            return True
        return False

    async def add_issue_security_levels(
        self,
        scheme_id: str,
        *,
        levels: list[dict[str, Any]],
    ) -> None:
        """Add levels to an existing scheme.

        ``levels`` entries: ``{"name": ..., "description": ..., "isDefault": bool}``.
        The response is 204 with no body — no level ids; capture them via
        ``get_issue_security_levels`` right after (same call as after create).

        **Permissions required:** Administer Jira global permission.

        **OAuth scopes:** `manage:jira-configuration`
        """
        await self.client.put_json(
            f"{self.api_root}/issuesecurityschemes/{scheme_id}/level",
            json={"levels": levels},
        )

    async def set_default_issue_security_levels(self, defaults: dict[str, str | None]) -> None:
        """Set (or clear) each scheme's default level: ``{scheme_id: level_id}``.

        A ``None`` value sends ``"defaultLevelId": null``, which the API
        documents as "reset the default level": issues then get no security
        level and stay visible to anyone who can browse the project. An empty
        mapping puts no request on the wire (an empty body 400s, like every
        sibling updater).

        **Permissions required:** Administer Jira global permission.

        **OAuth scopes:** `manage:jira-configuration`
        """
        if not defaults:
            return
        await self.client.put_json(
            f"{self.api_root}/issuesecurityschemes/level/default",
            json={
                "defaultValues": [
                    {"issueSecuritySchemeId": sid, "defaultLevelId": lid} for sid, lid in defaults.items()
                ]
            },
        )

    async def resolve_security_level_member(self, *, member_type: str, member_value: str) -> str:
        """Normalize a declared member to Jira's ``holder.parameter`` form.

        Users (emails) and project roles (names) resolve the same way
        permission-scheme holders do. Groups, application keys, and
        parameterless holders pass through.
        """
        return await self.resolve_permission_holder(member_type, member_value)
