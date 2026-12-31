"""Notification schemes, event recipients, and project bindings."""

from __future__ import annotations

from typing import Any

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import (
    _as_api_int,
    _expect_id,
    _transport_body,
)
from stint.exceptions import (
    BadRequestError,
    ConfigurationError,
    NotFoundError,
    ReflectionError,
)
from stint.schema.notifications import canonical_notification_type, notification_type_key
from stint.state.snapshot import NotificationSchemeSnapshot

# expand must include notificationSchemeEvents or the scheme comes back with
# no recipients and every declared watcher looks like drift.
_SCHEME_EXPAND = "notificationSchemeEvents,user,group,projectRole"


class NotificationsMixin(CloudDialectBase):
    """Mixin: notification schemes and project bindings."""

    async def _reflect_notification_schemes(self) -> dict[str, NotificationSchemeSnapshot]:
        """All notification schemes the caller can administer, keyed by id."""
        result: dict[str, NotificationSchemeSnapshot] = {}
        async for entry in common.paginate(
            self.client,
            f"{self.api_root}/notificationscheme",
            extra_params={"expand": _SCHEME_EXPAND},
        ):
            if not isinstance(entry, dict):
                raise ReflectionError(f"notification scheme entry is not an object: {str(entry)[:200]!r}")
            scheme = common.parse_notification_scheme(entry)
            result[scheme.id] = scheme
        return result

    async def _reflect_project_notification_scheme_bindings(self, project_ids: list[str]) -> dict[str, str]:
        """project id -> notification scheme id, from the bulk mapping listing.

        The listing is company-managed projects only. One paginated call
        (chunked by project id) replaces one GET per project.
        """
        if not project_ids:
            return {}
        out: dict[str, str] = {}
        for chunk in self._chunked_ids(project_ids, self.PROJECT_FILTER_BATCH_SIZE):
            async for entry in common.paginate(
                self.client,
                f"{self.api_root}/notificationscheme/project",
                extra_params={"projectId": chunk},
            ):
                if not isinstance(entry, dict):
                    continue
                project_id = entry.get("projectId")
                scheme_id = entry.get("notificationSchemeId")
                if project_id is None or scheme_id is None:
                    continue
                pid = str(project_id)
                sid = str(scheme_id)
                out[pid] = sid
                self._notification_scheme_bindings_cache[pid] = sid
        return out

    async def create_notification_scheme(
        self,
        *,
        name: str,
        description: str = "",
        notification_scheme_events: list[dict[str, Any]] | None = None,
    ) -> str:
        """Create a notification scheme and return its id."""
        body: dict[str, Any] = {"name": name}
        if description:
            body["description"] = description
        if notification_scheme_events:
            body["notificationSchemeEvents"] = notification_scheme_events
        result = await self.client.post_json(f"{self.api_root}/notificationscheme", json=body)
        return _expect_id(result, f"POST {self.api_root}/notificationscheme")

    async def update_notification_scheme(
        self, scheme_id: str, *, name: str | None = None, description: str | None = None
    ) -> None:
        """Update a scheme's name and/or description. Events are not replaced here."""
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if not body:
            return
        await self.client.put_json(f"{self.api_root}/notificationscheme/{scheme_id}", json=body)

    async def delete_notification_scheme(self, scheme_id: str) -> None:
        """Delete a notification scheme. The default scheme cannot be deleted."""
        await self.client.delete(f"{self.api_root}/notificationscheme/{scheme_id}")

    async def get_notification_scheme(self, scheme_id: str) -> NotificationSchemeSnapshot:
        """One scheme with its events and recipients."""
        payload = await self.client.get_json(
            f"{self.api_root}/notificationscheme/{scheme_id}",
            params={"expand": _SCHEME_EXPAND},
        )
        if not isinstance(payload, dict):
            raise ReflectionError(f"notification scheme {scheme_id} payload is not an object")
        return common.parse_notification_scheme(payload)

    async def find_notification_scheme_id_by_name(self, name: str) -> str | None:
        """Id of the one scheme with this name, or None."""
        matches: list[str] = []
        async for entry in common.paginate(self.client, f"{self.api_root}/notificationscheme"):
            if isinstance(entry, dict) and str(entry.get("name", "")) == name and entry.get("id") is not None:
                matches.append(str(entry["id"]))
        if not matches:
            return None
        if len(matches) > 1:
            raise ConfigurationError(f"notification scheme name {name!r} matches more than one live scheme")
        return matches[0]

    async def add_notification(
        self,
        scheme_id: str,
        *,
        event_id: str,
        notification_type: str,
        parameter: str = "",
    ) -> str:
        """Add one recipient to one event. A 400 that says it already exists is done.

        The add endpoint returns 204, so the new notification id is not in
        the response. Callers re-read the scheme when they need the id.
        """
        notification_type = canonical_notification_type(notification_type)
        notification: dict[str, str] = {"notificationType": notification_type}
        if parameter:
            notification["parameter"] = parameter
        body = {
            "notificationSchemeEvents": [
                {"event": {"id": event_id}, "notifications": [notification]},
            ]
        }
        try:
            await self.client.put_json(
                f"{self.api_root}/notificationscheme/{scheme_id}/notification",
                json=body,
            )
        except BadRequestError as exc:
            if "already" in _transport_body(exc).lower():
                return ""
            raise
        return ""

    async def remove_notification(self, scheme_id: str, notification_id: str) -> None:
        """Delete one notification by id. A 404 is treated as already-removed."""
        try:
            await self.client.delete(f"{self.api_root}/notificationscheme/{scheme_id}/notification/{notification_id}")
        except NotFoundError:
            return

    async def assign_project_notification_scheme(self, *, project_id: str, scheme_id: str) -> dict[str, Any]:
        """Bind a notification scheme to a project.

        Jira accepts ``notificationScheme`` on the project PUT. The response
        may be the updated project or a task bean; the caller decides whether
        to poll.
        """
        result = await self.client.put_for_task(
            f"{self.api_root}/project/{project_id}",
            json={"notificationScheme": _as_api_int(scheme_id)},
        )
        self._notification_scheme_bindings_cache.pop(project_id, None)
        if isinstance(result, dict):
            return result
        return {}

    async def resolve_notification_recipient(self, notification_type: str, parameter: str) -> str:
        """Resolve a declared recipient parameter to the value Jira stores.

        Users resolve to accountIds. Project roles resolve to role ids.
        Groups and parameterless types pass through.
        """
        key = notification_type_key(notification_type)
        if key == "user":
            if not parameter:
                raise ConfigurationError("notification user recipient needs an email or accountId")
            return await self.resolve_user(parameter)
        if key == "projectrole":
            if not parameter:
                raise ConfigurationError("notification project-role recipient needs a role name")
            return await self.get_global_role_id(parameter)
        return parameter
