#!/usr/bin/env python3
"""Benchmark dialect.reflect() against a live tenant (.stint/verify.env).

Read-only: the reflect stages are all GETs; nothing is written. Measures
the whole-tenant snapshot `engine.check` pays at startup — the number the
0.22 follow-up report measured at 113-123 s on a busy tenant.

Two runs:

- default: one full ``dialect.reflect()`` call, wall time printed. This is
  the honest A/B number for concurrency work (stage-level gather overlaps).
- ``--stages``: each reflect stage timed separately, in the serial order
  reflect() awaits them. Under serial code the stage times sum to the
  total, so this locates the hotspots; under concurrent code the stage
  times overlap and only their wall span matters.

``--rules`` additionally times ``reflect_automation_rules()`` (skipped by
reflect() unless a schema module declares automation rules).

Concurrency comes from the client limiter; override with
``--concurrency N`` (1 = effectively serial) or STINT_HTTP_MAX_CONCURRENCY.

Usage:

    uv run python scripts/bench_reflect.py
    uv run python scripts/bench_reflect.py --stages --rules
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
from stint.dialects.jira.cloud import JiraCloudDialect


def load_verify_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip()
    return env


async def timed(label: str, coro: Any) -> tuple[str, float, Any]:
    start = time.perf_counter()
    try:
        result = await coro
    finally:
        elapsed = time.perf_counter() - start
    return label, elapsed, result


async def run(args: argparse.Namespace) -> None:
    env = load_verify_env(Path(".stint/verify.env"))
    base_url = env.get("JIRA_URL", "")
    email = env.get("SERVICE_EMAIL", "")
    token = env.get("SERVICE_TOKEN", "")
    if not (base_url and email and token):
        raise SystemExit("JIRA_URL / SERVICE_EMAIL / SERVICE_TOKEN missing from .stint/verify.env")

    async with JiraHTTPClient(
        base_url,
        auth=APITokenAuth(email, token),
        timeout=60.0,
        max_concurrency=args.concurrency,
    ) as client:
        dialect = JiraCloudDialect(client)

        if args.stages:
            # Mirror reflect()'s stage order with per-stage timers. Serial
            # awaits here: under the current code this sums to the total
            # and names the hotspots.
            stages: list[tuple[str, Any]] = [
                ("server_info", dialect._server_info()),
                ("custom_fields", dialect._reflect_custom_fields()),
                ("issuetypes", dialect._reflect_issuetypes()),
                ("projects", dialect._reflect_projects()),
                ("screens", dialect._reflect_screens()),
                ("screen_schemes", dialect._reflect_screen_schemes()),
                ("issuetype_schemes", dialect._reflect_issuetype_schemes()),
                ("issuetype_screen_schemes", dialect._reflect_issuetype_screen_schemes()),
                ("field_configurations", dialect._reflect_field_configurations()),
                ("field_configuration_schemes", dialect._reflect_field_configuration_schemes()),
                ("security_schemes", dialect._reflect_issue_security_schemes()),
                ("permission_schemes", dialect._reflect_permission_schemes()),
                ("project_roles", dialect._reflect_global_project_roles()),
                ("workflows", dialect._reflect_workflows()),
                ("workflow_schemes", dialect._reflect_workflow_schemes()),
            ]
            total = 0.0
            counts: list[tuple[str, float, int]] = []
            for label, coro in stages:
                name, elapsed, result = await timed(label, coro)
                total += elapsed
                size = len(result) if hasattr(result, "__len__") else -1
                counts.append((name, elapsed, size))
            if args.rules:
                name, elapsed, result = await timed("automation_rules", dialect.reflect_automation_rules())
                total += elapsed
                counts.append((name, elapsed, len(result)))
            print(f"{'stage':<32}{'seconds':>10}  {'entities':>9}")
            for name, elapsed, size in counts:
                size_str = str(size) if size >= 0 else "?"
                print(f"{name:<32}{elapsed:>10.2f}  {size_str:>9}")
            print(f"{'TOTAL (serial sum)':<32}{total:>10.2f}")
        else:
            _, elapsed, _ = await timed("reflect()", dialect.reflect())
            print(f"reflect(): {elapsed:.2f}s (concurrency={args.concurrency})")
            if args.rules:
                _, elapsed, result = await timed("automation_rules", dialect.reflect_automation_rules())
                print(f"automation_rules: {elapsed:.2f}s ({len(result)} rules)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stages", action="store_true", help="time each reflect stage separately (serial)")
    parser.add_argument("--rules", action="store_true", help="also time reflect_automation_rules()")
    parser.add_argument(
        "--concurrency", type=int, default=None, help="client max in-flight requests (default: env or 8)"
    )
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
