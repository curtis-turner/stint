"""Helpers shared inside the Jira dialect layer.

Pagination, payload parsers for each admin object. ``JiraCloudDialect``
builds URLs against its own api_root and delegates parsing here.
"""

from __future__ import annotations

import warnings
from collections.abc import AsyncIterator
from typing import Any

from stint.client.http import JiraHTTPClient
from stint.exceptions import ReflectionError
from stint.state.snapshot import (
    CustomFieldSnapshot,
    FieldConfigurationItemSnapshot,
    FieldConfigurationSchemeMappingSnapshot,
    FieldConfigurationSchemeSnapshot,
    FieldConfigurationSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeScreenSchemeMappingSnapshot,
    IssueTypeScreenSchemeSnapshot,
    IssueTypeSnapshot,
    NotificationSchemeSnapshot,
    NotificationSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
    ScreenSchemeSnapshot,
    ScreenSnapshot,
    ScreenTabSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    TransitionRuleSnapshot,
    TransitionSnapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
    WorkflowStatusSnapshot,
)

# ── Pagination ────────────────────────────────────────────────────────
# Safety bounds for the page loop itself (a run-away pager must terminate,
# not hang). _MAX_PAGES: any tenant reflection stays well below this.
_MAX_PAGES = 1000
_ECHO_MISMATCH_REFETCHES = 2  # extra fetches before trusting a cursor bug


def _drop_page_overlap(
    prev_page: list[dict[str, Any]] | None,
    fetched: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop the rows ``fetched`` repeats from the immediately previous page.

    Correct pagination never overlaps, but a lagging Jira endpoint serves the
    previous page under the next ``startAt`` (observed live on ``/screens``
    and ``/config/fieldschemes/{id}/fields``, 2026-11), so every row came
    back twice. The overlap is always a suffix of the previous page matching
    a prefix of the new one; skipping it makes reflection idempotent without
    trusting row counts. Rows further back than the previous page are not
    deduped — callers key results by id where that matters.
    """
    if not prev_page or not fetched:
        return fetched
    for overlap in range(min(len(prev_page), len(fetched)), 0, -1):
        if prev_page[len(prev_page) - overlap :] == fetched[:overlap]:
            return fetched[overlap:]
    return fetched


async def paginate(
    client: JiraHTTPClient,
    path: str,
    *,
    envelope_key: str = "values",
    page_size: int = 50,
    extra_params: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield items from a Jira admin endpoint, page by page.

    Handles four response shapes seen on Jira admin endpoints:
      1. Bare JSON array (e.g. /field, /issuetype on older Cloud) - single page.
      2. ``{"values": [...], "isLast": bool, "startAt": int, ...}`` - paginated
         by ``startAt``.
      3. ``{"values": [...], "nextPage": "https://..."}`` - cursor-paginated:
         the server-provided next-page URL is followed verbatim, so this
         works for endpoints that ignore ``startAt``. A ``nextPage`` URL is
         never followed more than once (a self-referential loop raises).
      4. A non-paginated dict envelope carrying no ``startAt`` and no
         ``isLast`` (e.g. ``{"issueSecuritySchemes": [...]}``) - yielded items
         of the single page only. Trusting such a response to paginate makes
         the endpoint ignore our ``startAt`` and serve page 1 forever.

    Raise ``ReflectionError`` on:
      - a dict response with no ``"{envelope_key}"`` key (unrecognized
        envelope).
      - a repeated ``nextPage`` URL, verified across refetches (a
        self-referential cursor; single stale repeats recover).
      - more than ``_MAX_PAGES`` pages (a run-away pager must never spin the
        generator forever).

    Echo-mismatch policy: a response whose ``startAt`` echo disagrees with
    the requested page is first re-fetched once (transient glitch guard), then
    — if it persists — treated as the server's authoritative cursor: warn
    once, align to it, and keep going. Jira's experimental v2 Field Schemes
    endpoints have been observed doing this in the wild; the previous
    hard-abort made such tenants unreflectable, while silently trusting our
    own numbering risks skipping items. A misaligned cursor never loops: a
    later echo *behind* our aligned position is treated as clamped
    duplicates already seen (end of pages).

    Overlap policy: a lagging endpoint can serve the previous page's rows
    under the next ``startAt`` (observed on ``/screens`` and the v2
    ``/config/fieldschemes/{id}/fields`` endpoints, 2026-11), so every row
    came back twice. Rows shared between the previous page's suffix and the
    current page's prefix are skipped (see ``_drop_page_overlap``); page
    numbering still advances by the fetched count. Only consecutive pages
    are compared — callers key results by id where deeper dedup matters.
    """
    start = 0
    pages_fetched = 0
    seen_next_urls: set[str] = set()
    warned_cursor = False
    next_url: str | None = None
    preloaded: dict[str, Any] | None = None  # recovered-from-glitch response
    prev_page: list[dict[str, Any]] | None = None  # last page's raw values, for overlap detection
    while True:
        fetched_via_cursor = False
        if preloaded is not None:
            resp = preloaded
            preloaded = None
            fetched_via_cursor = True
        elif next_url is not None:
            resp = await client.get_json(next_url)
            next_url = None
            fetched_via_cursor = True
        else:
            params = {"startAt": start, "maxResults": page_size}
            if extra_params:
                params.update(extra_params)
            resp = await client.get_json(path, params=params)

        if isinstance(resp, list):
            for item in resp:
                yield item
            return

        if not isinstance(resp, dict) or envelope_key not in resp:
            raise ReflectionError(
                f"{path} returned an unrecognized pagination envelope: "
                f"expected a list or a dict with a '{envelope_key}' key, got "
                f"{type(resp).__name__}: {str(resp)[:200]!r}"
            )

        pages_fetched += 1
        if pages_fetched > _MAX_PAGES:
            raise ReflectionError(
                f"{path} exceeded {_MAX_PAGES} pages without an end marker "
                f"(isLast/empty values); refusing to loop forever"
            )

        echoed = resp.get("startAt")
        # A page fetched through ``nextPage`` is addressed by that URL, not
        # by our ``startAt``. Comparing its echo to the previous page's
        # start would treat the next page as a cursor ahead of us and
        # refetch an earlier page from the base path.
        if not fetched_via_cursor and echoed is not None and echoed != start:
            try:
                echoed_int = int(echoed)
            except (TypeError, ValueError):
                echoed_int = start  # unparsable echo: treat as aligned
            if echoed_int < start:
                # Clamped echo: the server clamped our out-of-range startAt
                # back onto a page it already served — those items were
                # yielded on an earlier iteration. Treat the clamp as
                # end-of-pages instead of re-serving duplicates or spinning.
                return
            # The server's cursor sits AHEAD of ours — a page the client did
            # not ask for. Verify before believing: an inconsistent echo can
            # be a transient glitch (a stale envelope racing our request),
            # so refetch the same page a couple of times first. Only a
            # persistent mismatch is treated as the server's authoritative
            # numbering (seen in the wild on Atlassian's experimental v2
            # Field Schemes endpoints): warn once, align, continue.
            for _ in range(_ECHO_MISMATCH_REFETCHES):
                params = {"startAt": start, "maxResults": page_size}
                if extra_params:
                    params.update(extra_params)
                resp = await client.get_json(path, params=params)
                if not isinstance(resp, dict) or envelope_key not in resp:
                    break  # shape handling below takes it from here
                new_echoed = resp.get("startAt")
                try:
                    new_int = int(new_echoed) if new_echoed is not None else None
                except (TypeError, ValueError):
                    break
                if new_int is None or new_int == start:
                    echoed_int = start  # transient glitch: back in sync
                    break
                echoed_int = new_int
            if echoed_int > start:
                if not warned_cursor:
                    warnings.warn(
                        f"{path} echoes startAt={echoed!r} while we requested "
                        f"startAt={start!r}; this endpoint does not honor page "
                        f"numbering — continuing aligned to the server's echo",
                        stacklevel=2,
                    )
                    warned_cursor = True
                start = echoed_int

        fetched = resp.get(envelope_key) or []
        for item in _drop_page_overlap(prev_page, fetched):
            yield item
        prev_page = fetched

        cursor = resp.get("nextPage")
        if isinstance(cursor, str) and cursor.startswith("http"):
            if cursor in seen_next_urls:
                # Recover before raising: a stale envelope race can serve a
                # previous page's cursor wrapped around current rows (seen on
                # the v2 Field Schemes endpoints: page-1 rows in an envelope
                # whose echo claimed startAt=50 and whose nextPage pointed at
                # startAt=50 — itself). If following the cursor a few more
                # times moves off it, the repeat was transient; only a
                # persistent repeat is a real self-referential cursor.
                recovered: dict[str, Any] | None = None
                for _ in range(_ECHO_MISMATCH_REFETCHES):
                    cand = await client.get_json(cursor)
                    if isinstance(cand, dict) and cand.get("nextPage") != cursor:
                        recovered = cand
                        break
                if recovered is None:
                    raise ReflectionError(
                        f"{path} returned the same nextPage URL two or more "
                        f"times (verified by {_ECHO_MISMATCH_REFETCHES} "
                        f"refetches); refusing to loop forever on a "
                        f"self-referential cursor: {cursor!r}"
                    )
                # Align numbering to the recovered page so its own ``startAt``
                # echo doesn't re-trigger the mismatch machinery (which would
                # refetch the unrelated base path).
                try:
                    start = int(recovered.get("startAt", start))
                except (TypeError, ValueError):
                    pass
                preloaded = recovered
                continue
            seen_next_urls.add(cursor)
            next_url = cursor
            # Keep ``start`` aligned with the pages already yielded so a
            # later startAt fallback does not rewind to an earlier page.
            start += len(fetched)
            continue

        if not fetched:
            return
        if resp.get("isLast") is True:
            return
        # Bare-envelope defense: a true PageBean always echoes ``startAt``
        # (every Atlassian paginated admin endpoint does). A response with
        # neither ``startAt`` nor ``isLast`` is a non-paginated envelope that
        # will ignore our ``startAt=N`` and serve the same page forever —
        # treat it as a single page instead of looping (this is exactly the
        # mistake /issuesecurityschemes made when routed through paginate).
        if "startAt" not in resp:
            return
        start += len(fetched)


# ── Custom fields ─────────────────────────────────────────────────────
def is_custom_field(payload: dict[str, Any]) -> bool:
    return str(payload.get("id", "")).startswith("customfield_")


def parse_custom_field(payload: dict[str, Any]) -> CustomFieldSnapshot:
    schema = payload.get("schema") or {}
    type_id = str(schema.get("custom", "") or schema.get("type", ""))
    # /field/search includes description; diffing needs it (L21).
    return CustomFieldSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        type_id=type_id,
        options={},
        description=str(payload.get("description", "") or ""),
        # Present on GET /field and GET /field/search. None/absent means the
        # field's search template is unset, so JQL clauses on it fail.
        searcher_key=str(payload.get("searcherKey", "") or ""),
    )


SELECT_TYPE_FRAGMENTS = ("select", "multiselect", "radiobuttons", "checkboxes")


def is_select_style(type_id: str) -> bool:
    """Heuristic for needing an option fetch. Matches Jira Cloud type IDs."""
    return any(frag in type_id.lower() for frag in SELECT_TYPE_FRAGMENTS)


def parse_field_options(payloads: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Parse a /field/{id}/option response into parent and child maps.

    Returns (parents, child_options): ``parents`` maps option name -> option
    id for top-level options; ``child_options`` maps parent option name ->
    (child option name -> child option id) for the entries whose ``optionId``
    names a parent option (the cascading-select shape). Children of a parent
    that is not itself in the list are dropped (can't address them by name).
    """
    parents: dict[str, str] = {}
    name_by_id: dict[str, str] = {}
    child_by_parent_id: dict[str, dict[str, str]] = {}
    for opt in payloads:
        name = str(opt.get("value", "") or opt.get("name", ""))
        opt_id = str(opt.get("id", ""))
        if not name or not opt_id:
            continue
        if opt.get("optionId"):
            child_by_parent_id.setdefault(str(opt["optionId"]), {})[name] = opt_id
        else:
            parents[name] = opt_id
            name_by_id[opt_id] = name
    child_options = {
        name_by_id[parent_id]: children for parent_id, children in child_by_parent_id.items() if parent_id in name_by_id
    }
    return parents, child_options


# ── Issue types ───────────────────────────────────────────────────────
def parse_issuetype(payload: dict[str, Any]) -> IssueTypeSnapshot:
    scope = payload.get("scope") or {}
    return IssueTypeSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "")),
        subtask=bool(payload.get("subtask", False)),
        project_scoped=scope.get("type") == "PROJECT",
        avatar_id=str(payload.get("avatarId") or ""),
    )


# ── Projects ──────────────────────────────────────────────────────────
def parse_project(payload: dict[str, Any]) -> ProjectSnapshot:
    lead = payload.get("lead") or {}
    lead_name = lead.get("name") or lead.get("accountId") or lead.get("displayName")
    return ProjectSnapshot(
        id=str(payload["id"]),
        key=str(payload.get("key", "")),
        name=str(payload.get("name", "")),
        lead=str(lead_name) if lead_name else None,
        project_type_key=str(payload.get("projectTypeKey", "")),
        style=str(payload.get("style", "classic")),
        # /project/search returns the description; diffing needs it (L21).
        description=str(payload.get("description", "") or ""),
    )


# ── Screens ───────────────────────────────────────────────────────────
def parse_screen_header(payload: dict[str, Any]) -> ScreenSnapshot:
    """Build a ScreenSnapshot with no tabs. Tabs are populated by a follow-up call."""
    return ScreenSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "")),
        tabs=(),
    )


def parse_screen_tab(payload: dict[str, Any], fields: list[dict[str, Any]]) -> ScreenTabSnapshot:
    return ScreenTabSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        fields=tuple(str(f.get("id", "")) for f in fields if f.get("id")),
    )


# ── Screen schemes ────────────────────────────────────────────────────
def parse_screen_scheme(payload: dict[str, Any]) -> ScreenSchemeSnapshot:
    screens = payload.get("screens") or {}
    mappings: dict[str, str] = {}
    for op, ref in screens.items():
        if ref is None:
            continue
        # Cloud screens are referenced by id; a few payload shapes wrap it as {"id": "..."}.
        if isinstance(ref, dict):
            sid = ref.get("id")
        else:
            sid = ref
        if sid is not None:
            mappings[str(op)] = str(sid)
    return ScreenSchemeSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "")),
        mappings=mappings,
    )


# ── Issue type screen schemes ─────────────────────────────────────────
def parse_itss_header(payload: dict[str, Any]) -> IssueTypeScreenSchemeSnapshot:
    """Issue-type screen scheme with empty mappings; mappings come from /mapping."""
    return IssueTypeScreenSchemeSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "")),
        mappings=(),
    )


def parse_itss_mapping(payload: dict[str, Any]) -> IssueTypeScreenSchemeMappingSnapshot:
    return IssueTypeScreenSchemeMappingSnapshot(
        issuetype_id=str(payload.get("issueTypeId", "default")),
        screen_scheme_id=str(payload.get("screenSchemeId", "")),
    )


# ── Field configurations ──────────────────────────────────────────────
def parse_field_configuration_header(payload: dict[str, Any]) -> FieldConfigurationSnapshot:
    return FieldConfigurationSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description") or ""),
        items={},
    )


def parse_field_configuration_item(payload: dict[str, Any]) -> FieldConfigurationItemSnapshot:
    return FieldConfigurationItemSnapshot(
        field_id=str(payload.get("id", "")),
        required=bool(payload.get("isRequired", False) or payload.get("required", False)),
        hidden=bool(payload.get("isHidden", False) or payload.get("hidden", False)),
        description=str(payload.get("description", "")),
    )


def parse_field_scheme_field(payload: dict[str, Any]) -> FieldConfigurationItemSnapshot:
    """Parse one row of ``GET /config/fieldschemes/{id}/fields`` (v2).

    v2 has no ``isHidden``: a field that is not associated with the scheme
    is absent from this listing, which is the hiding mechanism. Required can
    be set at the scheme default (``parameters``) or per work type
    (``workTypeParameters``); the snapshot carries one bool, so any required
    override counts as required.
    """
    parameters = payload.get("parameters") or {}
    work_type_parameters = payload.get("workTypeParameters") or []
    required = bool(parameters.get("isRequired")) or any(
        bool((wt or {}).get("isRequired")) for wt in work_type_parameters
    )
    return FieldConfigurationItemSnapshot(
        field_id=str(payload.get("fieldId", "")),
        required=required,
        hidden=False,
        description=str(parameters.get("description") or ""),
    )


# ── Field configuration schemes ───────────────────────────────────────
def parse_fcs_header(payload: dict[str, Any]) -> FieldConfigurationSchemeSnapshot:
    return FieldConfigurationSchemeSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description") or ""),
        mappings=(),
    )


def parse_fcs_mapping(payload: dict[str, Any]) -> FieldConfigurationSchemeMappingSnapshot:
    return FieldConfigurationSchemeMappingSnapshot(
        issuetype_id=str(payload.get("issueTypeId", "default")),
        field_configuration_id=str(payload.get("fieldConfigurationId", "")),
    )


# ── Project role actors ───────────────────────────────────────────────
_ACTOR_USER_TYPES = frozenset({"atlassian-user-role-actor", "user"})
_ACTOR_GROUP_TYPES = frozenset({"atlassian-group-role-actor", "group"})


def parse_role_actors(actors: list[dict[str, Any]]) -> tuple[RoleActorSnapshot, ...]:
    """Parse the ``actors`` array of a project-role payload.

    User actors carry ``actorUser.accountId``; group actors carry
    ``actorGroup.name`` (and ``groupId``). The normalized ``type`` and the
    ``parameter`` (accountId / group name) are what actor add/remove and the
    diff compare against.
    """
    out: list[RoleActorSnapshot] = []
    for actor in actors:
        if not isinstance(actor, dict):
            continue
        raw_type = str(actor.get("type", ""))
        actor_user = actor.get("actorUser") or {}
        actor_group = actor.get("actorGroup") or {}
        if raw_type in _ACTOR_USER_TYPES or actor_user:
            # accountId lives in actorUser; some payloads repeat it in the
            # bare "user" field (historically a username key — only trust
            # actorUser.accountId).
            parameter = str(actor_user.get("accountId", ""))
            out.append(
                RoleActorSnapshot(
                    id=str(actor.get("id", "")),
                    type="user",
                    name=str(actor.get("displayName", "")),
                    parameter=parameter,
                )
            )
        elif raw_type in _ACTOR_GROUP_TYPES or actor_group:
            parameter = str(actor_group.get("name", ""))
            out.append(
                RoleActorSnapshot(
                    id=str(actor.get("id", "")),
                    type="group",
                    name=str(actor.get("displayName", "") or parameter),
                    parameter=parameter,
                )
            )
        # Other actor types (e.g. SD customer portal placeholders) are
        # ignored: stint never declares them, and a diff that saw them would
        # try to remove what it cannot represent.
    return tuple(out)


def parse_global_role(payload: dict[str, Any]) -> tuple[str, str]:
    """One row of GET /rest/api/3/role. Returns (name, id)."""
    return str(payload.get("name", "")), str(payload.get("id", ""))


def parse_permission_grant(payload: dict[str, Any]) -> PermissionGrantSnapshot:
    """One grant of ``GET /permissionscheme/{id}?expand=permissions``."""
    holder = payload.get("holder") or {}
    return PermissionGrantSnapshot(
        id=str(payload.get("id", "")),
        permission=str(payload.get("permission", "")),
        holder_type=str(holder.get("type", "")),
        holder_parameter=str(holder.get("parameter", "") or holder.get("value", "")),
    )


def parse_permission_scheme(payload: dict[str, Any]) -> PermissionSchemeSnapshot:
    """Parse a permission scheme payload that embeds its ``permissions``."""
    scheme_id = payload.get("id")
    if scheme_id is None:
        raise ReflectionError(f"permission scheme payload has no 'id': {str(payload)[:200]!r}")
    grants: list[PermissionGrantSnapshot] = []
    for entry in payload.get("permissions") or []:
        if isinstance(entry, dict):
            grants.append(parse_permission_grant(entry))
    return PermissionSchemeSnapshot(
        id=str(scheme_id),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "") or ""),
        grants=tuple(grants),
    )


def _notification_parameter(entry: dict[str, Any]) -> str:
    """Recipient parameter, falling back to an expanded user, group, or role."""
    raw = entry.get("parameter")
    if raw not in (None, ""):
        return str(raw)
    user = entry.get("user")
    if isinstance(user, dict) and user.get("accountId"):
        return str(user["accountId"])
    group = entry.get("group")
    if isinstance(group, dict) and group.get("name"):
        return str(group["name"])
    role = entry.get("projectRole")
    if isinstance(role, dict) and role.get("id") is not None:
        return str(role["id"])
    return ""


def parse_notification(payload: dict[str, Any], *, event_id: str) -> NotificationSnapshot:
    """Parse one notification recipient on one event."""
    notification_id = payload.get("id")
    return NotificationSnapshot(
        id="" if notification_id is None else str(notification_id),
        event_id=event_id,
        notification_type=str(payload.get("notificationType", "")),
        parameter=_notification_parameter(payload),
    )


def _event_id(event: Any) -> str:
    if isinstance(event, dict) and event.get("id") is not None:
        return str(event["id"])
    if event is None or event == "":
        return ""
    return str(event)


def parse_notification_scheme(payload: dict[str, Any]) -> NotificationSchemeSnapshot:
    """Parse a notification scheme payload that embeds ``notificationSchemeEvents``."""
    scheme_id = payload.get("id")
    if scheme_id is None:
        raise ReflectionError(f"notification scheme payload has no 'id': {str(payload)[:200]!r}")
    notifications: list[NotificationSnapshot] = []
    for event_entry in payload.get("notificationSchemeEvents") or []:
        if not isinstance(event_entry, dict):
            continue
        event_id = _event_id(event_entry.get("event"))
        for item in event_entry.get("notifications") or []:
            if isinstance(item, dict):
                notifications.append(parse_notification(item, event_id=event_id))
    return NotificationSchemeSnapshot(
        id=str(scheme_id),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "") or ""),
        notifications=tuple(notifications),
    )


# ── Issue type schemes ────────────────────────────────────────────────
def parse_issuetype_scheme_header(payload: dict[str, Any]) -> IssueTypeSchemeSnapshot:
    """Scheme without members; members come from /issuetypescheme/mapping."""
    default_id = payload.get("defaultIssueTypeId")
    return IssueTypeSchemeSnapshot(
        id=str(payload["id"]),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "")),
        issuetype_ids=(),
        default_issuetype_id=str(default_id) if default_id is not None else None,
    )


def parse_issuetype_scheme_mapping(payload: dict[str, Any]) -> tuple[str, str]:
    """One row of /issuetypescheme/mapping. Returns (scheme_id, issuetype_id)."""
    return (
        str(payload.get("issueTypeSchemeId", "")),
        str(payload.get("issueTypeId", "")),
    )


def parse_issue_security_scheme(payload: dict[str, Any]) -> SecuritySchemeSnapshot:
    """Parse a single issue security scheme entry from the /issuesecurityschemes endpoint.

    The paginated list returns entries like:
    {
      "id": 10000,
      "name": "Default Issue Security Scheme",
      "description": "Description for the default issue security scheme",
      "defaultSecurityLevelId": 10021,
      "self": "https://your-domain.atlassian.net/rest/api/3/issuesecurityschemes/10000"
    }
    """
    scheme_id = payload.get("id")
    if scheme_id is None:
        raise ReflectionError(f"issue security scheme payload has no 'id': {str(payload)[:200]!r}")
    levels: list[SecurityLevelSnapshot] = []
    # If the entry includes levels (some API versions do), parse them
    for level_entry in payload.get("levels", []):
        if not isinstance(level_entry, dict):
            raise ReflectionError(f"issue security scheme payload has a non-object level: {level_entry!r}")
        members: list[SecurityLevelMemberSnapshot] = []
        for m in level_entry.get("members", []):
            if not isinstance(m, dict):
                raise ReflectionError(f"security level {level_entry.get('id')!r} has a non-object member: {m!r}")
            holder = m.get("holder", {})
            members.append(
                SecurityLevelMemberSnapshot(
                    id=str(m.get("id", "")),
                    type=str(holder.get("type", "unknown")),
                    name=str(holder.get("name", "")),
                    # holder.parameter is the group name / accountId; fall back
                    # to name for payloads that only carry the display name.
                    parameter=str(holder.get("parameter", "") or holder.get("name", "")),
                )
            )
        levels.append(
            SecurityLevelSnapshot(
                id=str(level_entry.get("id", "")),
                name=str(level_entry.get("name", "")),
                description=str(level_entry.get("description", "")),
                is_default=level_entry.get("isDefault", False),
                members=tuple(members),
            ),
        )

    return SecuritySchemeSnapshot(
        id=str(scheme_id),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "")),
        default_security_level_id=str(payload.get("defaultSecurityLevelId", ""))
        if payload.get("defaultSecurityLevelId")
        else None,
        levels=levels,
    )


# ── Workflows / statuses / workflow schemes ───────────────────────────
_STATUS_CATEGORY_TO_STINT = {
    "TODO": "new",
    "IN_PROGRESS": "indeterminate",
    "DONE": "done",
}


def stint_status_category(jira_category: Any) -> str:
    """Jira's status-category enum (TODO/IN_PROGRESS/DONE) → stint's
    declaration vocabulary (new/indeterminate/done). Unknown values are
    preserved as-is so drift detection keeps reporting what Jira said."""
    raw = str(jira_category or "")
    return _STATUS_CATEGORY_TO_STINT.get(raw, raw)


def parse_workflow_status(payload: dict[str, Any]) -> tuple[str, WorkflowStatusSnapshot]:
    """One ``JiraWorkflowStatus`` → (id, snapshot). The status id doubles as
    the persisted ``statusReference``."""
    status_id = str(payload.get("id", ""))
    scope = payload.get("scope") or {}
    scope_type = str(scope.get("type", "GLOBAL"))
    return (
        status_id,
        WorkflowStatusSnapshot(
            id=status_id,
            name=str(payload.get("name", "")),
            category=stint_status_category(payload.get("statusCategory")),
            description=str(payload.get("description", "") or ""),
            scope=scope_type if scope_type == "GLOBAL" else f"PROJECT:{(scope.get('project') or {}).get('id', '')}",
        ),
    )


def parse_workflow_status_map(payloads: list[dict[str, Any]]) -> dict[str, WorkflowStatusSnapshot]:
    """The flattened ``statuses[]`` of a workflow-search page → id → snapshot."""
    out: dict[str, WorkflowStatusSnapshot] = {}
    for entry in payloads:
        if isinstance(entry, dict):
            _id, status = parse_workflow_status(entry)
            out[_id] = status
    return out


def parse_workflow(payload: dict[str, Any], statuses: dict[str, WorkflowStatusSnapshot]) -> WorkflowSnapshot:
    """Parse one ``JiraWorkflow`` entry of the workflow-search response.

    ``statuses`` is the id → snapshot map from the same response (workflow
    entries reference statuses by ``statusReference``, which equals the
    persisted status id). Transition rules keep their raw payloads
    (conditions/validators/actions) — the diff compares declared restrict
    holders against parsed restrict rules and leaves everything else
    unmanaged.
    """
    workflow_statuses: list[WorkflowStatusSnapshot] = []
    status_properties: dict[str, dict[str, str]] = {}
    for entry in payload.get("statuses") or []:
        if not isinstance(entry, dict):
            continue
        reference = str(entry.get("statusReference", ""))
        status = statuses.get(reference)
        if status is None:
            continue
        workflow_statuses.append(status)
        # Status properties live on the workflow's status NODE
        # (WorkflowReferenceStatus.properties), not on the tenant-global
        # status record — the same status in another workflow carries
        # its own.
        raw_props = entry.get("properties")
        if isinstance(raw_props, dict) and raw_props:
            status_properties[status.name] = {str(k): str(v) for k, v in raw_props.items()}

    transitions: list[TransitionSnapshot] = []
    for entry in payload.get("transitions") or []:
        if not isinstance(entry, dict):
            continue
        t_type = str(entry.get("type", "DIRECTED"))
        links = [
            str(link.get("fromStatusReference", "")) for link in entry.get("links") or [] if isinstance(link, dict)
        ]
        from_names: list[str] = []
        for reference in links:
            status = statuses.get(reference)
            if status is not None:
                from_names.append(status.name)
        to_ref = str(entry.get("toStatusReference", ""))
        to_status = statuses.get(to_ref)
        to_name = to_status.name if to_status is not None else to_ref
        validators = tuple(
            TransitionRuleSnapshot(kind="validator", raw=v)
            for v in (entry.get("validators") or [])
            if isinstance(v, dict)
        )
        postfunctions = tuple(
            TransitionRuleSnapshot(kind="postfunction", raw=a)
            for a in (entry.get("actions") or [])
            if isinstance(a, dict)
        )
        conditions = entry.get("conditions")
        screen = entry.get("transitionScreen") or {}
        transitions.append(
            TransitionSnapshot(
                id=str(entry.get("id", "")),
                name=str(entry.get("name", "")),
                from_statuses=tuple(from_names),
                to_status=to_name,
                is_initial=t_type == "INITIAL",
                conditions=conditions if isinstance(conditions, dict) else None,
                validators=validators,
                postfunctions=postfunctions,
                screen_id=str(screen.get("id")) if screen.get("id") is not None else None,
                raw=dict(entry),
            )
        )

    scope = payload.get("scope") or {}
    scope_type = str(scope.get("type", "GLOBAL"))
    version = payload.get("version") or {}
    return WorkflowSnapshot(
        id=str(payload.get("id", "")),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "") or ""),
        scope=scope_type if scope_type == "GLOBAL" else f"PROJECT:{(scope.get('project') or {}).get('id', '')}",
        statuses=tuple(workflow_statuses),
        transitions=tuple(transitions),
        is_draft=bool(payload.get("isDraft", False)),
        version_id=str(version.get("id", "")),
        version_number=int(version.get("versionNumber", 0) or 0),
        status_properties=status_properties,
    )


def parse_workflow_scheme(payload: dict[str, Any]) -> WorkflowSchemeSnapshot:
    """Parse one classic ``WorkflowScheme`` entry (GET/POST /workflowscheme).

    The classic shape: ``defaultWorkflow`` is a workflow NAME, and
    ``issueTypeMappings`` maps issueTypeId → workflow NAME. ``issueTypes``
    (id → IssueTypeDetails) is included in responses and gives the
    mappings their display names, but the diff keys on the raw ids.
    """
    return WorkflowSchemeSnapshot(
        id=str(payload.get("id", "")),
        name=str(payload.get("name", "")),
        description=str(payload.get("description", "") or ""),
        default_workflow=str(payload.get("defaultWorkflow", "") or ""),
        mappings={
            str(it_id): str(workflow_name) for it_id, workflow_name in (payload.get("issueTypeMappings") or {}).items()
        },
        is_draft=bool(payload.get("draft", False)),
    )
