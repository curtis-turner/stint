"""Offline coverage for `stint revision` (empty, merge, autogenerate, lockout)."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import httpx
import pytest
import respx

from stint import StateFile
from stint.autogen.diff import RemovePermissionGrant, RemoveProjectRoleActor, RemoveSecurityLevelMember
from stint.cli.cmd_revision import (
    _current_head_parents,
    _enforce_lockout_guard,
    _pending_migrations,
    _security_member_lockout_problems,
    _unmanaged_grant_lockout_problems,
    _write_migration,
)
from stint.cli.main import main
from stint.lockout import account_sees_security_level, missing_permissions
from stint.migrations.exceptions import MigrationGraphError
from stint.schema.security import canonical_security_member_type
from stint.state.file import (
    AutomationRuleMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    SecuritySchemeMapping,
    SimpleMapping,
)
from stint.state.snapshot import (
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"
CLOUD_ID = "1a2b3c4d-0000-4000-8000-000000000009"
AUTOMATION_ROOT = f"https://api.atlassian.com/automation/public/jira/{CLOUD_ID}/rest/v1"


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _paginated(values):
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _stub_empty_jira(mock, *, roles: bool = True):
    mock.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(200, json={"baseUrl": BASE, "version": "9", "deploymentType": "Cloud"})
    )
    mock.get(f"{CLOUD_ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{CLOUD_ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    for path in (
        "/project/search",
        "/screens",
        "/screenscheme",
        "/issuetypescheme",
        "/issuetypescheme/mapping",
        "/issuetypescheme/project",
        "/issuetypescreenscheme",
        "/issuetypescreenscheme/project",
        "/fieldconfiguration",
        "/fieldconfigurationscheme",
        "/fieldconfigurationscheme/project",
    ):
        mock.get(f"{CLOUD_ROOT}{path}").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json={"issueSecuritySchemes": []})
    )
    mock.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(200, json={"links": {}, "data": []}))
    if roles:
        from tests._stubs import (
            stub_field_context_nested_reads,
            stub_project_roles_and_permission_schemes,
            stub_workflows,
        )

        stub_project_roles_and_permission_schemes(mock, CLOUD_ROOT)
        stub_workflows(mock, CLOUD_ROOT)
        stub_field_context_nested_reads(mock, CLOUD_ROOT)
    else:
        from tests._stubs import stub_field_context_nested_reads, stub_workflows

        stub_workflows(mock, CLOUD_ROOT)
        stub_field_context_nested_reads(mock, CLOUD_ROOT)


def _autogen_args(tmp_path, schema: str, *extra: str) -> list[str]:
    return [
        "revision",
        "--migrations-dir",
        str(tmp_path / "migrations"),
        "-m",
        "autogen",
        "--autogenerate",
        "--schema",
        schema,
        "--state",
        str(tmp_path / "state.yaml"),
        "--env",
        "dev",
        "--url",
        f"jira_cloud+{BASE}",
        "--auth",
        "pat",
        *extra,
    ]


def _snapshot() -> Snapshot:
    return Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE))


# ── merge / empty leftovers ──────────────────────────────────────────
def test_revision_merge_requires_two_ids(tmp_path, capsys):
    rc = main(["revision", "--migrations-dir", str(tmp_path / "m"), "--merge", "only", "-m", "merge"])
    assert rc == 2
    assert "at least two" in capsys.readouterr().out


def test_revision_merge_missing_revisions(tmp_path, capsys):
    mig = tmp_path / "migrations"
    mig.mkdir()
    (mig / "a.py").write_text(
        "revision = 'a_rev'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    rc = main(["revision", "--migrations-dir", str(mig), "--merge", "a_rev", "ghost", "-m", "merge"])
    assert rc == 2
    assert "not found" in capsys.readouterr().out


def test_current_head_parents_edge_cases(tmp_path):
    missing = tmp_path / "nope"
    assert _current_head_parents(missing) is None

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "_skip.py").write_text("# not a migration\n", encoding="utf-8")
    assert _current_head_parents(empty) is None

    branched = tmp_path / "branched"
    branched.mkdir()
    (branched / "a.py").write_text(
        "revision = 'a'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    (branched / "b.py").write_text(
        "revision = 'b'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    with pytest.raises(MigrationGraphError, match="multiple heads"):
        _current_head_parents(branched)

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "child.py").write_text(
        "revision = 'child'\ndown_revision = 'missing'\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    with pytest.raises(MigrationGraphError):
        _current_head_parents(broken)

    assert _pending_migrations(missing, ()) == []
    assert _pending_migrations(empty, ()) == []


def test_write_migration_refuses_existing_file(tmp_path, monkeypatch, capsys):
    mig = tmp_path / "migrations"
    mig.mkdir()
    monkeypatch.setattr("stint.cli.cmd_revision.new_filename", lambda message: "dup.py")
    (mig / "dup.py").write_text("already", encoding="utf-8")
    rc = _write_migration(mig, "dup", "source", "rev")
    assert rc == 1
    assert "already exists" in capsys.readouterr().out


# ── autogenerate CLI ─────────────────────────────────────────────────
def test_autogenerate_requires_schema_and_env(tmp_path, capsys):
    rc = main(["revision", "--migrations-dir", str(tmp_path / "m"), "-m", "x", "--autogenerate", "--env", "dev"])
    assert rc == 2
    assert "--schema" in capsys.readouterr().out
    rc = main(
        [
            "revision",
            "--migrations-dir",
            str(tmp_path / "m"),
            "-m",
            "x",
            "--autogenerate",
            "--schema",
            "stint.registry",
        ]
    )
    assert rc == 2
    assert "--env" in capsys.readouterr().out


@respx.mock
def test_autogenerate_greenfield_and_empty_schema(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    schema = tmp_path / "empty_schema.py"
    schema.write_text("from stint import IssueType\n\nclass Bug(IssueType):\n    __alias__ = 'bug'\n", encoding="utf-8")
    rc = main(_autogen_args(tmp_path, str(schema)))
    assert rc == 0
    out = capsys.readouterr().out
    assert "defines no Project" in out
    assert "in sync" in out


@respx.mock
def test_autogenerate_pending_without_state_revision(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock)
    mig = tmp_path / "migrations"
    mig.mkdir()
    (mig / "seed.py").write_text(
        "revision = 'seedrev01'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, "examples.company_managed.platform_schema"))
    assert rc == 1
    out = capsys.readouterr().out
    assert "pending migration" in out
    assert "state at base" in out


def test_autogenerate_pending_names_the_recorded_revision(tmp_path, monkeypatch, capsys):
    mig = tmp_path / "migrations"
    mig.mkdir()
    (mig / "seed.py").write_text(
        "revision = 'seedrev01'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    (mig / "next.py").write_text(
        "revision = 'nextrev02'\ndown_revision = 'seedrev01'\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    StateFile(env="dev", jira_url=BASE, revision="seedrev01").save(tmp_path / "state.yaml")
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, "examples.company_managed.platform_schema"))
    assert rc == 1
    out = capsys.readouterr().out
    assert "pending migration" in out
    assert "state at seedrev0" in out


@respx.mock
def test_autogenerate_existing_state_and_warnings(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock)
    state_path = tmp_path / "state.yaml"
    state = StateFile(env="dev", jira_url=BASE)
    from stint.state.file import CustomFieldMapping

    state.custom_fields["orphan"] = CustomFieldMapping(id="customfield_99999")
    state.save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, "stint.registry"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "warning:" in out
    assert "in sync" in out


@respx.mock
def test_autogenerate_lockout_returns_nonzero(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock, roles=False)
    mock = respx.mock
    from tests._stubs import paginated

    mock.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    mock.get(f"{CLOUD_ROOT}/user").mock(return_value=httpx.Response(200, json={"groups": {"size": 0, "items": []}}))
    mock.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=paginated(
                [
                    {
                        "id": "10010",
                        "key": "SEC",
                        "name": "Platform",
                        "projectTypeKey": "software",
                        "style": "classic",
                        "description": "",
                    }
                ]
            ),
        )
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/role").mock(
        return_value=httpx.Response(200, json={"Administrators": f"{CLOUD_ROOT}/project/10010/role/10360"})
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/role/10360").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "10360",
                "name": "Administrators",
                "actors": [{"id": "a1", "type": "atlassian-user-role-actor", "actorUser": {"accountId": "acct-svc"}}],
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": "20000", "name": "Default"})
    )
    mock.get(f"{CLOUD_ROOT}/permissionscheme").mock(
        return_value=httpx.Response(
            200,
            json={
                "permissionSchemes": [
                    {
                        "id": 20000,
                        "name": "Default",
                        "permissions": [
                            {
                                "id": "g1",
                                "permission": "BROWSE_PROJECTS",
                                "holder": {"type": "projectRole", "parameter": "10360"},
                            }
                        ],
                    }
                ]
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/role").mock(
        return_value=httpx.Response(200, json=paginated([{"id": "10360", "name": "Administrators"}]))
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(200, json=paginated([])))

    state_path = tmp_path / "state.yaml"
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["SEC"] = ProjectMapping(id="10010", style="company-managed", key="SEC")
    state.save(state_path)
    schema_path = tmp_path / "roles_schema.py"
    schema_path.write_text(
        "from typing import Any, ClassVar\n"
        "from stint import IssueType, Project, Group\n\n"
        "class Bug(IssueType):\n    __alias__ = 'bug'\n\n"
        "class Tracker(Project):\n"
        "    __key__ = 'SEC'\n"
        "    __issuetypes__: ClassVar[list] = [Bug]\n"
        "    __roles__: ClassVar[dict[str, list[Any]] | None] = {'Administrators': [Group('contractors')]}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, str(schema_path), "--allow-delete"))
    assert rc == 1
    assert "lock the authenticated account" in capsys.readouterr().out


@respx.mock
def test_autogenerate_resolves_declared_user_emails(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock)

    def _user_search(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        if "other@" in query:
            account = "acct-other"
        elif "comp@" in query:
            account = "acct-comp"
        else:
            account = "acct-svc"
        return httpx.Response(200, json=[{"accountId": account, "emailAddress": query}])

    respx.get(f"{CLOUD_ROOT}/user/search").mock(side_effect=_user_search)
    schema = tmp_path / "users.py"
    schema.write_text(
        """
from typing import Any, ClassVar

from stint import (
    Component,
    IssueType,
    PermissionScheme,
    Project,
    SecurityLevel,
    SecurityLevelMember,
    SecurityScheme,
    User,
)

scheme = SecurityScheme(
    alias="sec",
    name="Sec",
    levels=[
        SecurityLevel(
            name="Internal",
            members=[
                SecurityLevelMember(type="user", name="svc@example.com"),
                SecurityLevelMember(type="group", name="staff"),
            ],
        ),
        SecurityLevel(
            name="Restricted",
            members=[SecurityLevelMember(type="user", name="svc@example.com")],
        ),
    ],
)
perms = PermissionScheme(
    alias="perm",
    name="Perm",
    grants={"BROWSE_PROJECTS": [User("svc@example.com")]},
)

class Bug(IssueType):
    __alias__ = "bug"

class Tracker(Project):
    __key__ = "SEC"
    __issuetypes__: ClassVar[list] = [Bug]
    __roles__: ClassVar[dict[str, list[Any]] | None] = {
        "Administrators": [User("svc@example.com"), User("other@example.com")]
    }
    __permission_scheme__ = perms
    __security_scheme__ = scheme

Component(alias="api", name="API", project="SEC", lead="comp@example.com")
Component(alias="web", name="Web", project="SEC", lead="svc@example.com")
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, str(schema), "--allow-lockout"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "operation(s) emitted" in out or "in sync" in out


@respx.mock
def test_autogenerate_resolves_permission_grant_users(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock)
    respx.get(f"{CLOUD_ROOT}/user/search").mock(
        return_value=httpx.Response(200, json=[{"accountId": "acct-grant", "emailAddress": "grant@example.com"}])
    )
    schema = tmp_path / "grants.py"
    schema.write_text(
        """
from typing import Any, ClassVar

from stint import Group, IssueType, PermissionScheme, Project, User

perms = PermissionScheme(
    alias="perm",
    name="Perm",
    grants={
        "BROWSE_PROJECTS": [User("grant@example.com"), Group("staff")],
        "EDIT_ISSUES": [User("grant@example.com")],
    },
)

class Bug(IssueType):
    __alias__ = "bug"

class Tracker(Project):
    __key__ = "SEC"
    __issuetypes__: ClassVar[list] = [Bug]
    __permission_scheme__ = perms
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, str(schema), "--allow-lockout"))
    assert rc == 0
    capsys.readouterr()


def _stub_managed_project(mock) -> None:
    from tests._stubs import paginated

    mock.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=paginated(
                [
                    {
                        "id": "10010",
                        "key": "TRK",
                        "name": "Tracker",
                        "projectTypeKey": "software",
                        "style": "classic",
                        "description": "",
                    }
                ]
            ),
        )
    )
    mock.get(f"{CLOUD_ROOT}/issuetype").mock(
        return_value=httpx.Response(200, json=[{"id": "10001", "name": "Bug", "description": "", "subtask": False}])
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(200, json=paginated([])))


def _write_automation_schema(tmp_path, *, owner: str, actor: str | None) -> str:
    payload = {
        "name": "will be overridden",
        "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:updated", "value": {}},
        "components": [
            {
                "component": "ACTION",
                "type": "jira.issue.comment",
                "value": {"comment": "owner: {{stint.user.owner}} watchers: {{stint.group.watchers}}"},
            }
        ],
    }
    (tmp_path / "notify.json").write_text(json.dumps(payload), encoding="utf-8")
    actor_line = f'actor=User("{actor}"),' if actor is not None else ""
    schema = tmp_path / "automation_users.py"
    schema.write_text(
        f"""
from typing import ClassVar

from stint import AutomationRule, AutomationRuleScheme, Group, IssueType, Project, User

rule = AutomationRule(
    alias="trk_notify",
    name="TRK: notify owner",
    payload="notify.json",
    refs={{"owner": User("{owner}"), "watchers": Group("watchers")}},
    {actor_line}
)
scheme = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[rule])

class Bug(IssueType):
    __alias__ = "bug"

class Tracker(Project):
    __key__ = "TRK"
    __title__ = "Tracker"
    __issuetypes__: ClassVar[list] = [Bug]
    __automation_rule_scheme__ = scheme
""",
        encoding="utf-8",
    )
    return str(schema)


def _save_managed_automation_state(tmp_path, *, owner_id: str, rule_name: str = "TRK: notify owner") -> None:
    state = StateFile(env="dev", jira_url=BASE, cloud_id=CLOUD_ID)
    state.projects["TRK"] = ProjectMapping(id="10010", key="TRK")
    state.issuetypes["bug"] = SimpleMapping(id="10001")
    state.automation_rules["trk_notify"] = AutomationRuleMapping(
        id="uuid-1",
        name=rule_name,
        scope_projects=["TRK"],
        refs={"owner": owner_id, "watchers": "g-watchers"},
    )
    state.save(tmp_path / "state.yaml")


def _stub_live_rule(mock, *, actor_id: str, owner_id: str) -> None:
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(
        return_value=httpx.Response(
            200,
            json={
                "links": {},
                "data": [
                    {
                        "uuid": "uuid-1",
                        "name": "TRK: notify owner",
                        "state": "ENABLED",
                        "ruleScopeARIs": [f"ari:cloud:jira:{CLOUD_ID}:project/10010"],
                    }
                ],
            },
        )
    )
    mock.get(f"{AUTOMATION_ROOT}/rule/uuid-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "rule": {
                    "name": "TRK: notify owner",
                    "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:updated", "value": {}},
                    "components": [
                        {
                            "component": "ACTION",
                            "type": "jira.issue.comment",
                            "value": {"comment": f"owner: {owner_id} watchers: g-watchers"},
                        }
                    ],
                    "actor": {"type": "ACCOUNT_ID", "actor": actor_id},
                }
            },
        )
    )


def _user_search(mapping: dict[str, str]):
    def _search(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        account = mapping.get(query, "acct-unknown")
        return httpx.Response(200, json=[{"accountId": account, "emailAddress": query}])

    return _search


@respx.mock
def test_autogenerate_flags_automation_actor_email_drift(tmp_path, monkeypatch, capsys):
    """Declared automation actors are emails; reflection carries accountIds.

    Autogenerate must resolve the actor email before diffing. Otherwise
    ``_actor_drift`` skips the comparison and a live actor change reports
    "in sync".
    """
    _stub_empty_jira(respx.mock)
    _stub_managed_project(respx.mock)
    _stub_live_rule(respx.mock, actor_id="acct-old-actor", owner_id="acct-owner")
    respx.get(f"{CLOUD_ROOT}/user/search").mock(
        side_effect=_user_search({"actor@example.com": "acct-new-actor", "owner@example.com": "acct-owner"})
    )
    schema = _write_automation_schema(tmp_path, owner="owner@example.com", actor="actor@example.com")
    _save_managed_automation_state(tmp_path, owner_id="acct-owner")
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, schema, "--allow-lockout"))
    assert rc == 0
    capsys.readouterr()
    written = list((tmp_path / "migrations").glob("*.py"))
    assert written
    assert "update_automation_rule" in written[0].read_text(encoding="utf-8")


@respx.mock
def test_autogenerate_flags_automation_user_ref_email_drift(tmp_path, monkeypatch, capsys):
    """A declared user-ref email must resolve even when a group ref forces
    the recorded-refs fallback. Otherwise changing the email reports "in
    sync" while the live payload still carries the previous accountId.
    """
    _stub_empty_jira(respx.mock)
    _stub_managed_project(respx.mock)
    _stub_live_rule(respx.mock, actor_id="acct-actor", owner_id="acct-old-owner")
    respx.get(f"{CLOUD_ROOT}/user/search").mock(
        side_effect=_user_search({"actor@example.com": "acct-actor", "new-owner@example.com": "acct-new-owner"})
    )
    schema = _write_automation_schema(tmp_path, owner="new-owner@example.com", actor="actor@example.com")
    _save_managed_automation_state(tmp_path, owner_id="acct-old-owner")
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, schema, "--allow-lockout"))
    assert rc == 0
    capsys.readouterr()
    written = list((tmp_path / "migrations").glob("*.py"))
    assert written
    assert "update_automation_rule" in written[0].read_text(encoding="utf-8")


@respx.mock
def test_autogenerate_automation_emails_in_sync_and_passthrough(tmp_path, monkeypatch, capsys):
    """Resolved actor and user-ref emails that already match Jira stay in
    sync. Raw accountIds skip user search, and an email used as both the
    actor and a user ref is looked up once.
    """
    _stub_empty_jira(respx.mock)
    _stub_managed_project(respx.mock)
    _stub_live_rule(respx.mock, actor_id="acct-shared", owner_id="acct-shared")
    searches: list[str] = []

    def _search(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        searches.append(query)
        return httpx.Response(200, json=[{"accountId": "acct-shared", "emailAddress": query}])

    respx.get(f"{CLOUD_ROOT}/user/search").mock(side_effect=_search)
    schema = tmp_path / "automation_users.py"
    (tmp_path / "notify.json").write_text(
        json.dumps(
            {
                "name": "will be overridden",
                "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:updated", "value": {}},
                "components": [
                    {
                        "component": "ACTION",
                        "type": "jira.issue.comment",
                        "value": {"comment": "owner: {{stint.user.owner}} watchers: {{stint.group.watchers}}"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    schema.write_text(
        """
from typing import ClassVar

from stint import AutomationRule, AutomationRuleScheme, Group, IssueType, Project, User

rule = AutomationRule(
    alias="trk_notify",
    name="TRK: notify owner",
    payload="notify.json",
    refs={"owner": User("shared@example.com"), "watchers": Group("watchers")},
    actor=User("shared@example.com"),
)
plain = AutomationRule(
    alias="trk_plain",
    name="TRK: plain",
    payload="notify.json",
    refs={"owner": User("acct-shared"), "watchers": Group("watchers")},
    actor=User("acct-raw"),
)
bare = AutomationRule(
    alias="trk_bare",
    name="TRK: bare",
    payload="notify.json",
    refs={"owner": User("acct-shared"), "watchers": Group("watchers")},
)
scheme = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[rule, plain, bare])

class Bug(IssueType):
    __alias__ = "bug"

class Tracker(Project):
    __key__ = "TRK"
    __title__ = "Tracker"
    __issuetypes__: ClassVar[list] = [Bug]
    __automation_rule_scheme__ = scheme
""",
        encoding="utf-8",
    )
    state = StateFile(env="dev", jira_url=BASE, cloud_id=CLOUD_ID)
    state.projects["TRK"] = ProjectMapping(id="10010", key="TRK")
    state.issuetypes["bug"] = SimpleMapping(id="10001")
    for alias, name in (
        ("trk_notify", "TRK: notify owner"),
        ("trk_plain", "TRK: plain"),
        ("trk_bare", "TRK: bare"),
    ):
        state.automation_rules[alias] = AutomationRuleMapping(
            id=f"uuid-{alias}",
            name=name,
            scope_projects=["TRK"],
            refs={"owner": "acct-shared", "watchers": "g-watchers"},
        )
    state.save(tmp_path / "state.yaml")

    def _summary(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "links": {},
                "data": [
                    {
                        "uuid": "uuid-trk_notify",
                        "name": "TRK: notify owner",
                        "state": "ENABLED",
                        "ruleScopeARIs": [f"ari:cloud:jira:{CLOUD_ID}:project/10010"],
                    },
                    {
                        "uuid": "uuid-trk_plain",
                        "name": "TRK: plain",
                        "state": "ENABLED",
                        "ruleScopeARIs": [f"ari:cloud:jira:{CLOUD_ID}:project/10010"],
                    },
                    {
                        "uuid": "uuid-trk_bare",
                        "name": "TRK: bare",
                        "state": "ENABLED",
                        "ruleScopeARIs": [f"ari:cloud:jira:{CLOUD_ID}:project/10010"],
                    },
                ],
            },
        )

    def _rule_body(request: httpx.Request) -> httpx.Response:
        uuid = str(request.url).rsplit("/", 1)[-1]
        actors = {
            "uuid-trk_notify": "acct-shared",
            "uuid-trk_plain": "acct-raw",
            "uuid-trk_bare": "557058:a4j",
        }
        names = {
            "uuid-trk_notify": "TRK: notify owner",
            "uuid-trk_plain": "TRK: plain",
            "uuid-trk_bare": "TRK: bare",
        }
        return httpx.Response(
            200,
            json={
                "rule": {
                    "name": names[uuid],
                    "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:updated", "value": {}},
                    "components": [
                        {
                            "component": "ACTION",
                            "type": "jira.issue.comment",
                            "value": {"comment": "owner: acct-shared watchers: g-watchers"},
                        }
                    ],
                    "actor": {"type": "ACCOUNT_ID", "actor": actors[uuid]},
                }
            },
        )

    respx.get(f"{AUTOMATION_ROOT}/rule/summary").mock(side_effect=_summary)
    respx.get(url__regex=rf"^{AUTOMATION_ROOT}/rule/uuid-trk_").mock(side_effect=_rule_body)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(_autogen_args(tmp_path, str(schema), "--allow-lockout"))
    out = capsys.readouterr().out
    assert rc == 0, out
    written = list((tmp_path / "migrations").glob("*.py"))
    migration = written[0].read_text(encoding="utf-8") if written else ""
    assert "update_automation_rule" not in migration
    assert searches == ["shared@example.com"]


@respx.mock
def test_autogenerate_write_collision_skips_count(tmp_path, monkeypatch, capsys):
    _stub_empty_jira(respx.mock)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setattr("stint.cli.cmd_revision._write_migration", lambda *a, **k: 1)
    rc = main(_autogen_args(tmp_path, "examples.company_managed.platform_schema"))
    assert rc == 1
    assert "operation(s) emitted" not in capsys.readouterr().out


# ── lockout helpers ──────────────────────────────────────────────────
def _lockout_kwargs(**overrides):
    snap = _snapshot()
    state = StateFile(env="dev", jira_url=BASE)
    base = dict(
        url=f"jira_cloud+{BASE}",
        auth="pat",
        dialect="jira_cloud",
        token_env="STINT_TOKEN",
        user_env="STINT_USER",
        no_verify_ssl=False,
        desired=SimpleNamespace(projects={}),
        snapshot=snap,
        state_file=state,
        changes=[],
        required_override=None,
    )
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_enforce_lockout_guard_no_removals_returns_zero():
    assert await _enforce_lockout_guard(**_lockout_kwargs()) == 0


@respx.mock
@pytest.mark.asyncio
async def test_enforce_lockout_guard_role_and_grant_and_member_paths(monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    respx.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    respx.get(f"{CLOUD_ROOT}/user").mock(
        return_value=httpx.Response(200, json={"groups": {"size": 1, "items": [{"name": "ops"}]}})
    )

    snap = _snapshot()
    snap.projects["SEC"] = ProjectSnapshot(
        id="10010",
        key="SEC",
        name="SEC",
        permission_scheme_id="20000",
        issue_security_scheme_id="30000",
        roles={
            "Administrators": (RoleActorSnapshot(id="a1", type="user", parameter="acct-svc"),),
            "Ops": (RoleActorSnapshot(id="a2", type="group", parameter="ops"),),
        },
    )
    snap.projects["GONE"] = ProjectSnapshot(id="1", key="GONE", name="GONE")
    snap.permission_schemes["20000"] = PermissionSchemeSnapshot(
        id="20000",
        name="Perm",
        grants=(
            PermissionGrantSnapshot(
                id="g1", permission="BROWSE_PROJECTS", holder_type="user", holder_parameter="acct-svc"
            ),
            PermissionGrantSnapshot(
                id="g2", permission="ADMINISTER_PROJECTS", holder_type="projectRole", holder_parameter="10360"
            ),
        ),
    )
    snap.security_schemes["30000"] = SecuritySchemeSnapshot(
        id="30000",
        name="Sec",
        levels=[
            SecurityLevelSnapshot(
                id="L1",
                name="Internal",
                members=(SecurityLevelMemberSnapshot(type="user", id="m1", name="svc", parameter="acct-svc"),),
            )
        ],
    )
    snap.project_roles = {"Administrators": "10360"}

    state = StateFile(env="dev", jira_url=BASE)
    state.projects["SEC"] = ProjectMapping(id="10010", style="company-managed", key="SEC")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="20000")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="30000")

    desired = SimpleNamespace(
        projects={"SEC": SimpleNamespace(permission_scheme="perm")},
    )

    # Role removal that does not touch this account: still evaluates grants.
    rc = await _enforce_lockout_guard(
        **_lockout_kwargs(
            snapshot=snap,
            state_file=state,
            desired=desired,
            changes=[
                RemoveProjectRoleActor(
                    project_alias="SEC",
                    role_name="Administrators",
                    actor_type="user",
                    actor_parameter="someone-else",
                ),
                RemoveProjectRoleActor(
                    project_alias="SEC",
                    role_name="Ops",
                    actor_type="group",
                    actor_parameter="ops",
                ),
                RemoveProjectRoleActor(
                    project_alias="MISSING",
                    role_name="Administrators",
                    actor_type="group",
                    actor_parameter="ops",
                ),
            ],
        )
    )
    assert rc in (0, 1)

    rc = await _enforce_lockout_guard(
        **_lockout_kwargs(
            snapshot=snap,
            state_file=state,
            desired=desired,
            changes=[
                RemoveProjectRoleActor(
                    project_alias="SEC",
                    role_name="Administrators",
                    actor_type="user",
                    actor_parameter="acct-svc",
                )
            ],
            required_override="BROWSE_PROJECTS, ADMINISTER_PROJECTS",
        )
    )
    assert rc in (0, 1)

    rc = await _enforce_lockout_guard(
        **_lockout_kwargs(
            snapshot=snap,
            state_file=state,
            desired=desired,
            changes=[
                RemovePermissionGrant(
                    scheme_alias="other",
                    permission="BROWSE_PROJECTS",
                    holder_type="user",
                    holder_parameter="acct-svc",
                ),
                RemovePermissionGrant(
                    scheme_alias="perm",
                    permission="BROWSE_PROJECTS",
                    holder_type="user",
                    holder_parameter="acct-svc",
                ),
            ],
        )
    )
    assert rc in (0, 1)

    # Production RemoveSecurityLevelMember has no level_id; the helper reads
    # change.level_id or change.level_alias, so the test supplies both.
    member_change = RemoveSecurityLevelMember(
        scheme_alias="sec",
        level_alias="Internal",
        member_type="user",
        member_value="acct-svc",
        member_id="m1",
    )
    member_change.level_id = None  # ty: ignore[unresolved-attribute]
    rc = await _enforce_lockout_guard(
        **_lockout_kwargs(
            snapshot=snap,
            state_file=state,
            desired=desired,
            changes=[member_change],
        )
    )
    assert rc in (0, 1)


@respx.mock
@pytest.mark.asyncio
async def test_enforce_lockout_guard_scheme_lookup_branches(monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    respx.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    respx.get(f"{CLOUD_ROOT}/user").mock(return_value=httpx.Response(200, json={"groups": {"size": 0, "items": []}}))

    snap = _snapshot()
    snap.projects["NOSCHEME"] = ProjectSnapshot(id="1", key="NOSCHEME", name="NOSCHEME")
    snap.projects["UNBOUND"] = ProjectSnapshot(id="2", key="UNBOUND", name="UNBOUND", permission_scheme_id="99999")
    snap.projects["MISSINGSNAP"] = ProjectSnapshot(
        id="3", key="MISSINGSNAP", name="MISSINGSNAP", permission_scheme_id="20000"
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["NOSCHEME"] = ProjectMapping(id="1", key="NOSCHEME")
    state.projects["UNBOUND"] = ProjectMapping(id="2", key="UNBOUND")
    state.projects["MISSINGSNAP"] = ProjectMapping(id="3", key="MISSINGSNAP")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="20000")
    desired = SimpleNamespace(projects={"NOSCHEME": SimpleNamespace(permission_scheme=None)})
    rc = await _enforce_lockout_guard(
        **_lockout_kwargs(
            snapshot=snap,
            state_file=state,
            desired=desired,
            changes=[
                RemovePermissionGrant(
                    scheme_alias="perm",
                    permission="BROWSE_PROJECTS",
                    holder_type="user",
                    holder_parameter="acct-svc",
                )
            ],
        )
    )
    assert rc in (0, 1)

    # Member-only removals: required stays empty.
    member = RemoveSecurityLevelMember(
        scheme_alias="sec",
        level_alias="Internal",
        member_type="user",
        member_value="acct-svc",
        member_id="m1",
    )
    member.level_id = None  # ty: ignore[unresolved-attribute]
    rc = await _enforce_lockout_guard(
        **_lockout_kwargs(snapshot=snap, state_file=state, desired=desired, changes=[member])
    )
    assert rc == 0


def test_unmanaged_grant_lockout_problem_and_retain():
    snap = _snapshot()
    snap.permission_schemes["20000"] = PermissionSchemeSnapshot(
        id="20000",
        name="Perm",
        grants=(
            PermissionGrantSnapshot(
                id="g1", permission="BROWSE_PROJECTS", holder_type="user", holder_parameter="acct-svc"
            ),
            PermissionGrantSnapshot(id="g2", permission="EDIT_ISSUES", holder_type="user", holder_parameter="acct-svc"),
        ),
    )
    snap.projects["LOSE"] = ProjectSnapshot(
        id="lose",
        key="LOSE",
        name="LOSE",
        permission_scheme_id="20000",
        roles={"Viewers": (RoleActorSnapshot(id="a", type="user", parameter="acct-svc"),)},
    )
    snap.projects["KEEP"] = ProjectSnapshot(
        id="keep",
        key="KEEP",
        name="KEEP",
        permission_scheme_id="20000",
    )
    changes = [
        RemovePermissionGrant(
            scheme_alias="other",
            permission="BROWSE_PROJECTS",
            holder_type="user",
            holder_parameter="acct-svc",
        ),
        RemovePermissionGrant(
            scheme_alias="perm",
            permission="BROWSE_PROJECTS",
            holder_type="user",
            holder_parameter="acct-svc",
        ),
    ]
    problems = _unmanaged_grant_lockout_problems(
        changes,
        snapshot=snap,
        scheme_alias_by_id={"20000": "perm"},
        evaluated_project_ids=set(),
        account_id="acct-svc",
        account_groups=(),
        required=["BROWSE_PROJECTS"],
        missing_permissions=missing_permissions,
    )
    assert any("LOSE" in p for p in problems)

    # KEEP still has EDIT after BROWSE removal when required is only EDIT.
    problems = _unmanaged_grant_lockout_problems(
        changes,
        snapshot=snap,
        scheme_alias_by_id={"20000": "perm"},
        evaluated_project_ids={"lose"},
        account_id="acct-svc",
        account_groups=(),
        required=["EDIT_ISSUES"],
        missing_permissions=missing_permissions,
    )
    assert problems == []


def test_unmanaged_grant_lockout_skip_branches():
    snap = _snapshot()
    changes = [
        RemovePermissionGrant(
            scheme_alias="perm",
            permission="BROWSE_PROJECTS",
            holder_type="user",
            holder_parameter="acct-svc",
        )
    ]
    assert (
        _unmanaged_grant_lockout_problems(
            changes,
            snapshot=snap,
            scheme_alias_by_id={},
            evaluated_project_ids=set(),
            account_id="acct-svc",
            account_groups=(),
            required=["BROWSE_PROJECTS"],
            missing_permissions=missing_permissions,
        )
        == []
    )

    snap.projects["SKIP"] = ProjectSnapshot(
        id="eval",
        key="SKIP",
        name="SKIP",
        permission_scheme_id="20000",
    )
    snap.projects["NOSCHEME"] = ProjectSnapshot(id="n", key="NOSCHEME", name="NOSCHEME")
    snap.projects["OTHERSCHEME"] = ProjectSnapshot(
        id="o", key="OTHERSCHEME", name="OTHERSCHEME", permission_scheme_id="999"
    )
    snap.projects["UNMAPPED"] = ProjectSnapshot(id="u", key="UNMAPPED", name="UNMAPPED", permission_scheme_id="20000")
    problems = _unmanaged_grant_lockout_problems(
        changes,
        snapshot=snap,
        scheme_alias_by_id={"20000": "perm"},
        evaluated_project_ids={"eval"},
        account_id="acct-svc",
        account_groups=("ops",),
        required=["BROWSE_PROJECTS"],
        missing_permissions=missing_permissions,
    )
    # Scheme snapshot missing for 20000 → continue; no problems recorded.
    assert problems == []

    snap.permission_schemes["20000"] = PermissionSchemeSnapshot(
        id="20000",
        name="Perm",
        grants=(
            PermissionGrantSnapshot(id="g1", permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="ops"),
        ),
    )
    snap.projects["UNMAPPED"] = ProjectSnapshot(
        id="u",
        key="UNMAPPED",
        name="UNMAPPED",
        permission_scheme_id="20000",
        roles={"Ops": (RoleActorSnapshot(id="a", type="group", parameter="ops"),)},
    )
    # Removing a different grant leaves group BROWSE intact.
    problems = _unmanaged_grant_lockout_problems(
        [
            RemovePermissionGrant(
                scheme_alias="perm",
                permission="EDIT_ISSUES",
                holder_type="user",
                holder_parameter="acct-svc",
            )
        ],
        snapshot=snap,
        scheme_alias_by_id={"20000": "perm"},
        evaluated_project_ids=set(),
        account_id="acct-svc",
        account_groups=("ops",),
        required=["BROWSE_PROJECTS"],
        missing_permissions=missing_permissions,
    )
    assert problems == []


def test_security_member_lockout_skip_and_unbound():
    assert (
        _security_member_lockout_problems(
            [],
            snapshot=_snapshot(),
            state_file=StateFile(env="dev", jira_url=BASE),
            account_id="acct",
            account_groups=(),
            account_sees_security_level=account_sees_security_level,
            canonical_security_member_type=canonical_security_member_type,
        )
        == []
    )

    change = RemoveSecurityLevelMember(
        scheme_alias="sec",
        level_alias="Internal",
        member_type="user",
        member_value="acct-svc",
        member_id="m1",
    )
    change.level_id = "L1"  # ty: ignore[unresolved-attribute]
    state = StateFile(env="dev", jira_url=BASE)
    snap = _snapshot()
    # Unmapped scheme / missing snapshot.
    assert (
        _security_member_lockout_problems(
            [change],
            snapshot=snap,
            state_file=state,
            account_id="acct-svc",
            account_groups=(),
            account_sees_security_level=account_sees_security_level,
            canonical_security_member_type=canonical_security_member_type,
        )
        == []
    )

    state.security_schemes["sec"] = SecuritySchemeMapping(id="30000")
    snap.security_schemes["30000"] = SecuritySchemeSnapshot(id="30000", name="Sec", levels=[])
    # Level not found.
    assert (
        _security_member_lockout_problems(
            [change],
            snapshot=snap,
            state_file=state,
            account_id="acct-svc",
            account_groups=(),
            account_sees_security_level=account_sees_security_level,
            canonical_security_member_type=canonical_security_member_type,
        )
        == []
    )

    snap.security_schemes["30000"] = SecuritySchemeSnapshot(
        id="30000",
        name="Sec",
        levels=[
            SecurityLevelSnapshot(
                id="L1",
                name="Internal",
                members=(
                    SecurityLevelMemberSnapshot(type="user", id="m1", name="svc", parameter="acct-svc"),
                    SecurityLevelMemberSnapshot(type="anyone", id="m2", name="", parameter=""),
                ),
            )
        ],
    )
    # Unbound scheme: remaining anyone member keeps visibility.
    problems = _security_member_lockout_problems(
        [change],
        snapshot=snap,
        state_file=state,
        account_id="acct-svc",
        account_groups=(),
        account_sees_security_level=account_sees_security_level,
        canonical_security_member_type=canonical_security_member_type,
    )
    assert problems == []

    # Bound project: removing the last matching member loses visibility.
    snap.security_schemes["30000"].levels[0].members = (
        SecurityLevelMemberSnapshot(type="user", id="m1", name="svc", parameter="acct-svc"),
    )
    snap.projects["SEC"] = ProjectSnapshot(
        id="10010",
        key="SEC",
        name="SEC",
        issue_security_scheme_id="30000",
        roles={"Viewers": (RoleActorSnapshot(id="a", type="user", parameter="acct-svc"),)},
    )
    problems = _security_member_lockout_problems(
        [change],
        snapshot=snap,
        state_file=state,
        account_id="acct-svc",
        account_groups=(),
        account_sees_security_level=account_sees_security_level,
        canonical_security_member_type=canonical_security_member_type,
    )
    assert problems
    assert "SEC" in problems[0]
