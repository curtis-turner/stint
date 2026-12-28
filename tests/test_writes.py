"""M6 data plane: writes via add/delete/commit + dirty tracking."""

import sys
from datetime import datetime
from typing import Annotated

import httpx
import pytest
import respx
from pydantic import Field

import examples.adf.schema as p
from stint import (
    AsyncSession,
    CustomField,
    DateTimeField,
    IssueType,
    PartialCommitError,
    PATAuth,
    StateFile,
    TextAreaField,
    TimeTracking,
    create_engine,
)
from stint.engine import Engine
from stint.exceptions import ConfigurationError
from stint.query.adf import wrap_plain_text
from stint.query.hydrate import field_keys_for_model, hydrate
from stint.query.payload import (
    build_fields_payload,
    build_insert_payload,
    build_update_payload,
)
from stint.state.file import (
    CustomFieldMapping,
    ProjectMapping,
    SimpleMapping,
)

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _cloud_engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _platform_state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["vuln_severity"] = CustomFieldMapping(
        id="customfield_10042",
        options={"S1": "100", "S2": "101", "S3": "102", "S4": "103"},
    )
    state.custom_fields["vuln_root_cause"] = CustomFieldMapping(
        id="customfield_10043",
    )
    state.custom_fields["bug_severity"] = CustomFieldMapping(
        "customfield_10044", options={"S1": "100", "S2": "101", "S3": "102", "S4": "103"}
    )
    state.issuetypes["bug"] = SimpleMapping(id="10010")
    state.projects["SEC"] = ProjectMapping(id="proj-1", key="SEC")
    return state


# ── ADF helper ───────────────────────────────────────────────────────
def test_wrap_plain_text_minimal():
    doc = wrap_plain_text("hello world")
    assert doc == {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "hello world"}]},
        ],
    }


def test_wrap_plain_text_multi_paragraph():
    doc = wrap_plain_text("first.\n\nsecond.")
    assert len(doc["content"]) == 2
    assert doc["content"][0]["content"][0]["text"] == "first."
    assert doc["content"][1]["content"][0]["text"] == "second."


def test_wrap_plain_text_empty():
    assert wrap_plain_text("") == {"type": "doc", "version": 1, "content": []}


# ── Payload construction ─────────────────────────────────────────────
def test_payload_select_field_emitted_as_value_object():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(
        summary="boom",
        reporter="alice",
        severity="S2",
    )
    fields = build_fields_payload(bug, state)
    assert fields["customfield_10044"] == {"value": "S2"}
    assert fields["summary"] == "boom"
    assert fields["reporter"] == {"accountId": "alice"}


def test_payload_reporter_account_id():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="acc-123", severity="S1")
    fields = build_fields_payload(bug, state)
    assert fields["reporter"] == {"accountId": "acc-123"}


# ── List-of-name system fields: components / fixVersions (GH #79) ────


class ListFieldsIT(IssueType):
    __alias__ = "list_fields_it"
    summary: str
    components: list[str] | None = None
    fix_versions: list[str] | None = None
    versions: list[str] | None = None
    affects_versions: list[str] | None = None
    labels: list[str] | None = None


class NamedSystemIT(IssueType):
    __alias__ = "named_system_it"
    summary: str
    resolution: str | None = None
    issuetype: str | None = None
    security: str | None = None
    created: datetime | None = None
    updated: datetime | None = None
    status: str | None = None


def test_payload_named_system_fields_use_name_objects():
    """resolution, issuetype, and security are objects on the wire. A bare
    string 400s; Jira Cloud's create sample uses {"id": ...} and reads
    answer {"name": ...}.
    """
    from datetime import UTC

    instance = NamedSystemIT(
        summary="x",
        resolution="Fixed",
        issuetype="Bug",
        security="Internal",
        created=datetime(2026, 1, 2, 3, 4, tzinfo=UTC),
        updated=datetime(2026, 1, 3, 3, 4, tzinfo=UTC),
        status="Open",
    )
    fields = build_fields_payload(instance, _platform_state())
    assert fields["resolution"] == {"name": "Fixed"}
    assert fields["issuetype"] == {"name": "Bug"}
    assert fields["security"] == {"name": "Internal"}
    assert "created" not in fields
    assert "updated" not in fields
    assert "status" not in fields


def test_update_payload_omits_read_only_system_fields():
    instance = NamedSystemIT(summary="x", created=datetime(2026, 1, 2), status="Done")
    body = build_update_payload(instance, _platform_state(), dirty={"created", "updated", "summary"})
    assert body["fields"] == {"summary": "x"}


def test_payload_named_system_fields_pass_through_dicts_and_null():
    instance = NamedSystemIT.model_construct(summary="x", resolution={"name": "Fixed"})
    fields = build_fields_payload(instance, _platform_state(), only={"resolution"})
    assert fields["resolution"] == {"name": "Fixed"}
    cleared = NamedSystemIT(summary="x")
    body = build_update_payload(cleared, _platform_state(), dirty={"resolution", "security"})
    assert body["fields"] == {"resolution": None, "security": None}


def test_payload_list_of_name_system_fields():
    """components/fixVersions/versions/affectsVersions emit [{"name": ...}]
    objects; a bare list of strings 400s on the wire (live-verified,
    scripts/probe_system_list_fields.py). Labels stays a bare list. Attrs
    are snake_case; the wire keys are Jira's camelCase ids."""
    instance = ListFieldsIT(
        summary="x",
        components=["backend"],
        fix_versions=["1.0"],
        versions=["2.0"],
        affects_versions=["0.9"],
        labels=["a", "b"],
    )
    fields = build_fields_payload(instance, _platform_state())
    assert fields["components"] == [{"name": "backend"}]
    assert fields["fixVersions"] == [{"name": "1.0"}]  # camelCase wire id
    assert fields["versions"] == [{"name": "2.0"}]
    assert fields["affectsVersions"] == [{"name": "0.9"}]
    assert fields["labels"] == ["a", "b"]  # bare list, no {"name"} wrap


def test_payload_single_string_list_field_wraps_to_object():
    """A single string value for a list-of-name field emits one object
    (defensive leniency — Pydantic list[str] attrs reject bare strings at
    construction, so this path is model_construct-only)."""
    instance = ListFieldsIT.model_construct(summary="x", fix_versions="1.0")
    fields = build_fields_payload(instance, _platform_state())
    assert fields["fixVersions"] == [{"name": "1.0"}]


def test_hydrate_list_of_name_system_fields():
    """components/fixVersions answer as lists of objects; hydrate stores the
    names. camelCase ids are looked up from snake_case attrs."""
    issue = {
        "key": "PLAT-1",
        "fields": {
            "summary": "x",
            "components": [{"self": "https://x", "id": "10002", "name": "10000"}],
            "fixVersions": [{"self": "https://x", "id": "10020", "name": "1.0"}],
            "labels": ["probe-orig-label"],
        },
    }
    back = hydrate(ListFieldsIT, issue, _platform_state())
    assert back.components == ["10000"]
    assert back.fix_versions == ["1.0"]
    assert back.labels == ["probe-orig-label"]


class DefaultListFieldsIT(IssueType):
    __alias__ = "default_list_fields_it"
    summary: str
    components: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)


def test_hydrate_skips_null_system_fields_like_custom_fields():
    """Jira answers null for unset list fields. Hydration must skip those
    Nones the same way it skips null custom fields, so the model default
    is kept instead of crashing Pydantic with ``components=None``.
    """
    issue = {
        "key": "PLAT-1",
        "fields": {
            "summary": "x",
            "components": None,
            "labels": None,
        },
    }
    back = hydrate(DefaultListFieldsIT, issue, _platform_state())
    assert back.components == []
    assert back.labels == []

    missing = hydrate(DefaultListFieldsIT, {"key": "PLAT-1", "fields": {"summary": "x"}}, _platform_state())
    assert missing.components == []
    assert missing.labels == []


def test_field_keys_uses_wire_names():
    """The ?fields= request uses Jira's real (camelCase) ids."""
    keys = field_keys_for_model(ListFieldsIT, _platform_state())
    assert "fixVersions" in keys
    assert "affectsVersions" in keys
    assert "components" in keys


def test_payload_description_wrapped_in_adf():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(
        summary="x",
        reporter="alice",
        severity="S1",
        description="multi-line\n\nbody",
    )
    fields = build_fields_payload(bug, state)
    assert fields["description"]["type"] == "doc"
    assert len(fields["description"]["content"]) == 2  # two paragraphs


def test_payload_environment_wrapped_in_adf():
    """environment joins description in adf.SYSTEM_TEXT_FIELDS: a bare string
    write 400s with 'Operation value must be an Atlassian Document'
    (live-verified, GH #77)."""
    bug = p.Foo(summary="x", environment="probe env")
    fields = build_fields_payload(bug, _platform_state())
    assert fields["environment"]["type"] == "doc"
    assert fields["environment"]["content"][0]["content"][0]["text"] == "probe env"


def test_hydrate_environment_from_adf():
    # environment answers as an ADF document on Cloud, same as description.
    issue = {
        "key": "PLAT-1",
        "fields": {
            "summary": "x",
            "reporter": {"name": "alice"},
            "environment": {
                "type": "doc",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "linux/amd64"},
                        ],
                    }
                ],
            },
        },
    }
    bug = hydrate(p.Foo, issue, _platform_state())
    assert bug.environment == "linux/amd64"


def test_payload_system_text_field_dict_passthrough():
    """A dict value for description/environment is taken as raw ADF and
    sent as-is (builder output: stint.adf.doc(...)); a str still wraps."""
    from stint.query import adf as adf_mod

    rich = adf_mod.doc(
        adf_mod.heading(2, "Env"),
        adf_mod.bullet_list("linux", adf_mod.paragraph("mac ", adf_mod.bold("m1"))),
    )
    bug_str = p.Foo(summary="x", environment="plain")
    bug_dict = p.Foo(summary="x", environment=rich)
    cloud_str = build_fields_payload(bug_str, _platform_state())
    cloud_dict = build_fields_payload(bug_dict, _platform_state())
    assert cloud_str["environment"]["type"] == "doc"  # wrapped
    assert cloud_dict["environment"] == rich  # passthrough, untouched


def test_payload_omits_unset_optionals():
    """assignee is Optional[str] = None; description default None. Skipped
    so a PUT doesn't accidentally clear existing Jira data."""
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="alice", severity="S1")
    fields = build_fields_payload(bug, state)
    assert "assignee" not in fields
    assert "description" not in fields


def test_payload_only_filter_for_update():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="alice", severity="S1")
    fields = build_fields_payload(
        bug,
        state,
        only={"severity"},
    )
    assert set(fields) == {"customfield_10044"}


def test_payload_unmapped_custom_field_raises():
    import examples.company_managed.platform_schema as p

    state = StateFile(env="dev", jira_url=BASE)  # empty state
    state.issuetypes["bug"] = SimpleMapping(id="10010")
    bug = p.Bug(summary="x", reporter="alice", severity="S1")
    with pytest.raises(ConfigurationError) as e:
        build_fields_payload(bug, state)
    assert "bug_severity" in str(e.value)


def test_payload_attr_shadowing_declared_custom_field_raises():
    """A model attribute named like a declared CustomField but NOT Annotated
    with it would be sent as a literal key (``test_text_field``) instead of
    resolving to ``customfield_10321`` — live-tenant bug (2026-11), found via
    Jira's reply "Field 'test_text_field' cannot be set ... or unknown".
    The builder must refuse with guidance naming the actual fix."""
    import examples.company_managed.platform_schema as p
    from stint import TextField
    from stint.fields import CustomField

    _ = CustomField(alias="shadow_test", name="TestTextField", type=TextField)

    class ShadowBug(p.IssueType):
        __alias__ = "shadow_bug"
        # Deliberate mistake: attribute named like the declaration, no marker.
        test_text_field: str | None = None

    state = _platform_state()
    bug = ShadowBug(test_text_field="boom")
    with pytest.raises(ConfigurationError) as e:
        build_fields_payload(bug, state)
    assert "test_text_field" in str(e.value)
    assert "Annotated" in str(e.value)
    assert "TestTextField" in str(e.value)  # the declaration it shadows


def test_payload_attr_self_shadowing_declaration_raises_with_rename_hint():
    """The attribute *is* Annotated, but its annotation name matches the
    attribute itself. Under ``from __future__ import annotations`` the name
    resolves to the attribute's default (None), so metadata is ``[None]`` and
    the declaration is lost (live tenant, 2026-11). The error must point at
    renaming the variable, not claim the annotation is missing."""
    from typing import Annotated

    import examples.company_managed.platform_schema as p

    class SelfShadowBug(p.IssueType):
        __alias__ = "self_shadow_bug"
        # Deliberate mistake: metadata resolves to None, not the CustomField.
        test_text_field: Annotated[str | None, None] = None

    state = _platform_state()
    bug = SelfShadowBug(test_text_field="boom")
    with pytest.raises(ConfigurationError) as e:
        build_fields_payload(bug, state)
    message = str(e.value)
    assert "resolves to None" in message
    assert "Rename the" in message
    assert "TestTextField" in message


def test_insert_payload_includes_project_and_issuetype():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="alice", severity="S1")
    body = build_insert_payload(bug, state, project_key="SEC")
    assert body["fields"]["project"] == {"key": "SEC"}
    assert body["fields"]["issuetype"] == {"id": "10010"}


def test_insert_payload_strips_reporter():
    """Jira Cloud sets the reporter from the caller's identity at create and
    rejects an explicit one ("Field 'reporter' cannot be set...", live-tenant
    verified) even when the field is on the create screen. Inserts therefore
    strip it — but hydration fills reporter on read, and UPDATE payloads
    still accept reporter reassignment."""
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="5b10ac8b86e24b0016d46e0f", severity="S1")
    body = build_insert_payload(bug, state, project_key="SEC")
    assert "reporter" not in body["fields"]
    # The attribute survives on the instance (hydration path fills it on read):
    assert bug.reporter == "5b10ac8b86e24b0016d46e0f"
    # Update payloads keep it: PUT /issue accepts reporter reassignment.
    body = build_update_payload(bug, state, dirty={"reporter"})
    assert body["fields"]["reporter"] == {"accountId": "5b10ac8b86e24b0016d46e0f"}


class _CreatorIT(IssueType):
    __alias__ = "creator_it"
    summary: str
    creator: str | None = None


def test_insert_payload_strips_creator():
    """Jira Cloud derives creator from the caller's identity and rejects an
    explicit one — same error class as reporter (live-verified 2026-12-12,
    scripts/probe_write_traps.py: "Field 'creator' cannot be set...")."""
    state = _platform_state()
    instance = _CreatorIT(summary="x", creator="5b10ac8b86e24b0016d46e0f")
    state.issuetypes["creator_it"] = SimpleMapping(id="10099")
    body = build_insert_payload(instance, state, project_key="SEC")
    assert "creator" not in body["fields"]
    # The attribute survives for hydration:
    assert instance.creator == "5b10ac8b86e24b0016d46e0f"


def test_update_payload_strips_creator():
    """creator is not in editmeta either (not editable via PUT), so unlike
    reporter there is NO update path that accepts it — the strip applies to
    both write paths."""
    state = _platform_state()
    state.issuetypes["creator_it"] = SimpleMapping(id="10099")
    instance = _CreatorIT(summary="x", creator="5b10ac8b86e24b0016d46e0f")
    body = build_update_payload(instance, state, dirty={"creator"})
    assert "creator" not in body["fields"]


def test_update_payload_status_raises_with_transition_hint():
    """status is transition-only: editmeta does not list it and a PUT with
    status 400s. A manually-assigned status attr (transition() re-baselines
    the dirty tracker, so a dirty status is always deliberate) raises at
    build time pointing at session.transition()."""
    from stint.exceptions import ConfigurationError

    class StatusIT(IssueType):
        __alias__ = "status_it"
        summary: str
        status: str | None = None

    state = _platform_state()
    state.issuetypes["status_it"] = SimpleMapping(id="10098")
    instance = StatusIT(summary="x", status="Done")
    with pytest.raises(ConfigurationError) as e:
        build_update_payload(instance, state, dirty={"status"})
    assert "session.transition" in str(e.value)
    # Other dirty fields still build normally.
    instance2 = StatusIT(summary="x")
    body = build_update_payload(instance2, state, dirty={"summary"})
    assert body["fields"]["summary"] == "x"


def test_update_payload_only_dirty_fields():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="alice", severity="S2")
    body = build_update_payload(bug, state, dirty={"severity"})
    assert set(body["fields"]) == {"customfield_10044"}


# ── Explicit None-clearing on update ─────────────────────────────────
def test_update_payload_emits_null_for_deliberate_clear():
    """Dirty-tracked None is a deliberate clear: the update path emits null
    for optional fields rather than silently dropping them (B4)."""
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="alice", severity="S1", assignee="acc-1")
    bug.assignee = None
    body = build_update_payload(bug, state, dirty={"assignee"})
    assert body["fields"] == {"assignee": None}


def test_update_payload_null_for_optional_custom_field_clear():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    state.custom_fields["bug_root_cause"] = CustomFieldMapping(
        id="customfield_10045",
    )
    bug = p.Bug(summary="x", reporter="alice", severity="S1", root_cause="cache")
    bug.root_cause = None
    body = build_update_payload(bug, state, dirty={"root_cause"})
    assert body["fields"] == {"customfield_10045": None}


# ── Project inference / __projects__ linkage ─────────────────────────
def test_project_meta_sets_projects_on_issuetype():
    import examples.company_managed.platform_schema as p

    assert "SEC" in p.Bug.__projects__


# ── Typed system fields: duedate and parent (#45) ────────────────────
def _workitem_model():
    """Local model declaring the typed system fields (the example fixture
    doesn't declare them, and Pydantic rejects unknown kwargs)."""
    from datetime import date

    import examples.company_managed.platform_schema as p

    class WorkItem(p.IssueType):
        __alias__ = "workitem"
        summary: str
        duedate: date | None = None
        parent: str | None = None

    return WorkItem


def _workitem_state() -> StateFile:
    state = _platform_state()
    state.issuetypes["workitem"] = SimpleMapping(id="10012")
    return state


def test_insert_payload_sends_duedate_datetime_as_date():
    """Jira's duedate is a date. A datetime value must emit YYYY-MM-DD,
    not an ISO timestamp.
    """
    from datetime import UTC, datetime

    import examples.company_managed.platform_schema as p

    class WorkItem(p.IssueType):
        __alias__ = "workitem"
        summary: str
        duedate: datetime | None = None

    state = _workitem_state()
    item = WorkItem(summary="x", duedate=datetime(2026, 12, 1, 15, 30, tzinfo=UTC))
    body = build_insert_payload(item, state, project_key="SEC")
    assert body["fields"]["duedate"] == "2026-12-01"


def test_datetime_writes_are_utc_normalized_jira_format():
    """DateTime writes must be timezone-aware Jira wire format:
    ``YYYY-MM-DDTHH:MM:SS.sss+0000``. Naive values are treated as UTC;
    aware non-UTC values convert to UTC.
    """
    from datetime import UTC, datetime, timedelta, timezone

    import examples.company_managed.platform_schema as p

    due_cf = CustomField(alias="due_at", name="Due At", type=DateTimeField)

    class Timed(p.IssueType):
        __alias__ = "timed"
        summary: str
        due_at: Annotated[datetime | None, due_cf] = None

    state = _platform_state()
    state.custom_fields["due_at"] = CustomFieldMapping(id="customfield_10050")
    state.issuetypes["timed"] = SimpleMapping(id="10013")

    utc = Timed(summary="x", due_at=datetime(2026, 1, 2, 3, 4, 5, 123000, tzinfo=UTC))
    assert build_insert_payload(utc, state, project_key="SEC")["fields"]["customfield_10050"] == (
        "2026-01-02T03:04:05.123+0000"
    )

    naive = Timed(summary="x", due_at=datetime(2026, 1, 2, 3, 4, 5))
    assert build_insert_payload(naive, state, project_key="SEC")["fields"]["customfield_10050"] == (
        "2026-01-02T03:04:05.000+0000"
    )

    pacific = timezone(timedelta(hours=-8))
    local = Timed(summary="x", due_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=pacific))
    assert build_insert_payload(local, state, project_key="SEC")["fields"]["customfield_10050"] == (
        "2026-01-02T11:04:05.000+0000"
    )


def test_insert_payload_sends_duedate_isoformat():
    """`duedate: date | None` needs no code: the generic system-field
    passthrough already emits YYYY-MM-DD (regression coverage for the
    documented behavior)."""
    from datetime import date

    model = _workitem_model()
    state = _workitem_state()
    item = model(summary="x", duedate=date(2026, 12, 1))
    body = build_insert_payload(item, state, project_key="SEC")
    assert body["fields"]["duedate"] == "2026-12-01"


def test_update_payload_clears_duedate_with_null():
    from datetime import date

    model = _workitem_model()
    state = _workitem_state()
    item = model(summary="x", duedate=date(2026, 12, 1), key="PLAT-1")
    item.duedate = None
    body = build_update_payload(item, state, dirty={"duedate"})
    assert body["fields"] == {"duedate": None}


def test_hydrate_coerces_duedate_string_to_date():
    from datetime import date

    model = _workitem_model()
    item = hydrate(model, {"key": "PLAT-1", "fields": {"summary": "x", "duedate": "2026-12-01"}}, _workitem_state())
    assert item.duedate == date(2026, 12, 1)


def test_insert_payload_wraps_parent_key():
    """parent must be an object with a key (Cloud and DC), not a bare string."""
    model = _workitem_model()
    state = _workitem_state()
    item = model(summary="x", parent="PLAT-9")
    body = build_insert_payload(item, state, project_key="SEC")
    assert body["fields"]["parent"] == {"key": "PLAT-9"}


def test_update_payload_wraps_parent_key():
    """Moving a sub-task to a new parent goes through the same PUT shape."""
    model = _workitem_model()
    state = _workitem_state()
    item = model(summary="x", parent="PLAT-1", key="PLAT-2")
    item.parent = "PLAT-10"
    body = build_update_payload(item, state, dirty={"parent"})
    assert body["fields"] == {"parent": {"key": "PLAT-10"}}


def test_hydrate_extracts_parent_key_from_object():
    model = _workitem_model()
    item = hydrate(
        model,
        {
            "key": "PLAT-2",
            "fields": {"summary": "x", "parent": {"id": "10001", "key": "PLAT-9", "fields": {"summary": "u"}}},
        },
        _workitem_state(),
    )
    assert item.parent == "PLAT-9"


def test_subtask_insert_without_parent_raises_before_request():
    """A type declared __subtask__ = True needs a parent on insert; the
    guard fires in the payload builder, before any request is sent."""
    model = _workitem_model()

    class FollowUp(model):
        __alias__ = "followup"
        __subtask__ = True

    state = _workitem_state()
    state.issuetypes["followup"] = SimpleMapping(id="10011")
    subtask = FollowUp(summary="x")
    with pytest.raises(ConfigurationError) as e:
        build_insert_payload(subtask, state, project_key="SEC")
    message = str(e.value)
    assert "parent" in message
    assert "__subtask__" in message


def test_subtask_insert_with_parent_passes_guard():
    model = _workitem_model()

    class FollowUp(model):
        __alias__ = "followup"
        __subtask__ = True

    state = _workitem_state()
    state.issuetypes["followup"] = SimpleMapping(id="10011")
    subtask = FollowUp(summary="x", parent="PLAT-9")
    body = build_insert_payload(subtask, state, project_key="SEC")
    assert body["fields"]["parent"] == {"key": "PLAT-9"}


def test_non_subtask_type_has_no_parent_guard():
    """The default is False: a model without __subtask__ treats parent as an
    ordinary optional field and a parentless insert is not blocked."""
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    bug = p.Bug(summary="x", reporter="alice", severity="S1")
    assert p.Bug.__subtask__ is False
    body = build_insert_payload(bug, state, project_key="SEC")
    assert "parent" not in body["fields"]


@pytest.mark.asyncio
@respx.mock
async def test_subtask_guard_surfaces_through_partial_commit():
    """The parentless-subtask guard raises inside the payload builder, which
    session.commit() wraps per-instance — callers see PartialCommitError
    carrying a ConfigurationError that names parent (the live-smoke
    contract). No issue POST may leave the process."""
    model = _workitem_model()
    state = _workitem_state()

    class FollowUp(model):
        __alias__ = "followup"
        __subtask__ = True

    state.issuetypes["followup"] = SimpleMapping(id="10011")

    engine = _cloud_engine()
    session = AsyncSession(engine, state)
    session.add(FollowUp(summary="x"), project="SEC")
    with pytest.raises(PartialCommitError) as exc_info:
        await session.commit()
    failed = [r for r in exc_info.value.results if not r.success]
    assert len(failed) == 1
    err = failed[0].error
    assert isinstance(err, ConfigurationError)
    assert "parent" in str(err)
    assert "__subtask__" in str(err)


# ── add / delete plumbing (no commit) ────────────────────────────────
def test_add_rejects_instance_with_existing_key():
    import examples.company_managed.platform_schema as p

    engine = _cloud_engine()
    session = AsyncSession(engine, _platform_state())
    bug = p.Bug(key="PLAT-1", summary="x", reporter="a", severity="S1")
    with pytest.raises(ConfigurationError) as e:
        session.add(bug)
    assert "already has key" in str(e.value)


def test_add_with_explicit_project_overrides_inferred():
    import examples.company_managed.platform_schema as p

    engine = _cloud_engine()
    session = AsyncSession(engine, _platform_state())
    bug = p.Bug(summary="x", reporter="a", severity="S1")
    session.add(bug, project="SEC")
    assert len(session._pending_inserts) == 1
    assert session._pending_inserts[0][1] == "SEC"


def test_delete_requires_key():
    import examples.company_managed.platform_schema as p

    engine = _cloud_engine()
    session = AsyncSession(engine, _platform_state())
    bug = p.Bug(summary="x", reporter="a", severity="S1")
    with pytest.raises(ConfigurationError):
        session.delete(bug)


# ── End-to-end: insert ──────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_commit_insert_posts_issue_and_sets_key():
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue").mock(
        return_value=httpx.Response(
            201,
            json={"id": "issue-1", "key": "PLAT-7"},
        )
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-7").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    bug = p.Bug(summary="boom", reporter="alice", severity="S1")
    async with AsyncSession(engine, state) as session:
        try:
            session.add(bug)
            results = await session.commit()
        finally:
            await engine.close()

    assert results[0].operation == "insert"
    assert results[0].success
    assert bug.key == "PLAT-7"  # mutated in place
    # The instance is now identity-cached:
    assert session._identity[(p.Bug, "PLAT-7")] is bug


@pytest.mark.asyncio
@respx.mock
async def test_commit_insert_puts_reporter_dropped_on_create():
    """Create strips reporter, so the insert baseline must not record it as
    written. The same commit then PUTs the reporter the caller set.
    """
    import json

    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "issue-1", "key": "PLAT-7"}))
    captured_put: list[dict] = []

    def _record(request):
        captured_put.append(json.loads(request.content))
        return httpx.Response(204)

    put = respx.put(f"{CLOUD_ROOT}/issue/PLAT-7").mock(side_effect=_record)

    engine = _cloud_engine()
    bug = p.Bug(summary="boom", reporter="alice", severity="S1")
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(bug)
            results = await session.commit()
        finally:
            await engine.close()

    assert [r.operation for r in results] == ["insert", "update"]
    assert all(r.success for r in results)
    assert put.call_count == 1
    assert captured_put[0]["fields"] == {"reporter": {"accountId": "alice"}}


@pytest.mark.asyncio
@respx.mock
async def test_commit_insert_without_reporter_does_not_put():
    """An insert that left reporter unset has nothing to PUT after create."""
    respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "issue-1", "key": "PLAT-7"}))
    put = respx.put(f"{CLOUD_ROOT}/issue/PLAT-7").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    state.issuetypes["watch_cov"] = SimpleMapping(id="10010")
    state.projects["PLAT"] = ProjectMapping(id="p", key="PLAT")

    class WatchTicket(IssueType):
        __alias__ = "watch_cov"
        summary: str

    ticket = WatchTicket(summary="boom")
    async with AsyncSession(engine, state) as session:
        try:
            session.add(ticket, project="PLAT")
            results = await session.commit()
        finally:
            await engine.close()

    assert [r.operation for r in results] == ["insert"]
    assert put.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_commit_insert_optional_reporter_none_does_not_put():
    """A model that declares reporter but leaves it None has nothing to PUT."""
    respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "issue-1", "key": "PLAT-7"}))
    put = respx.put(f"{CLOUD_ROOT}/issue/PLAT-7").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    state.issuetypes["optional_reporter"] = SimpleMapping(id="10011")
    state.projects["PLAT"] = ProjectMapping(id="p", key="PLAT")

    class OptionalReporter(IssueType):
        __alias__ = "optional_reporter"
        summary: str
        reporter: str | None = None

    ticket = OptionalReporter(summary="boom")
    async with AsyncSession(engine, state) as session:
        try:
            session.add(ticket, project="PLAT")
            results = await session.commit()
        finally:
            await engine.close()

    assert [r.operation for r in results] == ["insert"]
    assert put.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_commit_after_insert_reporter_put_is_clean():
    """Once the follow-up reporter PUT succeeds, a second commit is a no-op."""
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "issue-1", "key": "PLAT-7"}))
    put = respx.put(f"{CLOUD_ROOT}/issue/PLAT-7").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    bug = p.Bug(summary="boom", reporter="alice", severity="S1")
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(bug)
            await session.commit()
            results = await session.commit()
        finally:
            await engine.close()

    assert put.call_count == 1
    assert results == []


@pytest.mark.asyncio
@respx.mock
async def test_commit_insert_cloud_uses_adf_description():
    import examples.company_managed.platform_schema as p

    captured: list[dict] = []

    def _record(request):
        import json

        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"id": "i", "key": "PLAT-1"})

    respx.post(f"{CLOUD_ROOT}/issue").mock(side_effect=_record)
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    bug = p.Bug(
        summary="x",
        reporter="acc-1",
        severity="S1",
        description="hello world",
    )
    async with AsyncSession(engine, state) as session:
        try:
            session.add(bug)
            await session.commit()
        finally:
            await engine.close()

    assert captured[0]["fields"]["description"]["type"] == "doc"
    # reporter is stripped from inserts (Jira sets it from the caller identity):
    assert "reporter" not in captured[0]["fields"]


# ── End-to-end: update via dirty tracking ────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_dirty_tracking_emits_minimal_put():
    """Hydrate via get(), mutate one field, commit → PUT with only that field."""
    import json

    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "old",
                    "reporter": {"name": "alice"},
                    "customfield_10044": {"value": "S1"},
                },
            },
        )
    )

    captured_body: list[dict] = []

    def _record(request):
        captured_body.append(json.loads(request.content))
        return httpx.Response(204)

    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(side_effect=_record)

    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        try:
            bug = await session.get(p.Bug, "PLAT-1")
            assert bug is not None
            bug.severity = "S3"
            await session.commit()
        finally:
            await engine.close()

    # Only the dirty field appears in the PUT body.
    assert captured_body[0]["fields"] == {"customfield_10044": {"value": "S3"}}


@pytest.mark.asyncio
@respx.mock
async def test_dirty_none_assignment_puts_null_to_clear():
    """Setting an optional field to None on a hydrated instance must PUT a
    null once (clearing the field server-side), not skip the field and
    silently report success while losing the change (B4)."""
    import json

    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "x",
                    "reporter": {"accountId": "acc-1"},
                    "assignee": {"accountId": "acc-2"},
                    "customfield_10044": {"value": "S1"},
                },
            },
        )
    )
    captured_body: list[dict] = []

    def _record(request):
        captured_body.append(json.loads(request.content))
        return httpx.Response(204)

    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(side_effect=_record)

    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        try:
            bug = await session.get(p.Bug, "PLAT-1")
            assert bug is not None
            bug.assignee = None
            await session.commit()
        finally:
            await engine.close()

    assert captured_body[0]["fields"] == {"assignee": None}


@pytest.mark.asyncio
@respx.mock
async def test_no_dirty_changes_means_no_put():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "x",
                    "reporter": {"name": "alice"},
                    "customfield_10044": {"value": "S1"},
                },
            },
        )
    )
    # No PUT mock — if commit fires one, respx raises.

    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        try:
            await session.get(p.Bug, "PLAT-1")  # hydrate, no mutation
            results = await session.commit()
        finally:
            await engine.close()
    # No update operation recorded (only the GET happened):
    assert results == []


# ── End-to-end: delete ───────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_commit_delete_calls_dialect():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "x",
                    "bug_severity": {"value": "S1"},
                    "reporter": {"name": "alice"},
                    "customfield_10044": {"value": "S1"},
                },
            },
        )
    )
    respx.delete(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        try:
            bug = await session.get(p.Bug, "PLAT-1")
            assert bug is not None
            session.delete(bug)
            results = await session.commit()
        finally:
            await engine.close()
    assert results[-1].operation == "delete"
    assert results[-1].success
    assert (p.Bug, "PLAT-1") not in session._identity


def test_hydrate_description_from_adf():
    # ADF payload for description
    issue = {
        "key": "PLAT-1",
        "fields": {
            "summary": "x",
            "reporter": {"name": "alice"},
            "description": {
                "type": "doc",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "hello world"},
                        ],
                    }
                ],
            },
        },
    }
    bug = hydrate(p.Foo, issue, _platform_state())
    assert bug.description == "hello world"


@pytest.mark.asyncio
@respx.mock
async def test_session_get_raw_returns_untouched_json():
    """session.get_raw returns the untouched issue JSON — escape hatch for
    the raw ADF behind description/environment (GH #81)."""
    raw_issue = {
        "key": "TEST-1",
        "fields": {
            "summary": "x",
            "description": {
                "type": "doc",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "raw"}]}],
            },
        },
    }
    respx.get(f"{CLOUD_ROOT}/issue/TEST-1").mock(return_value=httpx.Response(200, json=raw_issue))
    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        raw = await session.get_raw("TEST-1")
        assert raw == raw_issue
        assert raw["fields"]["description"]["content"][0]["content"][0]["text"] == "raw"


# ── TextArea custom fields: ADF on Cloud ─────────────────────────────
# The module-level declaration carries the `_cf` suffix per the schema
# convention; the attribute name itself must not collide with it.
doc_notes_cf = CustomField(alias="doc_notes", name="Notes", type=TextAreaField)


class Doc(IssueType):
    __alias__ = "doc"
    __display_name__ = "Doc"

    summary: str
    notes: Annotated[str | None, doc_notes_cf] = None


def _textarea_state() -> StateFile:
    state = _platform_state()
    state.custom_fields["doc_notes"] = CustomFieldMapping(id="customfield_10050")
    return state


def test_payload_textarea_wrapped_in_adf():
    """A bare string in a multi-line text custom field 400s "Operation value
    must be an Atlassian Document"; it takes ADF, the same way the system
    description does (live tenant, 2026-11)."""
    doc = Doc(summary="x", notes="line one\n\nline two")
    fields = build_fields_payload(doc, _textarea_state())
    assert fields["customfield_10050"]["type"] == "doc"
    assert len(fields["customfield_10050"]["content"]) == 2


def test_payload_textarea_passes_raw_adf_through():
    """A value already shaped as ADF is sent as-is, like dict comment bodies."""
    doc = Doc.model_construct(summary="x", notes={"type": "doc", "version": 1, "content": []})
    fields = build_fields_payload(doc, _textarea_state())
    assert fields["customfield_10050"] == {"type": "doc", "version": 1, "content": []}


def test_hydrate_textarea_parses_adf_back_to_plain_text():
    """Cloud answers the stored ADF document; rendering it back to plain text
    keeps a read-modify-write from flapping the field dirty."""
    issue = {
        "key": "PLAT-1",
        "fields": {
            "summary": "x",
            "customfield_10050": {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "first"}]},
                    {"type": "paragraph", "content": [{"type": "text", "text": "second"}]},
                ],
            },
        },
    }
    doc = hydrate(Doc, issue, _textarea_state())
    assert doc.notes == "first\n\nsecond"


def test_hydrate_textarea_keeps_plain_string():
    """v2 / Data Center sends the bare string; it passes through unchanged."""
    issue = {"key": "PLAT-1", "fields": {"summary": "x", "customfield_10050": "plain"}}
    doc = hydrate(Doc, issue, _textarea_state())
    assert doc.notes == "plain"


# ── Mixed success/failure raises PartialCommitError ──────────────────
@pytest.mark.asyncio
@respx.mock
async def test_partial_commit_error_on_mixed_results():
    """First insert succeeds, second fails 400. Exception carries both results."""
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(
        return_value=httpx.Response(
            201,
            json={
                "issues": [{"id": "i1", "key": "PLAT-1"}],
                "errors": [
                    {
                        "status": 400,
                        "elementErrors": {"errorMessages": ["bad input"], "errors": {}},
                        "failedElementNumber": 1,
                    }
                ],
            },
        )
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        try:
            session.add(p.Bug(summary="ok", reporter="a", severity="S1"))
            session.add(p.Bug(summary="bad", reporter="a", severity="S1"))
            with pytest.raises(PartialCommitError) as e:
                await session.commit()
        finally:
            await engine.close()

    assert [r.operation for r in e.value.successes] == ["insert", "update"]
    assert len(e.value.failures) == 1
    # First successful insert kept its key:
    assert e.value.successes[0].instance.key == "PLAT-1"
    # Second instance never got a key:
    assert e.value.failures[0].instance.key is None
    assert "bad input" in str(e.value.failures[0].error) or "400" in str(e.value.failures[0].error)


@pytest.mark.asyncio
@respx.mock
async def test_partial_commit_retry_inserts_only_the_failed_instance():
    """A successful insert leaves the pending list. Retrying after a mixed
    commit must not POST the instance that already has a key.
    """
    import examples.company_managed.platform_schema as p

    bulk = respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(
        return_value=httpx.Response(
            201,
            json={
                "issues": [{"id": "i1", "key": "PLAT-1"}],
                "errors": [
                    {
                        "status": 400,
                        "elementErrors": {"errorMessages": ["bad input"], "errors": {}},
                        "failedElementNumber": 1,
                    }
                ],
            },
        )
    )
    posts = respx.post(f"{CLOUD_ROOT}/issue").mock(
        return_value=httpx.Response(201, json={"id": "i2", "key": "PLAT-2"}),
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-2").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    ok = p.Bug(summary="ok", reporter="a", severity="S1")
    bad = p.Bug(summary="bad", reporter="a", severity="S1")
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(ok)
            session.add(bad)
            with pytest.raises(PartialCommitError):
                await session.commit()
            results = await session.commit()
        finally:
            await engine.close()

    assert bulk.call_count == 1
    assert posts.call_count == 1
    assert results[0].success
    assert ok.key == "PLAT-1"
    assert bad.key == "PLAT-2"


def test_partial_commit_error_with_no_failures_does_not_crash():
    """Constructing the exception with an all-success (or empty) result list
    must not raise IndexError from the message formatting — the IndexError
    would mask the caller's actual error (L5)."""
    from stint.exceptions import PartialCommitError

    err = PartialCommitError(results=[])
    assert not err.failures
    assert not err.successes
    assert "0 failed" in str(err)


@pytest.mark.asyncio
@respx.mock
async def test_commit_retries_failed_insert_after_partial_commit():
    """A failed insert stays pending. The next commit retries it instead of
    dropping the instance.
    """
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue").mock(
        side_effect=[
            httpx.Response(400, json={"errorMessages": ["bad input"]}),
            httpx.Response(201, json={"id": "i1", "key": "PLAT-1"}),
        ]
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    bug = p.Bug(summary="retry me", reporter="a", severity="S1")
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(bug)
            with pytest.raises(PartialCommitError):
                await session.commit()
            results = await session.commit()
        finally:
            await engine.close()

    assert results[0].success
    assert bug.key == "PLAT-1"


@pytest.mark.asyncio
@respx.mock
async def test_commit_retries_failed_delete_after_partial_commit():
    """A failed delete stays pending. The next commit retries the DELETE."""
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "x",
                    "reporter": {"name": "alice"},
                    "customfield_10044": {"value": "S1"},
                },
            },
        )
    )
    respx.delete(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        side_effect=[
            httpx.Response(400, json={"errorMessages": ["busy"]}),
            httpx.Response(204),
        ]
    )

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            bug = await session.get(p.Bug, "PLAT-1")
            assert bug is not None
            session.delete(bug)
            with pytest.raises(PartialCommitError):
                await session.commit()
            results = await session.commit()
        finally:
            await engine.close()

    assert results[-1].operation == "delete"
    assert results[-1].success


@pytest.mark.asyncio
@respx.mock
async def test_commit_skips_update_when_instance_is_pending_delete():
    """Mutating an issue and then deleting it should DELETE only. A PUT of
    the dirty fields is wasted work on an issue that is about to disappear.
    """
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "old",
                    "reporter": {"name": "alice"},
                    "customfield_10044": {"value": "S1"},
                },
            },
        )
    )
    put = respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))
    respx.delete(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            bug = await session.get(p.Bug, "PLAT-1")
            assert bug is not None
            bug.severity = "S3"
            session.delete(bug)
            results = await session.commit()
        finally:
            await engine.close()

    assert put.call_count == 0
    assert [r.operation for r in results] == ["delete"]
    assert results[0].success


# ── Commit clears pending queues ─────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_commit_clears_pending_inserts_and_deletes():
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue").mock(
        return_value=httpx.Response(
            201,
            json={"id": "i", "key": "PLAT-1"},
        )
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    state = _platform_state()
    async with AsyncSession(engine, state) as session:
        try:
            session.add(p.Bug(summary="x", reporter="a", severity="S1"))
            await session.commit()
        finally:
            await engine.close()
    assert session._pending_inserts == []
    assert session._pending_deletes == []


# ── timetracking system field (GH #80) ────────────────────────────────


class TrackingIT(IssueType):
    __alias__ = "tracking_it"
    summary: str
    time_tracking: TimeTracking | None = None


def test_payload_timetracking_emits_estimate_object():
    instance = TrackingIT(summary="x", time_tracking=TimeTracking(original_estimate="30m"))
    fields = build_fields_payload(instance, _platform_state())
    assert fields["timetracking"] == {"originalEstimate": "30m"}


def test_payload_timetracking_both_fields_and_clear():
    both = TrackingIT(summary="x", time_tracking=TimeTracking(original_estimate="1h", remaining_estimate="30m"))
    fields = build_fields_payload(both, _platform_state())
    assert fields["timetracking"] == {"originalEstimate": "1h", "remainingEstimate": "30m"}

    # Deliberate clear (dirty None on update): {} — Jira rejects null
    # ("Time tracking is required", live-verified).
    cleared = TrackingIT.model_construct(summary="x", time_tracking=None)
    fields = build_update_payload(cleared, _platform_state(), dirty={"time_tracking"})
    assert fields["fields"]["timetracking"] == {}


def test_hydrate_timetracking():
    issue = {
        "key": "PLAT-1",
        "fields": {
            "summary": "x",
            "timetracking": {
                "originalEstimate": "30m",
                "remainingEstimate": "30m",
                "originalEstimateSeconds": 1800,
                "remainingEstimateSeconds": 1800,
            },
        },
    }
    back = hydrate(TrackingIT, issue, _platform_state())
    assert back.time_tracking == TimeTracking(original_estimate="30m", remaining_estimate="30m")

    # {} = nothing set -> None (keeps read-modify-write baselines stable)
    empty = {"key": "PLAT-1", "fields": {"summary": "x", "timetracking": {}}}
    back = hydrate(TrackingIT, empty, _platform_state())
    assert back.time_tracking is None
