"""One-off probe (run manually): creator settable on create? readonlyfield writable?

For the tier-3 write-trap guards. Evidence needed:

  1. ``creator`` on CREATE: is it accepted or 400? (update side is settled:
     ``/issue/KEY/editmeta`` does not list creator or status -- not editable)
  2. ``readonlyfield`` (Text Field (read only)): the coverage review claimed
     writes always fail; Atlassian's KB says the type is read-only in the
     UI but API-writable. Decided live: create one, add it to the same
     screen tab as an existing editable field, PUT a value on a throwaway
     issue.

All shape probes on throwaway objects, LIFO cleanup in ``finally``:
throwaway issue deleted, screen membership removed, field deleted. No
automation rules, nothing billed.

Usage: uv run python scripts/probe_write_traps.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

VERIFY_ENV = Path(".stint/verify.env")
PROJECT = "SEC"
READONLY_TYPE = "com.atlassian.jira.plugin.system.customfieldtypes:readonlyfield"


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


def _describe(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        errors = body.get("errors") or {}
        msgs = [f"{k}: {v}" for k, v in errors.items()] or [str(body)[:200]]
        return f"{resp.status_code} | " + "; ".join(msgs)
    except Exception:
        return f"{resp.status_code} | {resp.text[:200]}"


def main() -> None:
    env = _load_env()
    base = env["JIRA_URL"]
    c = httpx.Client(auth=(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]), timeout=30.0)

    me = c.get(f"{base}/rest/api/3/myself").json()
    account_id = me["accountId"]
    print(f"acting accountId: {account_id}")

    # Reference issue for issuetype name + existing screen discovery.
    ref = c.get(f"{base}/rest/api/3/issue/{env['ISSUE_KEY']}", params={"fields": "issuetype"}).json()
    issue_type = ref["fields"]["issuetype"]["name"]
    field_id = None
    issue_key = None
    screen_id = tab_id = None
    try:
        # 1. creator on create
        r = c.post(
            f"{base}/rest/api/3/issue",
            json={
                "fields": {
                    "project": {"key": PROJECT},
                    "issuetype": {"name": issue_type},
                    "summary": "stint write-trap probe (deleted before exit)",
                    "creator": {"accountId": account_id},
                }
            },
        )
        print(f"CREATE with creator  -> {_describe(r)}")
        if r.status_code in (200, 201):
            issue_key = r.json()["key"]
            print(f"  (created {issue_key} -- creator ACCEPTED on create; deleting later)")

        # 2. readonlyfield write path
        stamp = int(time.time())
        r = c.post(
            f"{base}/rest/api/3/field",
            json={
                "name": f"stint readonly probe ({stamp})",
                "type": READONLY_TYPE,
                "description": "scripts/probe_write_traps.py; deleted before exit.",
            },
        )
        print(f"create readonlyfield -> {_describe(r)}")
        if r.status_code in (200, 201):
            field_id = r.json()["id"]
            # Attach to the same screen tab as an already-editable field,
            # so "not on the appropriate screen" cannot mask the verdict.
            # SEC's edit screen (listed via /rest/api/3/screens).
            screen_id, tab_id = 10159, None
            tabs = c.get(f"{base}/rest/api/3/screens/{screen_id}/tabs").json()
            tab_id = tabs[0]["id"] if isinstance(tabs, list) and tabs else None
            if screen_id:
                r_add = c.post(
                    f"{base}/rest/api/3/screens/{screen_id}/tabs/{tab_id}/fields",
                    json={"fieldId": field_id},
                )
                print(f"add to screen {screen_id}/{tab_id} -> {_describe(r_add)}")
                if issue_key is None:
                    r = c.post(
                        f"{base}/rest/api/3/issue",
                        json={
                            "fields": {
                                "project": {"key": PROJECT},
                                "issuetype": {"name": issue_type},
                                "summary": "stint write-trap probe (deleted before exit)",
                                # SEC's create screen requires Severity.
                                "customfield_10320": {"value": "S3"},
                            }
                        },
                    )
                    print(f"CREATE plain         -> {_describe(r)}")
                    if r.status_code in (200, 201):
                        issue_key = r.json()["key"]
                if issue_key:
                    r = c.put(
                        f"{base}/rest/api/3/issue/{issue_key}",
                        json={"fields": {field_id: "probe value"}},
                    )
                    print(f"PUT readonly value   -> {_describe(r)}")
                    if r.status_code == 204:
                        print("  (readonlyfield ACCEPTED via PUT -- type is UI-read-only, API-writable)")
            else:
                print("no anchor screen found; skipping readonly write test")
    finally:
        if field_id and screen_id and tab_id:
            r = c.delete(f"{base}/rest/api/3/screens/{screen_id}/tabs/{tab_id}/fields/{field_id}")
            print(f"remove from screen   -> {r.status_code}")
        if field_id:
            r = c.delete(f"{base}/rest/api/3/field/{field_id}")
            print(f"delete field         -> {r.status_code}")
        if issue_key:
            r = c.delete(f"{base}/rest/api/3/issue/{issue_key}")
            print(f"delete issue         -> {r.status_code}")
    print("probe complete", file=sys.stderr)


if __name__ == "__main__":
    main()
