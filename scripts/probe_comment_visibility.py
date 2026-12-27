#!/usr/bin/env python3
"""Live probe: the comment action's commentVisibility shape (.stint env).

The guard harvests and every stint payload carry ``commentVisibility:
null``; the shape Jira accepts for a restricted comment (project role /
group) is not in any export. This probe creates a DISABLED rule per
candidate shape with a comment action, reads the rule back, and prints
what Jira stored (create-rejected shapes are recorded too). Every rule is
deleted before exit.

Usage: uv run python scripts/probe_comment_visibility.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import StintError
from stint.schema.automation import ControlFieldGuard
from stint.schema.roles import User

VERIFY_ENV = Path(".stint/verify.env")


def _read_verify_env() -> str:
    return VERIFY_ENV.read_text()


PROJECT_KEY = "SEC"
PROJECT_ID = "10100"
CLOUD_ID = "db4af41e-c12f-4cf7-8619-87223f09d63f"

NOBODY = "00000000-0000-0000-0000-000000000000"
ACTION_COMMENT = "jira.issue.comment"


def _visibility_comment_payload(visibility: Any) -> dict[str, Any]:
    """A known-good one-field guard payload with the comment action's
    visibility swapped to the candidate shape."""
    guard = ControlFieldGuard(
        alias="probe_vis_guard",
        name="stint vis probe",
        fields=["Summary"],
        allowed_writers=[User(NOBODY)],
    )
    payload = guard.build_payload(["Summary"])
    for component in payload["components"]:
        if component.get("type") == ACTION_COMMENT:
            component["value"]["commentVisibility"] = visibility
    return payload


async def main() -> None:
    env: dict[str, str] = {}
    for line in _read_verify_env().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
    dialect = JiraCloudDialect(client)
    me = await dialect.my_account_id()
    actor = await dialect.find_automation_actor_id()

    roles = await client.get_json(f"/rest/api/3/project/{PROJECT_ID}/role")
    role_id = ""
    for _name, ref in roles.items():
        role_id = str(ref).rstrip("/").split("/")[-1]
        break
    picker = await client.get_json("/rest/api/3/groups/picker", params={"maxResults": 5})
    group_name = next((g["name"] for g in picker.get("groups") or [] if g.get("name")), "")
    group_ids = await dialect.resolve_group_ids([group_name]) if group_name else {}
    group_id = group_ids.get(group_name, "")

    candidates: list[tuple[str, Any, bool]] = [
        ("CONTROL null", None, False),
        ("ROLE id only", {"type": "ROLE", "value": role_id}, False),
        ("ROLE id + projectId", {"type": "ROLE", "value": role_id, "projectId": PROJECT_ID}, False),
        ("GROUP name", {"type": "GROUP", "value": group_name}, not group_name),
        ("GROUP id", {"type": "GROUP", "value": group_id}, not group_id),
    ]

    created: list[str] = []
    print(f"role_id={role_id!r} group_name={group_name!r} group_id={group_id!r}")
    try:
        for label, visibility, skip in candidates:
            if skip:
                print(f"{label}: skipped (no id)")
                continue
            name = f"stint vis probe ({label}) {mint_rule_uuid()}"
            payload = _visibility_comment_payload(visibility)
            payload = complete_rule_payload(
                payload,
                uuid=mint_rule_uuid(),
                name=name,
                description="scripts/probe_comment_visibility.py; deleted before exit.",
                state="DISABLED",
                author_account_id=me,
                actor_account_id=actor,
                scope_apis=[f"ari:cloud:jira:{CLOUD_ID}:project/{PROJECT_ID}"],
            )
            try:
                uuid = await dialect.create_rule(payload)
            except StintError as e:
                print(f"{label}: CREATE REJECTED: {str(e)[:300]}")
                continue
            created.append(uuid)
            echo = await dialect.get_rule(uuid)
            stored: Any = None
            for comp in echo.get("components") or []:
                if comp.get("type") == ACTION_COMMENT:
                    stored = (comp.get("value") or {}).get("commentVisibility")
            print(f"{label}: created {uuid}; stored commentVisibility = {stored!r}")
    finally:
        for uuid in created:
            try:
                await dialect.delete_rule(uuid)
                print(f"cleanup: deleted {uuid}")
            except StintError as e:
                print(f"cleanup FAILED for {uuid}: {e}")
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
