"""One-off probe (run manually): list-of-{name} system fields (GH #79).

Pins the write/read shapes stint will emit for ``components`` /
``fixVersions`` / ``labels`` on the verify issue. REST only — no
automation rules, nothing billed. Originals restored; any version
created for the fixVersions probe is deleted.

Usage: uv run python scripts/probe_system_list_fields.py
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
FIELDS = "components,fixVersions,labels,versions"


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
        self.site = env["JIRA_URL"]
        self.client = JiraHTTPClient(self.site, APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
        self.project_key = self.issue_key.split("-")[0]
        self.original: dict[str, Any] = {}
        self.created_version_id: str | None = None

    async def snapshot_originals(self) -> None:
        resp = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}", params={"fields": FIELDS})
        self.original = {k: v for k, v in (resp["fields"] or {}).items()}
        print(
            "originals:",
            {k: (v if not isinstance(v, list) or not v else f"<{len(v)} items>") for k, v in self.original.items()},
        )

    async def find_or_create_version(self) -> str:
        versions = await self.client.get_json(f"/rest/api/3/project/{self.project_key}/versions")
        if versions:
            return str(versions[0]["id"])
        payload = {
            "name": f"stint-probe-version-{int(time.time())}",
            "projectId": (await self.client.get_json(f"/rest/api/3/project/{self.project_key}"))["id"],
        }
        created = await self.client.post_json("/rest/api/3/version", json=payload)
        self.created_version_id = str(created["id"])
        print(f"version created: {created['name']} ({self.created_version_id})")
        return self.created_version_id

    async def put_and_read(self, field: str, value: Any) -> None:
        try:
            await self.client.put_json(f"/rest/api/3/issue/{self.issue_key}", json={"fields": {field: value}})
            resp = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}", params={"fields": field})
            stored = (resp["fields"] or {}).get(field)
            print(f"{field} write {value!r}: accepted -> stored {stored!r}")
        except StintError as e:
            print(f"{field} write {value!r}: rejected -> {str(e).splitlines()[0][:160]}")

    async def run(self) -> None:
        await self.snapshot_originals()
        await self.find_or_create_version()  # ensure at least one version exists
        # component name on the probe project (read from the project itself)
        components = await self.client.get_json(f"/rest/api/3/project/{self.project_key}/components")
        print("project components:", [(c["name"], c["id"]) for c in components])
        if components:
            await self.put_and_read("components", [{"name": components[0]["name"]}])
        versions = await self.client.get_json(f"/rest/api/3/project/{self.project_key}/versions")
        if versions:
            await self.put_and_read("fixVersions", [{"id": versions[0]["id"]}])
        await self.put_and_read("labels", ["probe-label-1", "probe-label-2"])

    async def restore(self) -> None:
        try:
            body = {k: v for k, v in self.original.items()}
            await self.client.put_json(f"/rest/api/3/issue/{self.issue_key}", json={"fields": body})
            print("originals restored")
        except StintError as e:
            print(f"restore FAILED: {e} -- issue {self.issue_key}: {self.original!r}")
        if self.created_version_id:
            try:
                await self.client.delete(f"/rest/api/3/version/{self.created_version_id}")
                print("probe version deleted")
            except StintError as e:
                print(f"version delete FAILED: {e}")
        print("probe complete:", time.strftime("%Y-%m-%d %H:%M:%S"), file=sys.stderr)


async def main() -> None:
    probe = Probe(_load_env())
    try:
        await probe.run()
    finally:
        await probe.restore()


if __name__ == "__main__":
    asyncio.run(main())
