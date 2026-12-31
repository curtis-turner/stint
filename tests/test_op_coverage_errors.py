"""Offline op coverage: validation errors, missing aliases, and resume skips."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import ConfigurationError, NotFoundError
from stint.fields import SelectField, TextField
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.exceptions import MigrationError
from stint.state.file import (
    CustomFieldMapping,
    FieldConfigurationMapping,
    PendingCreate,
    ProjectMapping,
    ScreenMapping,
    SecuritySchemeMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)

BASE = "https://jira.example.com"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run(
    engine, state, body: Callable[[], Awaitable[Any]], *, direction: Literal["upgrade", "downgrade"] = "upgrade"
) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction=direction)
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


@pytest.mark.asyncio
async def test_empty_alias_is_rejected():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    try:
        with pytest.raises(ConfigurationError, match="non-empty alias"):
            await _run(engine, state, lambda: op.create_custom_field(alias="", name="X", type=TextField))
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_require_existing_unknown_alias():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    try:
        with pytest.raises(ConfigurationError, match="not present in state"):
            await _run(engine, state, lambda: op.update_custom_field(alias="ghost", name="X"))
        state.custom_fields["sev"] = CustomFieldMapping(id="cf-1")
        engine.dialect.update_custom_field = AsyncMock()
        await _run(engine, state, lambda: op.update_custom_field(alias="sev", name="Severity"))
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_custom_field_child_options_unknown_parent():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    engine.dialect.find_named_id = AsyncMock(return_value=None)
    engine.dialect.create_custom_field = AsyncMock(return_value="cf-1")
    engine.dialect.add_custom_field_options = AsyncMock(return_value={"A": "1"})
    try:
        with pytest.raises(ConfigurationError, match="child_options references parent"):
            await _run(
                engine,
                state,
                lambda: op.create_custom_field(
                    alias="sev",
                    name="Severity",
                    type=SelectField,
                    options=["A"],
                    child_options={"missing": ["c"]},
                ),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_custom_field_skips_already_mapped_child_options():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(
        id="cf-1",
        options={"A": "1"},
        child_options={"A": {"child": "2"}},
    )
    engine.dialect.add_custom_field_options = AsyncMock(return_value={"should-not": "0"})
    try:
        field_id = await _run(
            engine,
            state,
            lambda: op.create_custom_field(
                alias="sev",
                name="Severity",
                type=SelectField,
                options=["A"],
                child_options={"A": ["child"]},
            ),
        )
    finally:
        await engine.close()
    assert field_id == "cf-1"
    engine.dialect.add_custom_field_options.assert_not_called()


@pytest.mark.asyncio
async def test_add_custom_field_option_resume_and_child_paths():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(id="cf-1", options={"A": "1"}, child_options={"A": {"c": "2"}})
    engine.dialect.add_custom_field_option = AsyncMock(return_value="3")
    try:
        existing = await _run(engine, state, lambda: op.add_custom_field_option(field_alias="sev", value="A"))
        child_existing = await _run(
            engine, state, lambda: op.add_custom_field_option(field_alias="sev", value="c", parent="A")
        )
        with pytest.raises(ConfigurationError, match="no parent option"):
            await _run(engine, state, lambda: op.add_custom_field_option(field_alias="sev", value="x", parent="Z"))
        child_new = await _run(
            engine, state, lambda: op.add_custom_field_option(field_alias="sev", value="d", parent="A")
        )
        new_opt = await _run(engine, state, lambda: op.add_custom_field_option(field_alias="sev", value="B"))
    finally:
        await engine.close()
    assert existing == "1"
    assert child_existing == "2"
    assert child_new == "3"
    assert new_opt == "3"
    assert state.custom_fields["sev"].options["B"] == "3"
    assert state.custom_fields["sev"].child_options["A"]["d"] == "3"


@pytest.mark.asyncio
async def test_remove_custom_field_option_error_and_cascade_paths():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(
        id="cf-1",
        options={"A": "1", "B": "2"},
        child_options={"A": {"c1": "10", "c2": "11"}},
    )
    engine.dialect.delete_custom_field_option = AsyncMock()
    try:
        await _run(
            engine,
            state,
            lambda: op.remove_custom_field_option(field_alias="sev", value="ghost", parent="A"),
        )
        await _run(engine, state, lambda: op.remove_custom_field_option(field_alias="sev", value="c1", parent="A"))
        assert state.custom_fields["sev"].child_options["A"] == {"c2": "11"}
        await _run(engine, state, lambda: op.remove_custom_field_option(field_alias="sev", value="c2", parent="A"))
        assert "A" not in state.custom_fields["sev"].child_options
        await _run(engine, state, lambda: op.remove_custom_field_option(field_alias="sev", value="Z"))
        state.custom_fields["sev"].child_options["A"] = {"left": "12"}
        await _run(engine, state, lambda: op.remove_custom_field_option(field_alias="sev", value="A"))
        await _run(engine, state, lambda: op.remove_custom_field_option(field_alias="sev", value="B"))
        await _run(engine, state, lambda: op.remove_custom_field_option(field_alias="sev", value="A"))
    finally:
        await engine.close()
    assert "A" not in state.custom_fields["sev"].options
    assert "B" not in state.custom_fields["sev"].options


@pytest.mark.asyncio
async def test_remove_parent_option_persists_each_child_before_the_next_delete(tmp_path):
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(
        id="cf-1",
        options={"A": "1"},
        child_options={"A": {"c1": "10", "c2": "11"}},
    )
    state_path = tmp_path / "state.yaml"
    state.save(state_path)

    async def _delete(_field_id: str, option_id: str, **_kwargs: object) -> None:
        if option_id == "11":
            raise RuntimeError("second child failed")

    engine.dialect.delete_custom_field_option = AsyncMock(side_effect=_delete)
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade", state_path=state_path)
    token = set_context(ctx)
    try:
        with pytest.raises(RuntimeError, match="second child failed"):
            await op.remove_custom_field_option(field_alias="sev", value="A")
    finally:
        reset_context(token)
        await engine.close()
    saved = StateFile.load(state_path)
    assert saved.custom_fields["sev"].child_options["A"] == {"c2": "11"}
    assert saved.custom_fields["sev"].options["A"] == "1"


@pytest.mark.asyncio
async def test_update_and_delete_screen_helpers():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["s"] = ScreenMapping(id="scr-1")
    engine.dialect.update_screen = AsyncMock()
    engine.dialect.delete_screen = AsyncMock()
    try:
        await _run(engine, state, lambda: op.update_screen(alias="s", name="New"))
        await _run(engine, state, lambda: op.delete_screen(alias="missing"))
        await _run(engine, state, lambda: op.delete_custom_field(alias="missing"))
    finally:
        await engine.close()
    engine.dialect.update_screen.assert_awaited()
    assert "s" in state.screens


@pytest.mark.asyncio
async def test_scheme_updates_require_default_and_resolve_screens():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["s"] = ScreenMapping(id="scr-1")
    state.screen_schemes["ss"] = SimpleMapping(id="ss-1")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss-1")
    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1")
    state.field_configuration_schemes["fcs"] = SimpleMapping(id="fcs-1")
    engine.dialect.update_screen_scheme = AsyncMock()
    engine.dialect.update_issuetype_screen_scheme = AsyncMock()
    engine.dialect.set_issuetype_screen_scheme_mappings = AsyncMock()
    engine.dialect.update_field_configuration = AsyncMock()
    engine.dialect.update_field_configuration_scheme = AsyncMock()
    engine.dialect.set_field_configuration_scheme_mappings = AsyncMock()
    try:
        with pytest.raises(ConfigurationError, match="default"):
            await _run(engine, state, lambda: op.update_screen_scheme(alias="ss", screens={"create": "s"}))
        await _run(engine, state, lambda: op.update_screen_scheme(alias="ss", name="n"))
        await _run(engine, state, lambda: op.update_screen_scheme(alias="ss", screens={"default": "s"}))
        await _run(engine, state, lambda: op.update_issuetype_screen_scheme(alias="itss", name="n"))
        with pytest.raises(ConfigurationError, match="default"):
            await _run(engine, state, lambda: op.update_issuetype_screen_scheme(alias="itss", mappings={"bug": "ss"}))
        await _run(
            engine,
            state,
            lambda: op.update_issuetype_screen_scheme(alias="itss", mappings={"default": "ss"}),
        )
        await _run(engine, state, lambda: op.update_field_configuration(alias="fc", name="n"))
        await _run(engine, state, lambda: op.update_field_configuration_scheme(alias="fcs", description="d"))
        with pytest.raises(ConfigurationError, match="default"):
            await _run(
                engine,
                state,
                lambda: op.update_field_configuration_scheme(alias="fcs", mappings={"bug": "fc"}),
            )
        await _run(
            engine,
            state,
            lambda: op.update_field_configuration_scheme(alias="fcs", mappings={"default": "fc"}),
        )
        state.field_configuration_schemes["resume"] = SimpleMapping(id="fcs-2")
        with pytest.raises(ConfigurationError, match="default"):
            await _run(
                engine,
                state,
                lambda: op.create_field_configuration_scheme(alias="resume", name="R", mappings={"bug": "fc"}),
            )
        with pytest.raises(ConfigurationError, match="default"):
            await _run(
                engine,
                state,
                lambda: op.create_field_configuration_scheme(alias="new", name="N", mappings={"bug": "fc"}),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_scheme_idempotent_returns_existing_id():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.screen_schemes["ss"] = SimpleMapping(id="ss-1")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss-1")
    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1")
    state.issuetypes["bug"] = SimpleMapping(id="1")
    state.issuetype_schemes["its"] = SimpleMapping(id="its-1")
    try:
        assert (
            await _run(engine, state, lambda: op.create_screen_scheme(alias="ss", name="S", screens={"default": "x"}))
            == "ss-1"
        )
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_issuetype_screen_scheme(alias="itss", name="I", mappings={"default": "ss"}),
            )
            == "itss-1"
        )
        assert await _run(engine, state, lambda: op.create_field_configuration(alias="fc", name="F")) == "fc-1"
        assert await _run(engine, state, lambda: op.create_issuetype(alias="bug", name="Bug")) == "1"
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_issuetype_scheme(
                    alias="its", name="ITS", issuetypes=["bug"], default_issuetype="bug"
                ),
            )
            == "its-1"
        )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_issuetype_scheme_validation_and_update_branches():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.issuetypes["bug"] = SimpleMapping(id="1")
    state.issuetype_schemes["its"] = SimpleMapping(id="its-1")
    engine.dialect.find_named_id = AsyncMock(return_value=None)
    engine.dialect.set_issuetype_scheme_issuetypes = AsyncMock()
    engine.dialect.update_issuetype_scheme = AsyncMock()
    engine.dialect.update_issuetype = AsyncMock()
    engine.dialect.delete_issuetype_scheme = AsyncMock()
    try:
        with pytest.raises(ConfigurationError, match="non-empty"):
            await _run(
                engine,
                state,
                lambda: op.create_issuetype_scheme(alias="new", name="N", issuetypes=[], default_issuetype="bug"),
            )
        with pytest.raises(ConfigurationError, match="must be one of"):
            await _run(
                engine,
                state,
                lambda: op.create_issuetype_scheme(alias="new", name="N", issuetypes=["bug"], default_issuetype="task"),
            )
        with pytest.raises(ConfigurationError, match="non-empty"):
            await _run(engine, state, lambda: op.update_issuetype_scheme(alias="its", issuetypes=[]))
        await _run(engine, state, lambda: op.update_issuetype_scheme(alias="its", default_issuetype="bug"))
        await _run(engine, state, lambda: op.update_issuetype_scheme(alias="its", name="Renamed"))
        await _run(engine, state, lambda: op.update_issuetype(alias="bug", name="Defect"))
        await _run(engine, state, lambda: op.delete_issuetype_scheme(alias="missing"))
        await _run(engine, state, lambda: op.delete_issuetype_scheme(alias="its"))
    finally:
        await engine.close()
    assert "its" not in state.issuetype_schemes


@pytest.mark.asyncio
async def test_create_project_style_and_template_errors():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    try:
        with pytest.raises(ConfigurationError, match="unknown style"):
            await _run(
                engine,
                state,
                lambda: op.create_project(
                    alias="p", key="P", name="P", project_type_key="software", lead="acc", style="hybrid"
                ),
            )
        with pytest.raises(ConfigurationError, match="template"):
            await _run(
                engine,
                state,
                lambda: op.create_project(
                    alias="p",
                    key="P",
                    name="P",
                    project_type_key="software",
                    lead="acc",
                    style="company-managed",
                    project_template_key="com.pyxis.greenhopper.jira:gh-simplified-agility-kanban",
                ),
            )
        with pytest.raises(ConfigurationError, match="template"):
            await _run(
                engine,
                state,
                lambda: op.create_project(
                    alias="p",
                    key="P",
                    name="P",
                    project_type_key="software",
                    lead="acc",
                    style="team-managed",
                    project_template_key="com.pyxis.greenhopper.jira:gh-kanban-template",
                ),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_project_existing_key_under_another_alias():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["other"] = ProjectMapping(id="100", key="BUG")
    state.pending_creates["project:bug"] = PendingCreate(kind="project", alias="bug", name="Bug", token="BUG")
    engine.dialect.resolve_lead = AsyncMock(return_value="acc")
    engine.dialect.get_project = AsyncMock(return_value={"id": "100"})
    try:
        with pytest.raises(ConfigurationError, match="already recorded under another alias"):
            await _run(
                engine,
                state,
                lambda: op.create_project(alias="bug", key="BUG", name="Bug", project_type_key="software", lead="acc"),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_existing_project_id_dialect_gaps():
    from stint.migrations.op import _existing_project_id

    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    engine.dialect.get_project = None  # type: ignore[assignment]
    assert await _existing_project_id(ctx, "BUG") is None
    engine.dialect.get_project = AsyncMock(side_effect=NotFoundError("gone"))
    assert await _existing_project_id(ctx, "BUG") is None
    engine.dialect.get_project = AsyncMock(return_value={"name": "no-id"})
    assert await _existing_project_id(ctx, "BUG") is None
    engine.dialect.get_project = AsyncMock(return_value="not-a-dict")
    assert await _existing_project_id(ctx, "BUG") is None
    await engine.close()


@pytest.mark.asyncio
async def test_project_role_and_actor_error_paths():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.project_roles["r"] = SimpleMapping(id="10")
    state.projects["p"] = ProjectMapping(id="100", key="P")
    engine.dialect.get_project_role = AsyncMock(return_value=("Live", "Desc"))
    engine.dialect.update_project_role = AsyncMock()
    engine.dialect.resolve_user = AsyncMock(return_value="acc-1")
    engine.dialect.resolve_project_role_id = AsyncMock(return_value="10")
    engine.dialect.get_project_role_actors = AsyncMock(
        return_value=(type("A", (), {"type": "group", "parameter": "devs"})(),)
    )
    engine.dialect.add_project_role_actors = AsyncMock()
    try:
        assert await _run(engine, state, lambda: op.create_project_role(alias="r", name="R")) == "10"
        with pytest.raises(ConfigurationError, match="already mapped"):
            await _run(engine, state, lambda: op.adopt_project_role(alias="r", name="R", role_id="99"))
        assert await _run(engine, state, lambda: op.adopt_project_role(alias="r", name="R", role_id="10")) == "10"
        adopted = await _run(engine, state, lambda: op.adopt_project_role(alias="new", name="N", role_id="11"))
        assert adopted == "11"
        await _run(engine, state, lambda: op.update_project_role(alias="r", name="Renamed"))
        await _run(engine, state, lambda: op.update_project_role(alias="r", description="only-desc"))
        await _run(engine, state, lambda: op.update_project_role(alias="r", name="Both", description="both"))
        with pytest.raises(ConfigurationError, match="unknown actor_type"):
            await _run(
                engine,
                state,
                lambda: op.add_project_role_actor(project_alias="p", role_name="R", actor_type="role", actor_value="x"),
            )
        await _run(
            engine,
            state,
            lambda: op.add_project_role_actor(project_alias="p", role_name="R", actor_type="group", actor_value="devs"),
        )
        await _run(
            engine,
            state,
            lambda: op.add_project_role_actor(project_alias="p", role_name="R", actor_type="group", actor_value="devs"),
        )
        with pytest.raises(ConfigurationError, match="unknown actor_type"):
            await _run(
                engine,
                state,
                lambda: op.remove_project_role_actor(
                    project_alias="p", role_name="R", actor_type="role", actor_parameter="x"
                ),
            )
    finally:
        await engine.close()
    assert state.project_roles["new"].id == "11"


@pytest.mark.asyncio
async def test_update_project_and_security_level_errors():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(id="100", key="P")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={"pub": "1"})
    engine.dialect.resolve_lead = AsyncMock(return_value="acc")
    engine.dialect.update_project = AsyncMock()
    engine.dialect.update_issue_security_scheme = AsyncMock()
    engine.dialect.update_issue_security_level = AsyncMock()
    engine.dialect.add_issue_security_levels = AsyncMock()
    engine.dialect.get_issue_security_levels = AsyncMock(return_value=[])
    try:
        await _run(engine, state, lambda: op.update_project(alias="p", name="N", lead="acc"))
        await _run(engine, state, lambda: op.update_project(alias="p", description="d"))
        await _run(engine, state, lambda: op.update_issue_security_scheme(alias="sec", name="S"))
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level(scheme_alias="sec", level_alias="pub", name="Public"),
        )
        reads = {"n": 0}

        async def _levels(_scheme_id: str) -> list[Any]:
            reads["n"] += 1
            if reads["n"] == 1:
                return []
            return [type("L", (), {"id": "9", "name": "New", "is_default": False})()]

        engine.dialect.get_issue_security_levels = AsyncMock(side_effect=_levels)
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level(scheme_alias="sec", level_alias="new", name="New"),
        )
        with pytest.raises(ConfigurationError, match="no tracked level"):
            await _run(
                engine,
                state,
                lambda: op.add_issue_security_level_member(
                    scheme_alias="sec", level_alias="missing", member_type="group", member_value="g"
                ),
            )
        with pytest.raises(ConfigurationError, match="no tracked level"):
            await _run(
                engine,
                state,
                lambda: op.update_issue_security_level(scheme_alias="sec", level_alias="missing", name="X"),
            )
        await _run(
            engine,
            state,
            lambda: op.update_issue_security_level(scheme_alias="sec", level_alias="pub", name="Public"),
        )
        with pytest.raises(ConfigurationError, match="no tracked level"):
            await _run(
                engine,
                state,
                lambda: op.remove_issue_security_level_member(
                    scheme_alias="sec",
                    level_alias="missing",
                    member_type="group",
                    member_value="g",
                    member_id="m",
                    allow_lockout=True,
                ),
            )
        with pytest.raises(ConfigurationError, match="no tracked level"):
            await _run(engine, state, lambda: op.set_default_issue_security_level(scheme_alias="sec", level_alias="x"))
        # idempotent member already recorded and still live
        engine.dialect.get_issue_security_level_members = AsyncMock(
            return_value=[type("M", (), {"type": "group", "parameter": "g"})()]
        )
        state.security_schemes["sec"].member_values["pub"] = ["g"]
        assert (
            await _run(
                engine,
                state,
                lambda: op.add_issue_security_level_member(
                    scheme_alias="sec", level_alias="pub", member_type="group", member_value="g"
                ),
            )
            == "g"
        )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_tmp_project_refuses_cmp_scheme_ops():
    from stint.exceptions import UnsupportedTMPOpError

    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["tmp"] = ProjectMapping(id="1", key="TMP", style="team-managed")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="1")
    state.field_configuration_schemes["fcs"] = SimpleMapping(id="1")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="1")
    from stint.state.file import PermissionSchemeMapping

    state.permission_schemes["perm"] = PermissionSchemeMapping(id="1")
    state.workflow_schemes["wfs"] = WorkflowSchemeMapping(id="1")
    try:
        for body in (
            lambda: op.set_project_issuetype_screen_scheme(project_alias="tmp", scheme_alias="itss"),
            lambda: op.set_project_field_configuration_scheme(project_alias="tmp", scheme_alias="fcs"),
            lambda: op.set_project_issue_security_scheme(project_alias="tmp", scheme_alias="sec"),
            lambda: op.set_project_permission_scheme(project_alias="tmp", scheme_alias="perm"),
            lambda: op.set_project_workflow_scheme(project_alias="tmp", scheme_alias="wfs", live=False),
            lambda: op.add_project_role_actor(project_alias="tmp", role_name="R", actor_type="group", actor_value="g"),
            lambda: op.remove_project_role_actor(
                project_alias="tmp", role_name="R", actor_type="group", actor_parameter="g"
            ),
        ):
            with pytest.raises(UnsupportedTMPOpError):
                await _run(engine, state, body)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_remove_security_level_replace_and_search_errors():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    mapping = SecuritySchemeMapping(
        id="sc-1",
        level_ids={"pub": "1", "priv": "2"},
        default_level_id="1",
    )
    state.security_schemes["sec"] = mapping
    engine.dialect.get_issue_security_levels = AsyncMock(return_value=[type("L", (), {"id": "2", "name": "Private"})()])
    engine.dialect.set_default_issue_security_levels = AsyncMock()
    engine.dialect.security_level_has_issues = AsyncMock(side_effect=MigrationError("search failed"))
    engine.dialect.delete_issue_security_level = AsyncMock(return_value={"status": "COMPLETE"})
    try:
        await _run(
            engine,
            state,
            lambda: op.remove_issue_security_level(scheme_alias="sec", level_alias="ghost"),
        )
        with pytest.raises(ConfigurationError, match="no level"):
            await _run(
                engine,
                state,
                lambda: op.remove_issue_security_level(scheme_alias="sec", level_alias="pub", replace_with="missing"),
            )
        with pytest.raises(ConfigurationError, match="cannot replace itself"):
            await _run(
                engine,
                state,
                lambda: op.remove_issue_security_level(scheme_alias="sec", level_alias="pub", replace_with="pub"),
            )
        with pytest.raises(MigrationError, match="search for issues"):
            await _run(
                engine,
                state,
                lambda: op.remove_issue_security_level(scheme_alias="sec", level_alias="priv", level_name="Private"),
            )
        engine.dialect.security_level_has_issues = AsyncMock(return_value=True)
        with pytest.raises(MigrationError, match="still on one or more"):
            await _run(
                engine,
                state,
                lambda: op.remove_issue_security_level(scheme_alias="sec", level_alias="priv"),
            )
        engine.dialect.security_level_has_issues = AsyncMock(return_value=False)
        await _run(
            engine,
            state,
            lambda: op.remove_issue_security_level(
                scheme_alias="sec",
                level_alias="priv",
            ),
        )
        engine.dialect.get_issue_security_levels = AsyncMock(
            return_value=[type("L", (), {"id": "2", "name": "Private"})()]
        )
        # priv was dropped above; restore it so the replace-with-live-name path can run
        state.security_schemes["sec"].level_ids["priv"] = "2"
        await _run(
            engine,
            state,
            lambda: op.remove_issue_security_level(
                scheme_alias="sec",
                level_alias="pub",
                replace_with="Private",
            ),
        )
    finally:
        await engine.close()
    assert "pub" not in state.security_schemes["sec"].level_ids


@pytest.mark.asyncio
async def test_workflow_and_scheme_idempotent_and_missing_adoption():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow")
    state.workflow_schemes["wfs"] = WorkflowSchemeMapping(id="9")
    engine.dialect.read_workflow_by_name = AsyncMock(return_value=None)
    engine.dialect.find_workflow_scheme_id_by_name = AsyncMock(return_value=None)
    try:
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}],
                    initial="Open",
                    transitions=[],
                ),
            )
            == "wf-1"
        )
        assert await _run(engine, state, lambda: op.adopt_workflow(alias="wf", name="Flow")) == "wf-1"
        with pytest.raises(ConfigurationError, match="no workflow named"):
            await _run(engine, state, lambda: op.adopt_workflow(alias="new", name="Missing"))
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_workflow_scheme(alias="wfs", name="S", default_workflow="wf", mappings=[]),
            )
            == "9"
        )
        assert await _run(engine, state, lambda: op.adopt_workflow_scheme(alias="wfs", name="S")) == "9"
        with pytest.raises(ConfigurationError, match="no workflow scheme named"):
            await _run(engine, state, lambda: op.adopt_workflow_scheme(alias="fresh", name="Missing"))
        with pytest.raises(MigrationError, match="no workflow named"):
            await _run(
                engine,
                state,
                lambda: op.update_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}],
                    initial="Open",
                    transitions=[],
                ),
            )
        engine.dialect.read_workflow_by_name = AsyncMock(
            return_value=type(
                "W",
                (),
                {"version_id": "", "version_number": 0, "statuses": [], "transitions": [], "status_properties": {}},
            )()
        )
        with pytest.raises(MigrationError, match="no document version"):
            await _run(
                engine,
                state,
                lambda: op.update_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}],
                    initial="Open",
                    transitions=[],
                ),
            )
    finally:
        await engine.close()
