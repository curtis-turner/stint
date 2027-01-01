"""Throwaway Jira projects, schema files, CLI apply, and cleanup helpers.

Live tests own every project and issue they create. Names and keys carry a
unique marker so cleanup can find leftovers after a partial failure.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stint.dialects.jira import common
from stint.engine import Engine
from stint.exceptions import ConfigurationError, ConflictError, NotFoundError, PermissionError, StintError
from stint.migrations.loader import load_migrations
from stint.state.file import StateFile
from tests.integration.capabilities import CmpFeatures
from tests.integration.credentials import JiraCredentials
from tests.integration.retry import LIVE_429_RETRIES, cli_output_is_rate_limited, cli_sleep

CMP_TEMPLATE = "com.pyxis.greenhopper.jira:gh-kanban-template"
TMP_TEMPLATE = "com.pyxis.greenhopper.jira:gh-simplified-agility-kanban"
_CLI_TIMEOUT_S = 1200
_PREFERRED_ISSUE_TYPES = ("Task", "Bug", "Story", "Ticket")
FOLLOWUP_REVISION = "livextra0001"


@dataclass(frozen=True)
class ThrowawayIds:
    """Unique names for one live run."""

    marker: str
    key: str
    project_name: str
    field_name: str
    field_alias: str
    issue_type_name: str
    issue_type_alias: str
    create_screen: str
    edit_screen: str
    view_screen: str
    screen_scheme: str
    field_config: str

    @property
    def issue_type_scheme(self) -> str:
        return f"{self.key} Issue Type Scheme"

    @property
    def issue_type_screen_scheme(self) -> str:
        return f"{self.key} Issue Type Screen Scheme"

    @property
    def field_config_scheme(self) -> str:
        return f"{self.key} Field Configuration Scheme"

    @property
    def template_issue_type_scheme(self) -> str:
        return f"{self.key}: Kanban Issue Type Scheme"

    @property
    def template_issue_type_screen_scheme(self) -> str:
        return f"{self.key}: Kanban Issue Type Screen Scheme"

    @property
    def extra_field_name(self) -> str:
        return f"stint it extra {self.marker}"

    @property
    def extra_field_alias(self) -> str:
        return f"it_extra_{self.marker}"

    @property
    def permission_scheme(self) -> str:
        return f"stint it perms {self.marker}"

    @property
    def security_scheme(self) -> str:
        return f"stint it security {self.marker}"

    @property
    def workflow_name(self) -> str:
        return f"stint it flow {self.marker}"

    @property
    def workflow_scheme(self) -> str:
        return f"stint it wfs {self.marker}"

    @property
    def role_name(self) -> str:
        return f"stint it role {self.marker}"

    @property
    def role_keep_name(self) -> str:
        return f"stint it keep {self.marker}"

    @property
    def guard_name(self) -> str:
        return f"stint it guard {self.marker}"

    @property
    def typed_rule_name(self) -> str:
        return f"stint it typed {self.marker}"

    @property
    def status_open(self) -> str:
        return f"stint it open {self.marker}"

    @property
    def status_doing(self) -> str:
        return f"stint it doing {self.marker}"

    @property
    def status_done(self) -> str:
        return f"stint it done {self.marker}"

    @property
    def version_name(self) -> str:
        return f"stint it ver {self.marker}"

    def cmp_field_names(self) -> tuple[str, ...]:
        """Custom field names a full company-managed throwaway schema creates."""
        suffixes = (
            "note",
            "area",
            "severity",
            "multi",
            "radio",
            "checks",
            "cascade",
            "points",
            "due",
            "when",
            "owner",
            "watchers",
            "group",
            "groups",
            "homepage",
            "version",
            "versions",
            "project",
            "tags",
            "readonly",
            "audit",
            "extra",
        )
        return tuple(f"stint it {suffix} {self.marker}" for suffix in suffixes)


def new_marker() -> str:
    """Short unique token for names created by one test."""
    return uuid.uuid4().hex[:10]


def project_key_for(marker: str) -> str:
    """Jira Cloud project key: letter prefix, uppercase, at most 10 chars."""
    body = "".join(ch for ch in marker.upper() if ch.isalnum())[:9]
    return f"S{body}"


def new_throwaway(*, style: str) -> ThrowawayIds:
    """Build unique identifiers for a company-managed or team-managed run."""
    marker = new_marker()
    key = project_key_for(marker)
    label = "CMP" if style == "company-managed" else "TMP"
    return ThrowawayIds(
        marker=marker,
        key=key,
        project_name=f"stint it {label} {marker}",
        field_name=f"stint it note {marker}",
        field_alias=f"it_note_{marker}",
        issue_type_name="Task" if style == "team-managed" else f"stint it {marker}",
        issue_type_alias="task" if style == "team-managed" else f"it_type_{marker}",
        create_screen=f"stint it create {marker}",
        edit_screen=f"stint it edit {marker}",
        view_screen=f"stint it view {marker}",
        screen_scheme=f"stint it screens {marker}",
        field_config=f"stint it fields {marker}",
    )


def write_cmp_schema(
    path: Path,
    ids: ThrowawayIds,
    *,
    lead: str,
    features: CmpFeatures | None = None,
    view_updated: bool = True,
    drop_role: bool = False,
) -> None:
    """Write a company-managed schema that stint revision/upgrade can apply."""
    chosen = features or CmpFeatures()
    path.write_text(_cmp_schema_source(ids, lead=lead, features=chosen, view_updated=view_updated, drop_role=drop_role))


def write_tmp_schema(
    path: Path,
    ids: ThrowawayIds,
    *,
    extra_fields: bool = True,
    automation: bool = False,
    lead: str = "",
) -> None:
    """Write a team-managed schema that stint apply can reconcile."""
    path.write_text(_tmp_schema_source(ids, extra_fields=extra_fields, automation=automation, lead=lead))


def write_followup_migration(migrations_dir: Path, *, down_revision: str, ids: ThrowawayIds) -> Path:
    """Write a hand-authored second migration with a real downgrade."""
    path = migrations_dir / "2099_01_01_0000_add_followup_field.py"
    path.write_text(
        f'''"""Add a throwaway follow-up field the live suite can downgrade."""

from stint import op
from stint.fields import TextField

revision = {FOLLOWUP_REVISION!r}
down_revision = {down_revision!r}


async def upgrade():
    await op.create_custom_field(
        alias={ids.extra_field_alias!r},
        name={ids.extra_field_name!r},
        type=TextField,
        description="Throwaway live-integration follow-up field",
    )


async def downgrade():
    await op.delete_custom_field(alias={ids.extra_field_alias!r})
'''
    )
    return path


def applied_revision(migrations_dir: Path) -> str:
    """Return the single head revision in a throwaway migrations directory."""
    graph = load_migrations(migrations_dir)
    heads = graph.heads()
    if len(heads) != 1:
        raise AssertionError(f"expected one migration head, found {heads!r}")
    return heads[0].revision


def wipe_run_files(*paths: Path) -> None:
    """Remove schema, state, and migration files before a fallback retry."""
    for path in paths:
        if path.is_dir():
            for child in path.glob("*"):
                if child.is_file():
                    child.unlink()
        elif path.exists():
            path.unlink()


def run_stint(
    args: list[str],
    *,
    credentials: JiraCredentials,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run the stint CLI with integration credentials in the environment.

    The token is passed only through the process environment, never argv.
    """
    env = os.environ.copy()
    env["STINT_JIRA_URL"] = credentials.url
    env["STINT_JIRA_EMAIL"] = credentials.email
    env["STINT_JIRA_TOKEN"] = credentials.token
    attempt = 0
    while True:
        completed = subprocess.run(
            [sys.executable, "-m", "stint.cli.main", *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=_CLI_TIMEOUT_S,
        )
        output = (completed.stdout or "") + "\n" + (completed.stderr or "")
        if completed.returncode == 0 or not cli_output_is_rate_limited(output):
            break
        if attempt >= LIVE_429_RETRIES:
            raise AssertionError(
                "stint "
                + " ".join(args[:2])
                + " failed after Jira rate-limited the request\n"
                + _redact(completed.stdout, credentials)
                + _redact(completed.stderr, credentials)
            )
        cli_sleep(min(2.0 * (2**attempt), 60.0))
        attempt += 1
    if check and completed.returncode != 0:
        raise AssertionError(
            "stint "
            + " ".join(args[:2])
            + f" failed with exit {completed.returncode}\n"
            + _redact(completed.stdout, credentials)
            + _redact(completed.stderr, credentials)
        )
    return completed


def _redact(text: str, credentials: JiraCredentials) -> str:
    redacted = text
    for secret in (credentials.token, credentials.email):
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def cli_connection_args(credentials: JiraCredentials, *, tmp: bool = False) -> list[str]:
    """Shared CLI flags that point stint at the integration tenant."""
    url = credentials.tmp_engine_url if tmp else credentials.engine_url
    args = [
        "--url",
        url,
        "--auth",
        "api-token",
        "--token-env",
        "STINT_JIRA_TOKEN",
        "--user-env",
        "STINT_JIRA_EMAIL",
    ]
    if tmp:
        args.extend(["--dialect", "jira_cloud_tmp"])
    return args


def _issue_types(project: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = project.get("issueTypes")
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def pick_issue_type(project: Mapping[str, Any], *, preferred_name: str | None = None) -> dict[str, Any]:
    """Choose a standard issue type, preferring the schema's declared type."""
    candidates = [entry for entry in _issue_types(project) if not entry.get("subtask")]
    by_name = {str(entry.get("name")): entry for entry in candidates if entry.get("name")}
    if preferred_name and preferred_name in by_name:
        return by_name[preferred_name]
    for name in _PREFERRED_ISSUE_TYPES:
        if name in by_name:
            return by_name[name]
    if not candidates:
        raise AssertionError("project has no standard issue type the integration test can create")
    return candidates[0]


async def delete_quietly(call: Callable[[], Awaitable[None]]) -> None:
    """Run a delete and ignore a missing or still-associated object."""
    try:
        await call()
    except (NotFoundError, ConflictError, PermissionError):
        return


async def delete_project_issues(engine: Engine, project_key: str) -> None:
    """Delete every issue currently in ``project_key``."""
    try:
        issues = [
            issue
            async for issue in engine.dialect.search(
                jql=f'project = "{project_key}" ORDER BY created DESC',
                fields=["summary"],
                page_size=50,
            )
        ]
    except (NotFoundError, StintError):
        return
    for issue in issues:
        key = issue.get("key")
        if key:
            await delete_quietly(lambda k=str(key): engine.dialect.delete_issue(k))


def _matching_named_ids(named: list[tuple[str, str]], name: str) -> list[str]:
    """Return every listed id whose name matches ``name``.

    Exact spelling wins. A case-only difference still counts when no exact
    spelling is present, matching ``find_named_id``.
    """
    matches = [object_id for object_id, object_name in named if object_id and object_name == name]
    if matches:
        return matches
    folded = name.casefold()
    return [object_id for object_id, object_name in named if object_id and object_name.casefold() == folded]


async def _named_ids(engine: Engine, kind: str, name: str) -> list[str]:
    """List every live id of ``kind`` that still uses ``name``."""
    lister = getattr(engine.dialect, "_named_objects", None)
    if not callable(lister):
        raise ConfigurationError(f"cleanup cannot list {kind} objects named {name!r}")
    named = await lister(kind)
    if not isinstance(named, list):
        raise ConfigurationError(f"cleanup listing for {kind} returned {type(named).__name__}")
    pairs: list[tuple[str, str]] = []
    for entry in named:
        if isinstance(entry, tuple) and len(entry) == 2:
            pairs.append((str(entry[0]), str(entry[1])))
    return _matching_named_ids(pairs, name)


async def delete_named(engine: Engine, kind: str, name: str, delete: Callable[[str], Awaitable[None]]) -> None:
    """Delete every tenant object of ``kind`` that still uses ``name``.

    ``find_named_id`` raises when two Jira objects share a name, so cleanup
    lists matches itself and deletes each copy. A listing error is raised
    rather than treated as a missing object.
    """
    for object_id in await _named_ids(engine, kind, name):
        await delete_quietly(lambda i=object_id: delete(i))


async def _project_id_for_key(engine: Engine, project_key: str) -> str | None:
    """Return a live or trashed project id for ``project_key``."""
    try:
        payload = await engine.dialect.get_project(project_key)
    except (NotFoundError, StintError):
        payload = None
    if isinstance(payload, dict) and payload.get("id"):
        return str(payload["id"])
    try:
        page = await engine.client.get_json(
            "/rest/api/3/project/search",
            params={"query": project_key, "status": "deleted", "maxResults": 50},
        )
    except StintError:
        return None
    values = page.get("values") if isinstance(page, dict) else None
    if not isinstance(values, list):
        return None
    for entry in values:
        if isinstance(entry, dict) and entry.get("key") == project_key and entry.get("id"):
            return str(entry["id"])
    return None


async def cleanup_project(engine: Engine, *, project_key: str, project_id: str | None = None) -> None:
    """Delete leftover issues and permanently remove the throwaway project."""
    live_id = project_id or await _project_id_for_key(engine, project_key)
    await delete_project_issues(engine, project_key)
    if live_id:
        pid = live_id
        await delete_quietly(lambda: engine.client.delete(f"/rest/api/3/project/{pid}", params={"enableUndo": "false"}))


async def cleanup_cmp_objects(engine: Engine, ids: ThrowawayIds, state_path: Path | None = None) -> None:
    """Delete company-managed tenant objects created for one throwaway run."""
    errors: list[StintError] = []

    async def named(kind: str, name: str, delete: Callable[[str], Awaitable[None]]) -> None:
        try:
            await delete_named(engine, kind, name, delete)
        except StintError as exc:
            errors.append(exc)

    if state_path is not None:
        await _cleanup_cmp_from_state(engine, state_path)
    await named("permission_scheme", ids.permission_scheme, engine.dialect.delete_permission_scheme)
    await named("security_scheme", ids.security_scheme, engine.dialect.delete_issue_security_scheme)
    await _delete_workflow_scheme_named(engine, ids.workflow_scheme)
    await _delete_workflow_named(engine, ids.workflow_name)
    await named("field_configuration_scheme", ids.field_config_scheme, engine.dialect.delete_field_configuration_scheme)
    await named("issuetype_screen_scheme", ids.issue_type_screen_scheme, engine.dialect.delete_issuetype_screen_scheme)
    await named(
        "issuetype_screen_scheme",
        ids.template_issue_type_screen_scheme,
        engine.dialect.delete_issuetype_screen_scheme,
    )
    await named("issuetype_scheme", ids.issue_type_scheme, engine.dialect.delete_issuetype_scheme)
    await named("issuetype_scheme", ids.template_issue_type_scheme, engine.dialect.delete_issuetype_scheme)
    await named("field_configuration", ids.field_config, engine.dialect.delete_field_configuration)
    await named("screen_scheme", ids.screen_scheme, engine.dialect.delete_screen_scheme)
    for screen_name in (ids.create_screen, ids.edit_screen, ids.view_screen):
        await named("screen", screen_name, engine.dialect.delete_screen)
    issue_type_id = await engine.dialect.find_issuetype_id_by_name(ids.issue_type_name)
    if issue_type_id:
        await delete_quietly(lambda: engine.dialect.delete_issuetype(issue_type_id))
    for field_name in ids.cmp_field_names():
        await named("custom_field", field_name, engine.dialect.delete_custom_field)
    await _delete_role_named(engine, ids.role_name)
    await _delete_role_named(engine, ids.role_keep_name)
    await _delete_statuses(engine, ids)
    await cleanup_project_prefixed_objects(engine, ids.key)
    if errors:
        raise errors[0]


async def cleanup_tmp_objects(engine: Engine, ids: ThrowawayIds, state_path: Path | None = None) -> None:
    """Delete team-managed automation rules recorded for one throwaway run."""
    if state_path is None:
        return
    try:
        state = StateFile.load(state_path)
    except (OSError, StintError):
        return
    for mapping in state.automation_rules.values():
        await delete_quietly(lambda m=mapping: engine.dialect.delete_rule(m.id))


async def _cleanup_cmp_from_state(engine: Engine, state_path: Path) -> None:
    """Delete objects recorded in a migration state file, children first."""
    try:
        state = StateFile.load(state_path)
    except (OSError, StintError):
        return
    dialect = engine.dialect
    for mapping in state.automation_rules.values():
        await delete_quietly(lambda m=mapping: dialect.delete_rule(m.id))
    for mapping in state.workflow_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_workflow_scheme(m.id))
    for mapping in state.workflows.values():
        await delete_quietly(lambda m=mapping: dialect.delete_workflow(m.id))
    for mapping in state.permission_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_permission_scheme(m.id))
    for mapping in state.security_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_issue_security_scheme(m.id))
    for mapping in state.field_configuration_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_field_configuration_scheme(m.id))
    for mapping in state.issuetype_screen_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_issuetype_screen_scheme(m.id))
    for mapping in state.issuetype_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_issuetype_scheme(m.id))
    for mapping in state.field_configurations.values():
        await delete_quietly(lambda m=mapping: dialect.delete_field_configuration(m.id))
    for mapping in state.screen_schemes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_screen_scheme(m.id))
    for mapping in state.screens.values():
        await delete_quietly(lambda m=mapping: dialect.delete_screen(m.id))
    for mapping in state.issuetypes.values():
        await delete_quietly(lambda m=mapping: dialect.delete_issuetype(m.id))
    for mapping in state.custom_fields.values():
        await delete_quietly(lambda m=mapping: dialect.delete_custom_field(m.id))
    for mapping in state.project_roles.values():
        await _delete_role_id(engine, mapping.id)


async def cleanup_project_prefixed_objects(engine: Engine, project_key: str) -> None:
    """Delete tenant objects Jira named after a throwaway project key.

    Company-managed templates leave screens, schemes, and workflows named
    ``{key}: …`` after the project is deleted. Those objects are tenant
    global, so cleanup has to find them by that prefix.
    """
    prefix = f"{project_key}:"
    dialect = engine.dialect
    for path, delete in (
        ("/rest/api/3/issuetypescreenscheme", dialect.delete_issuetype_screen_scheme),
        ("/rest/api/3/issuetypescheme", dialect.delete_issuetype_scheme),
        ("/rest/api/3/screenscheme", dialect.delete_screen_scheme),
        ("/rest/api/3/screens", dialect.delete_screen),
        ("/rest/api/3/fieldconfigurationscheme", dialect.delete_field_configuration_scheme),
        ("/rest/api/3/fieldconfiguration", dialect.delete_field_configuration),
        ("/rest/api/3/workflowscheme", dialect.delete_workflow_scheme),
    ):
        try:
            async for entry in common.paginate(engine.client, path):
                if str(entry.get("name", "")).startswith(prefix) and entry.get("id"):
                    object_id = str(entry["id"])
                    await delete_quietly(lambda i=object_id, d=delete: d(i))
        except StintError:
            continue
    try:
        start = 0
        while True:
            page = await engine.client.get_json(
                "/rest/api/3/workflows/search",
                params={"queryString": project_key, "maxResults": 50, "startAt": start},
            )
            values = page.get("values") if isinstance(page, dict) else None
            if not isinstance(values, list) or not values:
                break
            for entry in values:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "")
                workflow_id = str(entry.get("id") or "")
                if name.startswith(prefix) and workflow_id:
                    await delete_quietly(lambda i=workflow_id: dialect.delete_workflow(i))
            if page.get("isLast", True):
                break
            start += len(values)
    except StintError:
        return


async def resolve_lead_account_id(engine: Engine) -> str:
    """Account id of the authenticated service account."""
    payload = await engine.client.get_json("/rest/api/3/myself")
    if not isinstance(payload, dict) or not payload.get("accountId"):
        raise AssertionError("GET /myself returned no accountId")
    return str(payload["accountId"])


async def ensure_project_version(engine: Engine, project_key: str, name: str) -> str | None:
    """Create a throwaway project version when the tenant allows it."""
    try:
        created = await engine.client.post_json(
            "/rest/api/3/version",
            json={"name": name, "project": project_key},
        )
    except StintError:
        return None
    if isinstance(created, dict) and created.get("name"):
        return str(created["name"])
    return name


async def first_visible_group(engine: Engine) -> str | None:
    """Return one group name the service account can see, if any."""
    try:
        payload = await engine.client.get_json("/rest/api/3/groups/picker", params={"maxResults": 1})
    except StintError:
        return None
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list) or not groups:
        return None
    first = groups[0]
    if isinstance(first, dict) and first.get("name"):
        return str(first["name"])
    return None


async def _delete_workflow_scheme_named(engine: Engine, name: str) -> None:
    try:
        async for entry in common.paginate(engine.client, "/rest/api/3/workflowscheme"):
            if str(entry.get("name") or "") == name and entry.get("id"):
                object_id = str(entry["id"])
                await delete_quietly(lambda i=object_id: engine.dialect.delete_workflow_scheme(i))
    except StintError:
        return


async def _delete_workflow_named(engine: Engine, name: str) -> None:
    try:
        page = await engine.client.get_json(
            "/rest/api/3/workflows/search",
            params={"queryString": name, "maxResults": 50},
        )
    except StintError:
        return
    values = page.get("values") if isinstance(page, dict) else None
    if not isinstance(values, list):
        return
    for entry in values:
        if isinstance(entry, dict) and str(entry.get("name") or "") == name and entry.get("id"):
            workflow_id = str(entry["id"])
            await delete_quietly(lambda i=workflow_id: engine.dialect.delete_workflow(i))


async def _global_roles(engine: Engine) -> list[dict[str, Any]]:
    try:
        payload = await engine.client.get_json("/rest/api/3/role")
    except StintError:
        return []
    if isinstance(payload, dict):
        values = payload.get("values")
        payload = values if isinstance(values, list) else []
    if not isinstance(payload, list):
        return []
    return [entry for entry in payload if isinstance(entry, dict)]


async def _administrators_role_id(engine: Engine) -> str | None:
    for entry in await _global_roles(engine):
        if str(entry.get("name") or "").casefold() == "administrators" and entry.get("id"):
            return str(entry["id"])
    return None


async def _delete_role_id(engine: Engine, role_id: str) -> None:
    """Delete a throwaway role, swapping onto Administrators when Jira says it is in use."""
    try:
        await engine.dialect.delete_project_role(role_id)
        return
    except NotFoundError:
        return
    except PermissionError:
        return
    except ConflictError:
        swap = await _administrators_role_id(engine)
        if not swap or swap == role_id:
            return
        try:
            await engine.dialect.delete_project_role(role_id, swap=swap)
        except (NotFoundError, ConflictError, PermissionError):
            return


async def _delete_role_named(engine: Engine, name: str) -> None:
    for entry in await _global_roles(engine):
        if entry.get("name") == name and entry.get("id"):
            await _delete_role_id(engine, str(entry["id"]))


async def live_role_names(engine: Engine) -> set[str]:
    """Role names currently on the tenant."""
    return {str(entry["name"]) for entry in await _global_roles(engine) if entry.get("name")}


async def _delete_statuses(engine: Engine, ids: ThrowawayIds) -> None:
    names = {ids.status_open, ids.status_doing, ids.status_done}
    try:
        page = await engine.client.get_json(
            "/rest/api/3/statuses/search",
            params={"searchString": ids.marker, "maxResults": 50},
        )
    except StintError:
        return
    values = page.get("values") if isinstance(page, dict) else None
    if not isinstance(values, list):
        return
    for entry in values:
        if isinstance(entry, dict) and entry.get("name") in names and entry.get("id"):
            status_id = str(entry["id"])
            await delete_quietly(lambda i=status_id: engine.client.delete(f"/rest/api/3/statuses/{i}"))


def _cmp_schema_source(
    ids: ThrowawayIds,
    *,
    lead: str,
    features: CmpFeatures,
    view_updated: bool = True,
    drop_role: bool = False,
) -> str:
    """Render a company-managed throwaway schema for the chosen surfaces."""
    extra = features.extra_fields
    field_block = _cmp_field_block(ids, extra=extra)
    screen_fields = _cmp_screen_fields(extra=extra)
    imports = _cmp_imports(features, drop_role=drop_role)
    decls = _cmp_scheme_decls(ids, lead=lead, features=features, drop_role=drop_role)
    issue_fields = _cmp_issue_fields(ids, extra=extra)
    project_attrs = _cmp_project_attrs(features)
    return f'''"""Throwaway company-managed schema for the live integration suite."""

from datetime import date, datetime
from typing import Annotated, ClassVar, Literal

from stint import (
{imports}
)

{field_block}
{decls}
create_screen = Screen(
    alias="it_create",
    name={ids.create_screen!r},
    fields=["Summary", "Description", "Reporter", "Assignee", {screen_fields["create"]}],
)
edit_screen = Screen(
    alias="it_edit",
    name={ids.edit_screen!r},
    fields=["Summary", "Description", "Reporter", "Assignee", {screen_fields["edit"]}],
)
view_updated = ["Updated"] if {view_updated!r} else []
view_screen = Screen(
    alias="it_view",
    name={ids.view_screen!r},
    tabs=[
        ScreenTab(name="Details", fields=["Summary", "Description", "Reporter", "Assignee"]),
        ScreenTab(
            name="Dates",
            fields=["Created", *view_updated, {screen_fields["view"]}],
        ),
    ],
)
screen_scheme = ScreenScheme(
    alias="it_screens",
    name={ids.screen_scheme!r},
    create=create_screen,
    edit=edit_screen,
    view=view_screen,
)
field_config = FieldConfiguration(
    alias="it_fields",
    name={ids.field_config!r},
    required=["Summary", "Reporter", "Issue Type"],
)


class ThrowawayType(IssueType):
    __alias__ = {ids.issue_type_alias!r}
    __title__ = {ids.issue_type_name!r}
    __description__ = "Throwaway live-integration issue type"
    __avatar__ = 10303
    __screen_scheme__ = screen_scheme
    __field_configuration__ = field_config

    summary: str
    description: str | None = None
    reporter: str | None = None
    assignee: str | None = None
    created: datetime | None = None
    updated: datetime | None = None
    status: str | None = None
{issue_fields}


class ThrowawayProject(Project):
    __key__ = {ids.key!r}
    __title__ = {ids.project_name!r}
    __lead__ = {lead!r}
    __style__ = "company-managed"
    __issuetypes__: ClassVar[list] = [ThrowawayType]
{project_attrs}
'''


def _cmp_imports(features: CmpFeatures, *, drop_role: bool = False) -> str:
    names = [
        "CustomField",
        "FieldConfiguration",
        "IssueType",
        "Project",
        "Screen",
        "ScreenScheme",
        "ScreenTab",
        "TextField",
    ]
    if features.extra_fields:
        names.extend(
            [
                "CascadingSelectField",
                "CheckboxesField",
                "DateField",
                "DateTimeField",
                "GroupField",
                "LabelsField",
                "MultiGroupField",
                "MultiSelectField",
                "MultiUserField",
                "MultiVersionField",
                "NumberField",
                "ProjectPickerField",
                "RadioButtonsField",
                "ReadOnlyField",
                "SelectField",
                "TextAreaField",
                "URLField",
                "UserField",
                "VersionField",
            ]
        )
    if features.permissions:
        names.extend(["PermissionScheme", "ProjectLead", "ProjectRole", "Reporter", "User"])
    elif features.automation:
        names.append("User")
    if features.security:
        names.extend(["SecurityLevel", "SecurityLevelMember", "SecurityScheme"])
    if features.workflow:
        names.extend(["Status", "Transition", "Workflow", "WorkflowScheme"])
    if features.roles:
        names.append("Role")
        if drop_role:
            names.append("RoleReplacement")
    if features.automation:
        names.extend(
            [
                "AutomationRule",
                "AutomationRuleScheme",
                "Comment",
                "ControlFieldGuard",
                "FieldChanged",
            ]
        )
        if "User" not in names:
            names.append("User")
    unique = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return "\n".join(f"    {name}," for name in unique)


def _cmp_field_block(ids: ThrowawayIds, *, extra: bool) -> str:
    marker = ids.marker
    lines = [
        "note_cf = CustomField(",
        f"    alias={ids.field_alias!r},",
        f"    name={ids.field_name!r},",
        "    type=TextField,",
        '    description="Throwaway live-integration field",',
        ")",
    ]
    if not extra:
        return "\n".join(lines)
    specs = [
        ("area_cf", f"it_area_{marker}", f"stint it area {marker}", "TextAreaField", ""),
        (
            "severity_cf",
            f"it_severity_{marker}",
            f"stint it severity {marker}",
            "SelectField",
            ', options=["S1", "S2", "S3"]',
        ),
        (
            "multi_cf",
            f"it_multi_{marker}",
            f"stint it multi {marker}",
            "MultiSelectField",
            ', options=["alpha", "beta"]',
        ),
        (
            "radio_cf",
            f"it_radio_{marker}",
            f"stint it radio {marker}",
            "RadioButtonsField",
            ', options=["red", "blue"]',
        ),
        (
            "checks_cf",
            f"it_checks_{marker}",
            f"stint it checks {marker}",
            "CheckboxesField",
            ', options=["one", "two"]',
        ),
        (
            "cascade_cf",
            f"it_cascade_{marker}",
            f"stint it cascade {marker}",
            "CascadingSelectField",
            ', options=["Parent"], child_options={"Parent": ["Child"]}',
        ),
        ("points_cf", f"it_points_{marker}", f"stint it points {marker}", "NumberField", ""),
        ("due_cf", f"it_due_{marker}", f"stint it due {marker}", "DateField", ""),
        ("when_cf", f"it_when_{marker}", f"stint it when {marker}", "DateTimeField", ""),
        ("owner_cf", f"it_owner_{marker}", f"stint it owner {marker}", "UserField", ""),
        ("watchers_cf", f"it_watchers_{marker}", f"stint it watchers {marker}", "MultiUserField", ""),
        ("group_cf", f"it_group_{marker}", f"stint it group {marker}", "GroupField", ""),
        ("groups_cf", f"it_groups_{marker}", f"stint it groups {marker}", "MultiGroupField", ""),
        ("homepage_cf", f"it_homepage_{marker}", f"stint it homepage {marker}", "URLField", ""),
        ("version_cf", f"it_version_{marker}", f"stint it version {marker}", "VersionField", ""),
        ("versions_cf", f"it_versions_{marker}", f"stint it versions {marker}", "MultiVersionField", ""),
        ("project_cf", f"it_project_{marker}", f"stint it project {marker}", "ProjectPickerField", ""),
        ("tags_cf", f"it_tags_{marker}", f"stint it tags {marker}", "LabelsField", ""),
        ("readonly_cf", f"it_readonly_{marker}", f"stint it readonly {marker}", "ReadOnlyField", ""),
        ("audit_cf", f"it_audit_{marker}", f"stint it audit {marker}", "TextField", ""),
    ]
    for var, alias, name, typ, extra_args in specs:
        lines.extend(
            [
                f"{var} = CustomField(",
                f"    alias={alias!r},",
                f"    name={name!r},",
                f"    type={typ}{extra_args},",
                ")",
            ]
        )
    return "\n".join(lines)


def _cmp_screen_fields(*, extra: bool) -> dict[str, str]:
    if not extra:
        return {"create": "note_cf", "edit": "note_cf", "view": "note_cf"}
    shared = (
        "note_cf, area_cf, severity_cf, multi_cf, radio_cf, checks_cf, cascade_cf, "
        "points_cf, due_cf, when_cf, owner_cf, watchers_cf, group_cf, groups_cf, "
        "homepage_cf, version_cf, versions_cf, project_cf, tags_cf, readonly_cf"
    )
    return {
        "create": f"{shared}, audit_cf",
        "edit": shared,
        "view": f"{shared}, audit_cf",
    }


def _cmp_scheme_decls(ids: ThrowawayIds, *, lead: str, features: CmpFeatures, drop_role: bool = False) -> str:
    blocks: list[str] = []
    if features.permissions:
        browse_holders = f"User({lead!r}), ProjectLead(), Reporter()"
        if features.roles and not drop_role:
            browse_holders = f"{browse_holders}, ProjectRole({ids.role_name!r})"
        blocks.append(
            f"""permission_scheme = PermissionScheme(
    alias="it_perms",
    name={ids.permission_scheme!r},
    grants={{
        "BROWSE_PROJECTS": [{browse_holders}],
        "CREATE_ISSUES": [User({lead!r}), ProjectLead()],
        "EDIT_ISSUES": [User({lead!r}), ProjectLead()],
        "DELETE_ISSUES": [User({lead!r}), ProjectLead()],
        "TRANSITION_ISSUES": [User({lead!r}), ProjectLead()],
        "ADD_COMMENTS": [User({lead!r}), ProjectLead(), Reporter()],
        "CREATE_ATTACHMENTS": [User({lead!r}), ProjectLead()],
        "LINK_ISSUES": [User({lead!r}), ProjectLead()],
        "ASSIGN_ISSUES": [User({lead!r}), ProjectLead()],
        "ADMINISTER_PROJECTS": [User({lead!r}), ProjectLead()],
        "SET_ISSUE_SECURITY": [User({lead!r}), ProjectLead()],
    }},
)
"""
        )
    if features.security:
        blocks.append(
            f"""lead_member = SecurityLevelMember(type="user", name={lead!r})
internal_level = SecurityLevel(
    id="internal",
    name={f"stint it internal {ids.marker}"!r},
    members=[lead_member],
)
security_scheme = SecurityScheme(
    alias="it_security",
    name={ids.security_scheme!r},
    levels=[internal_level],
    project={ids.key!r},
)
"""
        )
    if features.workflow:
        blocks.append(
            f"""open_status = Status({ids.status_open!r}, category="new")
doing_status = Status({ids.status_doing!r}, category="indeterminate")
done_status = Status({ids.status_done!r}, category="done")
throwaway_flow = Workflow(
    alias="it_flow",
    name={ids.workflow_name!r},
    statuses=[open_status, doing_status, done_status],
    initial=open_status,
    transitions=[
        Transition("Start", from_=[open_status], to=doing_status),
        Transition("Finish", from_=[doing_status], to=done_status),
        Transition("Reopen", from_=[done_status], to=open_status),
    ],
)
throwaway_wfs = WorkflowScheme(
    alias="it_wfs",
    name={ids.workflow_scheme!r},
    default=throwaway_flow,
)
"""
        )
    if features.roles:
        keep = f"""throwaway_keep = Role(
    alias="it_keep",
    name={ids.role_keep_name!r},
    description="Throwaway live-integration replacement role",
)
"""
        if drop_role:
            blocks.append(
                keep
                + """RoleReplacement(dropped="it_role", migrate_to="it_keep")
"""
            )
        else:
            blocks.append(
                f"""throwaway_role = Role(
    alias="it_role",
    name={ids.role_name!r},
    description="Throwaway live-integration role",
)
"""
                + keep
            )
    if features.automation:
        guarded = "severity_cf" if features.extra_fields else "note_cf"
        blocks.append(
            f"""throwaway_guard = ControlFieldGuard(
    alias="it_guard",
    name={ids.guard_name!r},
    fields=[{guarded}],
    allowed_writers=[User({lead!r})],
    actor=User({lead!r}),
    enabled=False,
    on_violation=["revert", "comment", "notify", "webhook"],
    webhook_url="https://example.invalid/stint-it-hook",
)
throwaway_typed = AutomationRule(
    alias="it_typed",
    name={ids.typed_rule_name!r},
    trigger=FieldChanged(fields=["summary"], actions=["edit"]),
    components=[Comment("stint typed builder")],
    actor=User({lead!r}),
    enabled=False,
)
throwaway_rules = AutomationRuleScheme(
    alias="it_rules",
    name={f"stint it rules {ids.marker}"!r},
    rules=[throwaway_guard, throwaway_typed],
)
"""
        )
    return "\n".join(blocks)


def _cmp_issue_fields(ids: ThrowawayIds, *, extra: bool) -> str:
    lines = ["    note: Annotated[str | None, note_cf] = None"]
    if not extra:
        return "\n".join(lines)
    lines.extend(
        [
            "    area: Annotated[str | None, area_cf] = None",
            '    severity: Annotated[Literal["S1", "S2", "S3"] | None, severity_cf] = None',
            '    multi: Annotated[list[Literal["alpha", "beta"]] | None, multi_cf] = None',
            '    radio: Annotated[Literal["red", "blue"] | None, radio_cf] = None',
            '    checks: Annotated[list[Literal["one", "two"]] | None, checks_cf] = None',
            '    cascade: Annotated[tuple[Literal["Parent"], Literal["Child"] | None] | None, cascade_cf] = None',
            "    points: Annotated[float | None, points_cf] = None",
            "    due: Annotated[date | None, due_cf] = None",
            "    when: Annotated[datetime | None, when_cf] = None",
            "    owner: Annotated[str | None, owner_cf] = None",
            "    watchers: Annotated[list[str] | None, watchers_cf] = None",
            "    group: Annotated[str | None, group_cf] = None",
            "    groups: Annotated[list[str] | None, groups_cf] = None",
            "    homepage: Annotated[str | None, homepage_cf] = None",
            "    version: Annotated[str | None, version_cf] = None",
            "    versions: Annotated[list[str] | None, versions_cf] = None",
            "    project_pick: Annotated[str | None, project_cf] = None",
            "    tags: Annotated[list[str] | None, tags_cf] = None",
            "    readonly: Annotated[str | None, readonly_cf] = None",
            "    audit: Annotated[str | None, audit_cf] = None",
        ]
    )
    return "\n".join(lines)


def _cmp_project_attrs(features: CmpFeatures) -> str:
    lines: list[str] = []
    if features.permissions:
        lines.append("    __permission_scheme__ = permission_scheme")
    if features.security:
        lines.append("    __security_scheme__ = security_scheme")
    if features.workflow:
        lines.append("    __workflow_scheme__ = throwaway_wfs")
    if features.automation:
        lines.append("    __automation_rule_scheme__ = throwaway_rules")
    return "\n".join(lines)


def _tmp_schema_source(ids: ThrowawayIds, *, extra_fields: bool, automation: bool, lead: str) -> str:
    extra_imports = ""
    extra_fields_src = ""
    extra_attrs = "    note: Annotated[str | None, note_field] = None\n"
    rules_src = ""
    project_rules = ""
    imports = ["CustomField", "IssueType", "Project", "TextField"]
    if extra_fields:
        imports.extend(
            [
                "CheckboxesField",
                "DateField",
                "DateTimeField",
                "LabelsField",
                "NumberField",
                "SelectField",
                "TextAreaField",
                "URLField",
            ]
        )
        extra_fields_src = f"""
severity_field = CustomField(
    alias="it_severity_{ids.marker}",
    name="stint it severity {ids.marker}",
    type=SelectField,
    options=["S1", "S2", "S3"],
)
area_field = CustomField(
    alias="it_area_{ids.marker}",
    name="stint it area {ids.marker}",
    type=TextAreaField,
)
checks_field = CustomField(
    alias="it_checks_{ids.marker}",
    name="stint it checks {ids.marker}",
    type=CheckboxesField,
    options=["one", "two"],
)
points_field = CustomField(
    alias="it_points_{ids.marker}",
    name="stint it points {ids.marker}",
    type=NumberField,
)
due_field = CustomField(
    alias="it_due_{ids.marker}",
    name="stint it due {ids.marker}",
    type=DateField,
)
when_field = CustomField(
    alias="it_when_{ids.marker}",
    name="stint it when {ids.marker}",
    type=DateTimeField,
)
homepage_field = CustomField(
    alias="it_homepage_{ids.marker}",
    name="stint it homepage {ids.marker}",
    type=URLField,
)
tags_field = CustomField(
    alias="it_tags_{ids.marker}",
    name="stint it tags {ids.marker}",
    type=LabelsField,
)
"""
        extra_attrs = """    note: Annotated[str | None, note_field] = None
    severity: Annotated[Literal["S1", "S2", "S3"] | None, severity_field] = None
    area: Annotated[str | None, area_field] = None
    checks: Annotated[list[Literal["one", "two"]] | None, checks_field] = None
    points: Annotated[float | None, points_field] = None
    due: Annotated[str | None, due_field] = None
    when: Annotated[str | None, when_field] = None
    homepage: Annotated[str | None, homepage_field] = None
    tags: Annotated[list[str] | None, tags_field] = None
"""
    if automation and lead:
        imports.extend(
            ["AutomationRule", "AutomationRuleScheme", "Comment", "ControlFieldGuard", "FieldChanged", "User"]
        )
        guarded = "severity_field" if extra_fields else "note_field"
        rules_src = f"""
tmp_guard = ControlFieldGuard(
    alias="it_tmp_guard",
    name={ids.guard_name!r},
    fields=[{guarded}],
    allowed_writers=[User({lead!r})],
    actor=User({lead!r}),
    enabled=False,
    on_violation=["revert", "comment", "notify", "webhook"],
    webhook_url="https://example.invalid/stint-it-hook",
)
tmp_typed = AutomationRule(
    alias="it_tmp_typed",
    name={ids.typed_rule_name!r},
    trigger=FieldChanged(fields=["summary"], actions=["edit"]),
    components=[Comment("stint typed builder")],
    actor=User({lead!r}),
    enabled=False,
)
tmp_rules = AutomationRuleScheme(
    alias="it_tmp_rules",
    name={f"stint it tmp rules {ids.marker}"!r},
    rules=[tmp_guard, tmp_typed],
)
"""
        project_rules = "    __automation_rule_scheme__ = tmp_rules\n"
    import_block = "\n".join(f"    {name}," for name in imports)
    typing_imports = (
        "from typing import Annotated, ClassVar, Literal" if extra_fields else "from typing import Annotated, ClassVar"
    )
    return f'''"""Throwaway team-managed schema for the live integration suite."""

{extra_imports}{typing_imports}

from stint import (
{import_block}
)

note_field = CustomField(
    alias={ids.field_alias!r},
    name={ids.field_name!r},
    type=TextField,
    description="Throwaway live-integration field",
)
{extra_fields_src}{rules_src}

class ThrowawayType(IssueType):
    __alias__ = {ids.issue_type_alias!r}
    __title__ = {ids.issue_type_name!r}
    __description__ = "A task"
    __avatar__ = 10303

    summary: str
{extra_attrs}

class ThrowawayProject(Project):
    __key__ = {ids.key!r}
    __title__ = {ids.project_name!r}
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [ThrowawayType]
{project_rules}'''
