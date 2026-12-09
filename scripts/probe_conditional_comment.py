#!/usr/bin/env python3
"""Live probe: conditional guard comment (.stint env).

The guard's comment posts even when Automation's Edit action skipped the
restore (editmeta follows the Edit screen; the action still reports
success). The candidate fix is a compare condition between the Edit and
the Comment actions: compare the field's CURRENT value against the value
the restore would have written, and let the rule stop there on success
(no comment) and continue on failure (comment). The compare-condition
component shape is undocumented; this probe pins it and verifies the
execution semantics live, both ways:

- **restore path** (field on the Edit screen): the restore lands, the
  compare goes EQUALS, the run stops before the comment -> NO comment.
- **skipped path** (field off the Edit screen): the Edit action ignores
  the field, the compare stays NOT_EQUALS, the run continues -> comment.

Candidate compare pairs differ in the smart values (the current-value
side of a select field renders differently per form). Modes:

  --shapes-only   acceptance pass only (create DISABLED, echo, delete)
  (default)       full live execution matrix, both scenarios per candidate

Every rule / field / option is cleaned up; the scratch issue's field is
restored to its pre-set value.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import StintError
from stint.fields import SelectField
from stint.schema.automation import ControlFieldGuard
from stint.schema.roles import User

VERIFY_ENV = Path(".stint/verify.env")
PROJECT_KEY = "SEC"
PROJECT_ID = "10100"
CLOUD_ID = "db4af41e-c12f-4cf7-8619-87223f09d63f"
EDIT_SCREEN_ID = 10159
EDIT_TAB_ID = 10168
POLL_SECONDS = 90.0
PROPAGATION_WAIT = 10.0
NOBODY = "00000000-0000-0000-0000-000000000000"
MARKER = "conditional-comment probe"

OPTION_A = "probe-a"
OPTION_B = "probe-b"

COMPARE_CONDITION_TYPE = "jira.comparator.condition"
ACTION_COMMENT = "jira.issue.comment"
ACTION_EDIT_ISSUE = "jira.issue.edit"


def _compare_candidates(field_id: str) -> list[tuple[str, dict[str, str]]]:
    """(label, value) candidates for the compare condition.

    The SECOND side is the value the restore writes for a select field:
    the raw option id ({{fieldChange.from}}) or its display text
    ({{fieldChange.fromString}}). The FIRST side reads the field's
    current value back off the issue — the uncertain half.
    """
    return [
        (
            "issue.raw vs fromString",
            {"first": f"{{{{issue.{field_id}}}}}", "second": "{{fieldChange.fromString}}", "operator": "NOT_EQUALS"},
        ),
        (
            "issue.value vs fromString",
            {
                "first": f"{{{{issue.{field_id}.value}}}}",
                "second": "{{fieldChange.fromString}}",
                "operator": "NOT_EQUALS",
            },
        ),
        (
            "issue.id vs from",
            {"first": f"{{{{issue.{field_id}.id}}}}", "second": "{{fieldChange.from}}", "operator": "NOT_EQUALS"},
        ),
        (
            "issue.raw vs from",
            {"first": f"{{{{issue.{field_id}}}}}", "second": "{{fieldChange.from}}", "operator": "NOT_EQUALS"},
        ),
    ]


def _guard_with_compare(field_id: str, compare_value: dict[str, str], *, if_block: bool = False) -> dict[str, Any]:
    """The known-good one-field guard payload with the comment action
    gated by a compare condition (flat chain, or inside an if-block)."""
    guard = ControlFieldGuard(
        alias="probe_cond_guard",
        name="stint conditional-comment probe",
        fields=["Summary"],
        allowed_writers=[User(NOBODY)],
    )
    # The payload is built for Summary; swap the trigger to the probe field.
    payload = guard.build_payload(["Summary"])
    payload["trigger"]["value"]["fields"] = [{"value": field_id, "type": "field"}]
    edit = next(c for c in payload["components"] if c.get("type") == ACTION_EDIT_ISSUE)
    edit["value"]["operations"][0]["field"] = {"type": "ID", "value": field_id}
    edit["value"]["operations"][0]["fieldType"] = "com.atlassian.jira.plugin.system.customfieldtypes:select"
    # The select restore form (verified live, see the restore-form matrix):
    edit["value"]["operations"][0]["value"] = {"type": "SMART", "value": "{{fieldChange.from}}"}
    comment = next(c for c in payload["components"] if c.get("type") == ACTION_COMMENT)
    comment["value"]["comment"] = f"{MARKER}: the restore did not land (field still differs from its previous value)."
    payload["components"] = [c for c in payload["components"] if c.get("type") != ACTION_COMMENT]

    comparator = {
        "component": "CONDITION",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 1,
        "type": COMPARE_CONDITION_TYPE,
        "value": dict(compare_value),
        "children": [],
        "conditions": [],
        "connectionId": None,
    }
    if not if_block:
        # Flat chain: edit -> comparator (stops the run on success) -> comment.
        payload["components"].extend([edit, comparator, comment])
        return payload

    # If-block variant: container wraps the if-block; the block carries
    # its condition in `conditions` and the branch action in `children`
    # (the export structure; parent ids are server-assigned on create).
    if_block_component = {
        "component": "CONDITION_BLOCK",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 1,
        "type": "jira.condition.if.block",
        "value": {"conditionMatchType": "ALL"},
        "children": [comment],
        "conditions": [comparator],
        "connectionId": None,
    }
    container = {
        "component": "CONDITION",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 1,
        "type": "jira.condition.container.block",
        "value": None,
        "children": [if_block_component],
        "conditions": [],
        "connectionId": None,
    }
    payload["components"].extend([edit, container])
    return payload


async def _create(rule_name: str, payload: dict[str, Any], dialect: JiraCloudDialect, me: str, actor: str) -> str:
    payload = complete_rule_payload(
        payload,
        uuid=mint_rule_uuid(),
        name=rule_name,
        description="scripts/probe_conditional_comment.py; deleted before exit.",
        state="DISABLED",
        author_account_id=me,
        actor_account_id=actor,
        scope_apis=[f"ari:cloud:jira:{CLOUD_ID}:project/{PROJECT_ID}"],
    )
    return await dialect.create_rule(payload)


async def _echo_components(dialect: JiraCloudDialect, uuid: str) -> list[dict[str, Any]]:
    echo = await dialect.get_rule(uuid)
    return echo.get("components") or []


async def _shapes_only(client: JiraHTTPClient, dialect: JiraCloudDialect, me: str, actor: str) -> int:
    created: list[str] = []
    try:
        field_id = await _make_field(client)
        for label, compare_value in _compare_candidates(field_id):
            for if_block in (False, True):
                variant = f"{label}{' + if-block' if if_block else ' (flat)'}"
                name = f"stint cond probe (shape) {mint_rule_uuid()}"
                try:
                    payload = _guard_with_compare(field_id, compare_value, if_block=if_block)
                    uuid = await _create(name, payload, dialect, me, actor)
                    created.append(uuid)
                    comps = await _echo_components(dialect, uuid)
                    types = [c.get("type") for c in comps]
                    print(f"{variant}: ACCEPTED; echo component types = {types}")
                except StintError as e:
                    print(f"{variant}: REJECTED: {str(e)[:600]}")
    finally:
        for uuid in created:
            try:
                await dialect.delete_rule(uuid)
            except StintError as e:
                print(f"cleanup FAILED for {uuid}: {e}")
        await client.close()
    return 0


async def _make_field(client: JiraHTTPClient) -> str:
    payload = await client.post_json(
        "/rest/api/3/field",
        json={
            "name": f"stint cond probe {int(time.time())}",
            "type": SelectField.jira_type_id,
            "description": "scripts/probe_conditional_comment.py; trashed and deleted before exit.",
            "searcherKey": SelectField.searcher_key,
        },
    )
    fid = str(payload["id"])
    # options live on the field's (single) context:
    ctx = await client.get_json(f"/rest/api/3/field/{fid}/contexts", params={"maxResults": 5})
    context_id = (ctx.get("values") or [{}])[0].get("id")
    await client.post_json(
        f"/rest/api/3/field/{fid}/context/{context_id}/option",
        json={"options": [{"value": OPTION_A}, {"value": OPTION_B}]},
    )
    await client.post_json(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields", json={"fieldId": fid})
    await asyncio.sleep(PROPAGATION_WAIT)
    return fid


async def _drop_field_from_edit_screen(client: JiraHTTPClient, field_id: str) -> None:
    try:
        await client.delete(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields/{field_id}")
    except StintError as e:
        print(f"    WARN: screen-field removal raised: {str(e)[:120]}")
    # editmeta caches lag: verify the field is really gone before trusting
    # the "restore skipped" premise (a failed removal made the first run's
    # failure scenario a success scenario).
    for _ in range(3):
        await asyncio.sleep(PROPAGATION_WAIT)
        tab_fields = await client.get_json(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields")
        present = any(str(f.get("fieldId") or (f.get("field") or {}).get("id")) == field_id for f in tab_fields)
        if not present:
            return
        print("    WARN: field still on the Edit screen; retrying removal")
        try:
            await client.delete(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields/{field_id}")
        except StintError:
            pass
    raise SystemExit("could not remove the probe field from the Edit screen — aborting (results would lie)")


async def _read_value(client: JiraHTTPClient, issue_key: str, field_id: str) -> Any:
    issue = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={field_id}")
    return (issue.get("fields") or {}).get(field_id)


async def _write_value(client: JiraHTTPClient, issue_key: str, field_id: str, option: str) -> None:
    await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {field_id: {"value": option}}})


async def _comments_with_marker(client: JiraHTTPClient, issue_key: str, since: float) -> int:
    """Comments containing the marker, authored after `since` (epoch s)."""
    payload = await client.get_json(
        f"/rest/api/3/issue/{issue_key}/comment", params={"maxResults": 50, "orderby": "-created"}
    )
    count = 0
    for c in payload.get("comments") or []:
        created = c.get("created") or ""
        try:
            ts = time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        except ValueError:
            continue
        if ts < since - 5:
            continue
        body = c.get("body") or {}
        text = " ".join(node.get("text", "") for node in _walk_text(body))
        if MARKER in text:
            count += 1
    return count


def _walk_text(node: Any):
    if isinstance(node, dict):
        if node.get("type") == "text":
            yield node
        for v in node.values():
            yield from _walk_text(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_text(v)


def _epoch(ts_text: str) -> float:
    try:
        return time.mktime(time.strptime(ts_text[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except ValueError:
        return 0.0


async def _wait_quiet(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _live(client: JiraHTTPClient, dialect: JiraCloudDialect, me: str, actor: str, issue_key: str) -> int:
    field_id = await _make_field(client)
    created: list[str] = []
    results: list[tuple[str, str]] = []
    try:
        for label, compare_value in _compare_candidates(field_id):
            verdict = await _run_candidate(
                client, dialect, me, actor, issue_key, field_id, label, compare_value, created
            )
            results.append((label, verdict))
            if "PASSES BOTH" in verdict:
                break
    finally:
        for uuid in created:
            try:
                await dialect.set_rule_state(uuid, enabled=False)
                await dialect.delete_rule(uuid)
                print(f"cleanup: deleted rule {uuid}")
            except StintError as e:
                print(f"cleanup FAILED for rule {uuid}: {e}")
        print("=== conditional-comment matrix (live) ===")
        for label, verdict in results:
            print(f"{label}: {verdict}")
        # Restore the scratch issue's field to option A best-effort.
        try:
            await _write_value(client, issue_key, field_id, OPTION_A)
        except StintError:
            pass
        # Remove the probe field from the Edit screen, then trash + delete.
        await _drop_field_from_edit_screen(client, field_id)
        try:
            await client.post_json(f"/rest/api/3/field/{field_id}/trash", json={})
            await client.delete(f"/rest/api/3/field/{field_id}")
            print(f"cleanup: deleted field {field_id}")
        except StintError as e:
            print(f"cleanup FAILED for field {field_id}: {e}")
        await client.close()
    return 0


async def _run_candidate(
    client: JiraHTTPClient,
    dialect: JiraCloudDialect,
    me: str,
    actor: str,
    issue_key: str,
    field_id: str,
    label: str,
    compare_value: dict[str, str],
    created: list[str],
) -> str:
    # Fresh field per candidate: field ON the edit screen for the restore
    # scenario, then REMOVED for the skipped scenario.
    await _write_value(client, issue_key, field_id, OPTION_A)
    name = f"stint cond probe ({label}) {mint_rule_uuid()}"
    payload = _guard_with_compare(field_id, compare_value)
    try:
        uuid = await _create(name, payload, dialect, me, actor)
    except StintError as e:
        return f"create rejected ({str(e)[:120]})"
    created.append(uuid)
    await dialect.set_rule_state(uuid, enabled=True)
    print(f"--- {label}: rule enabled")

    # Scenario 1: restore succeeds -> expect NO comment.
    await _write_value(client, issue_key, field_id, OPTION_B)  # violation
    t_violation = time.time()
    restored = None
    while time.time() - t_violation < POLL_SECONDS:
        await asyncio.sleep(3.0)
        value = await _read_value(client, issue_key, field_id)
        if isinstance(value, dict) and value.get("value") == OPTION_A:
            restored = time.time() - t_violation
            break
    if restored is None:
        return f"FAIL: restore did not land within {POLL_SECONDS:.0f}s — compare semantics untestable"
    await _wait_quiet(25.0)  # grace for a wrongly-gated comment
    late = await _comments_with_marker(client, issue_key, t_violation)
    if late:
        return f"FAIL: comment fired on the SUCCESS path (restore ~{restored:.0f}s) — gate backwards"
    print(f"    scenario 1 (restore path): restored ~{restored:.0f}s, no comment — gate held")

    # Scenario 2: field off the Edit screen -> Edit action skips -> expect comment.
    await _drop_field_from_edit_screen(client, field_id)
    await _write_value(client, issue_key, field_id, OPTION_A)
    await _write_value(client, issue_key, field_id, OPTION_B)  # violation
    t_violation2 = time.time()
    commented = False
    while time.time() - t_violation2 < POLL_SECONDS:
        await asyncio.sleep(5.0)
        if await _comments_with_marker(client, issue_key, t_violation2):
            commented = True
            break
    value = await _read_value(client, issue_key, field_id)
    still_b = isinstance(value, dict) and value.get("value") == OPTION_B
    if commented and still_b:
        return (
            f"PASSES BOTH (restore ~{restored:.0f}s, no comment on success; "
            f"comment on skipped restore, field left violating)"
        )
    if commented and not still_b:
        return "FAIL: comment fired but the restore LANDED — semantics inverted"
    return (
        f"FAIL: no comment on the skipped-restore path "
        f"(value {'stayed violating' if still_b else 'changed unexpectedly'})"
    )


async def _run() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shapes-only", action="store_true")
    args = parser.parse_args()

    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    issue_key = env["ISSUE_KEY"]
    client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
    dialect = JiraCloudDialect(client)
    me = await dialect.my_account_id()
    actor = await dialect.find_automation_actor_id()
    print(f"me: {me}  actor: {actor}  issue: {issue_key}")
    if args.shapes_only:
        return await _shapes_only(client, dialect, me, actor)
    return await _live(client, dialect, me, actor, issue_key)


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
