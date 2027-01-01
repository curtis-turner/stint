"""Per-environment state file: alias -> Jira ID mappings, committed to git.

Format (YAML) per plan Section 5. Schema version: 1.

Mappings cover every admin object stint manages. Each alias resolves to a
type-specific mapping carrying the Jira ID and (where relevant) per-element
sub-mappings — custom field options, screen tabs, scheme entries.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from stint.exceptions import ConfigurationError, StateFileCorruptError, StateFileWriteError

SCHEMA_VERSION = 1


def _fsync_directory(directory: Path) -> None:
    """Flush the directory entry after ``os.replace`` so the rename survives a crash."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _normalize_target_url(url: str) -> str:
    """Compare form for env/URL mismatch checks (M7): strip a dialect prefix
    (state files written before that normalization may carry one) and any
    trailing slash."""
    head, _, tail = url.partition("://")
    if tail and "+" in head:
        url = f"{head.split('+', 1)[1]}://{tail}"
    return url.rstrip("/")


def _drop_empty(d: dict[str, Any]) -> dict[str, Any]:
    """Drop keys whose value is an empty dict, list, or string. Keeps YAML tidy."""
    return {k: v for k, v in d.items() if v not in ({}, [], "")}


def _heads_from_raw(raw: Any) -> list[str]:
    """Parse the optional multi-head list. Missing means a single ``revision``."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise StateFileCorruptError("state file is corrupt: heads must be a list of revision ids")
    return [str(item) for item in raw]


def _pending_from_raw(raw: Any) -> dict[str, PendingCreate]:
    """Parse optional in-flight create markers. Missing means none are pending."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise StateFileCorruptError("state file is corrupt: pending_creates must be a mapping")
    pending: dict[str, PendingCreate] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key:
            raise StateFileCorruptError("state file is corrupt: pending_creates keys must be non-empty strings")
        pending[key] = PendingCreate.from_dict(value, where=f"pending_creates[{key!r}]")
    return pending


def _required(raw: dict[str, Any], key: str, where: str) -> Any:
    """Read a required key from a state-file mapping (M8).

    A corrupt/incomplete state file must surface as ``StateFileCorruptError``
    naming the missing path — a bare ``KeyError`` escapes the CLI's
    ``StintError`` handling and prints a raw traceback."""
    if not isinstance(raw, dict):
        raise StateFileCorruptError(f"state file is corrupt: {where} must be a mapping, got {type(raw).__name__}")
    if key not in raw:
        raise StateFileCorruptError(f"state file is corrupt: {where} is missing required key {key!r}")
    return raw[key]


@dataclass
class CustomFieldContextMapping:
    id: str
    options: dict[str, str] = field(default_factory=dict)
    child_options: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "options": dict(self.options),
                "child_options": {p: dict(c) for p, c in self.child_options.items()},
            }
        )

    @classmethod
    def from_dict(
        cls, raw: dict[str, Any], *, where: str = "<custom field context mapping>"
    ) -> CustomFieldContextMapping:
        return cls(
            id=_required(raw, "id", where),
            options=dict(raw.get("options", {})),
            child_options={p: dict(c) for p, c in (raw.get("child_options") or {}).items()},
        )


@dataclass
class CustomFieldMapping:
    id: str
    options: dict[str, str] = field(default_factory=dict)  # option name -> option id
    # Cascading select only: parent option name -> (child option name -> child
    # option id). Jira's option list is flat; children are the entries whose
    # ``optionId`` names a parent option.
    child_options: dict[str, dict[str, str]] = field(default_factory=dict)
    contexts: dict[str, CustomFieldContextMapping] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "options": dict(self.options),
                "child_options": {p: dict(c) for p, c in self.child_options.items()},
                "contexts": {alias: mapping.to_dict() for alias, mapping in self.contexts.items()},
            }
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<custom field mapping>") -> CustomFieldMapping:
        contexts_raw = raw.get("contexts") or {}
        if not isinstance(contexts_raw, dict):
            raise StateFileCorruptError(f"state file is corrupt: {where}.contexts must be a mapping")
        return cls(
            id=_required(raw, "id", where),
            options=dict(raw.get("options", {})),
            child_options={p: dict(c) for p, c in (raw.get("child_options") or {}).items()},
            contexts={
                alias: CustomFieldContextMapping.from_dict(value, where=f"{where}.contexts[{alias!r}]")
                for alias, value in contexts_raw.items()
            },
        )


@dataclass
class ScreenMapping:
    id: str
    tab_ids: dict[str, str] = field(default_factory=dict)  # tab name -> tab id

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({"id": self.id, "tab_ids": dict(self.tab_ids)})

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<screen mapping>") -> ScreenMapping:
        return cls(id=_required(raw, "id", where), tab_ids=dict(raw.get("tab_ids", {})))


@dataclass
class PendingCreate:
    """In-flight create: written before the Jira POST so a crash can resume.

    ``token`` holds a client-minted id when the create has one (automation
    rule UUID). Empty for name- or key-matched objects.
    """

    kind: str
    alias: str
    name: str
    token: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({"kind": self.kind, "alias": self.alias, "name": self.name, "token": self.token})

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<pending create>") -> PendingCreate:
        if not isinstance(raw, dict):
            raise StateFileCorruptError(f"state file is corrupt: {where} must be a mapping")
        return cls(
            kind=str(_required(raw, "kind", where)),
            alias=str(_required(raw, "alias", where)),
            name=str(_required(raw, "name", where)),
            token=str(raw.get("token") or ""),
        )


@dataclass
class ProjectOwnedMapping:
    """A project-scoped object: Jira id plus the owning project key."""

    id: str
    project: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty({"id": self.id, "project": self.project})

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<project-owned mapping>") -> ProjectOwnedMapping:
        return cls(id=_required(raw, "id", where), project=str(raw.get("project") or ""))


@dataclass
class SimpleMapping:
    """For objects with no sub-mappings: issuetypes, screen schemes,
    issuetype screen schemes, field config schemes."""

    id: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id}

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<mapping>") -> SimpleMapping:
        return cls(id=_required(raw, "id", where))


@dataclass
class FieldConfigurationMapping(SimpleMapping):
    """A field configuration id, plus the aliases stint last hid.

    Field schemes hide a field by omitting it from the listing. The
    snapshot cannot show a dropped hide, so the alias has to live here
    or the next revision cannot re-associate it.
    """

    hidden: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id}
        if self.hidden:
            out["hidden"] = list(self.hidden)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<field configuration>") -> FieldConfigurationMapping:
        hidden = raw.get("hidden") or ()
        if isinstance(hidden, str) or not isinstance(hidden, (list, tuple)):
            raise StateFileCorruptError(f"{where}: hidden must be a list of field aliases")
        return cls(id=_required(raw, "id", where), hidden=tuple(str(alias) for alias in hidden))


@dataclass
class ProjectMapping:
    """Projects carry style (CMP vs TMP) so runtime ops can branch. Defaults
    to ``"company-managed"`` for back-compat with state files written before M7.

    ``role_actors`` records the *resolved* actor set each declared role was
    applied with (``{"Administrators": [{"type": "user", "parameter":
    "<accountId>"}]}``) so re-runs are idempotent after email → accountId
    resolution — same reason ``SecuritySchemeMapping.member_values`` exists.
    """

    id: str
    style: str = "company-managed"  # or "team-managed"
    key: str = ""
    role_actors: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    workflow_scheme_id: str = ""  # bound workflow scheme ("" = unbound/default)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id}
        if self.style and self.style != "company-managed":
            out["style"] = self.style
        if self.key:
            out["key"] = self.key
        if self.role_actors:
            out["role_actors"] = {
                k: sorted(v, key=lambda m: (m.get("type", ""), m.get("parameter", "")))
                for k, v in self.role_actors.items()
            }
        if self.workflow_scheme_id:
            out["workflow_scheme_id"] = self.workflow_scheme_id
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<project mapping>") -> ProjectMapping:
        role_actors_raw = raw.get("role_actors") or {}
        if not isinstance(role_actors_raw, dict):
            raise StateFileCorruptError(f"state file is corrupt: {where} role_actors must be a mapping")
        return cls(
            id=_required(raw, "id", where),
            style=raw.get("style", "company-managed"),
            key=raw.get("key", ""),
            workflow_scheme_id=raw.get("workflow_scheme_id", ""),
            role_actors={
                str(k): [
                    {"type": str(m.get("type", "")), "parameter": str(m.get("parameter", ""))}
                    for m in (v or [])
                    if isinstance(m, dict)
                ]
                for k, v in role_actors_raw.items()
            },
        )


@dataclass
class SecuritySchemeMapping:
    """One alias -> Jira issue-security-scheme binding, plus level ids.

    ``level_ids`` maps a declared level designation (``SecurityLevel.id``, or
    ``name`` when undeclared) to Jira's level id. Jira's security-scheme write
    endpoints return no level ids (204 bodies), so ids are captured by a
    scheme GET right after each create/add and matched by level name when a
    stored id is missing (names must be unique within a scheme).
    ``member_values`` records the *resolved* member parameters (accountIds /
    group names) each level's members were set with, so re-runs are
    idempotent even after email → accountId resolution.
    """

    id: str
    default_level_id: str | None = None
    level_ids: dict[str, str] = field(default_factory=dict)  # designation -> jira level id
    member_values: dict[str, list[str]] = field(default_factory=dict)  # designation -> resolved params

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id}
        if self.default_level_id:
            out["default_level_id"] = self.default_level_id
        if self.level_ids:
            out["level_ids"] = dict(self.level_ids)
        if self.member_values:
            out["member_values"] = {k: sorted(v) for k, v in self.member_values.items()}
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<security scheme mapping>") -> SecuritySchemeMapping:
        return cls(
            id=_required(raw, "id", where),
            default_level_id=raw.get("default_level_id"),
            level_ids={str(k): str(v) for k, v in (raw.get("level_ids") or {}).items()},
            member_values={str(k): [str(v) for v in values] for k, values in (raw.get("member_values") or {}).items()},
        )


@dataclass
class PermissionSchemeMapping:
    """One alias -> Jira permission-scheme binding, plus resolved grants.

    ``grants`` records the *resolved* grant set each add was applied with:
    ``[{"permission": "BROWSE_PROJECTS", "type": "projectRole",
    "parameter": "10360"}, ...]``. The parameter is what Jira's holder
    carries (role id / accountId / group name), so re-runs stay idempotent
    even after email → accountId and role-name → role-id resolution.
    ``grant_ids`` maps "permission|type|parameter" to Jira's grant id, which
    grant removal needs (the grant POST answers 201 but existing grants
    never re-answer). ``copy_from`` records the source scheme name used at
    create (or stamp). Inherited grants stay unmanaged even if the schema
    later drops ``copy_from``.
    """

    id: str
    grants: list[dict[str, str]] = field(default_factory=list)
    grant_ids: dict[str, str] = field(default_factory=dict)
    copy_from: str | None = None

    @staticmethod
    def grant_key(permission: str, holder_type: str, parameter: str) -> str:
        return f"{permission}|{holder_type}|{parameter}"

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "grants": sorted(
                    self.grants, key=lambda g: (g.get("permission", ""), g.get("type", ""), g.get("parameter", ""))
                ),
                "grant_ids": dict(self.grant_ids),
                "copy_from": self.copy_from or "",
            }
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<permission scheme mapping>") -> PermissionSchemeMapping:
        grants_raw = raw.get("grants") or []
        if not isinstance(grants_raw, list):
            raise StateFileCorruptError(f"state file is corrupt: {where} grants must be a list")
        return cls(
            id=_required(raw, "id", where),
            grants=[
                {
                    "permission": str(g.get("permission", "")),
                    "type": str(g.get("type", "")),
                    "parameter": str(g.get("parameter", "")),
                }
                for g in grants_raw
                if isinstance(g, dict)
            ],
            grant_ids={str(k): str(v) for k, v in (raw.get("grant_ids") or {}).items()},
            copy_from=str(raw["copy_from"]) if raw.get("copy_from") else None,
        )


@dataclass
class NotificationSchemeMapping:
    """One alias -> Jira notification-scheme binding, plus resolved recipients.

    ``notifications`` records each applied recipient as
    ``{"event": "1", "type": "Group", "parameter": "jira-administrators"}``.
    The parameter is what Jira stores (accountId, group name, or role id).
    ``notification_ids`` maps ``event|type|parameter`` to Jira's notification
    id, which removal needs.
    """

    id: str
    notifications: list[dict[str, str]] = field(default_factory=list)
    notification_ids: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "notifications": sorted(
                    self.notifications,
                    key=lambda item: (item.get("event", ""), item.get("type", ""), item.get("parameter", "")),
                ),
                "notification_ids": dict(self.notification_ids),
            }
        )

    @classmethod
    def from_dict(
        cls, raw: dict[str, Any], *, where: str = "<notification scheme mapping>"
    ) -> NotificationSchemeMapping:
        notifications_raw = raw.get("notifications") or []
        if not isinstance(notifications_raw, list):
            raise StateFileCorruptError(f"state file is corrupt: {where} notifications must be a list")
        return cls(
            id=_required(raw, "id", where),
            notifications=[
                {
                    "event": str(item.get("event", "")),
                    "type": str(item.get("type", "")),
                    "parameter": str(item.get("parameter", "")),
                }
                for item in notifications_raw
                if isinstance(item, dict)
            ],
            notification_ids={str(k): str(v) for k, v in (raw.get("notification_ids") or {}).items()},
        )


@dataclass
class WorkflowMapping:
    """One alias -> Jira workflow binding, plus ids the update path needs.

    ``workflow_id`` is the new-model UUID (create/update reference the
    workflow by it and updates require optimistic-locking ``version``).
    ``version_id``/``version_number`` are the last observed
    ``DocumentVersion`` — every write must feed back the version it read,
    so ops capture it from the create/update response and reflection
    refreshes it. ``status_ids`` maps a declared status name to Jira's
    numeric status id (statuses are tenant-global, resolved by name).
    """

    id: str  # workflow UUID
    name: str = ""
    version_id: str = ""
    version_number: int = 0
    status_ids: dict[str, str] = field(default_factory=dict)  # status name -> numeric id

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "name": self.name,
                "version_id": self.version_id,
                "version_number": self.version_number,
                "status_ids": dict(self.status_ids),
            }
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<workflow mapping>") -> WorkflowMapping:
        return cls(
            id=_required(raw, "id", where),
            name=raw.get("name", ""),
            version_id=raw.get("version_id", ""),
            version_number=int(raw.get("version_number", 0) or 0),
            status_ids={str(k): str(v) for k, v in (raw.get("status_ids") or {}).items()},
        )


@dataclass
class WorkflowSchemeMapping:
    """One alias -> Jira workflow-scheme binding.

    ``id`` is the scheme's numeric id. ``workflows`` maps workflow *alias*
    to workflow UUID (the scheme's classic APIs talk workflow names, the
    new-model switch/update APIs talk ids; both need state).
    ``issue_type_ids`` maps a declared issuetype alias to the Jira issuetype
    id used as the ``issueTypeMappings`` key. ``mappings`` keeps the
    declared issuetype-alias → workflow-alias association (ops re-derive
    the Jira shapes from it); ``default_workflow`` is the default
    workflow's alias (the new-model required-mappings call wants the
    default's id).
    """

    id: str
    workflows: dict[str, str] = field(default_factory=dict)  # workflow alias -> workflow id
    issue_type_ids: dict[str, str] = field(default_factory=dict)  # issuetype alias -> jira issuetype id
    mappings: dict[str, str] = field(default_factory=dict)  # issuetype alias -> workflow alias
    default_workflow: str = ""  # default workflow alias

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "workflows": dict(self.workflows),
                "issue_type_ids": dict(self.issue_type_ids),
                "mappings": dict(self.mappings),
                "default_workflow": self.default_workflow,
            }
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<workflow scheme mapping>") -> WorkflowSchemeMapping:
        return cls(
            id=_required(raw, "id", where),
            workflows={str(k): str(v) for k, v in (raw.get("workflows") or {}).items()},
            issue_type_ids={str(k): str(v) for k, v in (raw.get("issue_type_ids") or {}).items()},
            mappings={str(k): str(v) for k, v in (raw.get("mappings") or {}).items()},
            default_workflow=raw.get("default_workflow", ""),
        )


@dataclass
class AutomationRuleMapping:
    """One alias -> Jira automation-rule binding (uuid keyed).

    ``scope_projects`` records the project keys the rule was last scoped to
    (the rule-scope op re-derives the ARIs from the project ids). ``refs``
    records the *resolved* substitution values each apply used
    (``{"severity": "customfield_10056", "owner": "<accountId>"}``) so
    re-runs stay idempotent after email → accountId / alias → field-id
    resolution, and so audits can show the ids a payload was sent with.
    ``allow_lockout`` records that the rule was applied with the
    ``--allow-lockout`` escape hatch (an admin managing the guard on the
    service's behalf): later applies skip the operator lockout error and
    ``engine.check`` reports the operator's exclusion as an info, not
    drift.
    """

    id: str  # rule UUID
    name: str = ""
    enabled: bool = True
    scope_projects: list[str] = field(default_factory=list)  # project keys
    refs: dict[str, str] = field(default_factory=dict)  # ref name -> resolved value
    allow_lockout: bool = False  # applied with the --allow-lockout escape hatch

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "id": self.id,
                "name": self.name,
                "enabled": self.enabled,
                "scope_projects": sorted(self.scope_projects),
                "refs": dict(self.refs),
                **({"allow_lockout": True} if self.allow_lockout else {}),
            }
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<automation rule mapping>") -> AutomationRuleMapping:
        return cls(
            id=_required(raw, "id", where),
            name=raw.get("name", ""),
            enabled=bool(raw.get("enabled", True)),
            scope_projects=[str(k) for k in (raw.get("scope_projects") or [])],
            refs={str(k): str(v) for k, v in (raw.get("refs") or {}).items()},
            allow_lockout=bool(raw.get("allow_lockout", False)),
        )


@dataclass
class TmpProjectState:
    """One team-managed project's alias -> Jira ID mappings.

    Kept as a generic, TMP-shaped record here (not imported from
    ``stint.dialects.jira.tmp``, per that package's isolation rule: core must
    never import from it, only the reverse). ``layout_ids`` is carried for
    diagnostics only (L27): ``SetLayout`` always takes its layout id from the
    fresh snapshot or a new ``read_layout``, never from this record — the
    internal API hands the layout back on every read.
    """

    fields: dict[str, str] = field(default_factory=dict)  # alias -> fieldId
    worktypes: dict[str, str] = field(default_factory=dict)  # alias -> issuetype id
    layout_ids: dict[str, str] = field(default_factory=dict)  # worktype alias -> layoutId

    def to_dict(self) -> dict[str, Any]:
        return _drop_empty(
            {
                "fields": dict(self.fields),
                "worktypes": dict(self.worktypes),
                "layout_ids": dict(self.layout_ids),
            }
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "<tmp project state>") -> TmpProjectState:
        # No required keys (all sections optional), but a non-mapping value is
        # still corruption and must not escape as an AttributeError.
        if not isinstance(raw, dict):
            raise StateFileCorruptError(f"state file is corrupt: {where} must be a mapping, got {type(raw).__name__}")
        return cls(
            fields=dict(raw.get("fields", {})),
            worktypes=dict(raw.get("worktypes", {})),
            layout_ids=dict(raw.get("layout_ids", {})),
        )


@dataclass
class StateFile:
    env: str
    jira_url: str
    jira_version: str = ""
    deployment_type: str = ""
    # The tenant's cloudId (GET /_edge/tenant_info), resolved once and kept:
    # the automation rule-management API addresses rules under
    # api.atlassian.com/automation/public/jira/{cloudId}/rest/v1.
    cloud_id: str = ""
    last_applied: str | None = None
    schema_version: int = SCHEMA_VERSION
    revision: str | None = None  # current migration revision id, None = base
    # Present only while a merge downgrade has left more than one applied head.
    # Empty means ``revision`` is the single applied head (or base).
    heads: list[str] = field(default_factory=list)
    # Create attempts that have not yet recorded an alias mapping. Keyed
    # ``{kind}:{alias}``. A create adopts a live object only when its marker
    # was already present at the start of the call.
    pending_creates: dict[str, PendingCreate] = field(default_factory=dict)
    custom_fields: dict[str, CustomFieldMapping] = field(default_factory=dict)
    issuetypes: dict[str, SimpleMapping] = field(default_factory=dict)
    projects: dict[str, ProjectMapping] = field(default_factory=dict)
    screens: dict[str, ScreenMapping] = field(default_factory=dict)
    screen_schemes: dict[str, SimpleMapping] = field(default_factory=dict)
    issuetype_schemes: dict[str, SimpleMapping] = field(default_factory=dict)
    issuetype_screen_schemes: dict[str, SimpleMapping] = field(default_factory=dict)
    field_configurations: dict[str, FieldConfigurationMapping] = field(default_factory=dict)
    field_configuration_schemes: dict[str, SimpleMapping] = field(default_factory=dict)
    security_schemes: dict[str, SecuritySchemeMapping] = field(default_factory=dict)
    permission_schemes: dict[str, PermissionSchemeMapping] = field(default_factory=dict)
    notification_schemes: dict[str, NotificationSchemeMapping] = field(default_factory=dict)
    workflows: dict[str, WorkflowMapping] = field(default_factory=dict)
    workflow_schemes: dict[str, WorkflowSchemeMapping] = field(default_factory=dict)
    automation_rules: dict[str, AutomationRuleMapping] = field(default_factory=dict)
    # Tenant-global project roles stint created or adopted. Alias -> id.
    # Actor membership stays on ProjectMapping.role_actors.
    project_roles: dict[str, SimpleMapping] = field(default_factory=dict)
    # Tenant-global priority and resolution catalogs. Alias -> id.
    priorities: dict[str, SimpleMapping] = field(default_factory=dict)
    resolutions: dict[str, SimpleMapping] = field(default_factory=dict)
    components: dict[str, ProjectOwnedMapping] = field(default_factory=dict)
    versions: dict[str, ProjectOwnedMapping] = field(default_factory=dict)
    tmp_projects: dict[str, TmpProjectState] = field(default_factory=dict)  # project alias -> TMP state

    def to_yaml(self) -> str:
        return yaml.safe_dump(self._to_dict(), sort_keys=False)

    def _to_dict(self) -> dict[str, Any]:
        mappings = _drop_empty(
            {
                "custom_fields": {a: m.to_dict() for a, m in self.custom_fields.items()},
                "issuetypes": {a: m.to_dict() for a, m in self.issuetypes.items()},
                "projects": {a: m.to_dict() for a, m in self.projects.items()},
                "screens": {a: m.to_dict() for a, m in self.screens.items()},
                "screen_schemes": {a: m.to_dict() for a, m in self.screen_schemes.items()},
                "issuetype_schemes": {a: m.to_dict() for a, m in self.issuetype_schemes.items()},
                "issuetype_screen_schemes": {a: m.to_dict() for a, m in self.issuetype_screen_schemes.items()},
                "field_configurations": {a: m.to_dict() for a, m in self.field_configurations.items()},
                "field_configuration_schemes": {a: m.to_dict() for a, m in self.field_configuration_schemes.items()},
                "security_schemes": {a: m.to_dict() for a, m in self.security_schemes.items()},
                "permission_schemes": {a: m.to_dict() for a, m in self.permission_schemes.items()},
                "notification_schemes": {a: m.to_dict() for a, m in self.notification_schemes.items()},
                "workflows": {a: m.to_dict() for a, m in self.workflows.items()},
                "workflow_schemes": {a: m.to_dict() for a, m in self.workflow_schemes.items()},
                "automation_rules": {a: m.to_dict() for a, m in self.automation_rules.items()},
                "project_roles": {a: m.to_dict() for a, m in self.project_roles.items()},
                "priorities": {a: m.to_dict() for a, m in self.priorities.items()},
                "resolutions": {a: m.to_dict() for a, m in self.resolutions.items()},
                "components": {a: m.to_dict() for a, m in self.components.items()},
                "versions": {a: m.to_dict() for a, m in self.versions.items()},
                "tmp_projects": {a: m.to_dict() for a, m in self.tmp_projects.items()},
            }
        )
        payload = {
            "schema_version": self.schema_version,
            "env": self.env,
            "jira_url": self.jira_url,
            "jira_version": self.jira_version,
            "deployment_type": self.deployment_type,
            "cloud_id": self.cloud_id,
            "revision": self.revision,
            "last_applied": self.last_applied,
            "mappings": mappings,
        }
        if self.heads:
            payload["heads"] = list(self.heads)
        if self.pending_creates:
            payload["pending_creates"] = {key: marker.to_dict() for key, marker in self.pending_creates.items()}
        return payload

    def applied_heads(self) -> tuple[str, ...]:
        """Applied graph heads. ``heads`` wins when a merge left several."""
        if self.heads:
            return tuple(self.heads)
        if self.revision:
            return (self.revision,)
        return ()

    def set_applied_heads(self, heads: tuple[str, ...] | list[str]) -> None:
        """Record the applied heads after one upgrade or downgrade step."""
        ordered = tuple(sorted(heads))
        if len(ordered) <= 1:
            self.revision = ordered[0] if ordered else None
            self.heads = []
            return
        self.revision = None
        self.heads = list(ordered)

    def applied_revision_label(self) -> str | None:
        """CLI label for the recorded heads. ``None`` means base."""
        heads = self.applied_heads()
        if not heads:
            return None
        if len(heads) == 1:
            return heads[0]
        return " ".join(heads)

    @classmethod
    def from_yaml(cls, text: str) -> StateFile:
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise StateFileCorruptError(f"state file is not valid YAML: {e}") from e
        if not isinstance(raw, dict):
            raise StateFileCorruptError("state file root must be a mapping")
        sv = raw.get("schema_version", SCHEMA_VERSION)
        if sv != SCHEMA_VERSION:
            raise StateFileCorruptError(f"state file schema_version {sv} not understood; expected {SCHEMA_VERSION}")
        m = raw.get("mappings") or {}
        return cls(
            env=_required(raw, "env", "state file root"),
            jira_url=_required(raw, "jira_url", "state file root"),
            jira_version=raw.get("jira_version", ""),
            deployment_type=raw.get("deployment_type", ""),
            cloud_id=raw.get("cloud_id", ""),
            last_applied=raw.get("last_applied"),
            revision=raw.get("revision"),
            heads=_heads_from_raw(raw.get("heads")),
            pending_creates=_pending_from_raw(raw.get("pending_creates")),
            schema_version=sv,
            custom_fields={
                a: CustomFieldMapping.from_dict(d, where=f"mappings.custom_fields[{a!r}]")
                for a, d in (m.get("custom_fields") or {}).items()
            },
            issuetypes={
                a: SimpleMapping.from_dict(d, where=f"mappings.issuetypes[{a!r}]")
                for a, d in (m.get("issuetypes") or {}).items()
            },
            projects={
                a: ProjectMapping.from_dict(d, where=f"mappings.projects[{a!r}]")
                for a, d in (m.get("projects") or {}).items()
            },
            screens={
                a: ScreenMapping.from_dict(d, where=f"mappings.screens[{a!r}]")
                for a, d in (m.get("screens") or {}).items()
            },
            screen_schemes={
                a: SimpleMapping.from_dict(d, where=f"mappings.screen_schemes[{a!r}]")
                for a, d in (m.get("screen_schemes") or {}).items()
            },
            issuetype_schemes={
                a: SimpleMapping.from_dict(d, where=f"mappings.issuetype_schemes[{a!r}]")
                for a, d in (m.get("issuetype_schemes") or {}).items()
            },
            issuetype_screen_schemes={
                a: SimpleMapping.from_dict(d, where=f"mappings.issuetype_screen_schemes[{a!r}]")
                for a, d in (m.get("issuetype_screen_schemes") or {}).items()
            },
            field_configurations={
                a: FieldConfigurationMapping.from_dict(d, where=f"mappings.field_configurations[{a!r}]")
                for a, d in (m.get("field_configurations") or {}).items()
            },
            field_configuration_schemes={
                a: SimpleMapping.from_dict(d, where=f"mappings.field_configuration_schemes[{a!r}]")
                for a, d in (m.get("field_configuration_schemes") or {}).items()
            },
            security_schemes={
                a: SecuritySchemeMapping.from_dict(d, where=f"mappings.security_schemes[{a!r}]")
                for a, d in (m.get("security_schemes") or {}).items()
            },
            permission_schemes={
                a: PermissionSchemeMapping.from_dict(d, where=f"mappings.permission_schemes[{a!r}]")
                for a, d in (m.get("permission_schemes") or {}).items()
            },
            notification_schemes={
                a: NotificationSchemeMapping.from_dict(d, where=f"mappings.notification_schemes[{a!r}]")
                for a, d in (m.get("notification_schemes") or {}).items()
            },
            workflows={
                a: WorkflowMapping.from_dict(d, where=f"mappings.workflows[{a!r}]")
                for a, d in (m.get("workflows") or {}).items()
            },
            workflow_schemes={
                a: WorkflowSchemeMapping.from_dict(d, where=f"mappings.workflow_schemes[{a!r}]")
                for a, d in (m.get("workflow_schemes") or {}).items()
            },
            automation_rules={
                a: AutomationRuleMapping.from_dict(d, where=f"mappings.automation_rules[{a!r}]")
                for a, d in (m.get("automation_rules") or {}).items()
            },
            project_roles={
                a: SimpleMapping.from_dict(d, where=f"mappings.project_roles[{a!r}]")
                for a, d in (m.get("project_roles") or {}).items()
            },
            priorities={
                a: SimpleMapping.from_dict(d, where=f"mappings.priorities[{a!r}]")
                for a, d in (m.get("priorities") or {}).items()
            },
            resolutions={
                a: SimpleMapping.from_dict(d, where=f"mappings.resolutions[{a!r}]")
                for a, d in (m.get("resolutions") or {}).items()
            },
            components={
                a: ProjectOwnedMapping.from_dict(d, where=f"mappings.components[{a!r}]")
                for a, d in (m.get("components") or {}).items()
            },
            versions={
                a: ProjectOwnedMapping.from_dict(d, where=f"mappings.versions[{a!r}]")
                for a, d in (m.get("versions") or {}).items()
            },
            tmp_projects={
                a: TmpProjectState.from_dict(d, where=f"mappings.tmp_projects[{a!r}]")
                for a, d in (m.get("tmp_projects") or {}).items()
            },
        )

    def save(self, path: str | Path) -> None:
        """Atomically write the state file, creating parent directories.

        Content goes to a sibling temp file in the target's directory (so
        ``os.replace`` never crosses a filesystem), is fsync()ed, then is
        moved onto the target with ``os.replace`` -- atomic on POSIX and
        Windows. The parent directory is then fsync()ed so the rename is
        durable across a crash. A crash, Ctrl-C, or full disk mid-write
        leaves either the previous complete file or the complete new one,
        never a truncated half-file: this file is the only record of
        alias -> Jira ID mappings. Failures raise ``StateFileWriteError``
        (a ``StintError``), not a raw ``OSError``, so the CLI prints a
        message rather than a traceback.

        When the on-disk bytes already match the serialized state, the
        write is skipped: no temp file and no fsync. Parent directories
        are still created on a real write. The throwaway writability
        probe lives on ``ensure_writable``, which CLI commands and the
        runner call once before any Jira write; ``save`` does not repeat
        that probe on every checkpoint.
        """
        p = Path(path)
        payload = self.to_yaml()
        encoded = payload.encode("utf-8")
        try:
            if p.is_file() and p.read_bytes() == encoded:
                return
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(encoded)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, p)
                _fsync_directory(p.parent)
            except BaseException:
                # Never strand a partial temp file beside the state file.
                Path(tmp_name).unlink(missing_ok=True)
                raise
        except OSError as e:
            raise StateFileWriteError(f"failed to write state file {p}: {e}") from e

    @staticmethod
    def ensure_writable(path: str | Path) -> None:
        """Fail fast if the state file path cannot be written.

        Creates parent directories (``stint upgrade --state state/dev.yaml``
        previously mutated Jira first and only then died on the missing
        ``state/``) and proves the directory accepts files by creating and
        removing a throwaway temp file. Call this once before issuing any
        Jira writes. ``save()`` creates parent directories on a real write
        and does not repeat this probe.
        """
        p = Path(path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, probe = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.probe-", suffix=".tmp")
            os.close(fd)
            os.unlink(probe)
        except OSError as e:
            raise StateFileWriteError(f"state file path {p} is not writable: {e}") from e

    @classmethod
    def load(cls, path: str | Path) -> StateFile:
        p = Path(path)
        if not p.exists():
            raise StateFileCorruptError(
                f"state file does not exist: {p}. Run `stint stamp` (brownfield) or "
                f"`stint upgrade` (greenfield) first, or pass --state."
            )
        return cls.from_yaml(p.read_text(encoding="utf-8"))

    def validate_target(self, *, env: str, jira_url: str, state_path: str | Path) -> None:
        """Refuse to run against a connection that disagrees with this file (M7).

        This file's id mappings belong to the tenant/env recorded when it was
        created. Pointing a prod state file at dev — or a typo'd ``--url`` —
        runs migrations on the wrong tenant using the other's ids, and
        name-based matching then binds wrong-tenant ids. Recorded URLs are
        compared modulo dialect prefix and trailing slash, so state files
        written before that normalization keep validating."""
        recorded_url = _normalize_target_url(self.jira_url)
        incoming = _normalize_target_url(jira_url)
        if self.env != env:
            raise ConfigurationError(
                f"state file {state_path} records env {self.env!r}, not {env!r}. "
                f"This file's id mappings belong to the recorded tenant/env; rerun "
                f"with --env {self.env}, or point --state at a separate file for "
                f"env {env!r}."
            )
        if recorded_url != incoming:
            raise ConfigurationError(
                f"state file {state_path} was written against {self.jira_url!r}, "
                f"but you are connecting to {jira_url!r}. Running migrations on one "
                f"tenant with another tenant's id mappings can create or clobber "
                f"project objects. Point --url at {self.jira_url!r}, or point "
                f"--state at a file for the target tenant."
            )
