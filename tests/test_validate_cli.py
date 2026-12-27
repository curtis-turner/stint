"""`stint validate` CLI: schema-level checks without network calls.

Covers the success path against the bundled example, the failure paths for
both registry-level problems and metaclass-time ConfigurationError raised
during import, and the unknown-module error.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import ClassVar

from stint import registry
from stint.cli.main import main


def _write_schema(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "schema.py"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


def test_validate_clean_schema_exits_zero(capsys):
    rc = main(["validate", "--schema", "examples.company_managed.platform_schema"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "OK" in out
    assert "examples.company_managed.platform_schema" in out


def test_validate_by_file_path_works(tmp_path, capsys):
    schema = _write_schema(
        tmp_path,
        """
        from typing import ClassVar, Annotated, Literal

        from stint import (
            CustomField, IssueType, Project, Screen, ScreenScheme,
            FieldConfiguration, SelectField,
        )

        sev = CustomField(
            alias="sev", name="Sev", type=SelectField, options=["A", "B"],
        )
        create = Screen(alias="s_create", name="Create", fields=["Summary", sev])
        edit = Screen(alias="s_edit", name="Edit", fields=["Summary", sev])
        view = Screen(alias="s_view", name="View", fields=["Summary", sev])
        scheme = ScreenScheme(
            alias="ss", name="Scheme", create=create, edit=edit, view=view,
        )
        fc = FieldConfiguration(alias="fc", name="FC", required=["Summary"])

        class Thing(IssueType):
            __alias__ = "thing"
            __screen_scheme__ = scheme
            __field_configuration__ = fc

            summary: str
            sev: Annotated[Literal["A", "B"], sev]

        class Proj(Project):
            __key__ = "PRJ"
            __lead__ = "x"
            __style__ = "company-managed"
            __issuetypes__: ClassVar[list] = [Thing]
        """,
    )
    rc = main(["validate", "--schema", str(schema)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "OK" in out


def test_validate_reports_registry_inconsistency(tmp_path, capsys):
    # Screen references a CustomField that is constructed but then mutated
    # to point at an alias not in the registry. Simulate by hand-injecting
    # an unregistered CustomField reference into a Screen.
    schema = _write_schema(
        tmp_path,
        """
        from stint import CustomField, Screen, SelectField
        from stint.registry import registry

        real = CustomField(alias="real", name="Real", type=SelectField, options=["A"])
        screen = Screen(alias="scr", name="Scr", fields=["Summary", real])
        # Drop the custom field from the registry so the Screen reference dangles.
        registry.custom_fields.pop("real")
        """,
    )
    rc = main(["validate", "--schema", str(schema)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Schema validation failed" in out
    assert "'real'" in out


def test_validate_surfaces_metaclass_configuration_error(tmp_path, capsys):
    # TMP project that references a ScreenScheme should be rejected by the
    # Project metaclass at class-definition time.
    schema = _write_schema(
        tmp_path,
        """
        from typing import ClassVar, Annotated, Literal

        from stint import (
            CustomField, IssueType, Project, Screen, ScreenScheme,
            FieldConfiguration, SelectField,
        )

        sev = CustomField(
            alias="sev", name="Sev", type=SelectField, options=["A"],
        )
        create = Screen(alias="s_c", name="C", fields=["Summary", sev])
        edit = Screen(alias="s_e", name="E", fields=["Summary", sev])
        view = Screen(alias="s_v", name="V", fields=["Summary", sev])
        scheme = ScreenScheme(
            alias="ss", name="Scheme", create=create, edit=edit, view=view,
        )
        fc = FieldConfiguration(alias="fc", name="FC", required=["Summary"])

        class Thing(IssueType):
            __alias__ = "thing"
            __screen_scheme__ = scheme
            __field_configuration__ = fc

            summary: str
            sev: Annotated[Literal["A"], sev]

        class Proj(Project):
            __key__ = "PRJ"
            __lead__ = "x"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [Thing]
        """,
    )
    rc = main(["validate", "--schema", str(schema)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "ERROR" in out


def test_validate_unknown_module_exits_one(capsys):
    rc = main(["validate", "--schema", "this.module.does.not.exist"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "ERROR" in out


def test_validate_catches_workflow_scheme_mismatched_project_hint_and_unregistered_refs():
    from stint import IssueType, Project, Status, Transition, Workflow, WorkflowScheme
    from stint.validate import validate

    open_s = Status(name="Open", category="new")
    done_s = Status(name="Done", category="done")
    wf_default = Workflow(
        alias="wf_default",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[Transition(name="Close", from_=["Open"], to="Done")],
    )
    wf_bug = Workflow(
        alias="wf_bug",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[Transition(name="Close", from_=["Open"], to="Done")],
    )
    ws = WorkflowScheme(
        alias="ws_bad_hint",
        default=wf_default,
        mappings={"bug": wf_bug},
        project="OTHER",
    )

    class Bug(IssueType):
        __alias__ = "bug"
        summary: str

    class Proj(Project):
        __key__ = "PRJ"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = ws

    problems = validate()
    assert any("WorkflowScheme 'ws_bad_hint'" in p and "'OTHER'" in p for p in problems)

    # Also catch dangling workflow references and unregistered workflow scheme.
    registry.workflows.pop("wf_default")
    registry.workflows.pop("wf_bug")
    problems = validate()
    assert any("WorkflowScheme 'ws_bad_hint'.default" in p and "'wf_default'" in p for p in problems)
    assert any("WorkflowScheme 'ws_bad_hint'.mappings['bug']" in p and "'wf_bug'" in p for p in problems)

    registry.workflow_schemes.pop("ws_bad_hint")
    problems = validate()
    assert any("Project 'PRJ' references WorkflowScheme 'ws_bad_hint' which is not registered." in p for p in problems)


def test_validate_catches_automation_rule_scheme_mismatched_project_hint_and_unregistered():
    from stint import AutomationRuleScheme, IssueType, Project
    from stint.validate import validate

    class Task(IssueType):
        __alias__ = "task"
        summary: str

    class OtherProj(Project):
        __key__ = "OTHER"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Task]

    ars = AutomationRuleScheme(alias="ars_wrong_hint", rules=[], project="OTHER")

    class Proj(Project):
        __key__ = "PRJ"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Task]
        __automation_rule_scheme__ = ars

    problems = validate()
    assert any(
        "Project 'PRJ' references AutomationRuleScheme 'ars_wrong_hint'" in p and "'OTHER'" in p for p in problems
    )

    registry.automation_rule_schemes.pop("ars_wrong_hint")
    problems = validate()
    assert any(
        "Project 'PRJ' references AutomationRuleScheme 'ars_wrong_hint' which is not registered." in p for p in problems
    )
