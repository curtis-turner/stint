"""One-off probe (run manually): ADF structured-node round-trip on Cloud.

For GH #82: verifies the write shapes stint's builder helpers will emit.

  1. GET the original description (restored on exit).
  2. PUT a paragraph containing text / hardBreak / text -- does Jira
     accept intra-paragraph line breaks and read them back as hardBreak
     nodes (or does it split paragraphs)?
  3. PUT each structured node type (heading, bulletList, orderedList,
     codeBlock) separately -- bisecting the INVALID_INPUT 400 the
     combined doc produced on the first run.
  4. Restore the original description.

REST reads/writes on the verify issue only -- no automation rules,
nothing billed. Usage: uv run python scripts/probe_adf_roundtrip.py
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
from stint.exceptions import StintError

VERIFY_ENV = Path(".stint/verify.env")


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


def t(text: str) -> dict:
    return {"type": "text", "text": text}


def paragraph(*nodes: dict) -> dict:
    return {"type": "paragraph", "content": list(nodes)}


async def main() -> None:
    env = _load_env()
    client = JiraHTTPClient(env["JIRA_URL"], APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]))
    issue_key = env["ISSUE_KEY"]

    resp = await client.get_json(f"/rest/api/3/issue/{issue_key}", params={"fields": "description"})
    original = resp["fields"].get("description")
    print(f"original: {json.dumps(original)[:120]}")

    # GATE 1: hardBreak inside one paragraph
    hardbreak_doc = {
        "type": "doc",
        "version": 1,
        "content": [paragraph(t("line one"), {"type": "hardBreak"}, t("line two"))],
    }
    try:
        await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {"description": hardbreak_doc}})
        back = (await client.get_json(f"/rest/api/3/issue/{issue_key}", params={"fields": "description"}))["fields"][
            "description"
        ]
        print("hardBreak write: accepted")
        print(f"read back: {json.dumps(back)}")
    except StintError as e:
        print(f"hardBreak write: rejected -> {e}")

    # GATE 2: each structured node type separately (bisecting the 400)
    node_docs = {
        "heading": {"type": "heading", "attrs": {"level": 2}, "content": [t("Head")]},
        "bulletList": {
            "type": "bulletList",
            "content": [
                {"type": "listItem", "content": [paragraph(t("one"))]},
                {"type": "listItem", "content": [paragraph(t("two"))]},
            ],
        },
        "orderedList": {
            "type": "orderedList",
            "attrs": {"order": 1},
            "content": [{"type": "listItem", "content": [paragraph(t("first"))]}],
        },
        "orderedList-no-attrs": {
            "type": "orderedList",
            "content": [{"type": "listItem", "content": [paragraph(t("first"))]}],
        },
        "codeBlock": {
            "type": "codeBlock",
            "attrs": {"language": None},
            "content": [{"type": "text", "text": "print('hi')\nprint('bye')"}],
        },
        "codeBlock-no-language": {
            "type": "codeBlock",
            "content": [{"type": "text", "text": "print('hi')"}],
        },
    }
    for name, node in node_docs.items():
        doc = {"type": "doc", "version": 1, "content": [node]}
        try:
            await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {"description": doc}})
            back = (await client.get_json(f"/rest/api/3/issue/{issue_key}", params={"fields": "description"}))[
                "fields"
            ]["description"]
            print(f"{name}: accepted; read back: {json.dumps(back)[:200]}")
        except StintError as e:
            print(f"{name}: rejected -> {e}")

    # Restore
    try:
        await client.put_json(f"/rest/api/3/issue/{issue_key}", json={"fields": {"description": original}})
        print("restored original description")
    except StintError as e:
        print(f"restore FAILED: {e} -- issue {issue_key} description={original!r}")

    print("probe complete:", time.strftime("%Y-%m-%d %H:%M:%S"), file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
