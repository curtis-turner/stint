"""M5 data plane (reads): expression AST, JQL compile, session, identity map."""

import sys
from typing import Annotated, Literal

import httpx
import pytest
import respx

from stint import (
    AsyncSession,
    CustomField,
    PATAuth,
    StateFile,
    create_engine,
    not_,
    or_,
    select,
)
from stint.engine import Engine
from stint.exceptions import ConfigurationError
from stint.registry import registry
from stint.state.file import CustomFieldMapping

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    registry.reset()
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _cloud_engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _platform_state() -> StateFile:
    """A state file matching the platform example's schema."""
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity"] = CustomFieldMapping(
        id="customfield_10042",
        options={"S1": "100", "S2": "101", "S3": "102", "S4": "103"},
    )
    state.custom_fields["bug_root_cause"] = CustomFieldMapping(
        id="customfield_10043",
    )
    return state


# ── Column access ────────────────────────────────────────────────────
def test_bug_c_severity_returns_column():
    import examples.company_managed.platform_schema as p

    col = p.Bug.c.severity
    assert col.attr_name == "severity"
    assert col.cf_alias == "bug_severity"


def test_bug_c_summary_is_system_field():
    import examples.company_managed.platform_schema as p

    col = p.Bug.c.summary
    assert col.attr_name == "summary"
    assert col.cf_alias is None


def test_bug_c_unknown_attr_raises():
    import examples.company_managed.platform_schema as p

    with pytest.raises(AttributeError) as e:
        _ = p.Bug.c.does_not_exist
    assert "Known fields" in str(e.value)


# ── JQL compile ──────────────────────────────────────────────────────
def test_compile_eq_on_custom_field_resolves_to_cf_notation():
    import examples.company_managed.platform_schema as p

    stmt = select(p.Bug).where(p.Bug.c.severity == "S1")
    jql = stmt.compile(_platform_state())
    assert jql == 'cf[10042] = "S1"'


def test_compile_eq_on_text_system_field_rewrites_to_contains():
    """summary/description/environment are text fields in JQL: `=` is
    "not supported by the field" (live 2026-12-11), so `=` rewrites to `~`."""
    import examples.company_managed.platform_schema as p

    stmt = select(p.Bug).where(p.Bug.c.summary == "boom")
    assert stmt.compile(_platform_state()) == 'summary ~ "boom"'
    assert p.Bug.c.summary.contains("boom").compile(_platform_state()) == 'summary ~ "boom"'


def test_compile_multiple_filters_and_joined():
    import examples.company_managed.platform_schema as p

    stmt = select(p.Bug).where(
        p.Bug.c.severity == "S1",
        p.Bug.c.reporter == "jdoe",
    )
    jql = stmt.compile(_platform_state())
    assert jql == '(cf[10042] = "S1" AND reporter = "jdoe")'


def test_compile_or_and_not():
    import examples.company_managed.platform_schema as p

    expr = or_(
        p.Bug.c.severity == "S1",
        p.Bug.c.severity == "S2",
    )
    stmt = select(p.Bug).where(not_(expr))
    jql = stmt.compile(_platform_state())
    assert jql == 'NOT ((cf[10042] = "S1" OR cf[10042] = "S2"))'


def test_compile_in_operator():
    import examples.company_managed.platform_schema as p

    stmt = select(p.Bug).where(p.Bug.c.severity.in_(["S1", "S2"]))
    jql = stmt.compile(_platform_state())
    assert jql == 'cf[10042] in ("S1", "S2")'


def test_compile_contains_substring():
    import examples.company_managed.platform_schema as p

    stmt = select(p.Bug).where(p.Bug.c.summary.contains("login"))
    assert stmt.compile(_platform_state()) == 'summary ~ "login"'


def test_compile_is_null():
    import examples.company_managed.platform_schema as p

    stmt = select(p.Bug).where(p.Bug.c.assignee.is_null())
    assert stmt.compile(_platform_state()) == "assignee is EMPTY"


def test_compile_none_comparison_uses_empty():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    assert select(p.Bug).where(p.Bug.c.assignee == None).compile(state) == "assignee is EMPTY"  # noqa: E711
    assert select(p.Bug).where(p.Bug.c.assignee != None).compile(state) == "assignee is not EMPTY"  # noqa: E711
    assert select(p.Bug).where(p.Bug.c.summary == None).compile(state) == "summary is EMPTY"  # noqa: E711
    assert select(p.Bug).where(p.Bug.c.summary != None).compile(state) == "summary is not EMPTY"  # noqa: E711


def test_compile_datetime_uses_jql_minute_format():
    """Jira JQL rejects Python's ``str(datetime)`` (seconds and offset).
    Literals must be ``yyyy/MM/dd HH:mm``.
    """
    from datetime import UTC, date, datetime

    import examples.company_managed.platform_schema as p

    state = _platform_state()
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert select(p.Bug).where(p.Bug.c.created > when).compile(state) == 'created > "2026/01/02 03:04"'
    naive = datetime(2026, 1, 2, 3, 4, 5)
    assert select(p.Bug).where(p.Bug.c.created >= naive).compile(state) == 'created >= "2026/01/02 03:04"'
    tracker = _typed_model()
    assert select(tracker).where(tracker.c.duedate < date(2026, 1, 2)).compile(_tracker_state()) == 'due < "2026-01-02"'


def test_compile_none_ordering_and_contains_raise():
    """Ordering against None and text ``contains(None)`` used to emit
    ``created > EMPTY`` / ``summary ~ EMPTY``, which Jira rejects.
    """
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    with pytest.raises(ConfigurationError, match="None"):
        select(p.Bug).where(p.Bug.c.created > None).compile(state)  # noqa: E711
    with pytest.raises(ConfigurationError, match="None"):
        select(p.Bug).where(p.Bug.c.created >= None).compile(state)  # noqa: E711
    with pytest.raises(ConfigurationError, match="None"):
        select(p.Bug).where(p.Bug.c.created < None).compile(state)  # noqa: E711
    with pytest.raises(ConfigurationError, match="None"):
        select(p.Bug).where(p.Bug.c.created <= None).compile(state)  # noqa: E711
    with pytest.raises(ConfigurationError, match="None"):
        select(p.Bug).where(p.Bug.c.summary.contains(None)).compile(state)  # ty: ignore[invalid-argument-type]


def test_compile_empty_in_raises():
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    with pytest.raises(ConfigurationError, match="at least one value"):
        select(p.Bug).where(p.Bug.c.severity.in_([])).compile(state)
    with pytest.raises(ConfigurationError, match="at least one value"):
        select(p.Bug).where(p.Bug.c.severity.not_in([])).compile(state)


def test_select_builders_return_independent_copies():
    """where/limit/order_by must not mutate a shared Select. Branching from
    one base query leaves the original and sibling queries unchanged.
    """
    import examples.company_managed.platform_schema as p

    state = _platform_state()
    base = select(p.Bug)
    s1 = base.where(p.Bug.c.severity == "S1")
    s2 = base.where(p.Bug.c.severity == "S2")
    assert base.compile(state) == "created is not EMPTY"
    assert s1.compile(state) == 'cf[10042] = "S1"'
    assert s2.compile(state) == 'cf[10042] = "S2"'

    limited = s1.limit(1)
    assert s1.limit_n is None
    assert limited.limit_n == 1

    ordered = s1.order_by(p.Bug.c.created, "DESC")
    assert s1.compile(state) == 'cf[10042] = "S1"'
    assert ordered.compile(state) == 'cf[10042] = "S1" ORDER BY created DESC'


def test_compile_order_by():
    import examples.company_managed.platform_schema as p

    stmt = (
        select(p.Bug)
        .where(p.Bug.c.severity == "S1")
        .order_by(
            p.Bug.c.created,
            "DESC",
        )
    )
    jql = stmt.compile(_platform_state())
    assert jql == 'cf[10042] = "S1" ORDER BY created DESC'


def test_compile_unmapped_custom_field_raises():
    """If state lacks the alias, compile errors with an actionable message."""
    import examples.company_managed.platform_schema as p

    state = StateFile(env="dev", jira_url=BASE)  # empty state
    stmt = select(p.Bug).where(p.Bug.c.severity == "S1")
    with pytest.raises(KeyError) as e:
        stmt.compile(state)
    assert "bug_severity" in str(e.value)
    assert "stint stamp" in str(e.value)


# ── System-field JQL names (live-verified 2026-12-11, scripts/probe_jql_names.py) ──
def _typed_model():
    """Ad-hoc model carrying the JQL-sensitive shapes: snake_case list
    fields, duedate, a cascading select, and text custom fields."""
    import examples.company_managed.platform_schema as p
    from stint.fields import (
        CascadingSelectField,
        ReadOnlyField,
        TextAreaField,
        TextField,
    )

    cascading_cf = CustomField(
        alias="location",
        name="Location",
        type=CascadingSelectField,
        options=["USA"],
        child_options={"USA": ["New York"]},
    )
    text_cf = CustomField(alias="short_note", name="Short Note", type=TextField)
    readonly_cf = CustomField(alias="external_ref", name="External Ref", type=ReadOnlyField)
    area_cf = CustomField(alias="long_note", name="Long Note", type=TextAreaField)

    class Tracker(p.IssueType):
        __alias__ = "tracker"
        summary: str
        duedate: str | None = None
        status_category: str | None = None
        fix_versions: list[str] = []
        components: list[str] = []
        affects_versions: list[str] = []
        location: Annotated[tuple[Literal["USA"], Literal["New York"] | None] | None, cascading_cf] = None
        short_note: Annotated[str | None, text_cf] = None
        external_ref: Annotated[str | None, readonly_cf] = None
        long_note: Annotated[str | None, area_cf] = None

    return Tracker


def _tracker_state() -> StateFile:
    state = _platform_state()
    for alias, num in (
        ("location", "10050"),
        ("short_note", "10051"),
        ("external_ref", "10052"),
        ("long_note", "10053"),
    ):
        state.custom_fields[alias] = CustomFieldMapping(id=f"customfield_{num}")
    return state


def test_compile_system_field_jql_names():
    """The snake_case attrs must compile to the JQL names Jira accepts:
    the raw spellings are invalid JQL ("Field 'fix_versions' does not
    exist", live); JQL is singular (fixVersion, component) and calls the
    Affects Versions object affectedVersion; due not duedate."""
    from stint.query import select

    tracker = _typed_model()
    state = _tracker_state()
    assert select(tracker).where(tracker.c.fix_versions == "1.0").compile(state) == 'fixVersion = "1.0"'
    assert (
        select(tracker).where(tracker.c.components.in_(["api", "web"])).compile(state) == 'component in ("api", "web")'
    )
    assert select(tracker).where(tracker.c.affects_versions == "2.0").compile(state) == 'affectedVersion = "2.0"'
    assert select(tracker).where(tracker.c.duedate < "2026/01/01").compile(state) == 'due < "2026/01/01"'
    assert select(tracker).where(tracker.c.status_category == "To Do").compile(state) == 'statusCategory = "To Do"'


def test_compile_timetracking_has_no_jql():
    """time_tracking has no direct JQL field; compiling raises instead of
    emitting `timetracking = ...` (which Jira answers "Field ... does not
    exist")."""
    import examples.company_managed.platform_schema as p
    from stint.exceptions import ConfigurationError
    from stint.query import select
    from stint.schema.issuetype import TimeTracking

    class Timed(p.IssueType):
        __alias__ = "timed"
        summary: str
        time_tracking: TimeTracking | None = None

    state = _tracker_state()
    with pytest.raises(ConfigurationError) as e:
        select(Timed).where(Timed.c.time_tracking.is_not_null()).compile(state)
    assert "no direct JQL equivalent" in str(e.value)


def test_compile_cascading_select_uses_cascade_option():
    """Cascading selects take IN/NOT IN with cascadeOption() only (JQL
    field reference + function reference): =/IS are rejected server-side,
    so ==/is_null rewrite. A bare string matches the parent tier; a pair
    matches parent+child."""
    from stint.query import select

    tracker = _typed_model()
    state = _tracker_state()
    assert (
        select(tracker).where(tracker.c.location == ("USA", "New York")).compile(state)
        == 'cf[10050] in cascadeOption("USA", "New York")'
    )
    assert select(tracker).where(tracker.c.location == "USA").compile(state) == 'cf[10050] in cascadeOption("USA")'
    assert (
        select(tracker).where(tracker.c.location != ("USA", "New York")).compile(state)
        == 'cf[10050] not in cascadeOption("USA", "New York")'
    )
    assert select(tracker).where(tracker.c.location.is_null()).compile(state) == "cf[10050] in cascadeOption(none)"
    assert (
        select(tracker).where(tracker.c.location.is_not_null()).compile(state) == "cf[10050] not in cascadeOption(none)"
    )


def test_compile_cascading_in_and_notin_or_and_and():
    """cascadeOption is single-valued: in_() OR-combines, not_in()
    AND-combines."""
    from stint.query import select

    tracker = _typed_model()
    state = _tracker_state()
    assert (
        select(tracker).where(tracker.c.location.in_(["USA", ("EU", "Berlin")])).compile(state)
        == '(cf[10050] in cascadeOption("USA") OR cf[10050] in cascadeOption("EU", "Berlin"))'
    )
    assert (
        select(tracker).where(tracker.c.location.not_in(["USA", "EU"])).compile(state)
        == '(cf[10050] not in cascadeOption("USA") AND cf[10050] not in cascadeOption("EU"))'
    )


def test_compile_cascading_unsupported_operator_raises():
    """Comparisons other than =/!=/in/not-in cannot be expressed as
    cascadeOption; raising beats emitting JQL Jira 400s."""
    from stint.exceptions import ConfigurationError
    from stint.query import select

    tracker = _typed_model()
    with pytest.raises(ConfigurationError):
        select(tracker).where(tracker.c.location < "USA").compile(_tracker_state())


def test_compile_cascading_bad_tuple_raises():
    from stint.exceptions import ConfigurationError
    from stint.query import select

    tracker = _typed_model()
    stmt = select(tracker).where(tracker.c.location == ("USA", "New York", "extra"))
    with pytest.raises(ConfigurationError):
        stmt.compile(_tracker_state())


def test_compile_text_custom_fields_rewrite_eq_and_in():
    """Text custom fields (Text/TextArea/ReadOnly) take ~ / !~ / IS only;
    `=` and in_() rewrite to contains instead of 400ing."""
    from stint.query import select

    tracker = _typed_model()
    state = _tracker_state()
    assert select(tracker).where(tracker.c.short_note == "crash").compile(state) == 'cf[10051] ~ "crash"'
    assert select(tracker).where(tracker.c.short_note != "crash").compile(state) == 'cf[10051] !~ "crash"'
    assert (
        select(tracker).where(tracker.c.short_note.in_(["crash", "hang"])).compile(state)
        == '(cf[10051] ~ "crash" OR cf[10051] ~ "hang")'
    )
    assert select(tracker).where(tracker.c.long_note.not_in(["flaky"])).compile(state) == '(cf[10053] !~ "flaky")'
    assert select(tracker).where(tracker.c.external_ref.contains("jira")).compile(state) == 'cf[10052] ~ "jira"'


def test_compile_select_style_custom_field_keeps_eq():
    """Non-text, non-cascading custom fields (select etc.) keep the
    operator the user wrote."""
    import examples.company_managed.platform_schema as p
    from stint.query import select

    assert select(p.Bug).where(p.Bug.c.severity == "S1").compile(_platform_state()) == 'cf[10042] = "S1"'


# ── End-to-end ────────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_session_get_by_key_hits_issue_endpoint():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-7").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-7",
                "fields": {
                    "summary": "specific bug",
                    "reporter": {"name": "alice"},
                    "customfield_10042": {"value": "S3"},
                },
            },
        )
    )

    state = _platform_state()
    engine = _cloud_engine()
    async with AsyncSession(engine, state) as session:
        try:
            bug = await session.get(p.Bug, "PLAT-7")
        finally:
            await engine.close()

    assert bug is not None
    assert bug.key == "PLAT-7"
    assert bug.severity == "S3"


@pytest.mark.asyncio
@respx.mock
async def test_session_get_returns_none_on_404():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/MISSING-1").mock(return_value=httpx.Response(404))
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            assert await session.get(p.Bug, "MISSING-1") is None
        finally:
            await engine.close()


# ── Identity map ─────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_identity_map_returns_same_instance():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "x",
                    "reporter": {"name": "alice"},
                    "customfield_10042": {"value": "S1"},
                },
            },
        )
    )

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            first = await session.get(p.Bug, "PLAT-1")
            second = await session.get(p.Bug, "PLAT-1")
        finally:
            await engine.close()
    assert first is second
    # And only ONE HTTP call (respx will record one match).
    assert respx.calls.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_get_fresh_bypasses_identity_and_refreshes_in_place():
    """``fresh=True`` must hit the server and update the cached instance.

    The demo's insert() read-back used the identity map, so it reported the
    just-created object even when Jira hid the issue (issue-level security:
    JQL empty, GET/PUT 404). A fresh read is the only proof of server state,
    and it must refresh in place so callers still holding the inserted
    instance can mutate and commit it.
    """
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "key": "PLAT-1",
                    "fields": {
                        "summary": "first",
                        "reporter": {"accountId": "acc-1"},
                        "customfield_10042": {"value": "S1"},
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "key": "PLAT-1",
                    "fields": {
                        "summary": "changed elsewhere",
                        "reporter": {"accountId": "acc-1"},
                        "customfield_10042": {"value": "S1"},
                    },
                },
            ),
        ]
    )

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            cached = await session.get(p.Bug, "PLAT-1")
            fresh = await session.get(p.Bug, "PLAT-1", fresh=True)
        finally:
            await engine.close()
    assert fresh is cached
    assert fresh is not None
    assert fresh.summary == "changed elsewhere"
    assert respx.calls.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_get_fresh_returns_none_when_server_hides_issue():
    """A create can succeed while the issue is unreadable to the same token;
    a fresh read must surface that as None instead of the identity cache."""
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(404))
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            cached = p.Bug(
                key="PLAT-1",
                summary="hidden",
                severity="S1",
                reporter="acc-1",
            )
            session._identity[(p.Bug, "PLAT-1")] = cached
            assert await session.get(p.Bug, "PLAT-1", fresh=True) is None
        finally:
            await engine.close()


@pytest.mark.asyncio
@respx.mock
async def test_scalars_then_get_reuses_identity():
    """Issue returned by scalars() is reused by subsequent .get()."""
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {
                        "key": "PLAT-1",
                        "fields": {
                            "summary": "s",
                            "reporter": {"accountId": "acc-1"},
                            "customfield_10042": {"value": "S1"},
                        },
                    }
                ],
            },
        )
    )
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            results = await session.scalars(
                select(p.Bug).where(p.Bug.c.severity == "S1"),
            )
            cached = await session.get(p.Bug, "PLAT-1")
        finally:
            await engine.close()
    assert results[0] is cached
    # Only the /search/jql call, no /issue/ call
    assert respx.calls.call_count == 1


# ── Cloud path ───────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_session_scalars_cloud_uses_search_jql():
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {
                        "key": "PLAT-1",
                        "fields": {
                            "summary": "cloud bug",
                            "reporter": {"accountId": "acc-1"},
                            "customfield_10042": {"value": "S1"},
                        },
                    },
                ],
            },
        )
    )

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            results = await session.scalars(
                select(p.Bug).where(p.Bug.c.severity == "S1"),
            )
        finally:
            await engine.close()

    assert results[0].reporter == "acc-1"  # Cloud → accountId


@pytest.mark.asyncio
@respx.mock
async def test_cloud_pagination_via_next_page_token():
    import examples.company_managed.platform_schema as p

    # First page returns nextPageToken, second page returns none.
    respx.post(f"{CLOUD_ROOT}/search/jql").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "issues": [
                        {
                            "key": "PLAT-1",
                            "fields": {
                                "summary": "p1",
                                "reporter": {"accountId": "a"},
                                "customfield_10042": {"value": "S1"},
                            },
                        }
                    ],
                    "nextPageToken": "tok-2",
                },
            ),
            httpx.Response(
                200,
                json={
                    "issues": [
                        {
                            "key": "PLAT-2",
                            "fields": {
                                "summary": "p2",
                                "reporter": {"accountId": "b"},
                                "customfield_10042": {"value": "S2"},
                            },
                        }
                    ],
                },
            ),
        ]
    )

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            results = await session.scalars(select(p.Bug))
        finally:
            await engine.close()
    assert [r.key for r in results] == ["PLAT-1", "PLAT-2"]


# ── limit truncates results before the next page is fetched ──────────
@pytest.mark.asyncio
@respx.mock
async def test_limit_truncates_results():
    import examples.company_managed.platform_schema as p

    # Page one advertises a nextPageToken, but limit(1) stops the generator
    # before the second page is ever requested.
    respx.post(f"{CLOUD_ROOT}/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {
                        "key": "PLAT-1",
                        "fields": {
                            "summary": "p1",
                            "reporter": {"accountId": "a"},
                            "customfield_10042": {"value": "S1"},
                        },
                    }
                ],
                "nextPageToken": "tok-2",
            },
        )
    )

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            results = await session.scalars(select(p.Bug).limit(1))
        finally:
            await engine.close()
    assert [r.key for r in results] == ["PLAT-1"]


# ── limit edge cases: zero is local, oversized is clamped (L10) ───────
@pytest.mark.asyncio
@respx.mock
async def test_limit_zero_returns_empty_without_http():
    import examples.company_managed.platform_schema as p

    search_route = respx.post(f"{CLOUD_ROOT}/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {
                        "key": "PLAT-1",
                        "fields": {
                            "summary": "p1",
                            "reporter": {"accountId": "a"},
                            "customfield_10042": {"value": "S1"},
                        },
                    }
                ],
            },
        )
    )
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            results = await session.scalars(select(p.Bug).limit(0))
        finally:
            await engine.close()
    assert results == []
    # The break previously ran after the first append, so one HTTP call and
    # one row slipped through.
    assert search_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_limit_page_size_clamped_to_jira_cap():
    """limit(500) used to forward maxResults=500 and lean on Jira's
    undocumented server-side clamping; the documented cap is 100."""
    import json

    import examples.company_managed.platform_schema as p

    captured: list[dict] = []

    def _capture(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"issues": []})

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(side_effect=_capture)
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            await session.scalars(select(p.Bug).limit(500))
        finally:
            await engine.close()
    assert captured[0]["maxResults"] == 100


# ── JQL literal quoting (L11) ─────────────────────────────────────────
def test_quote_escapes_jql_control_characters():
    """JQL string literals expect \\n/\\r/\\t escape sequences; embedding the
    raw characters makes multi-line values fail with an opaque 400."""
    from stint.query.expr import _quote

    assert _quote("line one\nline two") == '"line one\\nline two"'
    assert _quote("col\ttab") == '"col\\ttab"'
    assert _quote("cr\rreturn") == '"cr\\rreturn"'
    # Injection protection intact:
    assert _quote('has "quote" and backslash \\') == '"has \\"quote\\" and backslash \\\\"'
    assert _quote(None) == "EMPTY"


# ── No filters → bounded JQL that still matches every created issue ──
@pytest.mark.asyncio
@respx.mock
async def test_select_no_filters_emits_bounded_jql():
    import json

    import examples.company_managed.platform_schema as p

    captured: list[str] = []

    def _capture(request):
        captured.append(json.loads(request.content).get("jql", ""))
        return httpx.Response(200, json={"issues": []})

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(side_effect=_capture)
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            await session.scalars(select(p.Bug))
        finally:
            await engine.close()
    assert captured == ["created is not EMPTY"]
