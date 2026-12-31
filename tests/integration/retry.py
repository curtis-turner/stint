"""Bounded 429 retry for the live Jira suite.

The HTTP client already retries a 429 a fixed number of times. These helpers
retry a remaining rate limit a small extra number of times so one leftover
429 does not fail the live job on the first remaining response.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Protocol

import httpx2

from stint.client.http import RETRY_AFTER_CAP_SECONDS

LIVE_429_RETRIES = 2
LIVE_429_BACKOFF_SECONDS = 1.0

_sleep = asyncio.sleep
_INSTALLED_CLIENTS: set[int] = set()


class _HasClient(Protocol):
    client: Any


def cli_sleep(delay: float) -> None:
    """Wait between live CLI retries. Tests replace this to skip the wait."""
    time.sleep(delay)


def cli_output_is_rate_limited(text: str) -> bool:
    """True when CLI output names a Jira 429 rate limit."""
    lowered = text.lower()
    if "429" not in lowered:
        return False
    return "rate-limited" in lowered or "rate limited" in lowered or "too many requests" in lowered


def retry_after_delay(response: Any, attempt: int) -> float:
    """Honor Retry-After when present; otherwise a short live-suite backoff.

    The wait is capped so one Retry-After cannot hang the live job.
    """
    header = response.headers.get("Retry-After")
    if header is not None:
        try:
            delay = float(header)
        except ValueError:
            delay = LIVE_429_BACKOFF_SECONDS * (2**attempt)
        else:
            if delay < 0:
                delay = 0.0
            return min(delay, RETRY_AFTER_CAP_SECONDS)
    return min(LIVE_429_BACKOFF_SECONDS * (2**attempt), RETRY_AFTER_CAP_SECONDS)


def install_live_429_retry(engine: _HasClient) -> None:
    """Retry a remaining 429 on this engine's HTTP client a small extra bound."""
    client = engine.client
    marker = id(client)
    if marker in _INSTALLED_CLIENTS:
        return
    original = client._send_with_retry

    async def _send_with_retry(method: str, path: str, **kwargs: Any) -> httpx2.Response:
        attempt = 0
        while True:
            response = await original(method, path, **dict(kwargs))
            if response.status_code != 429 or attempt >= LIVE_429_RETRIES:
                return response
            await _sleep(retry_after_delay(response, attempt))
            attempt += 1

    client._send_with_retry = _send_with_retry
    _INSTALLED_CLIENTS.add(marker)
