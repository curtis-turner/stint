"""One-off E2E probe (run manually): text + labels restore round trips.

Setup per field kind (text, labels):
  1. create a throwaway custom field
  2. add it to the SEC project's Edit screen tab
  3. pre-set a real value on the scratch issue (as the service)
  4. create a per-field guard (ENABLED, allow-list matches nobody)
  5. violate via REST PUT
  6. poll until the PRE-SET value is back (the finding-11 check: a restore
     that lands as empty/skipped reads as data loss)
  7. disable + delete the rule, remove the field from the tab, trash +
     delete the field, restore the original issue values

Usage: uv run python scripts/probe_text_labels_restore.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import StintError
from stint.fields import CustomField, LabelsField, TextField
from stint.schema.automation import ControlFieldGuard, ref_placeholder, substitute_refs
from stint.schema.roles import User

VERIFY_ENV = Path(".stint/verify.env")
EDIT_SCREEN_ID = 10159
EDIT_TAB_ID = 10168
PROJECT_ID = "10100"


def _env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


async def _main() -> int:
    env = _env()
    issue_key = env["ISSUE_KEY"]
    client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
    dialect = JiraCloudDialect(client)
    created_rules: list[str] = []
    created_fields: list[str] = []
    original_values: dict[str, object] = {}
    try:
        actor = await dialect.find_automation_actor_id()
        author = await dialect.my_account_id()

        kinds = [
            ("text", "com.atlassian.jira.plugin.system.customfieldtypes:textfield", "textfield"),
            ("labels", "com.atlassian.jira.plugin.system.customfieldtypes:labels", "labels"),
        ]
        for kind, type_key, _searcher in kinds:
            print(f"=== {kind} round trip ===")
            searcher = type_key.replace(":textfield", ":textsearcher").replace(":labels", ":labelsearcher")
            payload = await client.post_json(
                "/rest/api/3/field",
                json={
                    "name": f"stint probe {kind} ({int(time.time())})",
                    "type": type_key,
                    "description": "scripts/probe_text_labels_restore.py; trashed and deleted before exit.",
                    "searcherKey": searcher,
                },
            )
            field_id = str(payload["id"])
            created_fields.append(field_id)
            await client.post_json(
                f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields", json={"fieldId": field_id}
            )
            print(f"probe field {field_id} on Edit screen tab {EDIT_TAB_ID}")
            # Screen membership propagates lazily: a PUT issued immediately
            # after the add can still read "not on the appropriate screen".
            await asyncio.sleep(10.0)

            pre_set: list[str] | str = (
                "probe-original" if kind == "text" else ["probe-original-label", "probe-original-2"]
            )
            violation: list[str] | str = "probe-violation" if kind == "text" else ["violation-1", "violation-2"]
            is_text = kind == "text"

            def _matches(value: object, *, _text: bool = is_text, _target: object = pre_set) -> bool:
                if _text:
                    return value == _target
                return sorted(_target if isinstance(_target, list) else []) == sorted(
                    value if isinstance(value, list) else []
                )

            issue = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={field_id}")
            original_values[field_id] = (issue.get("fields") or {}).get(field_id)
            await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {field_id: pre_set}})
            print(f"pre-set {field_id}={pre_set!r}")

            field_obj: CustomField = (
                CustomField(alias="probe_text", name=kind, type=TextField, options=[])
                if kind == "text"
                else CustomField(alias="probe_labels", name=kind, type=LabelsField, options=[])
            )
            guard = ControlFieldGuard(
                alias="probe_guard",
                name=f"stint probe guard ({kind})",
                fields=[field_obj],
                allowed_writers=[User("00000000-0000-0000-0000-000000000000")],
            )
            rule_payload = guard.build_payload([field_obj])
            rule_payload = substitute_refs(rule_payload, {ref_placeholder("field", field_obj.alias): field_id})
            rule_payload = complete_rule_payload(
                rule_payload,
                uuid=mint_rule_uuid(),
                name=rule_payload["name"],
                description="scripts/probe_text_labels_restore.py; deleted before exit.",
                state="ENABLED",
                author_account_id=author,
                actor_account_id=actor,
                scope_apis=[f"ari:cloud:jira:db4af41e-c12f-4cf7-8619-87223f09d63f:project/{PROJECT_ID}"],
            )
            uuid = await dialect.create_rule(rule_payload)
            created_rules.append(uuid)
            print(f"guard ENABLED: uuid={uuid}")

            await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {field_id: violation}})
            print(f"violation {field_id}={violation!r}")

            t0 = time.monotonic()
            restored = False
            while time.monotonic() - t0 < 120:
                await asyncio.sleep(3.0)
                now = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={field_id}")
                value = (now.get("fields") or {}).get(field_id)
                if _matches(value):
                    print(f"PASS: restored to {json.dumps(value)[:120]} after ~{time.monotonic() - t0:.0f}s")
                    restored = True
                    break
            if not restored:
                now = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={field_id}")
                last = json.dumps((now.get("fields") or {}).get(field_id))[:160]
                print(f"FAIL: not restored in 120s; last value {last}")

            try:
                await dialect.set_rule_state(uuid, enabled=False)
                await dialect.delete_rule(uuid)
                created_rules.remove(uuid)
                print("guard disabled + deleted")
            except StintError as e:
                print(f"rule cleanup FAILED ({e})")

            await client.delete(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields/{field_id}")
            await client.post_json(f"/rest/api/3/field/{field_id}/trash", json={})
            await client.delete(f"/rest/api/3/field/{field_id}")
            created_fields.remove(field_id)
            print(f"probe field {field_id} removed from screen, trashed + deleted")
    finally:
        for uuid in list(created_rules):
            try:
                await dialect.set_rule_state(uuid, enabled=False)
                await dialect.delete_rule(uuid)
                print(f"cleanup: deleted rule {uuid}")
            except StintError as e:
                print(f"cleanup FAILED for rule {uuid}: {e}")
        for field_id in list(created_fields):
            try:
                await client.delete(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields/{field_id}")
            except StintError:
                pass
            try:
                await client.post_json(f"/rest/api/3/field/{field_id}/trash", json={})
                await client.delete(f"/rest/api/3/field/{field_id}")
                print(f"cleanup: deleted probe field {field_id}")
            except StintError as e:
                print(f"cleanup FAILED for field {field_id}: {e}")
        for field_id, original in original_values.items():
            try:
                await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {field_id: original}})
            except StintError as e:
                print(f"cleanup FAILED restoring {field_id} on {issue_key}: {e}")
    await client.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
