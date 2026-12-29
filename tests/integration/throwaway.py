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
from stint.exceptions import ConflictError, NotFoundError, PermissionError, StintError
from stint.state.file import StateFile
from tests.integration.credentials import JiraCredentials

CMP_TEMPLATE = "com.pyxis.greenhopper.jira:gh-kanban-template"
TMP_TEMPLATE = "com.pyxis.greenhopper.jira:gh-simplified-agility-kanban"
_CLI_TIMEOUT_S = 900
_PREFERRED_ISSUE_TYPES = ("Task", "Bug", "Story", "Ticket")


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


def write_cmp_schema(path: Path, ids: ThrowawayIds, *, lead: str) -> None:
    """Write a company-managed schema that stint revision/upgrade can apply."""
    path.write_text(
        f'''"""Throwaway company-managed schema for the live integration suite."""

from typing import Annotated, ClassVar

from stint import (
    CustomField,
    FieldConfiguration,
    IssueType,
    Project,
    Screen,
    ScreenScheme,
    TextField,
)

note_field = CustomField(
    alias={ids.field_alias!r},
    name={ids.field_name!r},
    type=TextField,
    description="Throwaway live-integration field",
)

create_screen = Screen(
    alias="it_create",
    name={ids.create_screen!r},
    fields=["Summary", "Description", "Reporter", note_field],
)
edit_screen = Screen(
    alias="it_edit",
    name={ids.edit_screen!r},
    fields=["Summary", "Description", "Reporter", "Assignee", note_field],
)
view_screen = Screen(
    alias="it_view",
    name={ids.view_screen!r},
    fields=["Summary", "Description", "Reporter", "Assignee", note_field, "Created", "Updated"],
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
    required=["Summary"],
)


class ThrowawayType(IssueType):
    __alias__ = {ids.issue_type_alias!r}
    __title__ = {ids.issue_type_name!r}
    __description__ = "Throwaway live-integration issue type"
    __screen_scheme__ = screen_scheme
    __field_configuration__ = field_config

    summary: str
    description: str | None = None
    reporter: str
    assignee: str | None = None
    note: Annotated[str | None, note_field] = None


class ThrowawayProject(Project):
    __key__ = {ids.key!r}
    __title__ = {ids.project_name!r}
    __lead__ = {lead!r}
    __style__ = "company-managed"
    __issuetypes__: ClassVar[list] = [ThrowawayType]
'''
    )


def write_tmp_schema(path: Path, ids: ThrowawayIds) -> None:
    """Write a team-managed schema that stint apply can reconcile."""
    path.write_text(
        f'''"""Throwaway team-managed schema for the live integration suite."""

from typing import Annotated, ClassVar

from stint import CustomField, IssueType, Project, TextField

note_field = CustomField(
    alias={ids.field_alias!r},
    name={ids.field_name!r},
    type=TextField,
    description="Throwaway live-integration field",
)


class ThrowawayType(IssueType):
    __alias__ = {ids.issue_type_alias!r}
    __title__ = {ids.issue_type_name!r}
    __description__ = "A task"

    summary: str
    note: Annotated[str | None, note_field] = None


class ThrowawayProject(Project):
    __key__ = {ids.key!r}
    __title__ = {ids.project_name!r}
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [ThrowawayType]
'''
    )


def run_stint(args: list[str], *, credentials: JiraCredentials) -> subprocess.CompletedProcess[str]:
    """Run the stint CLI with integration credentials in the environment.

    The token is passed only through the process environment, never argv.
    """
    env = os.environ.copy()
    env["STINT_JIRA_URL"] = credentials.url
    env["STINT_JIRA_EMAIL"] = credentials.email
    env["STINT_JIRA_TOKEN"] = credentials.token
    completed = subprocess.run(
        [sys.executable, "-m", "stint.cli.main", *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=_CLI_TIMEOUT_S,
    )
    if completed.returncode != 0:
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


async def delete_named(engine: Engine, kind: str, name: str, delete: Callable[[str], Awaitable[None]]) -> None:
    """Delete a tenant object by unique name when it still exists."""
    try:
        object_id = await engine.dialect.find_named_id(kind, name)
    except StintError:
        return
    if object_id:
        await delete_quietly(lambda: delete(object_id))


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
    if state_path is not None:
        await _cleanup_cmp_from_state(engine, state_path)
    await delete_named(
        engine, "field_configuration_scheme", ids.field_config_scheme, engine.dialect.delete_field_configuration_scheme
    )
    await delete_named(
        engine, "issuetype_screen_scheme", ids.issue_type_screen_scheme, engine.dialect.delete_issuetype_screen_scheme
    )
    await delete_named(
        engine,
        "issuetype_screen_scheme",
        ids.template_issue_type_screen_scheme,
        engine.dialect.delete_issuetype_screen_scheme,
    )
    await delete_named(engine, "issuetype_scheme", ids.issue_type_scheme, engine.dialect.delete_issuetype_scheme)
    await delete_named(
        engine, "issuetype_scheme", ids.template_issue_type_scheme, engine.dialect.delete_issuetype_scheme
    )
    await delete_named(engine, "field_configuration", ids.field_config, engine.dialect.delete_field_configuration)
    await delete_named(engine, "screen_scheme", ids.screen_scheme, engine.dialect.delete_screen_scheme)
    for screen_name in (ids.create_screen, ids.edit_screen, ids.view_screen):
        await delete_named(engine, "screen", screen_name, engine.dialect.delete_screen)
    issue_type_id = await engine.dialect.find_issuetype_id_by_name(ids.issue_type_name)
    if issue_type_id:
        await delete_quietly(lambda: engine.dialect.delete_issuetype(issue_type_id))
    await delete_named(engine, "custom_field", ids.field_name, engine.dialect.delete_custom_field)
    await cleanup_project_prefixed_objects(engine, ids.key)


async def _cleanup_cmp_from_state(engine: Engine, state_path: Path) -> None:
    """Delete objects recorded in a migration state file, children first."""
    try:
        state = StateFile.load(state_path)
    except (OSError, StintError):
        return
    dialect = engine.dialect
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
