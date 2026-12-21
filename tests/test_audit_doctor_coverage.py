"""Offline branch coverage for ``stint.audit`` and ``stint.doctor`` that the
existing suites leave uncovered: report raising, guard aliases, writer
allow-lists, revert classification, doctor verdict sentences, and tolerant
permission reads.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import pytest

from stint import CustomField, IssueType, Project, Screen, ScreenScheme, SelectField, StateFile, registry
from stint.audit import (
    ControlFieldAuditReport,
    ControlFieldWrite,
    _change_value,
    _classify_reverted,
    _is_revert_entry,
    _parse_jira_ts,
    _resolve_since,
    _writer_label,
    allowed_writer_checker,
    audit_control_fields,
    control_fields_for_project,
    declared_guards,
    guard_rule_aliases,
)
from stint.doctor import OPERATIONS, DoctorReport, Verdict, _tolerant, run_doctor
from stint.exceptions import PermissionError, StintError
from stint.schema.automation import AutomationRuleScheme, ControlFieldGuard
from stint.schema.permissions import ProjectRole
from stint.schema.roles import Group, User
from stint.state.file import CustomFieldMapping, ProjectMapping
from stint.state.snapshot import ServerInfoSnapshot

BASE = "https://jira.example.com"

impact_field = CustomField(alias="aud_cov_impact", name="Impact", type=SelectField, options=["Low", "High"])


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    yield
    registry.reset()


def _schema():
    view = Screen(alias="t_view", name="V", fields=["Summary", impact_field, "Labels"])
    edit = Screen(alias="t_edit", name="E", fields=["Summary"])
    scheme = ScreenScheme(alias="t_screens", name="S", create=view, edit=edit, view=view)

    class Ticket(IssueType):
        __alias__ = "ticket"
        __screen_scheme__ = scheme

    class Tracker(Project):
        __key__ = "TRK"
        __issuetypes__ = [Ticket]

    return Tracker


def _state(*, with_project: bool = True) -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    if with_project:
        state.projects["TRK"] = ProjectMapping(id="10010", style="company-managed", key="TRK")
    state.custom_fields["aud_cov_impact"] = CustomFieldMapping(id="customfield_10042")
    return state


# ── audit report helpers ─────────────────────────────────────────────
def test_raise_for_writes_noop_and_reverted_only_and_mixed_suffix():
    report = ControlFieldAuditReport(project="TRK", since="x", control_fields=(), allowed_writers=())
    report.raise_for_writes()

    reverted = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="a",
        at="2026-11-20T09:00:00+00:00",
        from_value="Low",
        to_value="High",
        reverted=True,
    )
    report.writes = [reverted]
    report.raise_for_writes()  # all reverted: silent

    unreverted = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="b",
        at="2026-11-20T10:00:00+00:00",
        from_value="Low",
        to_value="High",
    )
    report.writes = [reverted, unreverted]
    with pytest.raises(Exception, match="1 of them were reverted"):
        report.raise_for_writes()


def test_guard_helpers_writer_labels_and_value_parsing():
    assert declared_guards(_schema()) == []

    class BareIssue(IssueType):
        __alias__ = "bare_issue"
        summary: str

    class Bare(Project):
        __key__ = "BARE"
        __issuetypes__ = [BareIssue]

    assert declared_guards(Bare) == []

    single = ControlFieldGuard(alias="g1", name="G1", fields=[impact_field], allowed_writers=[User("svc@example.com")])
    multi = ControlFieldGuard(
        alias="g2", name="G2", fields=[impact_field, "Labels"], allowed_writers=[User("svc@example.com")]
    )
    derived = ControlFieldGuard(alias="g3", name="G3", fields=None, allowed_writers=[User("svc@example.com")])
    assert guard_rule_aliases(single) == ["g1"]
    assert guard_rule_aliases(multi) == ["g2.aud_cov_impact", "g2.Labels"]
    assert guard_rule_aliases(derived) == ["g3"]  # no project: empty keys, len <= 1
    derived_aliases = guard_rule_aliases(derived, _schema())
    assert derived_aliases == ["g3.aud_cov_impact", "g3.Labels"] or derived_aliases == [
        "g3.Labels",
        "g3.aud_cov_impact",
    ]
    # Two issuetypes sharing a control field: the derived list dedupes.
    view = Screen(alias="v_a", name="V", fields=["Summary", "Labels"])
    edit = Screen(alias="e_a", name="E", fields=["Summary"])
    scheme = ScreenScheme(alias="ss_a", name="S", create=view, edit=edit, view=view)

    class A(IssueType):
        __alias__ = "a"
        __screen_scheme__ = scheme

    class B(IssueType):
        __alias__ = "b"
        __screen_scheme__ = scheme

    class Twin(Project):
        __key__ = "TWIN"
        __issuetypes__ = [A, B]

    assert guard_rule_aliases(derived, Twin) == ["g3"]  # one unique key: Labels

    mixed_scheme = AutomationRuleScheme(
        alias="mix2",
        name="Mix2",
        rules=[
            derived,
            ControlFieldGuard(
                alias="g1b", name="G1b", fields=[impact_field, impact_field], allowed_writers=[User("a")]
            ),
        ],
    )

    class Mixed(Project):
        __key__ = "MIX"
        __issuetypes__ = _schema().__issuetypes__
        __automation_rule_scheme__ = mixed_scheme

    # explicit_declared wins; derived guard is skipped; duplicate field refs dedupe.
    assert control_fields_for_project(Mixed) == ("aud_cov_impact",)

    # Fallback flatten dedupes the same control field declared on two issuetypes.
    assert control_fields_for_project(Twin) == ("Labels",)

    assert _writer_label(User("svc@example.com")) == "user:svc@example.com"
    assert _writer_label(Group("jira-admins")) == "group:jira-admins"
    assert _writer_label(ProjectRole("Administrators")) == "projectrole:Administrators"
    assert _writer_label("raw") == "raw"

    assert _resolve_since("2026/11/01 00:00") == "2026/11/01 00:00"
    assert _parse_jira_ts("not-a-timestamp") is None
    assert _parse_jira_ts(cast("Any", None)) is None
    assert _change_value({"from": "x"}, "from") == "x"
    assert _change_value({}, "from") is None


@pytest.mark.asyncio
async def test_allowed_writer_checker_users_groups_roles_and_caches():
    class Dialect:
        def __init__(self) -> None:
            self.group_calls = 0
            self.role_calls = 0

        async def resolve_user(self, value: str) -> str:
            return {"svc@example.com": "acct-svc"}.get(value, value)

        async def user_groups(self, account_id: str) -> frozenset[str]:
            self.group_calls += 1
            return frozenset({"jira-admins"} if account_id == "acct-group" else ())

        async def project_role_memberships(self, project_id: str, account_id: str) -> set[str]:
            self.role_calls += 1
            return {"Administrators"} if account_id == "acct-role" else set()

    dialect = Dialect()
    checker = await allowed_writer_checker(
        dialect,
        [User("svc@example.com"), Group("jira-admins"), ProjectRole("Administrators")],
        project_id="10010",
    )
    assert await checker("acct-svc") is True
    assert await checker("acct-group") is True
    assert await checker("acct-group") is True  # cache hit
    assert dialect.group_calls == 1
    assert await checker("acct-role") is True
    assert await checker("acct-role") is True
    assert dialect.role_calls == 1
    assert await checker("acct-nobody") is False

    no_project = await allowed_writer_checker(dialect, [ProjectRole("Administrators")], project_id=None)
    assert await no_project("acct-role") is False


def test_revert_classification_edge_cases():
    prior = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="intruder",
        at="2026-11-20T09:00:00+00:00",
        from_value="Low",
        to_value="High",
    )
    revert = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="guard",
        at="2026-11-20T09:01:00+00:00",
        from_value="High",
        to_value="Low",
    )
    same = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="intruder",
        at="2026-11-20T09:02:00+00:00",
        from_value="High",
        to_value="Low",
    )
    other_issue = ControlFieldWrite(
        issue_key="TRK-2",
        field="aud_cov_impact",
        author="guard",
        at="2026-11-20T09:01:00+00:00",
        from_value="High",
        to_value="Low",
    )
    bad_ts = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="guard",
        at="nope",
        from_value="High",
        to_value="Low",
    )
    earlier = ControlFieldWrite(
        issue_key="TRK-1",
        field="aud_cov_impact",
        author="guard",
        at="2026-11-20T08:00:00+00:00",
        from_value="High",
        to_value="Low",
    )
    writes = [prior, revert, same, other_issue, bad_ts, earlier]
    assert _is_revert_entry(revert, writes) is True
    assert _is_revert_entry(same, writes) is False  # same author
    assert _is_revert_entry(other_issue, writes) is False
    assert _is_revert_entry(bad_ts, writes) is False
    assert _is_revert_entry(earlier, writes) is False
    _classify_reverted(writes, "TRK-1")
    assert prior.reverted is True
    # A write that is not restored stays unreverted.
    leftover = ControlFieldWrite(
        issue_key="TRK-1",
        field="Labels",
        author="intruder",
        at="2026-11-20T09:00:00+00:00",
        from_value="a",
        to_value="b",
    )
    _classify_reverted([leftover], "TRK-1")
    assert leftover.reverted is False


class _AuditDialect:
    def __init__(self, issues: list[dict[str, Any]], changelog: dict[str, list[dict[str, Any]]]) -> None:
        self.issues = issues
        self.changelog = changelog
        self.users = {"svc@example.com": "acct-svc"}

    async def resolve_user(self, value: str) -> str:
        return self.users.get(value, value)

    async def user_groups(self, account_id: str) -> frozenset[str]:
        return frozenset()

    async def project_role_memberships(self, project_id: str, account_id: str) -> set[str]:
        return set()

    async def search(self, *, jql: str, fields: list[str]):
        for issue in self.issues:
            yield issue

    async def get_changelog(self, key: str):
        for entry in self.changelog.get(key, []):
            yield entry


class _Engine:
    def __init__(self, dialect: _AuditDialect) -> None:
        self.dialect = dialect


@pytest.mark.asyncio
async def test_audit_guard_mode_matches_fields_skips_junk_and_classifies_reverts():
    guard = ControlFieldGuard(
        alias="g_audit",
        name="Audit guard",
        fields=[impact_field, "Labels"],
        allowed_writers=[User("svc@example.com"), Group("jira-admins"), ProjectRole("Administrators")],
    )
    scheme = AutomationRuleScheme(alias="trk_rules", name="TRK", rules=[guard])
    view = Screen(alias="av", name="V", fields=["Summary", impact_field, "Labels"])
    edit = Screen(alias="ae", name="E", fields=["Summary", impact_field, "Labels"])
    ss = ScreenScheme(alias="ass", name="S", create=view, edit=edit, view=view)

    class Ticket(IssueType):
        __alias__ = "ticket"
        __screen_scheme__ = ss

    class Tracker(Project):
        __key__ = "TRK"
        __issuetypes__ = [Ticket]
        __automation_rule_scheme__ = scheme

    dialect = _AuditDialect(
        issues=[{"no": "key"}, {"key": "TRK-1"}],
        changelog={
            "TRK-1": [
                {
                    "created": "2026-11-20T09:00:00.000+0000",
                    "author": {"displayName": "Someone"},
                    "items": [
                        "skip-me",
                        {
                            "field": "Impact",
                            "fieldId": "customfield_10042",
                            "from": "Low",
                            "to": "High",
                        },
                        {"field": "Labels", "fieldId": "labels", "fromString": "a", "toString": "b"},
                        {"field": "summary", "fieldId": "summary", "fromString": "x", "toString": "y"},
                    ],
                },
                {
                    "created": "2026-11-20T09:01:00.000+0000",
                    "author": {"accountId": "acct-guard"},
                    "items": [
                        {
                            "field": "Impact",
                            "fieldId": "customfield_10042",
                            "fromString": "High",
                            "toString": "Low",
                        }
                    ],
                },
                {
                    "created": "not-a-date",
                    "author": {"accountId": "acct-junk-ts"},
                    "items": [{"field": "Labels", "fieldId": "labels", "fromString": "a", "toString": "c"}],
                },
                {
                    "created": "2026-10-01T00:00:00.000+0000",
                    "author": {"accountId": "acct-old"},
                    "items": [
                        {"field": "Impact", "fieldId": "customfield_10042", "fromString": "Low", "toString": "Mid"}
                    ],
                },
            ]
        },
    )
    registry.register_custom_field(impact_field)
    engine = _Engine(dialect)
    report = await audit_control_fields(
        cast("Any", engine),
        Tracker,
        _state(with_project=False),  # project_id None in guard mode
        since=datetime(2026, 11, 1, tzinfo=UTC),
        guard=guard,
    )
    assert report.allowed_writers[0].startswith("user:")
    fields = {w.field for w in report.writes}
    assert "aud_cov_impact" in fields or "Impact" in fields or "Labels" in fields
    # The revert entry is dropped after classification; the original write is marked.
    assert all(w.author != "acct-guard" for w in report.writes)

    # fieldId match when alias maps miss: Labels is a system field in ``flat``.
    dialect2 = _AuditDialect(
        issues=[{"key": "TRK-1"}],
        changelog={
            "TRK-1": [
                {
                    "created": "2026-11-20T09:00:00.000+0000",
                    "author": {"accountId": "acct-x"},
                    "items": [{"field": "Other", "fieldId": "Labels", "from": None, "to": "z"}],
                }
            ]
        },
    )
    report = await audit_control_fields(
        cast("Any", _Engine(dialect2)),
        _schema(),
        _state(),
        since="2026/11/01 00:00",
        allowed_writers=["acct-svc"],
    )
    assert any(w.field == "Labels" for w in report.writes)

    # Allowed author skipped; issue with empty changelog still classifies.
    dialect3 = _AuditDialect(issues=[{"key": "TRK-9"}], changelog={"TRK-9": []})
    report = await audit_control_fields(
        cast("Any", _Engine(dialect3)),
        _schema(),
        _state(),
        since=datetime(2026, 11, 1),  # naive datetime gets UTC
        allowed_writers=["svc@example.com"],
    )
    assert report.writes == []


# ── doctor ───────────────────────────────────────────────────────────
def test_verdict_ask_sentences():
    op = OPERATIONS[0]
    assert Verdict(op, "ok").ask == "granted"
    assert Verdict(op, "denied", missing=["Browse projects on project VULN"]).ask == "Browse projects on project VULN"
    assert Verdict(op, "unknown", detail="connection/identity check failed").ask == "connection/identity check failed"
    assert Verdict(op, "unknown").ask == "unknown"
    assert DoctorReport().denied() == []


@pytest.mark.asyncio
async def test_tolerant_swallows_errors_and_non_dicts():
    async def boom() -> dict[str, bool]:
        raise StintError("nope")

    async def listy() -> Any:
        return ["not", "a", "dict"]

    async def ok() -> dict[str, bool]:
        return {"ADMINISTER": True}

    assert await _tolerant(boom()) == {}
    assert await _tolerant(listy()) == {}
    assert await _tolerant(ok()) == {"ADMINISTER": True}


class _DoctorDialect:
    def __init__(self) -> None:
        self.field_api = "unknown"
        self.project_error: Exception | None = None
        self.global_perms: Any = {"ADMINISTER": True, "USER_PICKER": True}
        self.project_perms: Any = None
        self.automation: Exception | None = None

    async def server_info(self) -> ServerInfoSnapshot:
        return ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE)

    async def my_account_id(self) -> str:
        return "acct-1"

    async def observe_field_config_api(self) -> str:
        return self.field_api

    async def my_global_permissions(self, keys: list[str]) -> Any:
        return self.global_perms

    async def get_project(self, key: str) -> dict[str, str]:
        if self.project_error is not None:
            raise self.project_error
        return {"key": key}

    async def my_project_permissions_by_key(self, key: str, permissions: list[str]) -> Any:
        if self.project_perms is None:
            return {k: True for k in permissions}
        return self.project_perms

    async def probe_rule_management(self) -> None:
        if self.automation is not None:
            raise self.automation


@pytest.mark.asyncio
async def test_doctor_unknown_field_api_unread_project_and_partial_permissions():
    dialect = _DoctorDialect()
    dialect.project_error = StintError("gone")
    dialect.global_perms = {}  # keys missing -> unknown, not denied
    dialect.automation = StintError("timeout")
    report = await run_doctor(cast("Any", dialect), project_keys=["VULN"])
    assert "could not tell" in report.identity_lines[-1]
    assert any("cannot read" in line for line in report.project_lines)
    assert any(v.status == "unknown" for v in report.verdicts)

    dialect = _DoctorDialect()
    dialect.project_perms = {}  # project readable but permission keys missing
    dialect.automation = PermissionError("403")
    report = await run_doctor(cast("Any", dialect), project_keys=["VULN"])
    assert any("readable" in line for line in report.project_lines)
    automation = next(v for v in report.verdicts if v.op.automation)
    assert automation.status == "denied"
    assert "Probe:" in automation.detail

    dialect = _DoctorDialect()
    dialect.project_perms = ["not-a-dict"]  # _tolerant -> {}
    report = await run_doctor(cast("Any", dialect), project_keys=["VULN"])
    assert any(v.status == "unknown" for v in report.verdicts)


@pytest.mark.asyncio
async def test_doctor_skips_automation_probe_when_matrix_has_none(monkeypatch):
    dialect = _DoctorDialect()
    trimmed = tuple(op for op in OPERATIONS if not op.automation)
    monkeypatch.setattr("stint.doctor.OPERATIONS", trimmed)
    report = await run_doctor(cast("Any", dialect), project_keys=["VULN"])
    assert all(not v.op.automation for v in report.verdicts)
    assert any("readable" in line for line in report.project_lines)
