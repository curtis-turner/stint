"""One-off probe (run manually): canonical JQL field names + cascadeOption.

For the tier-2 JQL compilation fix. `POST /rest/api/3/jql/parse` validates
JQL in the caller's context WITHOUT executing a search -- a pure REST read,
nothing billed, no rules touched. Each candidate is sent as its own query;
a valid query returns a structure, an invalid one returns named errors.

Phase 1 probes fixed candidates against system fields. Phase 2 creates a
real cascading-select and a plain textfield custom field (shape probe:
create -> probe -> delete, LIFO cleanup in `finally`; no rule runs) because
`cascadeOption`/operator support is validated against the field's TYPE, and
a made-up cf id proves nothing (live: `cf[10001] = "parent"` parses VALID
even though the field does not exist -- only the cascadeOption function
check type-matched).

Usage: uv run python scripts/probe_jql_names.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

VERIFY_ENV = Path(".stint/verify.env")

# Phase 1: system-field names (attr spelling vs canonical JQL name).
PHASE1 = [
    # sanity -- attr name == JQL name (expected valid)
    'summary = "x"',
    'status = "x"',
    'priority = "x"',
    'labels = "x"',
    'created >= "2026/01/01"',
    'updated = "x"',
    'reporter = "x"',
    'assignee = "x"',
    'creator = "x"',
    'parent = "PLAT-1"',
    # offenders -- raw snake_case attr spellings (expected INVALID)
    'fix_versions = "1.0"',
    'components = "c"',
    'versions = "1.0"',
    'affects_versions = "1.0"',
    'duedate = "2026/01/01"',
    # canonical JQL names (expected valid)
    'fixVersion = "1.0"',
    'component = "c"',
    'affectedVersion = "1.0"',
    'due = "2026/01/01"',
    'dueDate = "2026/01/01"',
    # likely-unqueryable attrs (expected INVALID, message recorded)
    'timetracking = "1h"',
    'statusCategory = "To Do"',
    'environment = "x"',
    'security = "x"',
    # summary: docs say TEXT field -> only ~ / !~ / IS
    'summary ~ "x"',
    'summary !~ "x"',
    'summary in ("a", "b")',
    "summary is EMPTY",
    'description ~ "x"',
    'environment ~ "x"',
]


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


def _parse(client: httpx.Client, base: str, queries: list[str]) -> dict[str, object]:
    resp = client.post(
        f"{base}/rest/api/3/jql/parse",
        json={"queries": queries},
        timeout=30.0,
    )
    print(f"POST jql/parse ({len(queries)} queries) -> {resp.status_code}")
    if resp.status_code != 200:
        print(resp.text[:2000])
        sys.exit(1)
    return {r["query"]: r for r in resp.json()["queries"]}


def _report(queries: list[str], results: dict[str, object]) -> None:
    for q in queries:
        r = results[q]
        errors = r.get("errors") if isinstance(r, dict) else None
        if errors:
            msgs = [e if isinstance(e, str) else e.get("message", "?") for e in errors]
            print(f"INVALID  {q}\n         -> {'; '.join(msgs)[:180]}")
        else:
            print(f"VALID    {q}")


# Phase 2: real cascading-select + textfield ids, probed then deleted.
CASCADE_TYPE = "com.atlassian.jira.plugin.system.customfieldtypes:cascadingselect"
TEXT_TYPE = "com.atlassian.jira.plugin.system.customfieldtypes:textfield"


def _create_field(client: httpx.Client, base: str, name: str, type_id: str) -> str | None:
    resp = client.post(
        f"{base}/rest/api/3/field",
        json={
            "name": name,
            "type": type_id,
            "description": "scripts/probe_jql_names.py; deleted before exit.",
            # No searcherKey: Jira picks the type's default (live: an explicit
            # "cascadingsearcher" 400s "Unknown searcher chosen").
        },
        timeout=30.0,
    )
    if resp.status_code in (200, 201):
        return str(resp.json()["id"])
    print(f"create {type_id} -> {resp.status_code}: {resp.text[:300]}")
    return None


def _parse_with_retry(client: httpx.Client, base: str, queries: list[str], attempts: int = 4) -> dict[str, object]:
    """Parse, retrying briefly: a just-created field is not parse-visible
    immediately ("Field 'cf[N]' does not exist or you do not have
    permission", live). Validation context lags creation by a few seconds."""
    import time as _time

    results: dict[str, object] = {}
    for attempt in range(attempts):
        results = _parse(client, base, queries)
        visible = all(
            not (isinstance(r, dict) and r.get("errors"))
            or any(
                "does not exist" not in (e if isinstance(e, str) else e.get("message", ""))
                for e in (r.get("errors") or [])
            )
            for r in results.values()
        )
        if visible or attempt == attempts - 1:
            return results
        print("  (fresh field not parse-visible yet; retrying in 3s)")
        _time.sleep(3)
    return results


def _delete_field(client: httpx.Client, base: str, field_id: str) -> None:
    resp = client.delete(f"{base}/rest/api/3/field/{field_id}", timeout=30.0)
    print(f"delete {field_id} -> {resp.status_code}")


def _main() -> None:
    env = _load_env()
    base = env["JIRA_URL"]
    auth = (env["SERVICE_EMAIL"], env["SERVICE_TOKEN"])
    with httpx.Client(auth=auth) as client:
        print("── phase 1: system-field names ──")
        _report(PHASE1, _parse(client, base, PHASE1))

        stamp = int(time.time())
        cascade_id = _create_field(client, base, f"stint jql probe cascade ({stamp})", CASCADE_TYPE)
        text_id = _create_field(client, base, f"stint jql probe text ({stamp})", TEXT_TYPE)
        try:
            if cascade_id:
                num = cascade_id.removeprefix("customfield_")
                print(f"── phase 2: cascading {cascade_id} ──")
                q2 = [
                    f'cf[{num}] = "parent"',
                    f'cf[{num}] in cascadeOption("parent")',
                    f'cf[{num}] in cascadeOption("parent", "child")',
                    f"cf[{num}] in cascadeOption(none)",
                    f'cf[{num}] not in cascadeOption("parent")',
                    f'cf[{num}] ~ "parent"',
                    f"cf[{num}] is EMPTY",
                    f'cf[{num}] in ("parent", "child")',
                    f'cf[{num}] in ("parent")',
                ]
                _report(q2, _parse_with_retry(client, base, q2))
            if text_id:
                num = text_id.removeprefix("customfield_")
                print(f"── phase 2: textfield {text_id} ──")
                q3 = [
                    f'cf[{num}] = "x"',
                    f'cf[{num}] ~ "x"',
                    f'cf[{num}] in ("a", "b")',
                    f"cf[{num}] is EMPTY",
                ]
                _report(q3, _parse_with_retry(client, base, q3))
        finally:
            if cascade_id:
                _delete_field(client, base, cascade_id)
            if text_id:
                _delete_field(client, base, text_id)
    print("probe complete (validation only; nothing executed)", file=sys.stderr)


if __name__ == "__main__":
    _main()
