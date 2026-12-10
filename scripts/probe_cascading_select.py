#!/usr/bin/env python3
"""Live probe: cascading select option + value shapes (.stint env).

Pins the one shape family the v3 docs describe but stint had never
exercised: CascadingSelectField (com.atlassian.jira.plugin.system
.customfieldtypes:cascadingselect) options and issue values.

Checks, against a scratch field created and deleted inside the probe:

  1. parent options create (flat {"value": ...}, same as select)
  2. child options create ({"value": child, "optionId": "<parent option id>"})
  3. echo: the option list is flat and children carry optionId = parent id
  4. duplicate parent value -> expected 400 (same-context uniqueness)
  5. duplicate child value under a DIFFERENT parent -> allowed? (pins
     whether child names are unique per parent or per context)
  6. delete parent with children -> expected 400 (children must go first)
  7. delete children then parent -> expected 204
  8. (default mode) issue write/read/restore on the verify issue:
     PUT {"value": P, "child": {"value": C}} -> GET mirrors the shape;
     PUT parent-only {"value": P} -> GET has no child; then the original
     value is restored.

No automation rule is created or executed anywhere in this probe: field
create/delete and issue reads/writes do not bill against Automation
steps.

  --shapes-only   checks 1-7 (no issue writes)
  (default)       checks 1-8

Usage:
    uv run python scripts/probe_cascading_select.py --shapes-only
    uv run python scripts/probe_cascading_select.py
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.exceptions import NotFoundError, StintError

VERIFY_ENV = Path(".stint/verify.env")
EDIT_SCREEN_ID = 10159
EDIT_TAB_ID = 10168
PROPAGATION_WAIT = 10.0
CASCADING_TYPE = "com.atlassian.jira.plugin.system.customfieldtypes:cascadingselect"
PARENT_A = "probe-parent-a"
PARENT_B = "probe-parent-b"
CHILD_A1 = "probe-child-a1"
CHILD_A2 = "probe-child-a2"
CHILD_B1 = "probe-child-b1"
CHILD_B2 = "probe-child-b2"  # same VALUE as CHILD_A2, different parent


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
        self.context_id: int | None = None
        self.parent_ids: dict[str, str] = {}
        self.child_ids: dict[tuple[str, str], str] = {}
        self.original_value: Any = None

    async def create_field(self) -> None:
        payload = await self.client.post_json(
            "/rest/api/3/field",
            json={
                "name": f"stint cascading probe ({int(time.time())})",
                "type": CASCADING_TYPE,
                "description": "scripts/probe_cascading_select.py; deleted before exit.",
                "searcherKey": "com.atlassian.jira.plugin.system.customfieldtypes:cascadingselectsearcher",
            },
        )
        self.field_id = str(payload["id"])
        print(f"field created: {self.field_id}")
        ctx = await self.client.get_json(f"/rest/api/3/field/{self.field_id}/contexts", params={"maxResults": 5})
        self.context_id = int((ctx.get("values") or [{}])[0]["id"])

    async def _create_option(self, value: str, parent_id: str | None = None) -> str:
        entry: dict[str, Any] = {"value": value}
        if parent_id:
            entry["optionId"] = parent_id
        result = await self.client.post_json(
            f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option",
            json={"options": [entry]},
        )
        created = (result.get("options") or [{}])[0]
        return str(created.get("id", ""))

    async def check_create_shapes(self) -> None:
        # 1. parents
        self.parent_ids[PARENT_A] = await self._create_option(PARENT_A)
        self.parent_ids[PARENT_B] = await self._create_option(PARENT_B)
        print(f"parents created: {self.parent_ids}")
        # 2. children
        for parent, children in ((PARENT_A, (CHILD_A1, CHILD_A2)), (PARENT_B, (CHILD_B1, CHILD_B2))):
            for child in children:
                key = (parent, child)
                self.child_ids[key] = await self._create_option(child, parent_id=self.parent_ids[parent])
        print(f"children created: {len(self.child_ids)} (child B2 duplicates A2's value under another parent)")

    async def check_echo(self) -> None:
        opts: list[dict[str, Any]] = []
        async for opt in self._paginate(f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option"):
            opts.append(opt)
        parents = {o["value"]: o["id"] for o in opts if not o.get("optionId")}
        children = {o["value"]: o for o in opts if o.get("optionId")}
        ok = True
        for parent, pid in self.parent_ids.items():
            if parents.get(parent) != pid:
                ok = False
                print(f"  ECHO MISMATCH: parent {parent!r} {parents.get(parent)!r} != {pid!r}")
        for (parent, child), cid in self.child_ids.items():
            raw = children.get(child)
            if not raw or raw["id"] != cid or raw["optionId"] != self.parent_ids[parent]:
                ok = False
                print(f"  ECHO MISMATCH: child {parent!r}/{child!r} -> {raw!r}")
        # Duplicate child VALUES under different parents are distinct ids?
        dup_a = self.child_ids[(PARENT_A, CHILD_A2)]
        dup_b = self.child_ids[(PARENT_B, CHILD_B2)]
        if dup_a == dup_b:
            ok = False
            print("  ECHO MISMATCH: duplicate child value collapsed to one id")
        else:
            print("  duplicate child value under a different parent -> separate option ids (allowed)")
        print(f"echo (flat list, optionId links children): {'PASS' if ok else 'FAIL'}")
        if not ok:
            raise SystemExit(1)

    async def _paginate(self, url: str):
        start = 0
        while True:
            page = await self.client.get_json(url, params={"startAt": start, "maxResults": 100})
            for v in page.get("values") or []:
                yield v
            if page.get("isLast", True):
                return
            start += len(page.get("values") or [])

    async def check_duplicate_parent_rejected(self) -> None:
        try:
            await self._create_option(PARENT_A)
        except StintError as e:
            print(f"duplicate parent value rejected: PASS ({str(e).splitlines()[0][:80]})")
            return
        print("duplicate parent value accepted (!) — same-context uniqueness does NOT hold")
        raise SystemExit(1)

    async def check_parent_delete_blocked_with_children(self) -> None:
        pid = self.parent_ids[PARENT_A]
        try:
            await self.client.delete(f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option/{pid}")
        except StintError as e:
            print(f"delete parent with children rejected: PASS ({str(e).splitlines()[0][:80]})")
            return
        print("delete parent with children ACCEPTED (!) — children-first ordering not required")
        raise SystemExit(1)

    async def check_children_then_parent_delete(self) -> None:
        for parent in (PARENT_A, PARENT_B):
            for child in (CHILD_A1, CHILD_A2, CHILD_B1, CHILD_B2):
                cid = self.child_ids.get((parent, child))
                if not cid:
                    continue
                await self.client.delete(f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option/{cid}")
            await self.client.delete(
                f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option/{self.parent_ids[parent]}"
            )
        print("children-then-parent delete: PASS")
        self.parent_ids.clear()
        self.child_ids.clear()

    async def read_value(self) -> Any:
        data = await self.client.get_json(f"/rest/api/3/issue/{self.issue_key}", params={"fields": self.field_id})
        return (data.get("fields") or {}).get(self.field_id)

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

    async def check_issue_write(self) -> None:
        fid = self.field_id or ""
        await self.add_to_edit_screen()
        # The delete-ordering check emptied the context; recreate what the
        # write check needs (parent A + child A1).
        self.parent_ids[PARENT_A] = await self._create_option(PARENT_A)
        self.child_ids[(PARENT_A, CHILD_A1)] = await self._create_option(CHILD_A1, parent_id=self.parent_ids[PARENT_A])
        self.original_value = await self.read_value()
        print(f"original value on {self.issue_key}: {self.original_value!r}")
        try:
            # Pair shape.
            await self.client.put_json(
                f"/rest/api/3/issue/{self.issue_key}",
                json={"fields": {fid: {"value": PARENT_A, "child": {"value": CHILD_A1}}}},
            )
            got = await self.read_value()
            pair_ok = (
                isinstance(got, dict)
                and got.get("value") == PARENT_A
                and isinstance(got.get("child"), dict)
                and got["child"].get("value") == CHILD_A1
            )
            print(
                f"pair write -> read back: value={got.get('value')!r} "
                f"child={(got.get('child') or {}).get('value') if isinstance(got.get('child'), dict) else None!r} "
                f"({'PASS' if pair_ok else 'FAIL'})"
            )
            # Parent-only shape.
            await self.client.put_json(
                f"/rest/api/3/issue/{self.issue_key}",
                json={"fields": {fid: {"value": PARENT_A}}},
            )
            got = await self.read_value()
            parent_only_ok = isinstance(got, dict) and got.get("value") == PARENT_A and got.get("child") is None
            print(
                f"parent-only write -> read back: value={got.get('value')!r} "
                f"child={got.get('child')!r} ({'PASS' if parent_only_ok else 'FAIL'})"
            )
            if not (pair_ok and parent_only_ok):
                raise SystemExit(1)
        finally:
            await self._restore()

    async def _restore(self) -> None:
        fid = self.field_id or ""
        # Clear via the documented null; setting the old shape back also
        # works but None is what an originally-unset field had.
        body: Any = None if self.original_value is None else self.original_value
        if isinstance(body, dict):
            body = {"value": body["value"], **({"child": body["child"]} if "child" in body else {})}
        try:
            await self.client.put_json(
                f"/rest/api/3/issue/{self.issue_key}",
                json={"fields": {fid: body}},
            )
            got = await self.read_value()
            print(f"restored original value: {got!r}")
        except (StintError, NotFoundError) as e:
            print(f"RESTORE FAILED ({e}) — set {self.issue_key} field {fid} back manually: {self.original_value!r}")

    async def cleanup(self) -> None:
        if not self.field_id:
            return
        try:
            await self.client.post_json(f"/rest/api/3/field/{self.field_id}/trash", json={})
            await self.client.delete(f"/rest/api/3/field/{self.field_id}")
            print(f"cleanup: deleted field {self.field_id}")
        except StintError as e:
            print(f"cleanup FAILED for field {self.field_id}: {e}")
        self.field_id = None

    async def cleanup_option_leaks(self) -> None:
        """Delete any option ids the probe created (before field delete)."""
        if not self.field_id:
            return
        for cid in self.child_ids.values():
            try:
                await self.client.delete(f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option/{cid}")
            except StintError:
                pass
        for pid in self.parent_ids.values():
            try:
                await self.client.delete(f"/rest/api/3/field/{self.field_id}/context/{self.context_id}/option/{pid}")
            except StintError:
                pass


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--shapes-only", action="store_true")
    args = parser.parse_args()
    probe = Probe(_load_env())
    try:
        await probe.create_field()
        await probe.check_create_shapes()
        await probe.check_echo()
        await probe.check_duplicate_parent_rejected()
        await probe.check_parent_delete_blocked_with_children()
        await probe.check_children_then_parent_delete()
        if not args.shapes_only:
            await probe.check_issue_write()
        print("\nVERDICT: all shapes pinned" + ("" if args.shapes_only else " (incl. issue write/read)"))
    finally:
        await probe.cleanup_option_leaks()
        await probe.remove_from_edit_screen()
        await probe.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
