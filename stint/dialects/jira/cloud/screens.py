"""Screens, screen schemes, and issue-type screen schemes."""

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
from stint.dialects.jira.cloud.reflect_scope import ReflectionScope
from stint.exceptions import (
    BadRequestError,
    NotFoundError,
    ReflectionError,
)
from stint.state.snapshot import (
    IssueTypeScreenSchemeSnapshot,
    ScreenSchemeSnapshot,
    ScreenSnapshot,
    ScreenTabSnapshot,
)


def _warn_skipped_404_screen_walks(kind: str, skipped: list[str]) -> None:
    """One summary when a screen tab or field read 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


class ScreensMixin(CloudDialectBase):
    """Mixin: Screens, screen schemes, and issue-type screen schemes."""

    async def _reflect_screens(self, scope: ReflectionScope | None = None) -> dict[str, ScreenSnapshot]:
        headers: list[Any] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/screens"):
            headers.append(common.parse_screen_header(entry))
        # Tabs fan out per screen (and per-tab fields inside), then
        # results are processed in screen order so the skipped-screen
        # summary stays deterministic. A scoped run keeps unmanaged
        # screen headers (stamp matches by name) and skips their tabs.
        scoped_headers = [
            header for header in headers if scope is None or scope.includes_screen(header.id, header.name)
        ]
        # return_exceptions keeps one vanished screen from failing the whole
        # reflect; any other error still raises. A 404 on the tabs listing or
        # a per-tab field read means the screen or tab disappeared after the
        # screen listing.
        tab_lists = await asyncio.gather(
            *(self._reflect_screen_tabs(header.id) for header in scoped_headers),
            return_exceptions=True,
        )
        tabs_by_id = {header.id: result for header, result in zip(scoped_headers, tab_lists, strict=True)}
        screens: dict[str, ScreenSnapshot] = {}
        skipped: list[str] = []
        skipped_404: list[str] = []
        for header in headers:
            result = tabs_by_id.get(header.id)
            if result is None:
                screens[header.id] = ScreenSnapshot(
                    id=header.id,
                    name=header.name,
                    description=header.description,
                    tabs=(),
                )
                continue
            if isinstance(result, BaseException):
                # Cloud tenants with team-managed projects expose synthetic
                # screens in /screens whose /tabs endpoint returns 400
                # "Screen with id N does not exist". TMP does not use the
                # screens system, and these are never stint-managed. Collect
                # them and emit one summary instead of a per-screen warning
                # that buries the real output (a busy tenant has dozens).
                if isinstance(result, BadRequestError):
                    skipped.append(f"{header.id} ({header.name!r})")
                    continue
                if isinstance(result, NotFoundError):
                    skipped_404.append(f"{header.id} ({header.name})" if header.name else header.id)
                    continue
                raise result
            screens[header.id] = ScreenSnapshot(
                id=header.id,
                name=header.name,
                description=header.description,
                tabs=tuple(result),
            )
        _warn_skipped_404_screen_walks("screen tab or field read(s)", skipped_404)
        if skipped:
            # Summarize: a busy tenant has dozens of these, and listing every
            # id on one line buries the rest of reflection's output.
            shown = ", ".join(skipped[:3])
            more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
            warnings.warn(
                f"reflection skipped {len(skipped)} team-managed synthetic "
                f"screen(s) (their /tabs endpoint returns 400; not "
                f"stint-managed): {shown}{more}",
                stacklevel=2,
            )
        return screens

    async def _reflect_screen_tabs(self, screen_id: str) -> list[ScreenTabSnapshot]:
        raw_tabs = await self.client.get_json(f"{self.api_root}/screens/{screen_id}/tabs")
        if not isinstance(raw_tabs, list):
            raise ReflectionError(f"{self.api_root}/screens/{screen_id}/tabs returned non-list")
        # One fields GET per tab; they fan out (a screen with several tabs
        # costs one round trip instead of one per tab).
        field_payloads = await asyncio.gather(
            *(
                self.client.get_json(f"{self.api_root}/screens/{screen_id}/tabs/{tab.get('id', '')!s}/fields")
                for tab in raw_tabs
            )
        )
        out: list[ScreenTabSnapshot] = []
        for tab, raw_fields in zip(raw_tabs, field_payloads, strict=True):
            tab_id = str(tab.get("id", ""))
            if not isinstance(raw_fields, list):
                raise ReflectionError(f"tab {tab_id} on screen {screen_id} returned non-list fields")
            out.append(common.parse_screen_tab(tab, raw_fields))
        return out

    # ── Screen schemes ───────────────────────────────────────────────
    async def _reflect_screen_schemes(self) -> dict[str, ScreenSchemeSnapshot]:
        result: dict[str, ScreenSchemeSnapshot] = {}
        async for entry in common.paginate(self.client, f"{self.api_root}/screenscheme"):
            ss = common.parse_screen_scheme(entry)
            result[ss.id] = ss
        return result

    # ── Issue-type screen schemes ────────────────────────────────────
    async def _reflect_issuetype_screen_schemes(
        self,
    ) -> dict[str, IssueTypeScreenSchemeSnapshot]:
        headers: list[Any] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/issuetypescreenscheme"):
            headers.append(common.parse_itss_header(entry))
        mappings_by_scheme = await self._reflect_itss_mappings_by_scheme() if headers else {}
        result: dict[str, IssueTypeScreenSchemeSnapshot] = {}
        for header in headers:
            result[header.id] = IssueTypeScreenSchemeSnapshot(
                id=header.id,
                name=header.name,
                description=header.description,
                mappings=tuple(mappings_by_scheme.get(header.id, ())),
            )
        return result

    async def _reflect_itss_mappings_by_scheme(self):
        """One paginated ``GET /issuetypescreenscheme/mapping``, grouped by scheme."""
        grouped: dict[str, list[Any]] = {}
        async for entry in common.paginate(self.client, f"{self.api_root}/issuetypescreenscheme/mapping"):
            scheme_id = str(entry.get("issueTypeScreenSchemeId", ""))
            if scheme_id:
                grouped.setdefault(scheme_id, []).append(common.parse_itss_mapping(entry))
        return grouped

    # ── Screens ──────────────────────────────────────────────────────
    async def create_screen(self, *, name: str, description: str = "") -> str:
        body: dict[str, Any] = {"name": name, "description": description}
        result = await self.client.post_json(f"{self.api_root}/screens", json=body)
        return _expect_id(result, f"POST {self.api_root}/screens")

    async def delete_screen(self, screen_id: str) -> None:
        await self.client.delete(f"{self.api_root}/screens/{screen_id}")

    async def update_screen(
        self,
        screen_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        body = _body(name=name, description=description)
        if not body:
            return
        await self.client.put_json(f"{self.api_root}/screens/{screen_id}", json=body)

    async def add_screen_tab(self, screen_id: str, *, name: str) -> str:
        result = await self.client.post_json(
            f"{self.api_root}/screens/{screen_id}/tabs",
            json={"name": name},
        )
        return _expect_id(result, f"POST /screens/{screen_id}/tabs")

    async def rename_screen_tab(self, screen_id: str, tab_id: str, *, name: str) -> None:
        await self.client.put_json(
            f"{self.api_root}/screens/{screen_id}/tabs/{tab_id}",
            json={"name": name},
        )

    async def delete_screen_tab(self, screen_id: str, tab_id: str) -> None:
        await self.client.delete(f"{self.api_root}/screens/{screen_id}/tabs/{tab_id}")

    async def add_screen_tab_field(
        self,
        screen_id: str,
        tab_id: str,
        *,
        field_id: str,
    ) -> None:
        try:
            await self.client.post_json(
                f"{self.api_root}/screens/{screen_id}/tabs/{tab_id}/fields",
                json={"fieldId": field_id},
            )
        except BadRequestError as exc:
            # Re-running a partially applied migration hits this exact 400
            # for every field the first run already added ("The field with id
            # summary already exists on the screen."). The field is on the
            # tab, which is the declared state: treat it as done so resume
            # picks up where it left off instead of failing on the first
            # already-applied field.
            if "already exists on the screen" in _transport_body(exc):
                return
            raise

    async def remove_screen_tab_field(
        self,
        screen_id: str,
        tab_id: str,
        *,
        field_id: str,
    ) -> None:
        try:
            await self.client.delete(f"{self.api_root}/screens/{screen_id}/tabs/{tab_id}/fields/{field_id}")
        except NotFoundError:
            return

    # ── Screen schemes ───────────────────────────────────────────────
    async def create_screen_scheme(
        self,
        *,
        name: str,
        description: str,
        screens: dict[str, str],
    ) -> str:
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "screens": screens,
        }
        result = await self.client.post_json(f"{self.api_root}/screenscheme", json=body)
        return _expect_id(result, f"POST {self.api_root}/screenscheme")

    async def delete_screen_scheme(self, scheme_id: str) -> None:
        await self.client.delete(f"{self.api_root}/screenscheme/{scheme_id}")

    async def update_screen_scheme(
        self,
        scheme_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        screens: dict[str, str] | None = None,
    ) -> None:
        body = _body(name=name, description=description, screens=screens)
        if not body:
            return
        await self.client.put_json(
            f"{self.api_root}/screenscheme/{scheme_id}",
            json=body,
        )

    # ── Issue-type screen schemes ────────────────────────────────────
    async def create_issuetype_screen_scheme(
        self,
        *,
        name: str,
        description: str,
        mappings: list[dict[str, str]],
    ) -> str:
        """mappings: [{"issueTypeId": "...", "screenSchemeId": "..."}, ...].

        Must include exactly one entry with issueTypeId == "default".
        """
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "issueTypeMappings": mappings,
        }
        result = await self.client.post_json(
            f"{self.api_root}/issuetypescreenscheme",
            json=body,
        )
        return _expect_id(result, f"POST {self.api_root}/issuetypescreenscheme")

    async def delete_issuetype_screen_scheme(self, scheme_id: str) -> None:
        await self.client.delete(f"{self.api_root}/issuetypescreenscheme/{scheme_id}")

    async def update_issuetype_screen_scheme(
        self,
        scheme_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        body = _body(name=name, description=description)
        if not body:
            return
        await self.client.put_json(
            f"{self.api_root}/issuetypescreenscheme/{scheme_id}",
            json=body,
        )

    async def set_issuetype_screen_scheme_mappings(
        self,
        scheme_id: str,
        *,
        mappings: list[dict[str, str]],
    ) -> None:
        """Replace ITSS mappings. mappings: [{"issueTypeId": "...", "screenSchemeId": "..."}, ...]."""
        await self.client.put_json(
            f"{self.api_root}/issuetypescreenscheme/{scheme_id}/mapping",
            json={"issueTypeMappings": mappings},
        )

    async def set_project_issuetype_screen_scheme(
        self,
        *,
        project_id: str,
        scheme_id: str,
    ) -> None:
        await self.client.put_json(
            f"{self.api_root}/issuetypescreenscheme/project",
            json={"issueTypeScreenSchemeId": scheme_id, "projectId": project_id},
        )

    async def screen_tab_ids(self, screen_id: str) -> dict[str, str]:
        """Tab name → tab id for one screen."""
        tabs = await self._reflect_screen_tabs(screen_id)
        return {tab.name: tab.id for tab in tabs}
