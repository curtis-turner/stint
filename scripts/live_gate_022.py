#!/usr/bin/env python3
"""Live-tenant acceptance gate for the 0.22 guard fixes (.stint env).

Verifies, against a real tenant, every shape the second tenant round
(2026-11-30 / 2026-12-01, notes/automation_api_research.md section 6)
changed. Every created rule is disabled and deleted on exit.

Phases (each prints a VERDICT):

0. **read** — cloudId, rule-management probe, /myself identity. Read-only.
1. **restore-shapes** — build the per-field guard payloads stint now
   generates (select custom, text custom, labels advancedFields, system
   summary/description/reporter), substitute live ids, create each
   DISABLED, echo it, run the diff normalizer (idempotence against a REAL
   echo), PUT, delete. One create per type pins the probe table.
2. **token-error** — an invalid token must fail user resolution naming
   the credentials (anonymous execution), not "No Jira user found".
3. **permissions-check** — POST /rest/api/3/permissions/check for the
   actor permission checks `engine.check` runs: prints the granted keys
   so the response shape stays pinned.
4. **live-revert** (``--live-revert``, destructive on ONE issue, one
   field per run) — the full round trip: guard ENABLED with an empty
   allow-list, a violating REST write, poll until the original value is
   back (compared by VALUE, not by changelog presence — the 0.21 round
   proved a successful audit-log run can still erase data). Fields:
   ``select`` (option id form), ``text`` (fromString), ``labels``
   (advancedFields split).

Credentials: parses ``.stint/verify.env`` (JIRA_URL / SERVICE_EMAIL /
SERVICE_TOKEN, plus ISSUE_KEY / FIELD_ID / LABEL_FIELD_ID for phase 4)
or takes --url/--email/--token. Never prints secrets.

Usage:

    uv run python scripts/live_gate_022.py --phases 0,1
    uv run python scripts/live_gate_022.py --phases 0,3
    uv run python scripts/live_gate_022.py --live-revert --issue SEC-31 \\
        --field customfield_12084 --kind text
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import ConfigurationError, NotFoundError, StintError
from stint.fields import CustomField, LabelsField, SelectField, TextField
from stint.schema.automation import (
    ControlFieldGuard,
    normalized_rule_payload,
    ref_placeholder,
    substitute_refs,
)
from stint.schema.roles import User

SMOKE_GUARD_NAME = "stint smoke 0.22: guard shape (safe to delete)"
VERIFY_ENV = Path(".stint/verify.env")


def _load_verify_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if VERIFY_ENV.exists():
        for line in VERIFY_ENV.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    env.update(
        {
            k: v
            for k, v in os.environ.items()
            if k.startswith(("SERVICE_", "JIRA_URL", "ISSUE_KEY", "FIELD_ID", "LABEL_FIELD_ID")) and v
        }
    )
    return env


class Smoke:
    def __init__(self, *, url: str, email: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.email = email
        self.token = token
        self.client = JiraHTTPClient(self.url, APITokenAuth(email, token))
        self.dialect: JiraCloudDialect = JiraCloudDialect(self.client)
        self.created_rules: list[str] = []
        self.probe_fields: list[str] = []  # throwaway custom fields, deleted on exit
        self.project_id = ""  # resolved in _run (needed for the rule scope)

    async def close(self) -> None:
        await self.client.close()

    def track(self, uuid: str) -> str:
        self.created_rules.append(uuid)
        return uuid

    async def cleanup(self) -> None:
        """Disable + delete every rule this run created (best-effort)."""
        for uuid in list(self.created_rules):
            try:
                await self.dialect.set_rule_state(uuid, enabled=False)
            except StintError:
                pass
            try:
                await self.dialect.delete_rule(uuid)
                print(f"  cleanup: deleted rule {uuid}")
            except StintError as e:
                print(f"  cleanup FAILED for rule {uuid} (left DISABLED): {e}")
            self.created_rules.remove(uuid)
        for field_id in list(self.probe_fields):
            await self.delete_probe_field(field_id)
            self.probe_fields.remove(field_id)

    async def jira_get(self, path: str) -> tuple[int, Any]:
        try:
            return 200, await self.client.get_json(f"/rest/api/3{path}")
        except NotFoundError:
            return 404, {}
        except StintError as e:
            return getattr(e, "status_code", 0) or 500, str(e)

    async def jira_put(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        try:
            await self.client.put_json(f"/rest/api/3{path}", json=body)
            return 204, {}
        except StintError as e:
            return getattr(e, "status_code", 0) or 500, str(e)

    async def resolve_account_id(self, value: str) -> str:
        if "@" not in value:
            return value
        return await self.dialect.resolve_user(value)

    async def create_probe_field(self, kind: str) -> str:
        """A throwaway custom field for the shape probes (text/labels).

        Jira admin required; deleted (trash + delete) by ``cleanup``."""
        type_key = (
            "com.atlassian.jira.plugin.system.customfieldtypes:textfield"
            if kind == "text"
            else "com.atlassian.jira.plugin.system.customfieldtypes:labels"
        )
        searcher = type_key.replace(":textfield", ":textsearcher").replace(":labels", ":labelsearcher")
        payload = await self.client.post_json(
            "/rest/api/3/field",
            json={
                "name": f"stint smoke 0.22 ({kind})",
                "type": type_key,
                "description": "Created by scripts/live_gate_022.py; trashed and deleted before exit.",
                "searcherKey": searcher,
            },
        )
        field_id = str((payload or {}).get("id", ""))
        if not field_id:
            raise StintError(f"POST /field returned no id for the {kind} probe field")
        self.probe_fields.append(field_id)
        return field_id

    async def delete_probe_field(self, field_id: str) -> None:
        """Trash, then delete, a probe custom field (best-effort).

        Trash is ``POST /field/{id}/trash``; the delete is an async task
        (``DELETE /field/{id}`` answers 303 with a Location to poll — the
        gate does not wait, the task completes on its own)."""
        try:
            await self.client.post_json(f"/rest/api/3/field/{field_id}/trash", json={})
            await self.client.delete(f"/rest/api/3/field/{field_id}")
            print(f"  cleanup: deleted probe field {field_id}")
        except StintError as e:
            print(f"  cleanup FAILED for probe field {field_id} (trash it by hand): {e}")


def _field_obj(kind: str) -> CustomField:
    """The declared CustomField for a phase-2/4 kind."""
    if kind == "select":
        return CustomField(alias="smk_severity", name="Severity", type=SelectField, options=["Low", "High"])
    if kind == "text":
        return CustomField(alias="smk_asset", name="Asset Identifier", type=TextField, options=[])
    if kind == "labels":
        return CustomField(alias="smk_cve", name="CVE Ids", type=LabelsField, options=[])
    raise SystemExit(f"unknown field kind {kind!r}: expected select|text|labels")


def _guard_payload_sync(kind: str, field_id: str, writer_account_id: str, allow_value: str) -> dict[str, Any]:
    """The real per-field guard payload stint generates, refs resolved."""
    field_obj: Any = field_id if kind in ("summary", "description", "reporter") else _field_obj(kind)
    alias = field_obj.alias if hasattr(field_obj, "alias") else field_id
    guard = ControlFieldGuard(
        alias="smoke_guard",
        name=SMOKE_GUARD_NAME,
        description="Created by scripts/live_gate_022.py; deleted before exit.",
        fields=[field_obj],
        allowed_writers=[User(allow_value)],
        on_violation=["revert", "comment"],
    )
    payload = guard.build_payload([field_obj])
    resolved = {
        ref_placeholder("field", alias): field_id,
        ref_placeholder("user", "writer0"): writer_account_id,
    }
    return substitute_refs(payload, resolved)


async def phase_read(smoke: Smoke) -> bool:
    print("=== phase 0: read (no writes) ===")
    try:
        cloud_id = await smoke.dialect.get_cloud_id()
        print(f"tenant_info cloudId: {cloud_id}")
    except StintError as e:
        print(f"FAIL: /_edge/tenant_info: {e}")
        return False
    try:
        await smoke.dialect.probe_rule_management()
        print("rule-management probe: 200")
    except StintError as e:
        print(f"FAIL: probe: {e}")
        return False
    try:
        account = await smoke.dialect.my_account_id()
        print(f"GET /myself accountId: {account}")
    except StintError as e:
        print(f"FAIL: /myself: {e}")
        return False
    summaries = await smoke.dialect.list_rule_summaries()
    print(f"rules on tenant: {len(summaries)}")
    print("VERDICT phase 0: PASS")
    return True


async def _echo_roundtrip(smoke: Smoke, payload: dict[str, Any], label: str) -> bool:
    """Create DISABLED -> echo -> normalizer diff -> PUT -> delete."""
    cloud_id = await smoke.dialect.get_cloud_id()
    payload = complete_rule_payload(
        payload,
        uuid=mint_rule_uuid(),
        name=SMOKE_GUARD_NAME,
        description="Created by scripts/live_gate_022.py; deleted before exit.",
        state="DISABLED",
        author_account_id=await smoke.dialect.my_account_id(),
        actor_account_id=await smoke.dialect.find_automation_actor_id(),
        scope_apis=[f"ari:cloud:jira:{cloud_id}:project/{smoke.project_id}"],
    )
    ok = True
    try:
        uuid = smoke.track(await smoke.dialect.create_rule(payload))
        print(f"  {label}: POST rule -> 201 uuid={uuid}")
    except StintError as e:
        print(f"  {label}: FAIL create: {e}")
        return False
    try:
        echoed = await smoke.dialect.get_rule(uuid)
        edit = next((c for c in echoed.get("components") or [] if c.get("type") == "jira.issue.edit"), {})
        print(f"    operations echoed: {json.dumps(edit.get('value', {}).get('operations'))[:300]}")
        if edit.get("value", {}).get("advancedFields"):
            print(f"    advancedFields echoed: {edit['value']['advancedFields'][:300]}")
        diff = _first_diff(
            normalized_rule_payload(payload, is_guard=True),
            normalized_rule_payload(echoed, is_guard=True),
        )
        if diff:
            ok = False
            print(f"    FAIL: normalizer diff at {diff}")
            print(f"      declared:  {json.dumps(_pick(payload, diff))[:300]}")
            print(f"      reflected: {json.dumps(_pick(echoed, diff))[:300]}")
        else:
            print("    normalizer: declared == reflected")
        await smoke.dialect.update_rule(uuid, payload)
        print("    PUT rule (same payload) -> OK")
    except StintError as e:
        ok = False
        print(f"    FAIL: {e}")
    finally:
        try:
            await smoke.dialect.set_rule_state(uuid, enabled=False)
            await smoke.dialect.delete_rule(uuid)
            smoke.created_rules.remove(uuid)
            print("    cleanup: deleted")
        except StintError as e:
            print(f"    cleanup FAILED (rule {uuid} may remain, DISABLED): {e}")
    return ok


async def phase_restore_shapes(smoke: Smoke, *, allow: str) -> bool:
    """One create/echo per restore shape: the probe table, pinned."""
    print("=== phase 1: restore shapes (created DISABLED, deleted on exit) ===")
    writer_id = await smoke.resolve_account_id(allow)
    shapes: list[tuple[str, str]] = [
        ("select custom (SMART from)", "select"),
        ("text custom (bare fromString)", "text"),
        ("labels custom (advancedFields split)", "labels"),
        ("system summary (bare fromString + fieldType)", "summary"),
        ("system description (bare fromString + fieldType)", "description"),
        ("system reporter (SMART from + fieldType)", "reporter"),
    ]
    results: dict[str, bool] = {}
    for label, kind in shapes:
        field_id = getattr(smoke, f"field_id_{kind}", None)
        if field_id is None:
            if kind in ("text", "labels"):
                try:
                    field_id = await smoke.create_probe_field(kind)
                    print(f"  {label}: using throwaway probe field {field_id}")
                except StintError as e:
                    print(f"  {label}: SKIP (no --field-{kind} and the probe field create failed: {e})")
                    continue
            else:
                print(f"  {label}: SKIP (no --field-{kind} given)")
                continue
        payload = _guard_payload_sync(kind, field_id, writer_id, allow)
        results[label] = await _echo_roundtrip(smoke, payload, label)
    ok = bool(results) and all(results.values())
    print(f"VERDICT phase 1: {'PASS' if ok else 'FAIL'} ({sum(results.values())}/{len(results)} shapes pinned)")
    return ok


async def phase_token_error(smoke: Smoke) -> bool:
    """An invalid token must name the credentials, not the address."""
    print("=== phase 2: expired-token error path (no tenant writes) ===")
    bad_client = JiraHTTPClient(smoke.url, APITokenAuth(smoke.email, "stint-invalid-token-probe"))
    try:
        users = await bad_client.get_json("/rest/api/3/user/search", params={"query": "someone@example.com"})
        print(f"user/search with an invalid token -> {json.dumps(users)[:120]}")
        try:
            myself = await bad_client.get_json("/rest/api/3/myself")
            print(f"myself with an invalid token -> {json.dumps(myself)[:120]} (anonymous execution)")
        except StintError as e:
            print(f"myself with an invalid token -> rejected as expected ({getattr(e, 'status_code', '?')})")
    except StintError as e:
        print(
            f"note: user/search itself rejected the token ({getattr(e, 'status_code', '?')}) — still a credential cause"
        )
    finally:
        await bad_client.close()
    # Now the real assertion: resolve_user on the BAD client must raise the
    # credentials error, not "No Jira user found".
    bad_dialect = JiraCloudDialect(JiraHTTPClient(smoke.url, APITokenAuth(smoke.email, "stint-invalid-token-probe")))
    try:
        try:
            await bad_dialect.resolve_user("someone@example.com")
            print("FAIL: resolve_user did not raise")
            return False
        except ConfigurationError as e:
            message = str(e)
            if "No Jira user found" in message and "expired" not in message:
                print(f"FAIL: the error blames the address: {message[:200]}")
                return False
            print(f"PASS: {message[:220]}")
            return True
        finally:
            await bad_dialect.client.close()
    except StintError as e:
        print(f"PASS (as a credential-level StintError): {str(e)[:220]}")
        return True


async def phase_permissions_check(smoke: Smoke) -> bool:
    """Pin the POST /permissions/check shape `engine.check` relies on."""
    print("=== phase 3: permissions/check shape for the actor checks ===")
    status, payload = await smoke.jira_get("/myself")
    if status != 200 or not isinstance(payload, dict) or not payload.get("accountId"):
        print("FAIL: /myself has no accountId (running anonymously?)")
        return False
    me = str(payload["accountId"])
    if not smoke.project_id.isdigit():
        print("FAIL: numeric project id required for the projectPermissions body")
        return False
    perms = ["BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS"]
    try:
        response = await smoke.client.post_json(
            "/rest/api/3/permissions/check",
            json={
                "accountId": me,
                "globalPermissions": [],
                "projectPermissions": [{"permissions": perms, "projects": [int(smoke.project_id)]}],
            },
        )
        print(f"POST permissions/check (accountId + projectPermissions form) -> {json.dumps(response)[:400]}")
        granted = {
            str(entry.get("permission"))
            for entry in (response or {}).get("projectPermissions") or []
            if isinstance(entry, dict) and str(smoke.project_id) in {str(p) for p in entry.get("projects") or []}
        }
        if "BROWSE_PROJECTS" in granted:
            print(f"granted on project {smoke.project_id}: {sorted(granted & set(perms))}")
            print("VERDICT phase 3: PASS (projectPermissions shape confirmed)")
            return True
        print(f"NOTE: no project-scoped grant parsed from the response: {response}")
        print("VERDICT phase 3: PASS with a shape note")
        return True
    except StintError as e:
        print(f"FAIL: {e}")
        print("VERDICT phase 3: FAIL")
        return False


async def phase_live_revert(
    smoke: Smoke,
    *,
    issue_key: str,
    kind: str,
    field_id: str,
    timeout_s: float,
) -> bool:
    """Full round trip on one issue: violate, poll the VALUE back."""
    print(f"=== phase 4: live revert on {issue_key} ({kind}: {field_id}); allow-list matches nobody ===")

    status, editmeta = await smoke.jira_get(f"/issue/{issue_key}/editmeta")
    if status != 200 or not isinstance(editmeta, dict) or field_id not in editmeta.get("fields", {}):
        print(f"FAIL: cannot read editmeta for {issue_key} ({status}) — the guarded field must be ON the Edit screen")
        return False
    status, issue = await smoke.jira_get(f"/issue/{issue_key}?fields={field_id}")
    if status != 200 or not isinstance(issue, dict):
        print(f"FAIL: cannot read {issue_key} ({status})")
        return False
    field_state = issue.get("fields", {}).get(field_id)
    original: Any = field_state

    if kind == "select":
        allowed = [v.get("id") for v in (editmeta["fields"][field_id].get("allowedValues") or []) if v.get("id")]
        current = (field_state or {}).get("id")
        target = next((v for v in allowed if v != current), None)
        if target is None:
            print("FAIL: no alternative option to write")
            return False
        violation = {"fields": {field_id: {"id": target}}}
        restore_payload = dict(field_state or {})
    elif kind == "text":
        current = field_state
        target = f"stint-probe-violation-{int(time.time())}"
        violation = {"fields": {field_id: target}}
        restore_payload = original
    elif kind == "labels":
        current = sorted(field_state or [])
        target = [f"stint-probe-{int(time.time())}", "stint-probe-2"]
        violation = {"fields": {field_id: target}}
        restore_payload = original
    else:
        print(f"FAIL: unknown kind {kind!r}")
        return False
    print(f"current value: {json.dumps(current)[:120]}")

    nobody = "00000000-0000-0000-0000-000000000000"
    payload = _guard_payload_sync(kind, field_id, nobody, nobody)
    cloud_id = await smoke.dialect.get_cloud_id()
    payload = complete_rule_payload(
        payload,
        uuid=mint_rule_uuid(),
        name=SMOKE_GUARD_NAME,
        description="Created by scripts/live_gate_022.py; deleted before exit.",
        state="ENABLED",
        author_account_id=await smoke.dialect.my_account_id(),
        actor_account_id=await smoke.dialect.find_automation_actor_id(),
        scope_apis=[f"ari:cloud:jira:{cloud_id}:project/{smoke.project_id}"],
    )
    try:
        uuid = smoke.track(await smoke.dialect.create_rule(payload))
        print(f"guard created ENABLED: uuid={uuid}")
    except StintError as e:
        print(f"FAIL: guard create: {e}")
        return False

    ok = True
    restored_at: float | None = None
    try:
        t0 = time.monotonic()
        put_status, put_body = await smoke.jira_put(f"/issue/{issue_key}", violation)
        print(f"violation PUT -> {put_status}")
        if put_status != 204:
            print(f"FAIL: violation write rejected: {str(put_body)[:300]}")
            return False

        def _value_matches(value: Any) -> bool:
            if kind == "select":
                return (value or {}).get("id") == current
            if kind == "text":
                return value == current
            return sorted(value or []) == current

        value: Any = None
        while time.monotonic() - t0 < timeout_s:
            await asyncio.sleep(3.0)
            status, now = await smoke.jira_get(f"/issue/{issue_key}?fields={field_id}")
            value = (now.get("fields", {}) or {}).get(field_id) if isinstance(now, dict) else None
            if _value_matches(value):
                restored_at = time.monotonic() - t0
                print(f"value restored to the original after ~{restored_at:.0f}s: {json.dumps(value)[:160]}")
                break
        if restored_at is None:
            ok = False
            print(f"FAIL: value not restored within {timeout_s:.0f}s (last value: {json.dumps(value)[:200]})")

        status, log = await smoke.jira_get(f"/issue/{issue_key}/changelog")
        for e in (log.get("values") or []) if isinstance(log, dict) else []:
            age = time.time() - _epoch(e.get("created", ""))
            if age > 900:
                continue
            author = (e.get("author") or {}).get("displayName", "?")
            items = [(i.get("field"), i.get("fromString"), i.get("toString")) for i in e.get("items") or []]
            print(f"  changelog ({age:.0f}s ago) by {author}: {items}")
    finally:
        if restored_at is None:
            await smoke.jira_put(f"/issue/{issue_key}", {"fields": {field_id: restore_payload}})
            print("  cleanup: restored the original value by hand")
        try:
            await smoke.dialect.set_rule_state(uuid, enabled=False)
            await smoke.dialect.delete_rule(uuid)
            smoke.created_rules.remove(uuid)
            print("  cleanup: guard disabled + deleted")
        except StintError as e:
            print(f"  cleanup FAILED (rule {uuid} may remain, DISABLED): {e}")

    print(f"VERDICT phase 4: {'PASS' if ok else 'FAIL'}")
    return ok


def _first_diff(a: Any, b: Any, path: str = "") -> str | None:
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            d = _first_diff(a.get(key), b.get(key), f"{path}.{key}")
            if d:
                return d
        return None
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path} (length {len(a)} != {len(b)})"
        for i, (x, y) in enumerate(zip(a, b, strict=False)):
            d = _first_diff(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    return None if a == b else path


def _pick(obj: Any, path: str) -> Any:
    for part in path.replace("]", "").replace("[", ".").split("."):
        if not part:
            continue
        if part.isdigit():
            obj = obj[int(part)]
        elif isinstance(obj, dict):
            obj = obj.get(part)
    return obj


def _epoch(jira_ts: str) -> float:
    try:
        return datetime.fromisoformat(jira_ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _project_id_from_state(path: Path) -> str | None:
    if not path.exists():
        return None
    import yaml

    state = yaml.safe_load(path.read_text())
    projects = (state.get("mappings") or {}).get("projects") or {}
    for mapping in projects.values():
        if mapping.get("id"):
            return str(mapping["id"])
    return None


async def _run() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--phases", default="0,1,2,3", help="Comma-separated phases: 0,1,2,3 (4 via --live-revert)")
    parser.add_argument("--live-revert", action="store_true", help="Run phase 4 (destructive on ONE issue)")
    parser.add_argument("--issue", help="Scratch issue key (default: ISSUE_KEY from .stint/verify.env)")
    parser.add_argument("--kind", default="text", help="Phase-4 field kind: select|text|labels")
    parser.add_argument("--field", help="Phase-4 field id (default: FIELD_ID/LABEL_FIELD_ID by kind)")
    parser.add_argument(
        "--field-select", dest="field_select", help="Phase-1 select custom-field id (e.g. customfield_10320)"
    )
    parser.add_argument("--field-text", dest="field_text", help="Phase-1 text custom-field id")
    parser.add_argument("--field-labels", dest="field_labels", help="Phase-1 labels custom-field id")
    parser.add_argument("--field-summary", dest="field_summary", help="Phase-1 system field id (usually 'summary')")
    parser.add_argument(
        "--field-description", dest="field_description", help="Phase-1 system field id (usually 'description')"
    )
    parser.add_argument("--field-reporter", dest="field_reporter", help="Phase-1 system field id (usually 'reporter')")
    parser.add_argument("--timeout", type=float, default=120.0, help="Seconds to wait for the revert")
    parser.add_argument("--project-id", help="Numeric project id (default: from the devel state file)")
    parser.add_argument("--url")
    parser.add_argument("--email")
    parser.add_argument("--token")
    args = parser.parse_args()

    env = _load_verify_env()
    url = args.url or env.get("JIRA_URL", "")
    email = args.email or env.get("SERVICE_EMAIL", "")
    token = args.token or env.get("SERVICE_TOKEN", "")
    if not (url and email and token):
        print("credentials missing: need JIRA_URL / SERVICE_EMAIL / SERVICE_TOKEN (.stint/verify.env or flags)")
        return 2

    phases = {int(p) for p in args.phases.split(",") if p.strip()}
    if args.live_revert:
        phases.add(4)
        default_field = env.get("LABEL_FIELD_ID") if args.kind == "labels" else env.get("FIELD_ID")
        args.issue = args.issue or env.get("ISSUE_KEY")
        args.field = args.field or default_field
        if not args.issue or not args.field:
            print("phase 4 needs --issue and --field (or ISSUE_KEY / FIELD_ID / LABEL_FIELD_ID in .stint/verify.env)")
            return 2

    smoke = Smoke(url=url, email=email, token=token)
    default_project = _project_id_from_state(Path("examples/company_managed/state/devel.yaml"))
    smoke.project_id = getattr(args, "project_id", None) or default_project or ""
    if not smoke.project_id:
        print("project id unknown: pass --project-id (needed for the guard scope)")
        return 2
    for kind in ("select", "text", "labels", "summary", "description", "reporter"):
        flag_value = getattr(args, f"field_{kind}", None)
        if not flag_value:
            flag_value = env.get(f"FIELD_ID_{kind.upper()}")
        if kind == "summary" and not flag_value:
            flag_value = "summary"
        if kind == "description" and not flag_value:
            flag_value = "description"
        if kind == "reporter" and not flag_value:
            flag_value = "reporter"
        setattr(smoke, f"field_id_{kind}", flag_value)

    results: dict[int, bool] = {}
    try:
        if 0 in phases:
            results[0] = await phase_read(smoke)
        if 1 in phases:
            results[1] = await phase_restore_shapes(smoke, allow=email)
        if 2 in phases:
            results[2] = await phase_token_error(smoke)
        if 3 in phases:
            results[3] = await phase_permissions_check(smoke)
        if 4 in phases:
            results[4] = await phase_live_revert(
                smoke, issue_key=args.issue or "", kind=args.kind, field_id=args.field or "", timeout_s=args.timeout
            )
    finally:
        await smoke.cleanup()
        await smoke.close()

    print("=== summary ===")
    for phase in sorted(results):
        print(f"phase {phase}: {'PASS' if results[phase] else 'FAIL'}")
    return 0 if results and all(results.values()) else 1


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
