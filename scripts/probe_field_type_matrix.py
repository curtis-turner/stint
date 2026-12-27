#!/usr/bin/env python3
"""Live field-type matrix for ControlFieldGuard restore forms (.stint env).

Exhausts every Jira field type stint can guard: 17 writable custom types
(text, textarea, url, number, date, datetime, select, radio, multiselect,
checkboxes, labels, user, multiuser, group, multigroup, version,
multiversion) plus the writable system fields (priority, labels,
assignee, duedate, environment, fixVersions, components). For each:

  1. create the field (and its options / versions / components as needed),
     add it to the Edit screen, wait for propagation
  2. pre-set a real value on the scratch issue
  3. create a per-field guard (ENABLED, allow-list matches nobody) with
     the FIRST candidate restore form
  4. violate via REST; poll ~75s for the PRE-SET value to come back
  5. on failure, delete the rule, re-set the pre-set value, PUT the next
     candidate and repeat
  6. print the verdict per type and the resulting restore-form table;
     every rule / field / option / version / component is cleaned up

``--shapes-only`` runs the cheap acceptance pass (create DISABLED with
each type's first candidate form, echo, delete) without live reverts.
``--kinds`` narrows to specific probe labels.

The output is the evidence for stint's restore table; update
``stint/schema/automation.py`` + the notes with the verdicts.

Usage:
    uv run python scripts/probe_field_type_matrix.py --shapes-only
    uv run python scripts/probe_field_type_matrix.py
    uv run python scripts/probe_field_type_matrix.py --kinds number,date
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import NotFoundError, StintError
from stint.fields import (
    CheckboxesField,
    CustomField,
    DateField,
    DateTimeField,
    GroupField,
    LabelsField,
    MultiGroupField,
    MultiSelectField,
    MultiUserField,
    MultiVersionField,
    NumberField,
    RadioButtonsField,
    SelectField,
    TextAreaField,
    TextField,
    URLField,
    UserField,
    VersionField,
)
from stint.schema.automation import ControlFieldGuard, ref_placeholder, substitute_refs
from stint.schema.roles import User

VERIFY_ENV = Path(".stint/verify.env")
PROJECT_KEY = "SEC"
PROJECT_ID = "10100"
CLOUD_ID = "db4af41e-c12f-4cf7-8619-87223f09d63f"
EDIT_SCREEN_ID = 10159
EDIT_TAB_ID = 10168
POLL_SECONDS = 75.0
PROPAGATION_WAIT = 10.0
NOBODY = "00000000-0000-0000-0000-000000000000"

SELECT_STYLES = (SelectField, MultiSelectField, RadioButtonsField, CheckboxesField)

SMART = "{{fieldChange.from}}"
FROM = SMART
FROM_STRING = "{{fieldChange.fromString}}"
SPLIT_COMMA_FROM = '{{fieldChange.from.split(", ")}}'
SPLIT_COMMA_FROM_STRING = '{{fieldChange.fromString.split(", ")}}'
SPLIT_SPACE_ARRAY = '{{fieldChange.fromString.split(" ").asJsonStringArray}}'
SMART_FROM = {"type": "SMART", "value": SMART}
SMART_SPLIT_FROM = {"type": "SMART", "value": SPLIT_COMMA_FROM}
SMART_SPLIT_FROM_STRING = {"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}


def _op(value: Any) -> tuple[str, Any]:
    return ("op", value)


def _adv(fields: dict[str, Any]) -> tuple[str, Any]:
    return ("adv", fields)


@dataclass
class Probe:
    label: str
    cf_type: Any = None  # stint field type class; None for system fields
    system_id: str | None = None
    options: list[str] | None = None  # select-family: create these options
    needs_versions: bool = False
    needs_users: bool = False
    needs_groups: bool = False
    needs_components: bool = False
    needs_priorities: bool = False
    pre_set: Any = None
    violation: Any = None
    candidates: list[tuple[str, Any]] = field(default_factory=list)


def _build_probes() -> list[Probe]:
    text_candidates = [_op(FROM_STRING)]
    scalar_candidates = [_op(SMART_FROM)]
    scalar_or_text = [_op(FROM_STRING), _op(SMART_FROM)]
    multi_candidates = [
        _op(SMART_SPLIT_FROM),
        _op(SPLIT_COMMA_FROM),
        _op(SMART_SPLIT_FROM_STRING),
        _op(SPLIT_COMMA_FROM_STRING),
        # array-typed fields accept LIST values (the labels pattern) ...
        _op([{"type": "SMART", "value": SPLIT_COMMA_FROM}]),
        _op([{"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}]),
        _op([SPLIT_COMMA_FROM]),
        # ... or the advancedFields JSON-array split
        _adv({"{{stint.field.probe_matrix}}": '{{fieldChange.fromString.split(", ").asJsonStringArray}}'}),
        _adv({"{{stint.field.probe_matrix}}": '{{fieldChange.from.split(", ").asJsonStringArray}}'}),
    ]

    def _adf(text: str) -> dict[str, Any]:
        return {
            "type": "doc",
            "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
        }

    return [
        Probe("text", cf_type=TextField, pre_set="probe-orig", violation="probe-viol", candidates=text_candidates),
        Probe(
            "textarea",
            cf_type=TextAreaField,
            pre_set=_adf("probe-orig"),
            violation=_adf("probe-viol"),
            candidates=text_candidates,
        ),
        Probe(
            "url",
            cf_type=URLField,
            pre_set="https://example.com/orig",
            violation="https://example.com/viol",
            candidates=text_candidates,
        ),
        Probe("number", cf_type=NumberField, pre_set=42, violation=99, candidates=scalar_or_text),
        Probe(
            "date",
            cf_type=DateField,
            pre_set="2026-12-10",
            violation="2026-12-20",
            candidates=[
                *scalar_or_text,
                _op({"type": "SMART", "value": FROM_STRING}),
                _op({"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}),
            ],
        ),
        Probe(
            "datetime",
            cf_type=DateTimeField,
            pre_set="2026-12-10T10:00:00.000+0000",
            violation="2026-12-20T10:00:00.000+0000",
            candidates=[
                *scalar_or_text,
                _op({"type": "SMART", "value": FROM_STRING}),
                _op({"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}),
            ],
        ),
        Probe(
            "select",
            cf_type=SelectField,
            options=["probe-low", "probe-high"],
            pre_set={"value": "probe-low"},
            violation={"value": "probe-high"},
            candidates=scalar_candidates,
        ),
        Probe(
            "radio",
            cf_type=RadioButtonsField,
            options=["probe-one", "probe-two"],
            pre_set={"value": "probe-one"},
            violation={"value": "probe-two"},
            candidates=scalar_candidates,
        ),
        Probe(
            "multiselect",
            cf_type=MultiSelectField,
            options=["probe-red", "probe-blue", "probe-green"],
            pre_set=[{"value": "probe-red"}, {"value": "probe-blue"}],
            violation=[{"value": "probe-green"}],
            candidates=multi_candidates,
        ),
        Probe(
            "checkboxes",
            cf_type=CheckboxesField,
            options=["probe-red", "probe-blue", "probe-green"],
            pre_set=[{"value": "probe-red"}, {"value": "probe-blue"}],
            violation=[{"value": "probe-green"}],
            candidates=multi_candidates,
        ),
        Probe(
            "labels-custom",
            cf_type=LabelsField,
            pre_set=["probe-orig-label"],
            violation=["probe-viol-1", "probe-viol-2"],
            candidates=[_adv({"{{stint.field.probe_matrix}}": SPLIT_SPACE_ARRAY})],
        ),
        Probe("user", cf_type=UserField, needs_users=True, candidates=[*scalar_candidates, _op(FROM_STRING)]),
        Probe("multiuser", cf_type=MultiUserField, needs_users=True, candidates=multi_candidates),
        Probe(
            "group",
            cf_type=GroupField,
            needs_groups=True,
            candidates=[
                _op(SMART_FROM),
                _op({"name": SMART}),
                _op({"name": FROM_STRING}),
                _op(FROM),
                _op(FROM_STRING),
                _op({"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}),
                _op({"type": "SMART", "value": FROM_STRING}),
            ],
        ),
        Probe("multigroup", cf_type=MultiGroupField, needs_groups=True, candidates=multi_candidates),
        Probe(
            "version",
            cf_type=VersionField,
            needs_versions=True,
            candidates=[
                _op(SMART_FROM),
                _op([{"type": "SMART", "value": FROM_STRING}]),
                _op([{"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}]),
                _op({"type": "SMART", "value": SPLIT_COMMA_FROM_STRING}),
                _op(SPLIT_COMMA_FROM_STRING),
            ],
        ),
        Probe("multiversion", cf_type=MultiVersionField, needs_versions=True, candidates=multi_candidates),
        # ── system fields ────────────────────────────────────────────
        Probe(
            "priority", system_id="priority", needs_priorities=True, candidates=[*scalar_candidates, _op(FROM_STRING)]
        ),
        Probe(
            "labels-system",
            system_id="labels",
            pre_set=["probe-orig-label"],
            violation=["probe-viol-1", "probe-viol-2"],
            candidates=[_adv({"labels": SPLIT_SPACE_ARRAY}), _op(SMART_FROM)],
        ),
        Probe("assignee", system_id="assignee", needs_users=True, candidates=[*scalar_candidates, _op(FROM_STRING)]),
        Probe("duedate", system_id="duedate", pre_set="2026-12-15", violation="2026-12-25", candidates=scalar_or_text),
        Probe(
            "environment",
            system_id="environment",
            pre_set=_adf("probe-orig"),
            violation=_adf("probe-viol"),
            candidates=text_candidates,
        ),
        Probe("fixVersions", system_id="fixVersions", needs_versions=True, candidates=multi_candidates),
        Probe("components", system_id="components", needs_components=True, candidates=multi_candidates),
        # the report's finding 4: description restore may garble ADF — verify
        # the runtime round trip, not just create acceptance
        Probe(
            "summary-system",
            system_id="summary",
            pre_set="probe-orig-summary",
            violation="probe-viol-summary",
            candidates=text_candidates,
        ),
        Probe(
            "description-system",
            system_id="description",
            pre_set=_adf("probe-orig-description"),
            violation=_adf("probe-viol-description"),
            candidates=text_candidates,
        ),
    ]


def _epoch(jira_ts: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(jira_ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _adf_text(doc: Any) -> str:
    """The concatenated plain text of an ADF document (probe comparison)."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "text":
                out.append(str(node.get("text") or ""))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(doc)
    return " ".join(out)


class Runner:
    def __init__(self) -> None:
        env: dict[str, str] = {}
        for line in VERIFY_ENV.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()
        self.issue_key = env["ISSUE_KEY"]
        self.client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
        self.dialect = JiraCloudDialect(self.client)
        self.rules: list[str] = []
        self.fields: list[str] = []
        self.versions: list[str] = []
        self.components: list[str] = []
        self.me: str = ""
        self.actor: str = ""
        self.group_names: list[str] = []

    async def setup_shared(self) -> None:
        self.me = await self.dialect.my_account_id()
        self.actor = await self.dialect.find_automation_actor_id()
        picker = await self.client.get_json("/rest/api/3/groups/picker", params={"maxResults": 10})
        self.group_names = [g["name"] for g in (picker.get("groups") or []) if g.get("name")][:2]
        if len(self.group_names) < 2:
            raise SystemExit(f"need two groups on the tenant for the group probes; found {self.group_names}")

    async def create_version(self, name: str) -> str:
        payload = await self.client.post_json("/rest/api/3/version", json={"name": name, "projectId": int(PROJECT_ID)})
        vid = str(payload["id"])
        self.versions.append(vid)
        return vid

    async def create_component(self, name: str) -> str:
        payload = await self.client.post_json("/rest/api/3/component", json={"name": name, "project": PROJECT_KEY})
        cid = str(payload["id"])
        self.components.append(cid)
        return cid

    async def create_custom_field(self, probe: Probe) -> str:
        assert probe.cf_type is not None
        payload = await self.client.post_json(
            "/rest/api/3/field",
            json={
                "name": f"stint matrix {probe.label} ({int(time.time())})",
                "type": probe.cf_type.jira_type_id,
                "description": "scripts/probe_field_type_matrix.py; trashed and deleted before exit.",
                "searcherKey": probe.cf_type.searcher_key,
            },
        )
        fid = str(payload["id"])
        self.fields.append(fid)
        if probe.options:
            ctx = await self.client.get_json(f"/rest/api/3/field/{fid}/contexts", params={"maxResults": 5})
            context_id = (ctx.get("values") or [{}])[0].get("id")
            await self.client.post_json(
                f"/rest/api/3/field/{fid}/context/{context_id}/option",
                json={"options": [{"value": v} for v in probe.options]},
            )
        return fid

    async def add_to_edit_screen(self, field_id: str) -> None:
        try:
            await self.client.post_json(
                f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields", json={"fieldId": field_id}
            )
        except StintError as e:
            if "already exists on the screen" not in str(e):
                raise

    async def remove_from_edit_screen(self, field_id: str) -> None:
        try:
            await self.client.delete(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields/{field_id}")
        except StintError:
            pass

    async def cleanup(self) -> None:
        for uuid in list(self.rules):
            try:
                await self.dialect.set_rule_state(uuid, enabled=False)
                await self.dialect.delete_rule(uuid)
                self.rules.remove(uuid)
                print(f"  cleanup: deleted rule {uuid}")
            except StintError as e:
                print(f"  cleanup FAILED for rule {uuid}: {e}")
        for fid in list(self.fields):
            await self.remove_from_edit_screen(fid)
            try:
                await self.client.post_json(f"/rest/api/3/field/{fid}/trash", json={})
                await self.client.delete(f"/rest/api/3/field/{fid}")
                self.fields.remove(fid)
                print(f"  cleanup: deleted field {fid}")
            except StintError as e:
                print(f"  cleanup FAILED for field {fid}: {e}")
        for vid in list(self.versions):
            try:
                await self.client.delete(f"/rest/api/3/version/{vid}")
                self.versions.remove(vid)
                print(f"  cleanup: deleted version {vid}")
            except StintError as e:
                print(f"  cleanup FAILED for version {vid}: {e}")
        for cid in list(self.components):
            try:
                await self.client.delete(f"/rest/api/3/component/{cid}")
                self.components.remove(cid)
                print(f"  cleanup: deleted component {cid}")
            except StintError as e:
                print(f"  cleanup FAILED for component {cid}: {e}")
        await self.client.close()

    async def build_guard_payload(
        self, probe: Probe, field_id: str, candidate: tuple[str, Any], *, custom: bool
    ) -> dict[str, Any]:
        kind, value = candidate
        field_obj: Any = (
            CustomField(
                alias="probe_matrix",
                name="matrix",
                type=probe.cf_type,
                options=probe.options or (["probe-a", "probe-b"] if probe.cf_type in SELECT_STYLES else []),
            )
            if custom
            else probe.system_id
        )
        guard = ControlFieldGuard(
            alias="probe_matrix_guard",
            name=f"stint matrix probe ({probe.label})",
            fields=[field_obj],
            allowed_writers=[User(NOBODY)],
        )
        payload = guard.build_payload([field_obj])
        placeholder = ref_placeholder("field", "probe_matrix") if custom else None
        resolved = {placeholder: field_id} if placeholder else {}
        payload = substitute_refs(payload, resolved)
        for component in payload["components"]:
            if component["type"] != "jira.issue.edit":
                continue
            if kind == "op":
                operation = {
                    "field": {"type": "ID", "value": field_id},
                    "fieldType": probe.cf_type.jira_type_id if custom else probe.system_id,
                    "type": "SET",
                    "value": substitute_refs(value, resolved),
                }
                component["value"]["operations"] = [operation]
                component["value"]["advancedFields"] = None
            else:
                advanced = {substitute_refs(k, resolved): substitute_refs(v, resolved) for k, v in value.items()}
                component["value"]["operations"] = []
                component["value"]["advancedFields"] = json.dumps({"fields": advanced})
        return complete_rule_payload(
            payload,
            uuid=mint_rule_uuid(),
            name=payload["name"],
            description="scripts/probe_field_type_matrix.py; deleted before exit.",
            state="ENABLED",
            author_account_id=self.me,
            actor_account_id=self.actor,
            scope_apis=[f"ari:cloud:jira:{CLOUD_ID}:project/{PROJECT_ID}"],
        )

    async def create_rule(self, payload: dict[str, Any]) -> str:
        uuid = await self.dialect.create_rule(payload)
        self.rules.append(uuid)
        return uuid

    async def read_value(self, field_id: str) -> Any:
        issue = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}?fields={field_id}")
        return (issue.get("fields") or {}).get(field_id)

    def matches(self, value: Any, target: Any) -> bool:
        if isinstance(target, list):
            key = next(iter(target[0])) if target and isinstance(target[0], dict) else None
            got = sorted(self._token(v, key) for v in value or [])
            want = sorted(self._token(v, key) for v in target)
            return got == want
        if isinstance(target, dict):
            key = next(iter(target))
            return self._token(value, key) == self._token(target, key)
        return value == target

    def _token(self, value: Any, target_key: str | None = None) -> Any:
        """A comparable token for a field value read back from the issue.

        Targets are written in PUT form ({"value": ...}, {"id": ...},
        {"name": ...}, ADF docs); reads come back decorated (options carry
        ids, users come back keyed by accountId, textareas are ADF).
        """
        if isinstance(value, dict):
            if value.get("type") == "doc" and "content" in value:
                return _adf_text(value)
            for key in (target_key, "id", "accountId", "value", "name"):
                if key and value.get(key) is not None:
                    return value[key]
            return json.dumps(value, sort_keys=True)
        return value

    async def poll_restore(self, field_id: str, pre_set: Any) -> float | None:
        t0 = time.monotonic()
        while time.monotonic() - t0 < POLL_SECONDS:
            await asyncio.sleep(3.0)
            value = await self.read_value(field_id)
            if self.matches(value, pre_set):
                return time.monotonic() - t0
        return None

    async def diagnose(self, field_id: str) -> None:
        """On poll failure: did the rule's edit land at all (changelog by
        the Automation actor), land LATE, or error? Distinguishes a dead
        restore form from throttling."""
        log = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}/changelog", params={"maxResults": 30})
        entries = sorted(log.get("values") or [], key=lambda e: e.get("created") or "", reverse=True)
        for e in entries:
            if time.time() - _epoch(e.get("created", "")) > 3 * POLL_SECONDS:
                break
            if (e.get("author") or {}).get("displayName") != "Automation for Jira":
                continue
            items = [(i.get("field"), i.get("fromString"), i.get("toString")) for i in e.get("items") or []]
            print(f"    changelog by Automation for Jira: {items}")


def _describe_candidate(candidate: tuple[str, Any]) -> str:
    kind, value = candidate
    if kind == "adv":
        return f"advancedFields {json.dumps(value)[:90]}"
    return f"operation {json.dumps(value)[:90]}"


async def _shapes_only(runner: Runner, probes: list[Probe]) -> int:
    ok = True
    for probe in probes:
        custom = probe.cf_type is not None
        fid = probe.system_id or await runner.create_custom_field(probe)
        await runner.add_to_edit_screen(fid)
        await asyncio.sleep(PROPAGATION_WAIT)
        accepted: str | None = None
        for index, candidate in enumerate(probe.candidates):
            payload = await runner.build_guard_payload(probe, fid, candidate, custom=custom)
            payload["state"] = "DISABLED"
            try:
                uuid = await runner.create_rule(payload)
                await runner.dialect.set_rule_state(uuid, enabled=False)
                accepted = f"candidate #{index} ({_describe_candidate(candidate)}) accepted"
                break
            except StintError as e:
                message = str(e)[:140]
                if index == len(probe.candidates) - 1:
                    accepted = f"FAIL all candidates rejected ({message})"
                    ok = False
        print(f"{probe.label}: {accepted}")
        await runner.remove_from_edit_screen(fid)
        if custom and fid in runner.fields:
            try:
                await runner.client.post_json(f"/rest/api/3/field/{fid}/trash", json={})
                await runner.client.delete(f"/rest/api/3/field/{fid}")
                runner.fields.remove(fid)
            except StintError as e:
                print(f"  cleanup FAILED for field {fid}: {e}")
    await runner.cleanup()
    print(f"shapes pass: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def _two_object_list(single: dict[str, Any], a: Any, b: Any) -> tuple[Any, Any]:
    key = next(iter(single))
    return [{key: a}], [{key: b}]


async def _resolve_values(runner: Runner, probe: Probe) -> tuple[Any, Any]:
    """Pre-set and violation values for a probe, creating what it needs.

    Single-value pickers take an object; multi-value ones take a list —
    Jira rejects a list for a single-value field ("GroupJsonBean out of
    START_ARRAY") and the single form for arrays ("data was not an
    array"). fixVersions/components are arrays even as system fields;
    priority takes {"id": <id>} (the string forms fail with a misleading
    "Specify the Priority (id or name) in the string format").
    """
    multi = bool(
        (probe.cf_type and "multi" in probe.cf_type.__name__.lower())
        or probe.system_id in ("fixVersions", "components")
    )
    if probe.needs_users:
        a, b = runner.me, runner.actor
        return ([{"id": a}], [{"id": b}]) if multi else ({"id": a}, {"id": b})
    if probe.needs_groups:
        a, b = runner.group_names[0], runner.group_names[1]
        return ([{"name": a}], [{"name": b}]) if multi else ({"name": a}, {"name": b})
    if probe.needs_versions:
        v1 = await runner.create_version(f"probe-v{int(time.time()) % 1000000}")
        v2 = await runner.create_version(f"probe-v{int(time.time()) % 1000000 + 1}")
        return ([{"id": v1}], [{"id": v2}]) if multi else ({"id": v1}, {"id": v2})
    if probe.needs_components:
        c1 = await runner.create_component(f"probe-c{int(time.time()) % 1000000}")
        c2 = await runner.create_component(f"probe-c{int(time.time()) % 1000000 + 1}")
        return [{"name": c1}], [{"name": c2}]
    if probe.needs_priorities:
        priorities = await runner.client.get_json("/rest/api/3/priority")
        ids = [str(p["id"]) for p in priorities][:2]
        return {"id": ids[0]}, {"id": ids[1]}
    return probe.pre_set, probe.violation


async def _live_probes(runner: Runner, probes: list[Probe]) -> int:
    table: list[tuple[str, str]] = []
    try:
        for probe in probes:
            custom = probe.cf_type is not None
            fid = probe.system_id or await runner.create_custom_field(probe)
            try:
                table.append(await _run_one_live_probe(runner, probe, fid, custom=custom))
            except StintError as e:
                table.append((probe.label, f"probe crashed: {str(e)[:160]}"))
                print(f"=== {probe.label}: probe crashed ({str(e)[:160]})")
            finally:
                await runner.remove_from_edit_screen(fid)
                if custom and fid in runner.fields:
                    try:
                        await runner.client.post_json(f"/rest/api/3/field/{fid}/trash", json={})
                        await runner.client.delete(f"/rest/api/3/field/{fid}")
                        runner.fields.remove(fid)
                        print(f"  cleanup: deleted field {fid}")
                    except StintError as e:
                        print(f"  cleanup FAILED for field {fid}: {e}")
    finally:
        await runner.cleanup()
    print("=== restore-form matrix (live) ===")
    for label, form in table:
        print(f"{label}: {form}")
    return 0


async def _run_one_live_probe(runner: Runner, probe: Probe, fid: str, *, custom: bool) -> tuple[str, str]:
    await runner.add_to_edit_screen(fid)
    await asyncio.sleep(PROPAGATION_WAIT)
    pre_set, violation = await _resolve_values(runner, probe)

    await runner.client.put_json(f"/rest/api/3/issue/{runner.issue_key}", json={"fields": {fid: pre_set}})
    print(f"--- {probe.label}: pre-set {json.dumps(pre_set)[:120]}")

    verdict = "FAIL (no candidate restored)"
    for index, candidate in enumerate(probe.candidates):
        payload = await runner.build_guard_payload(probe, fid, candidate, custom=custom)
        try:
            await runner.create_rule(payload)
        except StintError as e:
            # a create rejection kills only this candidate, not the type:
            # other value forms may be accepted
            verdict = f"candidate #{index} rejected at create ({str(e)[:110]})"
            print(f"    {verdict}")
            continue
        current = await runner.read_value(fid)
        if not runner.matches(current, pre_set):
            # a previous candidate's dead edit moved the value; re-set
            await runner.client.put_json(f"/rest/api/3/issue/{runner.issue_key}", json={"fields": {fid: pre_set}})
        await runner.client.put_json(f"/rest/api/3/issue/{runner.issue_key}", json={"fields": {fid: violation}})
        took = await runner.poll_restore(fid, pre_set)
        if took is not None:
            verdict = f"RESTORES in ~{took:.0f}s (candidate #{index}: {_describe_candidate(candidate)})"
            print(f"=== {probe.label}: {verdict}")
            return probe.label, _describe_candidate(candidate)
        verdict = f"candidate #{index} did not restore within {POLL_SECONDS:.0f}s ({_describe_candidate(candidate)})"
        print(f"    {verdict}")
        await runner.diagnose(fid)
        try:
            await runner.dialect.set_rule_state(runner.rules[-1], enabled=False)
            await runner.dialect.delete_rule(runner.rules[-1])
            runner.rules.pop()
        except StintError:
            pass
    print(f"=== {probe.label}: {verdict}")
    try:
        await runner.client.put_json(f"/rest/api/3/issue/{runner.issue_key}", json={"fields": {fid: pre_set}})
    except StintError:
        pass
    return probe.label, verdict


async def _run() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shapes-only", action="store_true", help="Acceptance pass only (no live reverts)")
    parser.add_argument("--kinds", help="Comma-separated probe labels to narrow (e.g. number,date)")
    args = parser.parse_args()

    probes = _build_probes()
    if args.kinds:
        wanted = {k.strip() for k in args.kinds.split(",")}
        probes = [p for p in probes if p.label in wanted]

    runner = Runner()
    await runner.setup_shared()
    if args.shapes_only:
        return await _shapes_only(runner, probes)
    return await _live_probes(runner, probes)


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    try:
        sys.exit(main())
    except NotFoundError as e:
        print(f"probe aborted: {e}")
        sys.exit(1)
