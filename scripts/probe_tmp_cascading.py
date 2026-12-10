"""One-off probe (run manually): cascading child options on the TMP path.

For GH #83 step 2. The type probe (tools/tmp_type_probe.py, 2026-12-10)
accepted ``cascadingselect`` on the TMP create mutation with a seeded
parent option; this probe verifies the FULL child-option mechanics
through the production TMP dialect (no raw GraphQL):

  1. create_field(cascadingselect, options=[parent])
  2. edit_field(options=[parent(option_id), child(option_id=parent)])
  3. re-fetch -> the child entry must carry optionId == parent's id
  4. delete_field

Runs against the throwaway target below (team-managed project). REST
writes only -- no automation rules, nothing billed.

Usage: uv run python scripts/probe_tmp_cascading.py
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.dialects.jira.tmp.dialect import TmpFieldOption
from stint.exceptions import StintError

VERIFY_ENV = Path(".stint/verify.env")
# Team-managed probe target (see notes/tmp_type_probe_verdicts.md).
TMP_PROJECT_KEY = "VM"

PARENT = "probe-parent-a"
CHILD = "probe-child-a1"


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in VERIFY_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


async def main() -> None:
    from stint.client.auth import APITokenAuth
    from stint.engine import create_tmp_engine

    env = _load_env()
    engine = create_tmp_engine(
        f"jira_cloud_tmp+{env['JIRA_URL']}",
        auth=APITokenAuth(env["SERVICE_EMAIL"], env["SERVICE_TOKEN"]),
    )
    dialect = engine.dialect
    ctx = await dialect.resolve_project(project_key=TMP_PROJECT_KEY)
    field_id = None
    try:
        created = await dialect.create_field(
            cloud_id=ctx.cloud_id,
            project_id=ctx.project_id,
            type_key="com.atlassian.jira.plugin.system.customfieldtypes:cascadingselect",
            name=f"stint tmp cascading probe ({int(time.time())})",
            description="scripts/probe_tmp_cascading.py; deleted before exit.",
            options=[TmpFieldOption(value=PARENT, option_id=None, external_uuid=None)],
        )
        field_id = created.field_id
        parent_opt = next(o for o in created.options if o.value == PARENT)
        print(f"field created: {field_id}; parent option id: {parent_opt.option_id}")

        # Full-replacement edit: parent (existing id) + child linked by optionId
        edited = await dialect.edit_field(
            cloud_id=ctx.cloud_id,
            project_id=ctx.project_id,
            field_id=field_id,
            name=created.name,
            description=created.description,
            options=[
                TmpFieldOption(value=PARENT, option_id=parent_opt.option_id, external_uuid=None),
                TmpFieldOption(value=CHILD, option_id=parent_opt.option_id, external_uuid=None),
            ],
        )
        children = [o for o in edited.options if o.value == CHILD]
        if children and children[0].option_id == parent_opt.option_id:
            print(f"child option created via TMP edit: PASS (child {CHILD!r} optionId == parent id)")
        elif children:
            got = children[0].option_id
            print(f"child option created but LINKAGE WRONG: child optionId={got!r} != parent {parent_opt.option_id!r}")
        else:
            print("child option MISSING after edit (children not expressible on TMP)")
    except StintError as e:
        print(f"probe FAILED -> {str(e).splitlines()[0][:200]}")
    finally:
        if field_id:
            try:
                await dialect.delete_field(cloud_id=ctx.cloud_id, project_id=ctx.project_id, field_id=field_id)
                print(f"field {field_id} deleted")
            except StintError as e:
                print(f"field delete FAILED: {e} -- field {field_id} left behind")
    print("probe complete:", time.strftime("%Y-%m-%d %H:%M:%S"), file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
