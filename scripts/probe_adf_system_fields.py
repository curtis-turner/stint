"""One-off probe (run manually): system-field ADF/shapes on Jira Cloud.

Pins two facts the field-coverage audit (GH #12/#22 follow-up) hinges on:

  1. ``environment`` on Cloud v3: like ``description``, is a bare string
     accepted, or must it be an ADF document? Read-only GET of the current
     value first (if it answers as an ADF dict, that already answers it),
     then one PUT with a plain string (restore afterwards).
  2. Read shapes of ``components`` / ``fixVersions`` / ``labels`` /
     ``security`` / ``timeoriginalestimate`` on the verify issue, so the
     gap issues can quote actual wire shapes instead of docs.

REST reads and one issue PUT -- no automation rules, nothing billed.
Original values restored on exit. Usage: uv run python scripts/probe_adf_system_fields.py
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
SYSTEM_FIELDS = [
    "summary",
    "description",
    "environment",
    "security",
    "labels",
    "components",
    "fixVersions",
    "timeoriginalestimate",
    "priority",
]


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
        self.original_environment: Any = None

    async def read_shapes(self) -> None:
        resp = await self.client.get_json(
            f"/rest/api/3/issue/{self.issue_key}",
            params={"fields": ",".join(SYSTEM_FIELDS), "fieldsByKeys": "true"},
        )
        fields = resp["fields"]
        for name in SYSTEM_FIELDS:
            print(f"{name}: {fields.get(name)!r}")

    async def probe_environment(self) -> None:
        resp = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}", params={"fields": "environment"})
        self.original_environment = resp["fields"].get("environment")
        print(f"\noriginal environment: {self.original_environment!r}")

        # GATE 1: bare string write (then immediately restore)
        try:
            await self.client.put_json(
                f"/rest/api/3/issue/{self.issue_key}", json={"fields": {"environment": "probe env plain"}}
            )
            print("PUT bare string: accepted")
        except StintError as e:
            print(f"PUT bare string: rejected -> {e}")
            # GATE 2: ADF write
            adf = {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "probe env adf"}]}],
            }
            try:
                await self.client.put_json(f"/rest/api/3/issue/{self.issue_key}", json={"fields": {"environment": adf}})
                print("PUT ADF: accepted")
            except StintError as e:
                print(f"PUT ADF: rejected -> {e}")

    async def restore(self) -> None:
        body: Any = None if self.original_environment is None else self.original_environment
        try:
            await self.client.put_json(f"/rest/api/3/issue/{self.issue_key}", json={"fields": {"environment": body}})
            print(f"restored environment ({(body is None and 'unset') or 'ADF'})")
        except StintError as e:
            print(f"restore FAILED: {e} -- issue {self.issue_key} environment={self.original_environment!r}")


async def main() -> None:
    env = _load_env()
    probe = Probe(env)
    await probe.read_shapes()
    await probe.probe_environment()
    await probe.restore()
    print("\nprobe complete:", time.strftime("%Y-%m-%d %H:%M:%S"), file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
