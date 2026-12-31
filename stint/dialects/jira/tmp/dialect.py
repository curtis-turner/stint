"""TmpDialect: the team-managed-project (TMP) write surface.

Builds incrementally across the TMP dialect build phases. Phase 2 added
field create/edit/delete on the
fields gateway plus two reads (field enumeration, work-type layout). Phase 3
added work-type create/delete (simplified REST) and the layout write (full-
replacement PUT, needs the ``layoutId`` from ``read_layout``). There is no
separate work-type *update*: renaming/re-describing a work type happens
through ``write_layout``'s owner data -- in TMP the work-type edit screen IS
the issue-layout screen.

Phase 4 adds ``reflect``: resolves a project by key (cloud id, numeric
project id, and project uuid all live in different places), lists its work
types via public REST, and assembles a ``TmpSnapshot`` -- a genuine,
dialect-agnostic ``Snapshot`` plus the per-work-type layout data ``Snapshot``
has no room for. ``reflect`` here takes a required ``project_key`` and
returns ``TmpSnapshot`` rather than bare ``Snapshot``, which is a deliberate
deviation from ``BaseDialect.reflect(self) -> Snapshot``: TMP objects are
inherently project-scoped (unlike CMP's genuinely tenant-wide schemes), so a
zero-arg, whole-tenant reflect would mean discovering and reflecting every
team-managed project on the site on every call. This class still does not
satisfy ``BaseDialect`` (no ``detect``, and the ``reflect`` signature above),
so it is never registered in ``Engine``/``create_engine``'s CMP-only
dialect registry -- it is reachable only through the separate
``stint.engine.create_tmp_engine``/``TmpEngine`` pair (core wiring, done
2026-07-05).

Every shape here was captured from a live tenant and confirmed working over
stint's existing token auth (see ``docs/guides/team-managed.md``); the query
text below is the hand-written, non-persisted form stint owns, not a replay
of a frontend persisted-query hash.

Values are rendered into the query text via ``json.dumps`` rather than naive
f-string interpolation -- GraphQL string-literal escaping is a superset-
compatible subset of JSON's, so this safely handles quotes/backslashes/
unicode in user-supplied names and descriptions without needing to know the
gateway's input-object type names (which aren't visible from any HAR capture,
since the confirmed stable path uses inline literals, not `$variables`, for
mutation inputs).

Phase 5 (``desired.py``/``state.py``/``ops.py``/``reconcile.py``, siblings of
this module) added reconcile and a TMP-local op set operating directly
against this class. Phase 6 adds ``check_capabilities`` (a read-only
pre-flight against a live tenant) and an experimental-use warning emitted on
construction. Core wiring (``stint.engine.create_tmp_engine``, `stint reflect
--dialect jira_cloud_tmp --project-key`, and ``TmpState`` persistence via
``StateFile.tmp_projects``) followed as a separate pass. That pipeline
assumes CmpDialect's op set throughout, so TMP uses ``stint apply``.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
import warnings
from typing import Any, ClassVar

from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import AutomationRuleClient
from stint.dialects.jira.tmp.graphql import FIELDS_GATEWAY_PATH, LAYOUT_READ_PATH, GraphQLClient
from stint.dialects.jira.tmp.internal_rest import ISSUE_LAYOUTS_PATH, SIMPLIFIED_PATH, InternalRestClient
from stint.dialects.jira.tmp.models import (
    TmpCapabilityCheck,
    TmpCapabilityReport,
    TmpField,
    TmpFieldAssociation,
    TmpFieldOption,
    TmpLayout,
    TmpLayoutItem,
    TmpLayoutOwner,
    TmpProjectContext,
    TmpSnapshot,
    TmpWorkType,
)
from stint.exceptions import ConfigurationError, ReflectionError, StintError, TmpApiError
from stint.state.snapshot import CustomFieldSnapshot, IssueTypeSnapshot, ProjectSnapshot, ServerInfoSnapshot, Snapshot

_EXPERIMENTAL_NOTICE = (
    "TmpDialect (team-managed project support) is experimental: it drives "
    "undocumented, unsupported Atlassian internal APIs that may change or "
    "break without notice. Reachable only via stint.engine.create_tmp_engine "
    "(dialect='jira_cloud_tmp'), never through create_engine. See "
    "docs/guides/team-managed.md for the full risk record."
)

# Public REST root. TMP is Cloud-only, so this is fixed.
_API_ROOT = "/rest/api/3"

# A standard system issue-type avatar id, used as create_worktype's default.
_DEFAULT_WORKTYPE_AVATAR = 10321

# Opt-in key convention: JiraProjectFieldsPage<Op>CustomField. The gateway
# names the real key in an OptInException if a call is missing its directive
# or has the wrong one, so a stale guess here is self-correcting, not silent.
# All three confirmed live 2026-07-05.
_OPTIN_CREATE_FIELD = "JiraProjectFieldsPageCreateCustomField"
_OPTIN_EDIT_FIELD = "JiraProjectFieldsPageEditCustomField"
_OPTIN_DELETE_FIELD = "JiraProjectFieldsPageDeleteCustomField"

# jiraProjectByKey (used by enumerate_fields) gates on this header instead of
# an @optIn directive -- a second, independent opt-in mechanism, confirmed
# live 2026-07-05.
_FIELD_ENUMERATION_HEADERS = {"X-ExperimentalApi": "JiraProject"}
# Type-key fragments whose GraphQL node carries selectable options. Other
# field types, including Atlassian-managed ones such as Agent Sessions,
# return ``fieldOptions: {}`` with no pageInfo.
_OPTION_TYPE_MARKERS = ("select", "checkbox", "radiobutton")


def _tmp_field_has_options(type_key: str) -> bool:
    """True when a TMP field type stores a selectable option list."""
    lowered = type_key.casefold()
    return any(marker in lowered for marker in _OPTION_TYPE_MARKERS)


_SECTION_MAP = {"PRIMARY": "primary", "SECONDARY": "secondary", "CONTENT": "content"}

_ENUM_LITERAL_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Trimmed from the captured `SwiftJswTmpInitial` query down to what reflect
# needs: the layout id, the work-type owner, and per-field position + config.
# Dropped: availableFieldTypes/availableItems (what CAN be added -- not needed
# to reflect current state) and the feature-flag-gated sub-selections.
_LAYOUT_READ_QUERY = """
query StintTmpLayoutRead($projectId: Long!, $extraDefinerId: Long!) {
  issueLayoutConfiguration(issueLayoutKey: {projectId: $projectId, extraDefinerId: $extraDefinerId}, type: ISSUE_VIEW) {
    __typename
    ... on JiraIssueLayoutConfigurationResult {
      issueLayoutResult {
        id
        name
        usageInfo {
          edges {
            currentProject
            node {
              layoutOwners {
                __typename
                ... on JiraIssueLayoutIssueTypeOwner { id name description avatarId iconUrl }
              }
            }
          }
        }
        containers {
          containerType
          items {
            nodes { __typename ... on JiraIssueItemFieldItem { fieldItemId containerPosition } }
            pageInfo { hasNextPage }
          }
        }
      }
      metadata {
        configuration {
          items {
            nodes {
              __typename
              ... on JiraIssueLayoutFieldItemConfiguration {
                fieldItemId key name type custom global required externalUuid description
                operations {
                  editable canModifyRequired canModifyOptions canModifyDefaultValue
                  canModifyPropertyConfiguration removable deletable canAssociateInSettings categoriesWhitelist
                }
                provider { key name }
              }
            }
            pageInfo { hasNextPage }
          }
        }
      }
    }
  }
}
"""


def _gql_str(value: str) -> str:
    """Render a Python string as an escaped GraphQL string literal."""
    return json.dumps(value)


def _gql_or_null(value: str | None) -> str:
    return "null" if value is None else _gql_str(value)


def _gql_enum(value: str) -> str:
    """Render a bare GraphQL enum literal (unquoted), e.g. for `color`.

    Sending an enum value as a quoted string 400s with a WrongType validation
    error (confirmed live 2026-07-05) -- JSON `variables` auto-coerce, but
    inline query-text literals don't. Validated against the enum-identifier
    shape (not a fixed value list, since the full JiraOptionColorInput set
    isn't captured) to avoid splicing arbitrary text into the query.
    """
    if not _ENUM_LITERAL_RE.match(value):
        raise TmpApiError(f"{value!r} is not a valid GraphQL enum literal (expected e.g. 'ORANGE_DARKER')")
    return value


def _gql_options(options: list[TmpFieldOption]) -> str:
    """Render a full-replacement options[] list for create/edit.

    Matches the captured shape exactly: existing options carry `optionId` +
    `value` only; new options (`option_id is None`) additionally carry a
    fresh `externalUuid`; `color` is included only when set.
    """
    parts = []
    for opt in options:
        fields = [f"value: {_gql_str(opt.value)}", f"optionId: {_gql_or_null(opt.option_id)}"]
        if opt.option_id is None:
            external_uuid = opt.external_uuid or str(uuid.uuid4())
            fields.append(f"externalUuid: {_gql_str(external_uuid)}")
        if opt.color is not None:
            fields.append(f"color: {_gql_enum(opt.color)}")
        parts.append("{" + ", ".join(fields) + "}")
    return "[" + ", ".join(parts) + "]"


def _parse_field_option(node: dict[str, Any]) -> TmpFieldOption:
    color = node.get("color")
    color_key = color.get("colorKey") if isinstance(color, dict) else color
    return TmpFieldOption(
        value=str(node.get("value", "")),
        option_id=str(node["optionId"]) if node.get("optionId") is not None else None,
        color=str(color_key) if color_key else None,
    )


def _parse_field(assoc: dict[str, Any]) -> TmpField:
    f = assoc["field"]
    edges = ((assoc.get("fieldOptions") or {}).get("edges")) or []
    return TmpField(
        field_id=str(f["fieldId"]),
        name=str(f.get("name", "")),
        description=str(f.get("description", "")),
        scope=str(f.get("scope", "")),
        options=tuple(_parse_field_option(e["node"]) for e in edges),
    )


def _parse_written_layout(layout_id: str, body: dict[str, Any]) -> TmpLayout:
    """Parse an issueLayouts PUT response.

    A meaningfully different shape from the gira read response (flatter, and
    `sectionType` comes back UPPERCASE where the read's `containerType` also
    is -- both map through the same lowercase section names in TmpLayoutItem).
    There is no explicit position field on write-back either; array order is
    the position, so it's assigned from enumeration order here.
    """
    owners = body.get("owners") or []
    if not owners:
        raise TmpApiError(f"issueLayouts PUT response for {layout_id} has no owners: {body!r}")
    owner_data = owners[0].get("data") or {}
    owner = TmpLayoutOwner(
        id=str(owner_data.get("id", "")),
        name=str(owner_data.get("name", "")),
        description=str(owner_data.get("description", "")),
        avatar_id=str(owner_data.get("avatarId", "")),
        icon_url=str(owner_data.get("iconUrl", "")),
    )
    items_payload = ((body.get("issueLayoutConfig") or {}).get("items")) or []
    items = tuple(
        TmpLayoutItem(
            field_id=str(item.get("key", "")),
            key=str((item.get("data") or {}).get("key", "")),
            name=str((item.get("data") or {}).get("name", "")),
            type_key=str((item.get("data") or {}).get("type", "")),
            custom=bool((item.get("data") or {}).get("custom", False)),
            global_=bool((item.get("data") or {}).get("global", False)),
            required=bool((item.get("data") or {}).get("required", False)),
            section=str(item.get("sectionType", "")).lower(),
            position=position,
            external_uuid=str((item.get("data") or {}).get("externalUuid") or ""),
            description=str((item.get("data") or {}).get("description") or ""),
            operations=dict((item.get("data") or {}).get("operations") or {}),
            provider=dict((item.get("data") or {}).get("provider") or {}),
        )
        for position, item in enumerate(items_payload)
    )
    return TmpLayout(layout_id=layout_id, owner=owner, items=items)


class TmpDialect(AutomationRuleClient):
    """Team-managed-project write surface. See module docstring for phase scope.

    Automation rules are tenant objects (not project-scoped), so the
    rule-management mixin works unchanged here: the scope ARI takes any
    project id, team- or company-managed. The identity helpers
    (``my_account_id``/``resolve_user``/``user_groups``) are local
    implementations of the same REST reads ``JiraCloudDialect`` uses --
    the automation guard's lockout check and ref resolution need them."""

    name = "jira_cloud_tmp"

    # The tenant REST root the identity/permission helpers read (the
    # rule-management mixin reads it too).
    api_root: ClassVar[str] = "/rest/api/3"

    def __init__(self, client: JiraHTTPClient) -> None:
        warnings.warn(_EXPERIMENTAL_NOTICE, stacklevel=2)
        self._client = client
        # The rule-management mixin (and the identity helpers) read `client`
        # and `api_root` by attribute.
        self.client = client
        self._graphql = GraphQLClient(client)
        self._internal_rest = InternalRestClient(client)
        self._cloud_id: str | None = None
        # The automation mixin's caches (instance-level: two dialects on the
        # same client must not share unresolved state).
        self._cloud_id_cache: str | None = None
        self._automation_actor_cache: str | None = None
        self._my_account_id_cache: str | None = None
        self._user_cache: dict[str, str] = {}
        self._user_groups_cache: dict[str, frozenset[str]] = {}
        # Layout reads are reused for the rest of the run. Writes that
        # change a layout drop the matching entries so a later read sees
        # the live screen. Concurrent callers share one in-flight fetch.
        self._layout_cache: dict[tuple[str, int], TmpLayout] = {}
        self._layout_tasks: dict[tuple[str, int], asyncio.Task[TmpLayout]] = {}

    # ── Identity (the reads the automation guard + refs need) ─────────
    async def my_account_id(self) -> str:
        """The accountId stint authenticates as (``GET /myself``). Cached."""
        if self._my_account_id_cache is None:
            payload = await self._client.get_json(f"{self.api_root}/myself")
            account_id = (payload or {}).get("accountId") if isinstance(payload, dict) else None
            if not account_id:
                raise ReflectionError("GET /myself returned no accountId")
            self._my_account_id_cache = str(account_id)
        return self._my_account_id_cache

    async def resolve_user(self, value: str) -> str:
        """Resolve an email to an accountId (``GET /user/search``). Cached.

        A value without an ``@`` is assumed already-resolved and passed
        through unchanged."""
        if "@" not in value:
            return value
        cached = self._user_cache.get(value)
        if cached is not None:
            return cached
        users = await self._client.get_json(
            f"{self.api_root}/user/search",
            params={"query": value},
        )
        if not isinstance(users, list) or not users:
            raise ConfigurationError(f"No Jira user found for email {value!r}.")
        matches = [u for u in users if str(u.get("emailAddress", "")).lower() == value.lower()]
        chosen = matches[0] if matches else (users[0] if len(users) == 1 else None)
        if chosen is None or not chosen.get("accountId"):
            raise ConfigurationError(
                f"Email {value!r} matched {len(users)} users but none by exact email; cannot disambiguate."
            )
        resolved = str(chosen["accountId"])
        self._user_cache[value] = resolved
        return resolved

    async def user_groups(self, account_id: str) -> frozenset[str]:
        """Group names the user belongs to (``GET /user?expand=groups``). Cached."""
        cached = self._user_groups_cache.get(account_id)
        if cached is not None:
            return cached
        payload = await self._client.get_json(
            f"{self.api_root}/user",
            params={"accountId": account_id, "expand": "groups"},
        )
        groups = (payload or {}).get("groups") or {}
        names = frozenset(
            str(item.get("name", ""))
            for item in (groups.get("items") or [])
            if isinstance(item, dict) and item.get("name")
        )
        self._user_groups_cache[account_id] = names
        return names

    # ── Fields: create / edit / delete ───────────────────────────────
    async def create_field(
        self,
        *,
        cloud_id: str,
        project_id: str,
        type_key: str,
        name: str,
        description: str = "",
        options: list[TmpFieldOption] | None = None,
    ) -> TmpField:
        """createCustomFieldInProjectAndAddToAllIssueTypes: creates a
        project-scoped field and associates it to every issue type in one call."""
        query = f"""
        mutation StintTmpFieldCreate {{
          jira {{
            createCustomFieldInProjectAndAddToAllIssueTypes(input: {{
              cloudId: {_gql_str(cloud_id)}, projectId: {_gql_str(project_id)},
              type: {_gql_str(type_key)}, name: {_gql_str(name)}, description: {_gql_str(description)},
              options: {_gql_options(options or [])}
            }}) @optIn(to: "{_OPTIN_CREATE_FIELD}") {{
              success
              fieldAssociationWithIssueTypes {{
                field {{ fieldId name description scope }}
                 fieldOptions {{ edges {{ node {{ optionId value color @optIn(to: "JiraColorfulSingleSelect")
                     {{ colorKey }} }} }} }}
              }}
            }}
          }}
        }}
        """
        data = await self._graphql.query(FIELDS_GATEWAY_PATH, query=query, operation_name="StintTmpFieldCreate")
        result = data["jira"]["createCustomFieldInProjectAndAddToAllIssueTypes"]
        if not result.get("success"):
            raise TmpApiError(f"field create for {name!r} returned success != true: {result!r}")
        # Create associates the field to every work type, so every cached
        # layout is stale.
        self._invalidate_layouts()
        return _parse_field(result["fieldAssociationWithIssueTypes"])

    async def edit_field(
        self,
        *,
        cloud_id: str,
        project_id: str,
        field_id: str,
        name: str,
        description: str = "",
        options: list[TmpFieldOption] | None = None,
    ) -> TmpField:
        """editCustomField: full-replacement rename + description + options[].

        Folds field rename/description and all option add/rename/delete into
        one declarative call -- there is no separate options surface.
        """
        query = f"""
        mutation StintTmpFieldEdit {{
          jira {{
            editCustomField(input: {{
              cloudId: {_gql_str(cloud_id)}, projectId: {_gql_str(project_id)}, fieldId: {_gql_str(field_id)},
              name: {_gql_str(name)}, description: {_gql_str(description)},
              options: {_gql_options(options or [])}
            }}) @optIn(to: "{_OPTIN_EDIT_FIELD}") {{
              success
              fieldAssociationWithIssueTypes {{
                field {{ fieldId name description scope }}
                 fieldOptions {{ edges {{ node {{ optionId value color @optIn(to: "JiraColorfulSingleSelect")
                     {{ colorKey }} }} }} }}
              }}
            }}
          }}
        }}
        """
        data = await self._graphql.query(FIELDS_GATEWAY_PATH, query=query, operation_name="StintTmpFieldEdit")
        result = data["jira"]["editCustomField"]
        if not result.get("success"):
            raise TmpApiError(f"field edit for {field_id!r} returned success != true: {result!r}")
        self._invalidate_layouts()
        return _parse_field(result["fieldAssociationWithIssueTypes"])

    async def delete_field(self, *, cloud_id: str, project_id: str, field_id: str) -> None:
        """deleteCustomField."""
        query = f"""
        mutation StintTmpFieldDelete {{
          jira {{
            deleteCustomField(input: {{
              cloudId: {_gql_str(cloud_id)}, projectId: {_gql_str(project_id)}, fieldId: {_gql_str(field_id)}
            }}) @optIn(to: "{_OPTIN_DELETE_FIELD}") {{ success }}
          }}
        }}
        """
        data = await self._graphql.query(FIELDS_GATEWAY_PATH, query=query, operation_name="StintTmpFieldDelete")
        result = data["jira"]["deleteCustomField"]
        if not result.get("success"):
            raise TmpApiError(f"field delete for {field_id!r} returned success != true: {result!r}")
        self._invalidate_layouts()

    # ── Reads ─────────────────────────────────────────────────────────
    async def enumerate_fields(
        self, *, cloud_id: str, project_key: str, page_size: int = 200
    ) -> list[TmpFieldAssociation]:
        """jiraProjectByKey...fieldAssociationWithIssueTypes: every field
        visible on the project, both TMP-native (scope PROJECT) and shared
        (scope GLOBAL), including select-field options (reflect needs these
        to detect option drift; the `fieldOptions` sub-selection is the same
        shape already confirmed live on create_field/edit_field's responses).

        Relay-paginated on the wire (`first`/`after`, `pageInfo.hasNextPage`
        and `endCursor`; confirmed live). Pages until the connection ends.
        A repeated or missing cursor fails loud rather than looping or
        silently under-reporting. ``fieldOptions`` has no cursor arguments
        on this gateway, so a truncated option list still fails loud.
        """
        associations: list[TmpFieldAssociation] = []
        after: str | None = None
        seen_cursors: set[str] = set()
        while True:
            after_arg = f", after: {_gql_str(after)}" if after is not None else ""
            query = f"""
            query StintTmpFieldEnumeration {{
              jira {{
                jiraProjectByKey(cloudId: {_gql_str(cloud_id)}, key: {_gql_str(project_key)}) {{
                  projectWithVisibleIssueTypeIds {{
                    fieldAssociationWithIssueTypes(first: {int(page_size)}{after_arg}) {{
                      edges {{
                        node {{
                          field {{ fieldId name scope typeKey description }}
                          fieldOptions {{
                            edges {{ node {{ optionId value color @optIn(to: "JiraColorfulSingleSelect")
                           {{ colorKey }} }} }}
                            pageInfo {{ hasNextPage }}
                          }}
                        }}
                      }}
                      pageInfo {{ hasNextPage endCursor }}
                    }}
                  }}
                }}
              }}
            }}
            """
            data = await self._graphql.query(
                FIELDS_GATEWAY_PATH,
                query=query,
                operation_name="StintTmpFieldEnumeration",
                extra_headers=_FIELD_ENUMERATION_HEADERS,
            )
            project = data.get("jira", {}).get("jiraProjectByKey")
            if not isinstance(project, dict):
                raise TmpApiError(
                    f"field enumeration returned no project for key {project_key!r} -- "
                    "unknown project key, or the token cannot see it"
                )
            conn = project["projectWithVisibleIssueTypeIds"]["fieldAssociationWithIssueTypes"]
            for edge in conn["edges"]:
                associations.append(self._parse_enumerated_field(edge["node"]))
            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return associations
            cursor = page_info.get("endCursor")
            if not cursor or str(cursor) in seen_cursors:
                raise TmpApiError(f"field enumeration for {project_key!r} reported hasNextPage without a new endCursor")
            seen_cursors.add(str(cursor))
            after = str(cursor)

    def _parse_enumerated_field(self, node: dict[str, Any]) -> TmpFieldAssociation:
        type_key = str(node["field"].get("typeKey", ""))
        options_conn = node.get("fieldOptions") or {}
        options: tuple[TmpFieldOption, ...] = ()
        if _tmp_field_has_options(type_key):
            page_info = options_conn.get("pageInfo")
            if not isinstance(page_info, dict):
                raise TmpApiError(
                    f"field options for {node['field'].get('fieldId', '')!r} returned no pageInfo: "
                    f"{str(options_conn)[:200]!r}"
                )
            if page_info.get("hasNextPage"):
                raise TmpApiError(
                    f"field options for {node['field'].get('fieldId', '')!r} have more values than the "
                    "gateway returned (pageInfo.hasNextPage); fieldOptions has no cursor arguments"
                )
            options = tuple(_parse_field_option(option["node"]) for option in (options_conn.get("edges") or []))
        return TmpFieldAssociation(
            field_id=str(node["field"]["fieldId"]),
            name=str(node["field"].get("name", "")),
            scope=str(node["field"].get("scope", "")),
            type_key=type_key,
            description=str(node["field"].get("description", "")),
            options=options,
        )

    def _layout_key(self, project_id: str, issuetype_id: int) -> tuple[str, int]:
        return (str(project_id), int(issuetype_id))

    def _invalidate_layouts(self, key: tuple[str, int] | None = None) -> None:
        """Drop cached layout reads. A field write clears every layout;
        a layout write or work-type delete clears that one issue type."""
        if key is None:
            self._layout_cache.clear()
            self._layout_tasks.clear()
            return
        self._layout_cache.pop(key, None)
        self._layout_tasks.pop(key, None)

    async def read_layout(self, *, project_id: str, issuetype_id: int) -> TmpLayout:
        """SwiftJswTmpInitial-equivalent read: the layoutId, work-type owner
        metadata, and per-field position + config for one issue type's layout.

        Both item connections select `pageInfo { hasNextPage }` and raise
        on truncation (H4): ``write_layout`` is a full-replacement PUT
        built from this read, so every un-returned field — including
        system fields the user never touched — would silently vanish from
        the layout on the next apply. A container field whose
        configuration node is missing raises for the same reason.

        Successful reads are memoized for the rest of the run. A failed
        read is not cached. Concurrent callers for the same work type
        share one in-flight fetch.
        """
        key = self._layout_key(project_id, issuetype_id)
        cached = self._layout_cache.get(key)
        if cached is not None:
            return cached
        task = self._layout_tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch_layout(project_id=str(project_id), issuetype_id=int(issuetype_id)))
            self._layout_tasks[key] = task
        try:
            layout = await task
        except BaseException:
            if self._layout_tasks.get(key) is task:
                del self._layout_tasks[key]
            raise
        if self._layout_tasks.get(key) is task:
            self._layout_cache[key] = layout
            del self._layout_tasks[key]
        return layout

    async def _fetch_layout(self, *, project_id: str, issuetype_id: int) -> TmpLayout:
        data = await self._graphql.query(
            LAYOUT_READ_PATH,
            query=_LAYOUT_READ_QUERY,
            operation_name="StintTmpLayoutRead",
            variables={"projectId": int(project_id), "extraDefinerId": int(issuetype_id)},
        )
        cfg = data["issueLayoutConfiguration"]
        if cfg.get("__typename") != "JiraIssueLayoutConfigurationResult":
            raise TmpApiError(f"unexpected issueLayoutConfiguration typename: {cfg.get('__typename')!r}")
        result = cfg["issueLayoutResult"]

        # Both item connections are truncated by any default connection cap
        # the gateway applies, and write_layout is a full-replacement PUT
        # built from this read: every un-returned field — including system
        # fields the user never touched — would silently vanish from the
        # layout on the next apply. Fail loud like enumerate_fields (H4):
        # a missing pageInfo is itself unexpected shape drift, so it, too,
        # raises rather than re-opening the silent-truncation hole.
        for i, container in enumerate(result["containers"]):
            page_info = container["items"].get("pageInfo")
            if not isinstance(page_info, dict):
                raise TmpApiError(
                    f"layout {result.get('id')!r} container {i} ({container['containerType']!r}) "
                    f"items connection returned no pageInfo: {str(container['items'])[:200]!r}"
                )
            if page_info.get("hasNextPage"):
                raise TmpApiError(
                    f"layout {result.get('id')!r} container {i} ({container['containerType']!r}) "
                    "has more items than the gateway returned (pageInfo.hasNextPage); "
                    "the layout connection rejects cursor arguments, so a truncated "
                    "read cannot be completed -- see read_layout docstring"
                )
        configuration_items = cfg["metadata"]["configuration"]["items"]
        if not isinstance(configuration_items.get("pageInfo"), dict):
            raise TmpApiError(
                f"layout {result.get('id')!r} configuration items connection returned "
                f"no pageInfo: {str(configuration_items)[:200]!r}"
            )
        if configuration_items["pageInfo"].get("hasNextPage"):
            raise TmpApiError(
                f"layout {result.get('id')!r} configuration has more items than the gateway "
                "returned (pageInfo.hasNextPage); the layout connection rejects cursor "
                "arguments, so a truncated read cannot be completed -- see read_layout docstring"
            )

        owner_node = next(
            (
                e["node"]["layoutOwners"][0]
                for e in result["usageInfo"]["edges"]
                if e["currentProject"] and e["node"].get("layoutOwners")
            ),
            None,
        )
        if owner_node is None:
            raise TmpApiError(f"layout {result.get('id')!r} usageInfo has no currentProject owner edge")
        owner = TmpLayoutOwner(
            id=str(owner_node["id"]),
            name=str(owner_node.get("name", "")),
            description=str(owner_node.get("description", "")),
            avatar_id=str(owner_node.get("avatarId", "")),
            icon_url=str(owner_node.get("iconUrl", "")),
        )

        positions: dict[str, tuple[str, int]] = {}
        for container in result["containers"]:
            section = _SECTION_MAP.get(container["containerType"])
            if section is None:
                raise TmpApiError(f"unrecognized containerType: {container['containerType']!r}")
            for node in container["items"]["nodes"]:
                if node.get("__typename") == "JiraIssueItemFieldItem":
                    positions[node["fieldItemId"]] = (section, node["containerPosition"])

        field_configs = {
            n["fieldItemId"]: n
            for n in cfg["metadata"]["configuration"]["items"]["nodes"]
            if n.get("__typename") == "JiraIssueLayoutFieldItemConfiguration"
        }
        missing_config = [fid for fid in positions if fid not in field_configs]
        if missing_config:
            # write_layout is a full-replacement PUT built from this read.
            # Dropping a field whose config node is missing would delete it
            # from the layout on the next apply.
            missing = ", ".join(sorted(missing_config))
            raise TmpApiError(f"layout {result.get('id')!r} field items have no configuration node: {missing}")

        items = tuple(
            TmpLayoutItem(
                field_id=fid,
                key=str(field_configs[fid]["key"]),
                name=str(field_configs[fid].get("name", "")),
                type_key=str(field_configs[fid].get("type", "")),
                custom=bool(field_configs[fid].get("custom", False)),
                global_=bool(field_configs[fid].get("global", False)),
                required=bool(field_configs[fid].get("required", False)),
                section=positions[fid][0],
                position=positions[fid][1],
                external_uuid=str(field_configs[fid].get("externalUuid") or ""),
                description=str(field_configs[fid].get("description") or ""),
                operations=dict(field_configs[fid].get("operations") or {}),
                provider=dict(field_configs[fid].get("provider") or {}),
            )
            for fid in sorted(positions, key=lambda fid: positions[fid][1])
        )
        return TmpLayout(layout_id=str(result["id"]), owner=owner, items=items)

    # ── Work types: create / delete ──────────────────────────────────
    async def create_worktype(
        self,
        *,
        project_id: str,
        project_uuid: str,
        name: str,
        description: str = "",
        avatar_id: int = _DEFAULT_WORKTYPE_AVATAR,
        external_uuid: str | None = None,
    ) -> TmpWorkType:
        """POST .../settings/issuetype: a project-scoped work type.

        No captured field controls hierarchy (subtask vs. standard vs. epic)
        on this endpoint -- every capture created a standard work type, so
        subtask/epic creation is not supported here pending a fresh capture.

        ``external_uuid``: the server dedups on it, so callers that re-send
        after a lost response pass a deterministic value instead of letting
        this endpoint mint a fresh random one (M19).
        """
        body = {
            "projectUuid": project_uuid,
            "externalUuid": external_uuid or str(uuid.uuid4()),
            "name": name,
            "description": description,
            "avatarId": avatar_id,
            "properties": {},
            "context": {"issueTypeKey": "custom"},
        }
        result = await self._internal_rest.post(f"{SIMPLIFIED_PATH}/project/{project_id}/settings/issuetype", json=body)
        if not isinstance(result, dict) or "id" not in result:
            raise TmpApiError(f"work-type create for {name!r} returned no id: {result!r}")
        return TmpWorkType(
            id=str(result["id"]),
            name=str(result.get("name", name)),
            avatar_id=str(result.get("avatarId", avatar_id)),
            hierarchy_level=int(result.get("hierarchyLevel", 0)),
        )

    async def delete_worktype(self, *, project_id: str, worktype_id: str) -> None:
        """Runs the checkDelete preflight before DELETE, refusing to delete a
        work type that still has issues on it rather than doing so silently.

        Fails closed: the preflight may only permit deletion when it returned a
        dict with `safeToDelete is True`. Any other shape (missing key, non-bool
        value, envelope, empty body) raises instead of proceeding -- an
        irreversible delete against an undocumented API warrants the stricter
        stance.
        """
        base = f"{SIMPLIFIED_PATH}/project/{project_id}/settings/issuetype"
        check = await self._internal_rest.get(f"{base}/checkDelete/{worktype_id}")
        if not isinstance(check, dict) or "safeToDelete" not in check:
            raise TmpApiError(
                f"work type {worktype_id}: checkDelete preflight returned an unexpected shape "
                f"(expected a JSON object with safeToDelete, got {type(check).__name__}: {check!r}); "
                "refusing to delete"
            )
        if check.get("safeToDelete") is not True:
            issue_count = check.get("issueCount", "?")
            raise TmpApiError(
                f"work type {worktype_id} is not safe to delete: "
                f"checkDelete reported safeToDelete={check.get('safeToDelete')!r} "
                f"with {issue_count} issue(s) referencing it"
            )
        await self._internal_rest.delete(f"{base}/{worktype_id}")
        self._invalidate_layouts(self._layout_key(project_id, int(worktype_id)))

    # ── Layout write ──────────────────────────────────────────────────
    async def write_layout(self, *, project_id: str, issuetype_id: int, layout: TmpLayout) -> TmpLayout:
        """PUT .../issueLayouts/{layoutId}: full-replacement declarative write.

        Carries both the work-type metadata (rename/description, via
        `layout.owner`) and the complete field list (association, order,
        required flags, via `layout.items`) in one call. Order is conveyed by
        array position, not an explicit field -- items are sorted by
        `position` before being sent.
        """
        items_payload = [
            {
                "type": "FIELD",
                "sectionType": item.section,
                "key": item.key,
                "data": {
                    "key": item.key,
                    "externalUuid": item.external_uuid,
                    "name": item.name,
                    "description": item.description,
                    "type": item.type_key,
                    "custom": item.custom,
                    "global": item.global_,
                    "required": item.required,
                    "operations": item.operations,
                    "provider": item.provider,
                    "properties": {},
                },
            }
            for item in sorted(layout.items, key=lambda i: i.position)
        ]
        body = {
            "projectId": int(project_id),
            "extraDefinerId": int(issuetype_id),
            "owners": [
                {
                    "type": "ISSUE_TYPE",
                    "data": {
                        "id": layout.owner.id,
                        "name": layout.owner.name,
                        "description": layout.owner.description,
                        "avatarId": layout.owner.avatar_id,
                        "iconUrl": layout.owner.icon_url,
                    },
                }
            ],
            "issueLayoutType": "ISSUE_VIEW",
            "issueLayoutConfig": {"items": items_payload},
        }
        response = await self._internal_rest.put(f"{ISSUE_LAYOUTS_PATH}/{layout.layout_id}", json=body)
        if not isinstance(response, dict):
            raise TmpApiError(f"issueLayouts PUT for {layout.layout_id} returned unexpected body: {response!r}")
        written = _parse_written_layout(layout.layout_id, response)
        # The PUT response is a different shape from the gira read, so drop
        # the cached read rather than storing the write-back.
        self._invalidate_layouts(self._layout_key(project_id, issuetype_id))
        return written

    # ── Reflect ─────────────────────────────────────────────────────────
    async def _server_info(self) -> ServerInfoSnapshot:
        """GET /serverInfo: style-agnostic, identical to CmpDialect's own
        version (duplicated rather than shared, to keep TmpDialect
        independent of JiraCloudDialect per the isolation principle)."""
        payload = await self._client.get_json(f"{_API_ROOT}/serverInfo")
        return ServerInfoSnapshot(
            deployment_type=str(payload.get("deploymentType", "")),
            version=str(payload.get("version", "")),
            base_url=str(payload.get("baseUrl", self._client.base_url)),
        )

    async def _resolve_cloud_id(self) -> str:
        """GET /_edge/tenant_info, cached: every fields-gateway call needs it."""
        if self._cloud_id is None:
            payload = await self._client.get_json("/_edge/tenant_info")
            cloud_id = payload.get("cloudId") if isinstance(payload, dict) else None
            if not cloud_id:
                raise TmpApiError(f"/_edge/tenant_info returned no cloudId: {payload!r}")
            self._cloud_id = str(cloud_id)
        return self._cloud_id

    async def resolve_project(self, *, project_key: str) -> TmpProjectContext:
        """jira_projectByIdOrKey: resolves the numeric project id and the
        project uuid (a separate identifier space that only work-type
        *creation* needs) from a project key, and confirms the project is
        actually team-managed. No `@optIn` on this field, confirmed live."""
        cloud_id = await self._resolve_cloud_id()
        query = f"""
        query StintTmpResolveProject {{
          jira_projectByIdOrKey(cloudId: {_gql_str(cloud_id)}, idOrKey: {_gql_str(project_key)}) {{
            projectId key uuid name projectType projectStyle
          }}
        }}
        """
        data = await self._graphql.query(FIELDS_GATEWAY_PATH, query=query, operation_name="StintTmpResolveProject")
        proj = data.get("jira_projectByIdOrKey")
        if not isinstance(proj, dict) or "projectId" not in proj:
            raise TmpApiError(f"project {project_key!r} not found: {data!r}")
        style = proj.get("projectStyle")
        if style != "TEAM_MANAGED_PROJECT":
            raise TmpApiError(
                f"project {project_key!r} is {style!r}, not TEAM_MANAGED_PROJECT; "
                "the TMP dialect only supports team-managed projects"
            )
        uuid = proj.get("uuid")
        if not uuid:
            # L28: accepting a missing uuid as "" pushed the failure all the
            # way to create_worktype as an opaque 400 (projectUuid: "");
            # projectStyle is already validated hard above, so validate this
            # identifier with the same rigor.
            raise TmpApiError(
                f"project {project_key!r} did not report a uuid in the "
                f"resolve response (got {proj!r}); work-type creation needs it"
            )
        return TmpProjectContext(
            cloud_id=cloud_id,
            project_id=str(proj["projectId"]),
            project_uuid=str(uuid),
            key=str(proj.get("key", project_key)),
            name=str(proj.get("name", "")),
        )

    async def list_worktypes(self, *, project_id: str) -> list[IssueTypeSnapshot]:
        """GET /rest/api/3/issuetype/project: this project's work types.
        Public REST, style-agnostic, already used by tools/tmp_discovery.py's
        project-context resolution."""
        raw = await self._client.get_json(f"{_API_ROOT}/issuetype/project", params={"projectId": project_id})
        if not isinstance(raw, list):
            raise TmpApiError(f"issuetype/project for {project_id!r} returned non-list: {type(raw)}")
        return [
            IssueTypeSnapshot(
                id=str(it["id"]),
                name=str(it.get("name", "")),
                description=str(it.get("description", "")),
                subtask=bool(it.get("subtask", False)),
                project_scoped=True,
                avatar_id=str(it.get("avatarId") or ""),
            )
            for it in raw
        ]

    async def reflect(self, *, project_key: str) -> TmpSnapshot:
        """Assemble a TmpSnapshot from the project's fields, work types, and
        each work type's layout. See the module docstring for why this takes
        a required project_key and returns TmpSnapshot rather than matching
        BaseDialect.reflect's exact zero-arg, bare-Snapshot signature.
        """
        ctx = await self.resolve_project(project_key=project_key)
        server_info = await self._server_info()
        fields = await self.enumerate_fields(cloud_id=ctx.cloud_id, project_key=ctx.key)
        custom_fields = {
            f.field_id: CustomFieldSnapshot(
                id=f.field_id,
                name=f.name,
                type_id=f.type_key,
                options={o.value: o.option_id for o in f.options if o.option_id is not None},
                description=f.description,
            )
            for f in fields
            if f.scope == "PROJECT"
        }
        worktypes = await self.list_worktypes(project_id=ctx.project_id)
        layout_list = await asyncio.gather(
            *(self.read_layout(project_id=ctx.project_id, issuetype_id=int(wt.id)) for wt in worktypes)
        )
        layouts = {wt.id: layout for wt, layout in zip(worktypes, layout_list, strict=True)}
        snapshot = Snapshot(
            server_info=server_info,
            custom_fields=custom_fields,
            issuetypes={wt.id: wt for wt in worktypes},
            projects={ctx.key: ProjectSnapshot(id=ctx.project_id, key=ctx.key, name=ctx.name, style="next-gen")},
        )
        return TmpSnapshot(snapshot=snapshot, layouts=layouts)

    # ── Capability probe ─────────────────────────────────────────────
    async def check_capabilities(self, *, project_key: str) -> TmpCapabilityReport:
        """Read-only pre-flight: confirms auth, the fields gateway, and the
        gira layout reader still respond as expected for ``project_key``,
        before a real apply run touches a live tenant.

        Deliberately does NOT verify ``@optIn`` keys are still correct --
        that can only be confirmed by attempting an actual mutation
        (create/edit/delete), and doing that automatically against a real
        user's project on every run would be wasteful and unsafe (visible
        audit-log noise, rate-limit exposure, and for create, a real
        throwaway object left behind). If Atlassian changes a required
        ``@optIn`` key, the first real write fails loudly instead
        (``TmpApiError``, naming the correct key, per the gateway's own
        self-documenting ``OptInException``/``BetaHeaderOptInException``)
        rather than being caught here. This probe only catches the class of
        breakage visible without mutating: moved endpoints, changed response
        shapes, and auth/permission failures.
        """
        checks: list[TmpCapabilityCheck] = []

        try:
            await self._client.get_json(f"{_API_ROOT}/myself")
        except StintError as e:
            checks.append(TmpCapabilityCheck("auth", False, f"{type(e).__name__}: {e}"))
            return TmpCapabilityReport(checks=tuple(checks))
        checks.append(TmpCapabilityCheck("auth", True, "token valid"))

        try:
            ctx = await self.resolve_project(project_key=project_key)
        except StintError as e:
            checks.append(TmpCapabilityCheck("resolve_project", False, f"{type(e).__name__}: {e}"))
            return TmpCapabilityReport(checks=tuple(checks))
        checks.append(TmpCapabilityCheck("resolve_project", True, f"resolved {project_key!r} -> {ctx.project_id}"))

        try:
            await self.enumerate_fields(cloud_id=ctx.cloud_id, project_key=project_key)
            checks.append(TmpCapabilityCheck("field_enumeration", True, "fields gateway read OK"))
        except StintError as e:
            checks.append(TmpCapabilityCheck("field_enumeration", False, f"{type(e).__name__}: {e}"))

        try:
            worktypes = await self.list_worktypes(project_id=ctx.project_id)
            if worktypes:
                await self.read_layout(project_id=ctx.project_id, issuetype_id=int(worktypes[0].id))
                checks.append(TmpCapabilityCheck("layout_read", True, "gira read OK"))
            else:
                checks.append(TmpCapabilityCheck("layout_read", True, "skipped: project has no work types yet"))
        except StintError as e:
            checks.append(TmpCapabilityCheck("layout_read", False, f"{type(e).__name__}: {e}"))

        return TmpCapabilityReport(checks=tuple(checks))
