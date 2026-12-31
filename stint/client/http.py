"""Thin async httpx2 wrapper for Jira REST. Handles auth, JSON, basic error mapping.

Does not know about admin objects or JQL. The dialect calls this for raw GETs.

Retry policy:
- 429: retried for every method, up to ``max_retries`` times (default 5)
  with exponential backoff (0.5s base, doubling). Honors the ``Retry-After``
  header when present, capped at ``RETRY_AFTER_CAP_SECONDS``. After the
  bound is exhausted the caller sees a ``TransportError`` that says Jira
  rate-limited the request.
- 503: retried only for idempotent methods (GET/PUT/DELETE) and for a POST
  the caller marked ``idempotent=True`` (JQL search). A 503 can arrive
  *after* the server committed a non-idempotent POST write, so retrying
  those POSTs risks duplicating the created object.
- Transport-level failures (``httpx2.RequestError``): retried with the same
  backoff for idempotent methods and idempotent POSTs. Other POSTs are
  retried only on pre-send failures (connect error/timeout, pool timeout);
  a read timeout or dropped connection after the body was sent may follow
  a committed write. Either way the failure is re-raised as
  ``TransportError`` with ``status_code=None`` so callers can
  ``except StintError`` for every network failure path.
Non-retryable HTTP errors (401/403/404/400/409/other 4xx) propagate immediately.

Concurrency: at most ``max_concurrency`` requests are in flight at once
(one semaphore slot per attempt; a slot is released during backoff sleeps,
so retries do not pin it). Callers may fan out with ``asyncio.gather``
freely — whole-tenant reflection does — and the wall-clock gain comes
without multiplying 429 pressure beyond the bound. Default 8, override
with ``STINT_HTTP_MAX_CONCURRENCY``.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from typing import Any

import httpx2

from stint.client.auth import Auth
from stint.exceptions import (
    AuthenticationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionError,
    TransportError,
)

# Bound locally so tests can no-op retry waits without replacing asyncio.sleep
# for the rest of the process (``stint.client.http.asyncio`` is the stdlib module).
_sleep = asyncio.sleep

RETRYABLE_STATUSES = (429, 503)
# A Retry-After of hours would stall the process. Cap the wait and retry.
RETRY_AFTER_CAP_SECONDS = 60.0
# POST is excluded by default: a 503 may follow a committed write, and
# re-sending a non-idempotent body can create duplicates the state file
# never learns about. ``post_json(..., idempotent=True)`` opts a read-only
# POST (JQL search) into the same retry policy as GET.
IDEMPOTENT_METHODS = ("GET", "PUT", "DELETE", "HEAD")
# Transport failures raised before any request bytes reach the server. Every
# other RequestError (ReadTimeout, ReadError, WriteError, RemoteProtocolError,
# ...) can follow a committed write, so a POST is not re-sent after one.
_PRE_SEND_ERRORS = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)

_DEFAULT_MAX_CONCURRENCY = 8


def _describe_error_body(body: str) -> str:
    """A readable, pointer-complete rendering of an error response body.

    Jira's 4xx/5xx bodies carry per-field pointers — the rule-management
    API answers ``{"errors": [{"title": ..., "field": "component:..."}]}``
    and the v3 REST API nests ``errors`` under ``errors``/``fieldErrors`` —
    that name the exact rejected field. A raw 200-character cut hides them
    (a field-scoped 400 reads as a generic failure and costs a debug
    round), so JSON bodies are parsed and the pointers are printed; any
    non-JSON body falls back to the truncated raw text.
    """
    try:
        parsed = json.loads(body) if body.strip() else None
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        return body[:200] if body else "(empty body)"

    parts: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _collect(item)
            return
        if not isinstance(node, dict):
            return
        # {"errors": [{"title": ..., "field": ...}]} — the rule-management
        # API's error envelope (and some v3 endpoints' top-level shape).
        title = node.get("title") or node.get("message")
        field = node.get("field")
        if title or field:
            parts.append(f"{field}: {title}" if field else str(title))
            return
        # Nested containers ({"errors": {"summary": "..."}} shapes).
        if "errors" in node or "fieldErrors" in node:
            _collect(node.get("errors"))
            _collect(node.get("fieldErrors"))
            return
        for key, value in node.items():
            if isinstance(value, str):
                parts.append(f"{key}: {value}")

    _collect(parsed)
    if not parts:
        return body[:200]
    return "; ".join(parts)[:600]


def _default_user_agent() -> str:
    """``stint/<version>``, matching the installed release.

    Imported lazily: ``stint/__init__`` (which defines ``__version__``)
    imports the query layer, which imports this module — a top-level
    ``from stint import __version__`` here would be a circular import.
    """
    from stint import __version__

    return f"stint/{__version__}"


def _default_max_concurrency() -> int:
    """In-flight request cap: ``STINT_HTTP_MAX_CONCURRENCY`` or 8.

    Eight keeps a full-tenant reflect (which fans out per-entity reads)
    well under the 429 territory a busy tenant reports, while cutting
    wall-clock several-fold over the serial baseline. Invalid values fall
    back to the default rather than raising — an env typo must not take
    down a startup check.
    """
    raw = os.environ.get("STINT_HTTP_MAX_CONCURRENCY", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return _DEFAULT_MAX_CONCURRENCY
        if value >= 1:
            return value
    return _DEFAULT_MAX_CONCURRENCY


class JiraHTTPClient:
    """Async HTTP client for a single Jira base URL."""

    def __init__(
        self,
        base_url: str,
        auth: Auth,
        *,
        verify_ssl: bool = True,
        timeout: float = 30.0,
        user_agent: str | None = None,
        max_retries: int = 5,
        backoff_base: float = 0.5,
        max_concurrency: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx2.AsyncClient(
            base_url=self.base_url,
            auth=auth.to_httpx_auth(),
            verify=verify_ssl,
            timeout=timeout,
            headers={
                "User-Agent": user_agent if user_agent is not None else _default_user_agent(),
                "Accept": "application/json",
            },
        )
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._limiter = asyncio.Semaphore(
            max_concurrency if max_concurrency is not None else _default_max_concurrency()
        )

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        return self._unwrap(await self._send_with_retry("GET", path, **kwargs))

    async def post_json(self, path: str, *, json: Any, idempotent: bool = False, **kwargs: Any) -> Any:
        return self._unwrap(await self._send_with_retry("POST", path, json=json, idempotent=idempotent, **kwargs))

    async def post_for_task(self, path: str, *, json: Any, **kwargs: Any) -> Any:
        """POST an endpoint that may signal an async task with 303 See Other.

        Jira's long-running operations (workflow-scheme project switch,
        draft publish, scheme update with issue migrations) answer 303 with
        a ``Location`` header pointing at the task-progress bean. The
        response is unwrapped there; synchronous 200/204s fall through to
        the normal JSON unwrap (the returned body is the operation's
        response, e.g. ``WorkflowUpdateResponse``).
        """
        response = await self._send_with_retry("POST", path, json=json, **kwargs)
        if response.status_code == 303:
            location = response.headers.get("Location", "")
            if not location:
                raise TransportError(
                    f"303 from {self._display_url(response.request.url)} without a Location header",
                    status_code=303,
                    body=response.text,
                )
            return await self.get_json(location)
        self._unwrap(response)
        return response.json() if response.content else {}

    async def put_json(self, path: str, *, json: Any, **kwargs: Any) -> Any:
        return self._unwrap(await self._send_with_retry("PUT", path, json=json, **kwargs))

    async def put_for_task(self, path: str, *, json: Any, **kwargs: Any) -> Any:
        """PUT an endpoint that may signal an async task with 303 See Other.

        Issue-security scheme association answers 303 with a ``Location``
        header pointing at the task-progress bean. A 303 that embeds the
        bean and omits Location is returned as-is. Synchronous 200/204
        fall through to the normal unwrap.
        """
        response = await self._send_with_retry("PUT", path, json=json, **kwargs)
        if response.status_code == 303:
            location = response.headers.get("Location", "")
            if location:
                return await self.get_json(location)
            if response.content:
                return self._unwrap(response)
            raise TransportError(
                f"303 from {self._display_url(response.request.url)} without a Location header or body",
                status_code=303,
                body=response.text,
            )
        unwrapped = self._unwrap(response)
        return unwrapped if isinstance(unwrapped, dict) else {}

    async def delete(self, path: str, **kwargs: Any) -> None:
        self._unwrap(
            await self._send_with_retry("DELETE", path, **kwargs),
            expect_json=False,
        )

    async def delete_for_task(self, path: str, **kwargs: Any) -> Any:
        """DELETE an endpoint that may signal an async task with 303 See Other.

        Issue-security level removal answers 303 with a ``Location`` header
        pointing at the task-progress bean. A 303 that embeds the bean and
        omits Location is returned as-is (the associate path's mocks do this).
        Synchronous 200/204 fall through to the normal unwrap.
        """
        response = await self._send_with_retry("DELETE", path, **kwargs)
        if response.status_code == 303:
            location = response.headers.get("Location", "")
            if location:
                return await self.get_json(location)
            if response.content:
                return self._unwrap(response)
            raise TransportError(
                f"303 from {self._display_url(response.request.url)} without a Location header or body",
                status_code=303,
                body=response.text,
            )
        unwrapped = self._unwrap(response, expect_json=bool(response.content))
        return unwrapped if isinstance(unwrapped, dict) else {}

    async def delete_json(self, path: str, **kwargs: Any) -> Any:
        """DELETE whose 2xx response body is returned.

        At least one Cloud endpoint (v2 bulk field-removal) reports
        per-item failures inside a 200 body instead of an error status,
        so the body must be inspectable (M14). Empty bodies -> ``None``.
        """
        return self._unwrap(await self._send_with_retry("DELETE", path, **kwargs))

    async def post_files(
        self,
        path: str,
        *,
        files: dict[str, Any],
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Multipart POST (attachment upload). httpx2 sets the
        multipart/form-data Content-Type itself; ``headers`` carries the
        CSRF-token header Jira requires (``X-Atlassian-Token: no-check``).
        Retry policy is POST's (see module docstring)."""
        return self._unwrap(await self._send_with_retry("POST", path, files=files, headers=headers, **kwargs))

    async def get_bytes(self, path: str, **kwargs: Any) -> bytes:
        """GET returning the raw response body, errors mapped as usual.

        Used by attachment download: the content endpoint may answer with a
        redirect to a pre-authenticated CDN URL, so callers pass
        ``follow_redirects=True``."""
        response = await self._send_with_retry("GET", path, **kwargs)
        self._unwrap(response, expect_json=False)
        return response.content

    async def _send_with_retry(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> httpx2.Response:
        """Issue the request, applying the documented retry policy.

        Retries: 429 always; 503 only for idempotent methods and POSTs
        marked ``idempotent=True``; transport-level ``httpx2.RequestError``
        for those same calls, and for other POSTs only when the failure is
        pre-send (see ``_PRE_SEND_ERRORS``). Exhausted or non-retryable
        transport failures raise ``TransportError(status_code=None)`` —
        never a raw httpx2 exception.
        """
        idempotent_override = kwargs.pop("idempotent", None)
        idempotent = method in IDEMPOTENT_METHODS if idempotent_override is None else bool(idempotent_override)
        attempt = 0
        while True:
            try:
                # One limiter slot per attempt, released before any backoff
                # sleep below: a retrying request must not pin capacity
                # while it waits.
                async with self._limiter:
                    response = await self._client.request(method, path, **kwargs)
            except httpx2.RequestError as exc:
                pre_send = isinstance(exc, _PRE_SEND_ERRORS)
                if attempt >= self._max_retries or (not idempotent and not pre_send):
                    raise TransportError(
                        f"{method} {path} failed at the transport layer: {exc}",
                        status_code=None,
                    ) from exc
                await _sleep(self._transport_backoff(attempt))
                attempt += 1
                continue
            if response.status_code not in RETRYABLE_STATUSES:
                return response
            if response.status_code == 503 and not idempotent:
                return response  # let _unwrap raise; a POST retry could duplicate a committed write
            if attempt >= self._max_retries:
                return response  # let _unwrap raise TransportError
            delay = self._compute_delay(response, attempt)
            await _sleep(delay)
            attempt += 1

    def _transport_backoff(self, attempt: int) -> float:
        """Exponential backoff + jitter for connection-level retries
        (no ``Retry-After`` exists without a response)."""
        return self._backoff_base * (2**attempt) + random.uniform(0, 0.1)

    def _compute_delay(self, response: httpx2.Response, attempt: int) -> float:
        """Honor Retry-After when present; otherwise exponential backoff + jitter."""
        ra = response.headers.get("Retry-After")
        if ra is not None:
            try:
                delay = float(ra)
            except ValueError:
                pass  # HTTP-date format unsupported; fall through
            else:
                if delay < 0:
                    delay = 0.0
                return min(delay, RETRY_AFTER_CAP_SECONDS)
        return self._backoff_base * (2**attempt) + random.uniform(0, 0.1)

    async def close(self) -> None:
        await self._client.aclose()

    def close_sync(self) -> None:
        """Synchronously close the underlying pool — for paths that cannot
        ``await close()``, i.e. a constructor failure before any request ran.

        No loop-scoped state exists at that point (no request has run, the
        pool was never bound to a loop), so driving ``aclose()`` through a
        dedicated event loop is safe. Inside an already-running loop there is
        nothing to free synchronously: the pool has not opened any transport
        yet, and is left for the running loop's owner (or GC) as before.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self._client.aclose())

    async def __aenter__(self) -> JiraHTTPClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def _display_url(self, url: httpx2.URL) -> str:
        """Endpoint identity for error messages, minus the query string.

        The path names the failed call; echoing the full query string would
        leak request parameters into logs/tracebacks — including PII such as
        a user's email passed to account-search endpoints as ``?query=``.
        """
        return str(url).split("?", 1)[0]

    def _unwrap(self, response: httpx2.Response, *, expect_json: bool = True) -> Any:
        status = response.status_code
        url = self._display_url(response.request.url)
        # Keep the full body on the exception: dialect helpers classify
        # errors by parsing the JSON in it (per-field parameter denials,
        # per-field association failures). Only the human-readable message
        # truncates — but through _describe_error_body, which extracts the
        # per-field pointers (Jira's 4xx bodies carry {"errors": [{title,
        # field}]} whose 200-char cut hides the field pointer that names
        # the rejected component).
        full_body = response.text
        described = _describe_error_body(full_body)
        if status == 401:
            raise AuthenticationError(f"401 from {url}: {described}")
        if status == 403:
            raise PermissionError(
                f"403 from {url}"
                + (f": {described}" if described else "")
                + ". Likely insufficient permission. Check the "
                "permission the endpoint needs (issue operations take their "
                "project-permission grant — CREATE_ISSUES / EDIT_ISSUES / "
                "DELETE_ISSUES on the project); admin endpoints typically "
                "require Jira Site Admin or Org Admin. `stint doctor` "
                "preflights which operations this account can perform."
            )
        if status == 404:
            # Jira's body often names the missing object (an id that does
            # not exist, a deleted project, a typo'd resource path);
            # "404 from <url>" alone leaves all three indistinguishable.
            raise NotFoundError(f"404 from {url}" + (f": {described}" if described else ""))
        if status == 400:
            raise BadRequestError(
                f"400 from {url}: {described}",
                status_code=400,
                body=full_body,
            )
        if status == 409:
            raise ConflictError(
                f"409 from {url}: {described}",
                status_code=409,
                body=full_body,
            )
        if status == 429:
            raise TransportError(
                f"Jira rate-limited the request (429 from {url}): {described}",
                status_code=429,
                body=full_body,
            )
        if 500 <= status < 600:
            raise TransportError(
                f"{status} from {url}: {described}",
                status_code=status,
                body=full_body,
            )
        if status >= 400:
            raise TransportError(
                f"{status} from {url}: {described}",
                status_code=status,
                body=full_body,
            )
        if not expect_json:
            return None
        if not response.content:
            return None
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            # Captive portals, proxies, or a wrong base_url can answer 2xx
            # with HTML/text. Surface it as a StintError, not a raw traceback.
            raise TransportError(
                f"non-JSON response from {url}: {described}",
                status_code=status,
                body=full_body,
            ) from exc
