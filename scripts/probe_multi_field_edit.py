"""One-off E2E probe (run manually): multi-field edits, one rule per field.

Verifies the fix's load-bearing assumption: when ONE edit changes TWO
guarded fields at once, each per-field rule fires and restores ITS OWN
field (not the event's first change). Setup:

  1. create two throwaway text fields, add both to the Edit screen
  2. pre-set A='probe-orig-a', B='probe-orig-b' on the scratch issue
  3. one guard rule per field (ENABLED, allow-list matches nobody)
  4. ONE PUT that changes both fields simultaneously
  5. poll until BOTH pre-set values are back; then read the changelog
     and check each revert entry restored the right field
  6. full cleanup: rules deleted, fields off the screen + trashed +
     deleted, issue values restored

Failure signature this probe exists to catch: rule B restoring B to
A's pre-set value (event-global fieldChange).

Usage: uv run python scripts/probe_multi_field_edit.py
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import StintError
from stint.fields import CustomField, TextField
from stint.schema.automation import ControlFieldGuard, ref_placeholder, substitute_refs
from stint.schema.roles import User

VERIFY_ENV = Path(".stint/verify.env")
EDIT_SCREEN_ID = 10159
EDIT_TAB_ID = 10168
PROJECT_ID = "10100"
CLOUD_ID = "db4af41e-c12f-4cf7-8619-87223f09d63f"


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
    ok = True
    try:
        actor = await dialect.find_automation_actor_id()
        author = await dialect.my_account_id()

        fields: dict[str, str] = {}
        for kind in ("a", "b"):
            payload = await client.post_json(
                "/rest/api/3/field",
                json={
                    "name": f"stint multi-field probe {kind} ({int(time.time())})",
                    "type": "com.atlassian.jira.plugin.system.customfieldtypes:textfield",
                    "description": "scripts/probe_multi_field_edit.py; trashed and deleted before exit.",
                    "searcherKey": "com.atlassian.jira.plugin.system.customfieldtypes:textsearcher",
                },
            )
            field_id = str(payload["id"])
            fields[kind] = field_id
            created_fields.append(field_id)
            await client.post_json(
                f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields", json={"fieldId": field_id}
            )
            original = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={field_id}")
            original_values[field_id] = (original.get("fields") or {}).get(field_id)
        print(f"probe fields on the Edit screen: {fields}")
        await asyncio.sleep(10.0)  # screen membership propagates lazily

        pre_set = {"a": "probe-orig-a", "b": "probe-orig-b"}
        violation = {"a": "probe-violation-a", "b": "probe-violation-b"}
        await client.put_json(
            f"/rest/api/3/issue/{issue_key}",
            json={"fields": {fields["a"]: pre_set["a"], fields["b"]: pre_set["b"]}},
        )
        print(f"pre-set: {pre_set}")

        for kind, field_id in fields.items():
            field_obj = CustomField(alias=f"probe_multi_{kind}", name=kind, type=TextField, options=[])
            guard = ControlFieldGuard(
                alias=f"probe_multi_guard_{kind}",
                name=f"stint multi-field guard ({kind})",
                fields=[field_obj],
                allowed_writers=[User("00000000-0000-0000-0000-000000000000")],
            )
            rule_payload = guard.build_payload([field_obj])
            rule_payload = substitute_refs(rule_payload, {ref_placeholder("field", field_obj.alias): field_id})
            rule_payload = complete_rule_payload(
                rule_payload,
                uuid=mint_rule_uuid(),
                name=rule_payload["name"],
                description="scripts/probe_multi_field_edit.py; deleted before exit.",
                state="ENABLED",
                author_account_id=author,
                actor_account_id=actor,
                scope_apis=[f"ari:cloud:jira:{CLOUD_ID}:project/{PROJECT_ID}"],
            )
            uuid = await dialect.create_rule(rule_payload)
            created_rules.append(uuid)
            print(f"guard {kind} ENABLED: uuid={uuid}")

        # ONE edit that changes both guarded fields simultaneously.
        await client.put_json(
            f"/rest/api/3/issue/{issue_key}",
            json={"fields": {fields["a"]: violation["a"], fields["b"]: violation["b"]}},
        )
        print(f"simultaneous violation PUT: {violation}")

        def _matches(value: object, target: str) -> bool:
            return value == target

        t0 = time.monotonic()
        restored: dict[str, bool] = {}
        while time.monotonic() - t0 < 120:
            await asyncio.sleep(3.0)
            for kind, field_id in fields.items():
                if restored.get(kind):
                    continue
                now = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={field_id}")
                value = (now.get("fields") or {}).get(field_id)
                if _matches(value, pre_set[kind]):
                    restored[kind] = True
                    print(f"PASS: {kind} ({field_id}) restored to {value!r} after ~{time.monotonic() - t0:.0f}s")
            if all(restored.get(k, False) for k in fields):
                break
        for kind in fields:
            if not restored.get(kind):
                ok = False
                now = await client.get_json(f"/rest/api/3/issue/{issue_key}?fields={fields[kind]}")
                value = (now.get("fields") or {}).get(fields[kind])
                print(f"FAIL: {kind} not restored in 120s; last value {value!r}")

        # The corruption signature: a field restored to the OTHER field's
        # pre-set value would read as restored-but-wrong above only if the
        # two pre-sets were equal, so assert per-field from the changelog.
        log = await client.get_json(f"/rest/api/3/issue/{issue_key}/changelog", params={"maxResults": 100})
        entries = sorted(log.get("values") or [], key=lambda e: e.get("created") or "", reverse=True)
        for e in entries[:8]:
            age = time.time() - _epoch(e.get("created", ""))
            if age > 600:
                break
            author = (e.get("author") or {}).get("displayName", "?")
            items = [(i.get("field"), i.get("fromString"), i.get("toString")) for i in e.get("items") or []]
            print(f"  changelog ({age:.0f}s ago) by {author}: {items}")
            for _field, from_string, to_string in items:
                if author == "Automation for Jira":
                    expected_from = {"a": violation["a"], "b": violation["b"]}
                    expected_to = {"a": pre_set["a"], "b": pre_set["b"]}
                    by_field = next(
                        (k for k, fid in fields.items() if fid and f"multi-field probe {k}" in _field), None
                    )
                    if by_field and from_string != expected_from[by_field]:
                        ok = False
                        print(f"  FAIL: revert restored {by_field} from the WRONG previous value ({from_string!r})")
                    if by_field and to_string != expected_to[by_field]:
                        ok = False
                        print(f"  FAIL: revert wrote the WRONG value into {by_field} ({to_string!r})")
    finally:
        for uuid in list(created_rules):
            try:
                await dialect.set_rule_state(uuid, enabled=False)
                await dialect.delete_rule(uuid)
                created_rules.remove(uuid)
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
                created_fields.remove(field_id)
                print(f"cleanup: deleted probe field {field_id}")
            except StintError as e:
                print(f"cleanup FAILED for field {field_id}: {e}")
        for field_id, original in original_values.items():
            try:
                await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {field_id: original}})
            except StintError:
                pass
    await client.close()
    print(f"VERDICT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def _epoch(jira_ts: str) -> float:
    try:
        from datetime import datetime

        return datetime.fromisoformat(jira_ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
