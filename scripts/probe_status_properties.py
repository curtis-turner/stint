#!/usr/bin/env python3
"""Live probe: workflow status properties round-trip (.stint env).

stint now declares workflow-scoped status properties
(``Workflow.status_properties``); the bulk create/update payloads carry
``properties`` on the workflow's status NODES (StatusLayoutUpdate). This
probe verifies the round-trip live on the .stint tenant, company-managed:

  1. create one scratch GLOBAL workflow whose status node carries
     ``{"jira.issue.editable": "false"}``
  2. GET /workflows/search -> echo the node's properties
  3. POST /workflows/update -> flip the property -> echo again
  4. POST /workflows/update -> REMOVE the property -> echo again
  5. delete the workflow (classic DELETE /workflow/{id}; an inactive
     unused workflow otherwise lingers named "stint ... probe")

Consumes NO automation steps: workflow configuration writes never
execute automation rules (only rule RUNS bill).
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.exceptions import StintError

VERIFY_ENV = Path(".stint/verify.env")
PROPERTY_ON = {"jira.issue.editable": "false"}
PROPERTY_FLIPPED = {"jira.issue.editable": "true"}
# The docs say company-managed statusReferences need not be UUIDs; this
# build rejects non-UUID references outright ("The reference
# stint-probe-status is not a UUID.") — mint one like stint does.
REFERENCE = str(__import__("uuid").uuid4())


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


def _workflow_payload(name: str, properties: dict[str, str], status_reference: str) -> dict[str, Any]:
    return {
        "name": name,
        "description": "scripts/probe_status_properties.py; deleted before exit.",
        "statuses": [
            {
                "statusReference": status_reference,
                **({"properties": dict(properties)} if properties else {}),
            }
        ],
        "transitions": [{"id": "1", "name": "Create", "type": "INITIAL", "toStatusReference": status_reference}],
    }


def _top_statuses(name: str, status_reference: str) -> list[dict[str, Any]]:
    return [{"name": name, "statusCategory": "IN_PROGRESS", "statusReference": status_reference}]


async def _echo_workflow(client: JiraHTTPClient, name: str) -> dict[str, Any] | None:
    payload = await client.get_json("/rest/api/3/workflows/search", params={"queryString": name, "maxResults": 5})
    for entry in payload.get("values") or []:
        if str(entry.get("name", "")).lower() == name.lower():
            return entry
    return None


def _node_properties(entry: dict[str, Any], status_reference: str) -> Any:
    for node in entry.get("statuses") or []:
        if str(node.get("statusReference", "")) in (status_reference,):
            return node.get("properties")
    return None


async def _update_workflows(client: JiraHTTPClient, payload: dict[str, Any]) -> dict[str, Any]:
    """POST /workflows/update with the 409 conflict handled: a previous
    update's async workflow task can still be running ("Other workflow
    updates are in progress"); wait, then retry. Also awaits any taskId
    the response embeds."""
    import asyncio

    for attempt in range(4):
        try:
            response = await client.post_json("/rest/api/3/workflows/update", json=payload)
            break
        except StintError as e:
            if "in progress" not in str(e) or attempt == 3:
                raise
            await asyncio.sleep(4.0 * (attempt + 1))
    task_id = response.get("taskId") if isinstance(response, dict) else None
    while task_id:
        task = await client.get_json(f"/rest/api/3/task/{task_id}")
        status = str(task.get("status", ""))
        if status in ("FAILED", "CANCELLED", "DEAD"):
            raise SystemExit(f"workflow update task {status}: {str(task)[:200]}")
        if status == "COMPLETE":
            break
        await asyncio.sleep(2.0)
    return response


async def main() -> int:
    env = _load_env()
    client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
    stamp = int(time.time())
    name = f"stint status-properties probe {stamp}"
    reference = REFERENCE
    status_name = f"Stint Probe {stamp}"
    workflow_id: str | None = None
    try:
        # 1. create with the property on the status node.
        created = await client.post_json(
            "/rest/api/3/workflows/create",
            json={
                "scope": {"type": "GLOBAL"},
                "statuses": _top_statuses(status_name, REFERENCE),
                "workflows": [_workflow_payload(name, PROPERTY_ON, REFERENCE)],
            },
        )
        entry = created["workflows"][0]
        workflow_id = str(entry["id"])
        version = entry["version"]
        print(f"created {name!r} id={workflow_id} version={version['versionNumber']}")
        # the created status's real numeric id (the reference maps back):
        real_ref = str((created.get("statuses") or [{}])[0].get("id", ""))
        if not real_ref:
            real_ref = reference
        print(f"status id (resolved reference): {real_ref}")

        # 2. echo: the property round-trips.
        echo = await _echo_workflow(client, name)
        assert echo is not None, "workflow not found in search after create"
        stored = _node_properties(echo, real_ref)
        print(f"echo after create: properties = {stored!r}")
        assert stored == PROPERTY_ON, f"properties did not round-trip (got {stored!r})"

        # 3. update: flip the property value. The update payload carries
        # the FULL statuses+transitions arrays; existing statuses are
        # reused via the numeric `id` field plus a fresh UUID reference
        # (a bare numeric reference is rejected: "not a UUID"). The
        # search echo does not echo transitions, so rebuild the Create
        # transition we sent.
        update_transitions = [{"id": "1", "name": "Create", "type": "INITIAL", "toStatusReference": REFERENCE}]
        await _update_workflows(
            client,
            {
                "statuses": [
                    {"id": real_ref, "name": status_name, "statusCategory": "IN_PROGRESS", "statusReference": REFERENCE}
                ],
                "workflows": [
                    {
                        "id": workflow_id,
                        "version": {"id": echo["version"]["id"], "versionNumber": echo["version"]["versionNumber"]},
                        "statuses": [{"statusReference": REFERENCE, "properties": PROPERTY_FLIPPED}],
                        "transitions": update_transitions,
                    }
                ],
            },
        )
        echo = await _echo_workflow(client, name)
        assert echo is not None, "workflow not found in search after update"
        stored = _node_properties(echo, real_ref)
        print(f"echo after update (flip): properties = {stored!r}")
        assert stored == PROPERTY_FLIPPED, f"property flip did not round-trip (got {stored!r})"

        # 4. update: REMOVE the property (declarative removal).
        echo = await _echo_workflow(client, name)
        assert echo is not None, "workflow not found in search before removal update"
        await _update_workflows(
            client,
            {
                "statuses": [
                    {"id": real_ref, "name": status_name, "statusCategory": "IN_PROGRESS", "statusReference": REFERENCE}
                ],
                "workflows": [
                    {
                        "id": workflow_id,
                        "version": {
                            "id": echo["version"]["id"],
                            "versionNumber": echo["version"]["versionNumber"],
                        },
                        "statuses": [{"statusReference": REFERENCE}],
                        "transitions": update_transitions,
                    }
                ],
            },
        )
        echo = await _echo_workflow(client, name)
        assert echo is not None, "workflow not found in search after update"
        stored = _node_properties(echo, real_ref)
        print(f"echo after update (remove): properties = {stored!r}")
        assert not stored, f"property removal did not hold (got {stored!r})"

        print("ROUND-TRIP PASS: set / flip / remove all verified live")
        return 0
    finally:
        if workflow_id is not None:
            for path in (f"/rest/api/3/workflow/{workflow_id}", f"/rest/api/3/workflows/{workflow_id}"):
                try:
                    await client.delete(path)
                    print(f"cleanup: deleted workflow {workflow_id} via {path}")
                    break
                except StintError as e:
                    print(f"cleanup via {path} failed: {str(e)[:160]}")
        else:
            print("cleanup: nothing to delete (create failed)")
        await client.close()


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except (StintError, AssertionError) as e:
        print(f"PROBE FAILED: {e}")
        sys.exit(1)
