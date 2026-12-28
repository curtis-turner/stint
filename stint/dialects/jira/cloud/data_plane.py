"""Issue search, writes, comments, attachments, and links."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.exceptions import (
    ConfigurationError,
    ReflectionError,
)

# Jira Cloud accepts at most 50 issues in one POST /issue/bulk call.
ISSUE_BULK_LIMIT = 50


class DataPlaneMixin(CloudDialectBase):
    """Mixin: Issue search, writes, comments, attachments, and links."""

    # ── Search (M5 data plane) ───────────────────────────────────────
    async def search(
        self,
        *,
        jql: str,
        fields: list[str],
        page_size: int = 100,
    ):
        """Cloud's newer search uses POST /search/jql with nextPageToken pagination.

        The POST is a read, so it is marked idempotent and retries 503s
        and dropped connections the same way a GET does.
        """
        next_token: str | None = None
        while True:
            body_in: dict[str, Any] = {
                "jql": jql,
                "fields": fields if fields else ["*all"],
                "maxResults": page_size,
            }
            if next_token:
                body_in["nextPageToken"] = next_token
            body = await self.client.post_json(
                f"{self.api_root}/search/jql",
                json=body_in,
                idempotent=True,
            )
            issues = body.get("issues", []) if isinstance(body, dict) else []
            for issue in issues:
                yield issue
            next_token = (body or {}).get("nextPageToken")
            if not next_token or not issues:
                return

    async def get_issue(self, key: str, *, fields: list[str]) -> dict:
        """Fetch one issue by key. Used by session.get(Model, key)."""
        params = {"fields": ",".join(fields) if fields else "*all"}
        return await self.client.get_json(
            f"{self.api_root}/issue/{key}",
            params=params,
        )

    # ── Issue writes (M6 data plane) ─────────────────────────────────
    async def create_issue(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST /issue with ``{"fields": ...}``. Returns ``{"id":..., "key":..., "self":...}``."""
        return await self.client.post_json(f"{self.api_root}/issue", json=body)

    async def create_issues_bulk(self, bodies: list[dict[str, Any]]) -> dict[str, Any]:
        """POST /issue/bulk with ``{"issueUpdates": [...]}``.

        Jira accepts at most 50 creates per call and answers 201 when any
        element succeeds. The body then carries ``issues`` for the created
        rows and ``errors`` with ``failedElementNumber`` for the rest. A
        call where every element fails is a 400 and raises like any other
        write. An empty list is a no-op.
        """
        if not bodies:
            return {"issues": [], "errors": []}
        if len(bodies) > ISSUE_BULK_LIMIT:
            raise ConfigurationError(
                f"create_issues_bulk: Jira accepts at most {ISSUE_BULK_LIMIT} issues per call, got {len(bodies)}."
            )
        payload = await self.client.post_json(
            f"{self.api_root}/issue/bulk",
            json={"issueUpdates": bodies},
        )
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"POST {self.api_root}/issue/bulk returned {type(payload).__name__} instead of a CreatedIssues envelope"
            )
        return payload

    async def update_issue(self, key: str, body: dict[str, Any]) -> None:
        """PUT /issue/{key}. Body is ``{"fields": ...}`` with dirty fields only."""
        await self.client.put_json(f"{self.api_root}/issue/{key}", json=body)

    async def delete_issue(self, key: str) -> None:
        await self.client.delete(f"{self.api_root}/issue/{key}")

    # ── Workflow transitions (data plane) ────────────────────────────
    async def get_transitions(self, key: str) -> list[dict[str, Any]]:
        """GET /issue/{key}/transitions. Returns the raw transition list.

        Each entry carries ``id``, ``name`` (the transition name, e.g. "Done")
        and ``to`` (the target status: ``{"name": ..., "statusCategory": {...}}``).
        """
        payload = await self.client.get_json(f"{self.api_root}/issue/{key}/transitions")
        if not isinstance(payload, dict):
            raise ReflectionError(
                f"GET {self.api_root}/issue/{key}/transitions returned "
                f"{type(payload).__name__} instead of a transitions envelope"
            )
        transitions = payload.get("transitions", [])
        return [t for t in transitions if isinstance(t, dict)]

    async def perform_transition(self, key: str, body: dict[str, Any]) -> None:
        """POST /issue/{key}/transitions. Body is
        ``{"transition": {"id": ...}, "fields": {...}}``."""
        await self.client.post_json(f"{self.api_root}/issue/{key}/transitions", json=body)

    # ── Comments (data plane) ────────────────────────────────────────
    def get_comments(self, key: str) -> AsyncIterator[dict[str, Any]]:
        """Yield comments from ``GET /issue/{key}/comment``, paginated.

        The endpoint answers a ``{"comments": [...], "startAt": ...,
        "total": ...}`` envelope, hence ``envelope_key="comments"``.
        """
        return common.paginate(
            self.client,
            f"{self.api_root}/issue/{key}/comment",
            envelope_key="comments",
        )

    async def add_comment(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST /issue/{key}/comment with ``{"body": <ADF>}``.

        Returns the created comment payload (id, author, created, body).
        """
        return await self.client.post_json(
            f"{self.api_root}/issue/{key}/comment",
            json={"body": body},
        )

    async def delete_comment(self, key: str, comment_id: str) -> None:
        await self.client.delete(f"{self.api_root}/issue/{key}/comment/{comment_id}")

    # ── Changelog (data plane) ───────────────────────────────────────
    def get_changelog(self, key: str) -> AsyncIterator[dict[str, Any]]:
        """Yield history entries from ``GET /issue/{key}/changelog``, paginated.

        Each entry carries ``author``, ``created`` and ``items`` (the
        per-field changes).
        """
        return common.paginate(
            self.client,
            f"{self.api_root}/issue/{key}/changelog",
            envelope_key="values",
        )

    # ── Attachments (data plane) ─────────────────────────────────────
    async def attach(self, key: str, *, data: bytes, filename: str) -> dict[str, Any]:
        """POST /issue/{key}/attachments, multipart.

        Jira requires the ``X-Atlassian-Token: no-check`` header on this
        endpoint (a CSRF guard; absent or wrong token answers 403). Some
        tenants answer with the created attachment object, some with a
        single-element array — the caller normalizes.
        """
        return await self.client.post_files(
            f"{self.api_root}/issue/{key}/attachments",
            files={"file": (filename, data)},
            headers={"X-Atlassian-Token": self.ATTACHMENT_TOKEN},
        )

    async def get_attachments(self, key: str) -> list[dict[str, Any]]:
        """One GET /issue/{key} with ``fields=attachment``; no expand needed."""
        payload = await self.client.get_json(
            f"{self.api_root}/issue/{key}",
            params={"fields": "attachment"},
        )
        fields = payload.get("fields") if isinstance(payload, dict) else None
        raw = (fields or {}).get("attachment") or []
        if not isinstance(raw, list):
            raise ReflectionError(
                f"GET {self.api_root}/issue/{key} fields.attachment returned {type(raw).__name__} instead of a list"
            )
        return [a for a in raw if isinstance(a, dict)]

    async def get_createmeta(self, project_key: str) -> dict[str, Any]:
        """GET /issue/createmeta for one project (read-only).

        Used by the runtime schema check to answer "settable on create":
        the response embeds, per issuetype, the fields on its create screen.
        ``expand=projects.issuetypes.fields`` is the expand Jira requires to
        actually include the fields: a bare ``expand=fields`` answers the
        issue types WITHOUT them, so every declared field reads as "not on
        the create screen" while inserts setting those fields succeed
        (live-tenant confirmed, 2026-11).
        """
        return await self.client.get_json(
            f"{self.api_root}/issue/createmeta",
            params={"projectKeys": project_key, "expand": "projects.issuetypes.fields"},
        )

    async def download_attachment(self, attachment_id: str) -> bytes:
        """GET /attachment/content/{id} as raw bytes.

        The endpoint may 302 to a pre-authenticated CDN URL, so redirects
        are followed for this call only.
        """
        return await self.client.get_bytes(
            f"{self.api_root}/attachment/content/{attachment_id}",
            follow_redirects=True,
        )

    async def delete_attachment(self, attachment_id: str) -> None:
        await self.client.delete(f"{self.api_root}/attachment/{attachment_id}")

    # ── Issue links (data plane) ─────────────────────────────────────
    async def get_issuelinks(self, key: str) -> list[dict[str, Any]]:
        """One GET /issue/{key} with ``fields=issuelinks``; no extra request
        per link."""
        payload = await self.client.get_json(
            f"{self.api_root}/issue/{key}",
            params={"fields": "issuelinks"},
        )
        fields = payload.get("fields") if isinstance(payload, dict) else None
        raw = (fields or {}).get("issuelinks") or []
        if not isinstance(raw, list):
            raise ReflectionError(
                f"GET {self.api_root}/issue/{key} fields.issuelinks returned {type(raw).__name__} instead of a list"
            )
        return [entry for entry in raw if isinstance(entry, dict)]

    async def create_issue_link(self, *, link_type: str, outward_key: str, inward_key: str) -> None:
        """POST /issueLink. ``outward_key`` is the subject (A in "A blocks
        B"), ``inward_key`` the object (B).

        Jira's create semantics are counter-intuitive: the issue listed under
        ``inwardIssue`` is the one that ends up carrying the link type's
        *outward* description ("blocks"). The subject A must therefore go
        under ``inwardIssue`` and the object B under ``outwardIssue`` —
        sending them the other way round creates the link reversed
        ("B blocks A") with the read side still reporting consistently
        (live-tenant confirmed, 2026-11).
        """
        await self.client.post_json(
            f"{self.api_root}/issueLink",
            json={
                "type": {"name": link_type},
                "inwardIssue": {"key": outward_key},
                "outwardIssue": {"key": inward_key},
            },
        )

    async def delete_issue_link(self, link_id: str) -> None:
        await self.client.delete(f"{self.api_root}/issueLink/{link_id}")
