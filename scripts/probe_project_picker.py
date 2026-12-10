"""One-off probe (run manually): ProjectPickerField wire shapes (GH #78).

Pins, REST-only (free — no automation rules, nothing billed):

  1. Create a project-picker custom field
     (customfieldtypes:project, searcher projectsearcher), add it to
     the Edit screen, wait for propagation.
  2. Write candidates to the scratch issue: {"value": KEY}, bare KEY
     string, {"key": KEY}. Print accept/reject per candidate.
  3. GET the stored shape after the first accepted write.
  4. Restore the original value (or leave unset), trash the field.

Usage: uv run python scripts/probe_project_picker.py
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
EDIT_SCREEN_ID = 10159
EDIT_TAB_ID = 10168
PROPAGATION_WAIT = 10.0
PROJECT_TYPE = "com.atlassian.jira.plugin.system.customfieldtypes:project"
PROJECT_SEARCHER = "com.atlassian.jira.plugin.system.customfieldtypes:projectsearcher"


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


class Probe:
    def __init__(self, env: dict[str, str]) -> None:
        self.issue_key = env["ISSUE_KEY"]
        self.client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
        self.field_id: str | None = None
        self.original_value: Any = None

    async def create_field(self) -> None:
        payload = await self.client.post_json(
            "/rest/api/3/field",
            json={
                "name": f"stint project picker probe ({int(time.time())})",
                "type": PROJECT_TYPE,
                "description": "scripts/probe_project_picker.py; deleted before exit.",
                "searcherKey": PROJECT_SEARCHER,
            },
        )
        self.field_id = str(payload["id"])
        print(f"field created: {self.field_id} (searcher {PROJECT_SEARCHER} accepted)")

    async def add_to_edit_screen(self) -> None:
        try:
            await self.client.post_json(
                f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields", json={"fieldId": self.field_id}
            )
        except StintError as e:
            if "already exists on the screen" not in str(e):
                raise
        await asyncio.sleep(PROPAGATION_WAIT)

    async def remove_from_edit_screen(self) -> None:
        try:
            await self.client.delete(f"/rest/api/3/screens/{EDIT_SCREEN_ID}/tabs/{EDIT_TAB_ID}/fields/{self.field_id}")
        except StintError:
            pass

    async def read_value(self) -> Any:
        data = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}", params={"fields": self.field_id})
        return (data.get("fields") or {}).get(self.field_id)

    async def put(self, value: Any) -> str:
        try:
            await self.client.put_json(f"/rest/api/3/issue/{self.issue_key}", json={"fields": {self.field_id: value}})
            return "accepted"
        except StintError as e:
            return f"rejected -> {str(e).splitlines()[0][:160]}"

    async def check_write_shapes(self) -> None:
        self.original_value = await self.read_value()
        print(f"original value on {self.issue_key}: {self.original_value!r}")

        candidates: list[tuple[str, Any]] = [
            ("{'value': KEY}", {"value": self.issue_key.split("-")[0]}),
            ("bare KEY string", self.issue_key.split("-")[0]),
            ("{'key': KEY}", {"key": self.issue_key.split("-")[0]}),
        ]
        for name, candidate in candidates:
            verdict = await self.put(candidate)
            print(f"write {name}: {verdict}")
            if verdict == "accepted":
                stored = await self.read_value()
                print(f"  stored/read-back: {stored!r}")
                # leave the first accepted shape in place; restore later

    async def cleanup(self) -> None:
        await self.remove_from_edit_screen()
        if self.original_value is None:
            try:
                await self.client.put_json(
                    f"/rest/api/3/issue/{self.issue_key}", json={"fields": {self.field_id: None}}
                )
            except StintError as e:
                print(f"unset restore: {e}")
        elif self.field_id:
            verdict = await self.put(self.original_value)
            print(f"restore original: {verdict}")
        if self.field_id:
            try:
                await self.client.delete(f"/rest/api/3/field/{self.field_id}")
                print(f"field {self.field_id} trashed")
            except StintError as e:
                print(f"field trash FAILED: {e} -- field {self.field_id} left behind")
        print("probe complete:", time.strftime("%Y-%m-%d %H:%M:%S"), file=sys.stderr)


async def main() -> None:
    env = _load_env()
    probe = Probe(env)
    await probe.create_field()
    try:
        await probe.add_to_edit_screen()
        await probe.check_write_shapes()
    finally:
        await probe.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
