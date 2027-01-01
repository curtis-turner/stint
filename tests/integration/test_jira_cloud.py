"""Live Jira Cloud checks against the configured service account.

These tests talk to a real tenant. They create throwaway company-managed
and team-managed projects, exercise schema, CLI, engine, and ORM surfaces,
and delete every object they created, including after a failure. They
never enable or execute automation rules.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stint import (
    APITokenAuth,
    AuthenticationError,
    NotFoundError,
    PermissionError,
    StateFile,
    create_engine,
    create_tmp_engine,
)
from stint.dialects.jira import common
from stint.engine import Engine
from stint.state.lock import StateLockError
from stint.state.tenant_lock import PROPERTY_KEY, TenantLock, choose_lock_issue_type_id
from tests.integration.capabilities import (
    CmpFeatures,
    cli_error_excerpt,
    next_features,
    note_limit,
    probe_cmp_features,
    probe_tmp_automation,
)
from tests.integration.create_fields import required_create_fields
from tests.integration.credentials import JiraCredentials
from tests.integration.orm import exercise_cmp_orm, exercise_tmp_orm, load_throwaway_schema
from tests.integration.retry import install_live_429_retry
from tests.integration.throwaway import (
    FOLLOWUP_REVISION,
    TMP_TEMPLATE,
    ThrowawayIds,
    applied_revision,
    cleanup_cmp_objects,
    cleanup_project,
    cleanup_tmp_objects,
    cli_connection_args,
    ensure_project_version,
    first_visible_group,
    live_role_names,
    new_throwaway,
    pick_issue_type,
    resolve_lead_account_id,
    run_stint,
    wipe_run_files,
    write_cmp_schema,
    write_followup_migration,
    write_tmp_schema,
)

pytestmark = pytest.mark.integration


async def test_detect_reports_jira_cloud(engine: Engine) -> None:
    assert await engine.detect() is True
    info = await engine.client.get_json("/rest/api/3/serverInfo")
    assert isinstance(info, dict)
    assert info.get("deploymentType") == "Cloud"
    assert info.get("baseUrl")


async def test_myself_returns_the_service_account(engine: Engine) -> None:
    payload = await engine.client.get_json("/rest/api/3/myself")
    assert isinstance(payload, dict)
    assert payload.get("accountId")
    assert payload.get("active") is True


async def test_rejected_token_raises_authentication_error(jira_credentials: JiraCredentials) -> None:
    engine = create_engine(
        jira_credentials.engine_url,
        auth=APITokenAuth(email=jira_credentials.email, token="stint-integration-invalid-token"),
    )
    install_live_429_retry(engine)
    async with engine:
        with pytest.raises(AuthenticationError):
            await engine.client.get_json("/rest/api/3/myself")


async def test_project_search_returns_a_page(engine: Engine) -> None:
    payload = await engine.client.get_json("/rest/api/3/project/search", params={"maxResults": 50})
    assert isinstance(payload, dict)
    values = payload.get("values")
    assert isinstance(values, list)


async def test_tenant_lock_round_trip(engine: Engine) -> None:
    """Acquire, refuse a second holder, then release a tenant lock this test owns.

    Acquire does not pass ``force_unlock``. An existing ``stint.apply.lock``
    stays in place, so an overlapping live suite or ``--tenant-lock`` apply
    keeps its marker.
    """
    issue_types = await engine.client.get_json("/rest/api/3/issuetype")
    issue_type_id = choose_lock_issue_type_id(issue_types)
    path = f"/rest/api/3/issuetype/{issue_type_id}/properties/{PROPERTY_KEY}"
    held = TenantLock(engine.client, env="integration")
    waiter = TenantLock(engine.client, env="integration")
    try:
        await held.acquire()
        stored = await engine.client.get_json(path)
        assert isinstance(stored, dict)
        assert stored.get("key") == PROPERTY_KEY
        with pytest.raises(StateLockError, match="tenant is locked"):
            await waiter.acquire()
    finally:
        await held.release()
        await waiter.release()
    with pytest.raises(NotFoundError):
        await engine.client.get_json(path)
    async with TenantLock(engine.client, env="integration"):
        again = await engine.client.get_json(path)
        assert isinstance(again, dict)


async def test_jql_search_returns_an_issues_list(engine: Engine) -> None:
    issues = [
        issue
        async for issue in engine.dialect.search(
            jql="created >= -30d ORDER BY created DESC", fields=["summary"], page_size=1
        )
    ]
    assert isinstance(issues, list)
    if issues:
        assert issues[0].get("key")


async def _exercise_issue(
    engine: Engine,
    project_key: str,
    *,
    preferred_type: str | None = None,
    require_delete: bool = True,
) -> str | None:
    """Create, read, update, and delete one throwaway issue.

    Returns the issue key when Jira refused the delete and the caller must
    remove the issue by deleting the project. Company-managed projects on
    this tenant grant ``DELETE_ISSUES`` only through the Administrators
    role, REST project create leaves that role empty, and the site cannot
    add role actors.
    """
    project = await engine.dialect.get_project(project_key)
    issue_type = pick_issue_type(project, preferred_name=preferred_type)
    type_id = issue_type.get("id")
    assert type_id, "chosen issue type has no id"

    marker = uuid.uuid4().hex[:12]
    summary = f"stint integration {marker}"
    extra = await required_create_fields(engine, project_key, str(type_id))
    created_key: str | None = None
    deleted = False
    try:
        created = await engine.dialect.create_issue(
            {
                "fields": {
                    "project": {"key": project_key},
                    "issuetype": {"id": str(type_id)},
                    "summary": summary,
                    **extra,
                }
            }
        )
        created_key = str(created.get("key") or "")
        assert created_key

        fetched = await engine.dialect.get_issue(created_key, fields=["summary"])
        fields = fetched.get("fields")
        assert isinstance(fields, dict)
        assert fields.get("summary") == summary

        updated = f"{summary} updated"
        await engine.dialect.update_issue(created_key, {"fields": {"summary": updated}})
        reread = await engine.dialect.get_issue(created_key, fields=["summary"])
        reread_fields = reread.get("fields")
        assert isinstance(reread_fields, dict)
        assert reread_fields.get("summary") == updated
        try:
            await engine.dialect.delete_issue(created_key)
            deleted = True
        except NotFoundError:
            deleted = True
        except PermissionError:
            if require_delete:
                raise
    finally:
        if created_key and not deleted:
            try:
                await engine.dialect.delete_issue(created_key)
                deleted = True
            except (NotFoundError, PermissionError):
                pass

    if created_key and deleted:
        with pytest.raises(NotFoundError):
            await engine.dialect.get_issue(created_key, fields=["summary"])
        return None
    return created_key


async def _live_screen_tabs(engine: Engine, screen_name: str) -> dict[str, list[str]]:
    """Tab name → field ids for one live company-managed screen."""
    screen_id = ""
    async for entry in common.paginate(engine.client, "/rest/api/3/screens"):
        if entry.get("name") == screen_name and entry.get("id") is not None:
            screen_id = str(entry["id"])
            break
    assert screen_id, f"live screen {screen_name!r} was not found"
    raw_tabs = await engine.client.get_json(f"/rest/api/3/screens/{screen_id}/tabs")
    assert isinstance(raw_tabs, list)
    tabs: dict[str, list[str]] = {}
    for tab in raw_tabs:
        assert isinstance(tab, dict)
        tab_id = str(tab.get("id") or "")
        tab_name = str(tab.get("name") or "")
        raw_fields = await engine.client.get_json(f"/rest/api/3/screens/{screen_id}/tabs/{tab_id}/fields")
        assert isinstance(raw_fields, list)
        tabs[tab_name] = [str(field.get("id") or "") for field in raw_fields if isinstance(field, dict)]
    return tabs


def _cmp_cli_paths(schema: Path, state: Path, migrations: Path) -> list[str]:
    return [
        "--schema",
        str(schema),
        "--env",
        "integration",
        "--state",
        str(state),
        "--migrations-dir",
        str(migrations),
    ]


async def _apply_cmp_schema(
    engine: Engine,
    *,
    ids: ThrowawayIds,
    schema: Path,
    migrations: Path,
    state: Path,
    credentials: JiraCredentials,
) -> CmpFeatures:
    """Autogenerate and upgrade the richest schema this tenant will apply."""
    start = await probe_cmp_features(engine)
    connection = cli_connection_args(credentials)
    last_error = "no company-managed schema applied"
    features = start
    seen: set[tuple[bool, ...]] = set()
    while True:
        fingerprint = (
            features.extra_fields,
            features.workflow,
            features.permissions,
            features.security,
            features.roles,
            features.automation,
        )
        if fingerprint in seen:
            break
        seen.add(fingerprint)
        await asyncio.to_thread(wipe_run_files, schema, state, migrations)
        await asyncio.to_thread(migrations.mkdir, exist_ok=True)
        await asyncio.to_thread(write_cmp_schema, schema, ids, lead=credentials.email, features=features)
        run_stint(["validate", "--schema", str(schema)], credentials=credentials)
        autogen = run_stint(
            [
                "revision",
                "--autogenerate",
                *_cmp_cli_paths(schema, state, migrations),
                "-m",
                f"create throwaway {ids.key}",
                *connection,
            ],
            credentials=credentials,
            check=False,
        )
        if autogen.returncode != 0:
            last_error = cli_error_excerpt(autogen.stderr or autogen.stdout)
            note_limit(f"autogenerate failed for features {features.enabled()}: {last_error}")
            await cleanup_project(engine, project_key=ids.key)
            await cleanup_cmp_objects(engine, ids, state_path=state)
            nxt = next_features(features, last_error)
            if nxt is None:
                break
            features = nxt
            continue
        upgrade = run_stint(
            [
                "upgrade",
                "--env",
                "integration",
                "--state",
                str(state),
                "--migrations-dir",
                str(migrations),
                *connection,
            ],
            credentials=credentials,
            check=False,
        )
        if upgrade.returncode != 0:
            last_error = cli_error_excerpt(upgrade.stderr or upgrade.stdout)
            note_limit(f"upgrade failed for features {features.enabled()}: {last_error}")
            await cleanup_project(engine, project_key=ids.key)
            await cleanup_cmp_objects(engine, ids, state_path=state)
            nxt = next_features(features, last_error)
            if nxt is None:
                break
            features = nxt
            continue
        if features != start:
            note_limit(f"company-managed live schema applied with features {features.enabled()}")
        return features
    raise AssertionError(f"company-managed throwaway schema did not apply: {last_error}")


async def test_company_managed_project_end_to_end(
    engine: Engine, jira_credentials: JiraCredentials, tmp_path: Path
) -> None:
    ids = new_throwaway(style="company-managed")
    schema = tmp_path / "cmp_schema.py"
    migrations = tmp_path / "migrations"
    state = tmp_path / "state.yaml"
    stamp_state = tmp_path / "stamp.yaml"
    await asyncio.to_thread(migrations.mkdir)
    connection = cli_connection_args(jira_credentials)
    project_id: str | None = None
    leftover_issue: str | None = None
    features = CmpFeatures()
    try:
        features = await _apply_cmp_schema(
            engine,
            ids=ids,
            schema=schema,
            migrations=migrations,
            state=state,
            credentials=jira_credentials,
        )

        project = await engine.dialect.get_project(ids.key)
        assert project.get("key") == ids.key
        project_id = str(project.get("id") or "")
        assert project_id
        assert project.get("simplified") is not True
        assert await engine.dialect.find_named_id("custom_field", ids.field_name)
        assert await engine.dialect.find_issuetype_id_by_name(ids.issue_type_name)
        if features.extra_fields:
            for field_name in ids.cmp_field_names():
                if field_name == ids.extra_field_name:
                    continue
                assert await engine.dialect.find_named_id("custom_field", field_name), field_name
            await ensure_project_version(engine, ids.key, ids.version_name)
            group = await first_visible_group(engine)
            if group is None:
                note_limit("no visible group for GroupField writes")

        run_stint(["doctor", "--schema", str(schema), *connection], credentials=jira_credentials)
        run_stint(
            ["check", "--schema", str(schema), "--state", str(state), *connection],
            credentials=jira_credentials,
        )
        reflected = run_stint(["reflect", *connection], credentials=jira_credentials)
        assert ids.key in reflected.stdout
        run_stint(
            [
                "stamp",
                "--schema",
                str(schema),
                "--env",
                "integration",
                "--state",
                str(stamp_state),
                *connection,
            ],
            credentials=jira_credentials,
        )
        stamped = StateFile.load(stamp_state)
        assert ids.key in stamped.projects
        current = run_stint(["current", "--state", str(state)], credentials=jira_credentials)
        first_revision = applied_revision(migrations)
        assert first_revision in current.stdout
        history = run_stint(["history", "--migrations-dir", str(migrations)], credentials=jira_credentials)
        assert first_revision[:8] in history.stdout

        module = load_throwaway_schema(schema)
        loaded_state = StateFile.load(state)
        snapshot = await engine.reflect(state=loaded_state)
        assert snapshot is not None
        report = await engine.check(module.ThrowawayProject, loaded_state, snapshot=snapshot)
        report.raise_for_errors()
        view_tabs = await _live_screen_tabs(engine, ids.view_screen)
        assert "Details" in view_tabs
        assert "Dates" in view_tabs
        assert "General" not in view_tabs
        assert "Field Tab" not in view_tabs
        assert "summary" in view_tabs["Details"]
        assert "updated" in view_tabs["Dates"]
        await asyncio.to_thread(
            write_cmp_schema,
            schema,
            ids,
            lead=jira_credentials.email,
            features=features,
            view_updated=False,
        )
        run_stint(["validate", "--schema", str(schema)], credentials=jira_credentials)
        run_stint(
            [
                "revision",
                "--autogenerate",
                "--allow-delete",
                *_cmp_cli_paths(schema, state, migrations),
                "-m",
                f"drop Updated from {ids.key} view screen",
                *connection,
            ],
            credentials=jira_credentials,
        )
        run_stint(
            [
                "upgrade",
                "--env",
                "integration",
                "--state",
                str(state),
                "--migrations-dir",
                str(migrations),
                *connection,
            ],
            credentials=jira_credentials,
        )
        view_tabs = await _live_screen_tabs(engine, ids.view_screen)
        assert "updated" not in view_tabs.get("Dates", [])
        assert "created" in view_tabs["Dates"]
        run_stint(
            ["check", "--schema", str(schema), "--state", str(state), *connection],
            credentials=jira_credentials,
        )
        live_types = await engine.client.get_json("/rest/api/3/issuetype")
        assert isinstance(live_types, list)
        declared = next((row for row in live_types if row.get("name") == ids.issue_type_name), None)
        assert declared is not None
        assert str(declared.get("avatarId")) == "10303"
        catalog = await engine.client.get_json("/rest/api/3/permissions")
        assert isinstance(catalog, dict)
        permissions = catalog.get("permissions")
        assert isinstance(permissions, dict)
        assert "ARCHIVE_ISSUES" in permissions
        if features.automation:
            guard_state = StateFile.load(state)
            mapping = guard_state.automation_rules.get("it_guard")
            if mapping is None:
                note_limit("company-managed guard was not recorded; notify/webhook echo skipped")
            else:
                rule = await engine.dialect.get_rule(mapping.id)
                types = [component.get("type") for component in rule.get("components", [])]
                assert "jira.issue.outgoing.email" in types
                assert "jira.issue.outgoing.webhook" in types
                assert str(rule.get("state", "")).upper() == "DISABLED"
            typed_mapping = guard_state.automation_rules.get("it_typed")
            if typed_mapping is None:
                note_limit("company-managed typed automation rule was not recorded")
            else:
                typed_rule = await engine.dialect.get_rule(typed_mapping.id)
                assert typed_rule.get("trigger", {}).get("type") == "jira.issue.field.changed"
                typed_types = [component.get("type") for component in typed_rule.get("components", [])]
                assert "jira.issue.comment" in typed_types
                assert str(typed_rule.get("state", "")).upper() == "DISABLED"
        if features.roles:
            names = await live_role_names(engine)
            assert ids.role_name in names
            assert ids.role_keep_name in names
            await asyncio.to_thread(
                write_cmp_schema,
                schema,
                ids,
                lead=jira_credentials.email,
                features=features,
                view_updated=False,
                drop_role=True,
            )
            run_stint(["validate", "--schema", str(schema)], credentials=jira_credentials)
            run_stint(
                [
                    "revision",
                    "--autogenerate",
                    "--allow-delete",
                    *_cmp_cli_paths(schema, state, migrations),
                    "-m",
                    f"drop {ids.role_name} onto {ids.role_keep_name}",
                    *connection,
                ],
                credentials=jira_credentials,
            )
            run_stint(
                [
                    "upgrade",
                    "--env",
                    "integration",
                    "--state",
                    str(state),
                    "--migrations-dir",
                    str(migrations),
                    *connection,
                ],
                credentials=jira_credentials,
            )
            names = await live_role_names(engine)
            assert ids.role_name not in names
            assert ids.role_keep_name in names
            dropped_state = StateFile.load(state)
            assert "it_role" not in dropped_state.project_roles
            assert "it_keep" in dropped_state.project_roles
            run_stint(
                ["check", "--schema", str(schema), "--state", str(state), *connection],
                credentials=jira_credentials,
            )
        else:
            note_limit("tenant skipped Role create; live role deletion was not exercised")
        first_revision = applied_revision(migrations)
        account_id = await resolve_lead_account_id(engine)
        guard = getattr(module, "throwaway_guard", None)
        audit = await engine.audit_control_fields(
            module.ThrowawayProject,
            loaded_state,
            since=datetime.now(UTC) - timedelta(days=1),
            allowed_writers=[account_id, jira_credentials.email],
            guard=guard,
        )
        assert audit.project

        leftover_issue = await _exercise_issue(
            engine, ids.key, preferred_type=ids.issue_type_name, require_delete=False
        )
        await exercise_cmp_orm(
            engine,
            schema=schema,
            state_path=state,
            ids=ids,
            credentials=jira_credentials,
            extra_fields=features.extra_fields,
            workflow=features.workflow,
        )

        write_followup_migration(migrations, down_revision=first_revision, ids=ids)
        run_stint(
            [
                "upgrade",
                "--env",
                "integration",
                "--state",
                str(state),
                "--migrations-dir",
                str(migrations),
                *connection,
            ],
            credentials=jira_credentials,
        )
        assert await engine.dialect.find_named_id("custom_field", ids.extra_field_name)
        run_stint(
            [
                "downgrade",
                "--revision",
                first_revision,
                "--env",
                "integration",
                "--state",
                str(state),
                "--migrations-dir",
                str(migrations),
                *connection,
            ],
            credentials=jira_credentials,
        )
        after = run_stint(["current", "--state", str(state)], credentials=jira_credentials)
        assert first_revision in after.stdout
        assert FOLLOWUP_REVISION not in after.stdout
        assert await engine.dialect.find_named_id("custom_field", ids.extra_field_name) is None
    finally:
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)
        await cleanup_cmp_objects(engine, ids, state_path=state)

    with pytest.raises(NotFoundError):
        await engine.dialect.get_project(ids.key)
    if leftover_issue:
        with pytest.raises(NotFoundError):
            await engine.dialect.get_issue(leftover_issue, fields=["summary"])
    assert await engine.dialect.find_named_id("custom_field", ids.field_name) is None


async def test_team_managed_project_end_to_end(
    engine: Engine, jira_credentials: JiraCredentials, tmp_path: Path
) -> None:
    ids = new_throwaway(style="team-managed")
    schema = tmp_path / "tmp_schema.py"
    state = tmp_path / "state.yaml"
    stamp_state = tmp_path / "stamp.yaml"
    automation = await probe_tmp_automation(engine)
    write_tmp_schema(schema, ids, extra_fields=True, automation=automation, lead=jira_credentials.email)
    project_id: str | None = None
    connection = cli_connection_args(jira_credentials, tmp=True)
    try:
        lead = await resolve_lead_account_id(engine)
        project_id = await engine.dialect.create_project(
            key=ids.key,
            name=ids.project_name,
            project_type_key="software",
            lead=lead,
            description="stint integration throwaway team-managed project",
            project_template_key=TMP_TEMPLATE,
        )
        project = await engine.dialect.get_project(ids.key)
        assert project.get("key") == ids.key
        assert project.get("simplified") is True

        run_stint(["validate", "--schema", str(schema)], credentials=jira_credentials)
        dry = run_stint(
            [
                "apply",
                "--schema",
                str(schema),
                "--project-key",
                ids.key,
                "--env",
                "integration",
                "--state",
                str(state),
                "--dry-run",
                *connection,
            ],
            credentials=jira_credentials,
            check=False,
        )
        if dry.returncode != 0:
            note_limit("team-managed extra field types or automation did not dry-run; falling back to a text field")
            write_tmp_schema(schema, ids, extra_fields=False, automation=False, lead=jira_credentials.email)
            run_stint(["validate", "--schema", str(schema)], credentials=jira_credentials)

        run_stint(
            [
                "apply",
                "--schema",
                str(schema),
                "--project-key",
                ids.key,
                "--env",
                "integration",
                "--state",
                str(state),
                "--auto-approve",
                *connection,
            ],
            credentials=jira_credentials,
        )

        tmp_engine = create_tmp_engine(
            jira_credentials.tmp_engine_url,
            auth=APITokenAuth(email=jira_credentials.email, token=jira_credentials.token),
        )
        install_live_429_retry(tmp_engine)
        async with tmp_engine:
            snapshot = await tmp_engine.reflect(project_key=ids.key)
        field_names = {field.name for field in snapshot.snapshot.custom_fields.values()}
        type_names = {issue_type.name for issue_type in snapshot.snapshot.issuetypes.values()}
        assert ids.field_name in field_names
        assert ids.issue_type_name in type_names

        reflected = run_stint(
            ["reflect", "--project-key", ids.key, *connection],
            credentials=jira_credentials,
        )
        assert ids.field_name in reflected.stdout
        live_tmp_types = await engine.client.get_json("/rest/api/3/issuetype/project", params={"projectId": project_id})
        assert isinstance(live_tmp_types, list)
        declared_tmp = next((row for row in live_tmp_types if row.get("name") == ids.issue_type_name), None)
        assert declared_tmp is not None
        assert str(declared_tmp.get("avatarId")) == "10303"
        run_stint(
            [
                "check",
                "--schema",
                str(schema),
                "--project-key",
                ids.key,
                "--state",
                str(state),
                *connection,
            ],
            credentials=jira_credentials,
        )
        tmp_state = StateFile.load(state)
        tmp_mapping = tmp_state.automation_rules.get("it_tmp_guard")
        if tmp_mapping is None:
            note_limit("team-managed guard was not recorded; notify/webhook echo skipped")
        else:
            tmp_engine = create_tmp_engine(
                jira_credentials.tmp_engine_url,
                auth=APITokenAuth(email=jira_credentials.email, token=jira_credentials.token),
            )
            install_live_429_retry(tmp_engine)
            async with tmp_engine:
                rule = await tmp_engine.dialect.get_rule(tmp_mapping.id)
            types = [component.get("type") for component in rule.get("components", [])]
            assert "jira.issue.outgoing.email" in types
            assert "jira.issue.outgoing.webhook" in types
            assert str(rule.get("state", "")).upper() == "DISABLED"
        tmp_typed = tmp_state.automation_rules.get("it_tmp_typed")
        if tmp_typed is None:
            note_limit("team-managed typed automation rule was not recorded")
        else:
            tmp_engine = create_tmp_engine(
                jira_credentials.tmp_engine_url,
                auth=APITokenAuth(email=jira_credentials.email, token=jira_credentials.token),
            )
            install_live_429_retry(tmp_engine)
            async with tmp_engine:
                typed_rule = await tmp_engine.dialect.get_rule(tmp_typed.id)
            assert typed_rule.get("trigger", {}).get("type") == "jira.issue.field.changed"
            typed_types = [component.get("type") for component in typed_rule.get("components", [])]
            assert "jira.issue.comment" in typed_types
            assert str(typed_rule.get("state", "")).upper() == "DISABLED"
        run_stint(
            [
                "stamp",
                "--schema",
                str(schema),
                "--project-key",
                ids.key,
                "--env",
                "integration",
                "--state",
                str(stamp_state),
                *connection,
            ],
            credentials=jira_credentials,
        )

        await _exercise_issue(engine, ids.key, preferred_type=ids.issue_type_name)
        await exercise_tmp_orm(engine, schema=schema, state_path=state, ids=ids)
    finally:
        await cleanup_tmp_objects(engine, ids, state_path=state)
        await cleanup_project(engine, project_key=ids.key, project_id=project_id)

    with pytest.raises(NotFoundError):
        await engine.dialect.get_project(ids.key)
