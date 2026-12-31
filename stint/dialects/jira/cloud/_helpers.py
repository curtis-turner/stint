"""Shared helpers for the Jira Cloud dialect."""

from __future__ import annotations

import json
from typing import Any, TypeAlias

from stint.exceptions import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ConflictError,
    ReflectionError,
    StintError,
    TransportError,
)
from stint.state.snapshot import (
    CustomFieldSnapshot,
    FieldConfigurationItemSnapshot,
    FieldConfigurationSchemeSnapshot,
    FieldConfigurationSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeScreenSchemeSnapshot,
    IssueTypeSnapshot,
    NotificationSchemeSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    ScreenSchemeSnapshot,
    ScreenSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    StatusSnapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
)

# Errors that keep the untruncated response body for classification.
_BodyError = TransportError | BadRequestError | ConflictError


async def _anonymous_credentials_problem(client: Any) -> str | None:
    """Why ``GET /myself`` says the credentials are not accepted, or None.

    Called when a user search comes back empty: an expired/revoked API
    token makes Jira Cloud run requests anonymously instead of 401-ing,
    so empty lookups are ambiguous between "no such user" and "no
    credentials". 401 or an identity-less 200 from /myself names the
    credential cause; any other failure is not a credentials problem.
    """
    try:
        payload = await client.get_json("/rest/api/3/myself")
    except AuthenticationError:
        return "GET /myself answered 401 — the credentials were rejected"
    except TransportError:
        return None  # network-level failure, not a credential problem
    except StintError:
        return None
    if isinstance(payload, dict) and payload.get("accountId"):
        return None  # credentials fine: the search genuinely found nobody
    return "GET /myself returned no account identity — the request ran anonymously"


def _unassociated_fields_as_hidden(
    associated: dict[str, FieldConfigurationItemSnapshot],
    all_ids: frozenset[str],
) -> dict[str, FieldConfigurationItemSnapshot]:
    """Record every field the scheme did not associate as hidden.

    Field schemes have no ``isHidden`` flag. Absence is the hide. The
    diff already clears a hidden flag the schema does not declare, so
    this is what lets a UI hide, or a dropped ``hidden`` entry, become
    an associate call.
    """
    items = dict(associated)
    for field_id in all_ids:
        if field_id in items:
            continue
        items[field_id] = FieldConfigurationItemSnapshot(field_id=field_id, hidden=True)
    return items


def _expect_id(result: Any, where: str) -> str:
    if not isinstance(result, dict) or "id" not in result:
        raise ReflectionError(f"{where} returned no id: {result!r}")
    return str(result["id"])


def _body(**fields: Any) -> dict[str, Any]:
    """JSON object of ``fields``, dropping keys whose value is ``None``."""
    return {key: value for key, value in fields.items() if value is not None}


def _transport_body(exc: _BodyError) -> str:
    """The full error body when available, else the exception message.

    ``body`` carries the untruncated response text; older messages (or
    callers constructing the error by hand) only have the truncated text
    in the message string.
    """
    if isinstance(exc.body, str) and exc.body:
        return exc.body
    if exc.args and isinstance(exc.args[0], str):
        return exc.args[0]
    return ""


def _failed_field_rows(error_body: str) -> dict[str, str] | None:
    """fieldId → error text for every failed row of a per-item Jira response.

    The v2 field-scheme association and parameter endpoints report per-item
    outcomes as ``{"results": [{"fieldId", "success", "error"}, ...]}``. The
    HTTP status is a single 400 even though only some rows failed, so callers
    use the field ids to drop-and-retry. Returns None when the body is not
    that shape (callers must not swallow unclassifiable errors).
    """
    body = error_body.strip()
    start = body.find("{")
    if start < 0:
        return None
    try:
        parsed = json.loads(body[start:])
    except (json.JSONDecodeError, TypeError):
        return None
    results = parsed.get("results") if isinstance(parsed, dict) else None
    if not isinstance(results, list):
        return None
    failed: dict[str, str] = {}
    for row in results:
        if not isinstance(row, dict) or row.get("success", True):
            continue
        field_id = str(row.get("fieldId", ""))
        error = str(row.get("error", ""))
        if field_id:
            failed[field_id] = error
    return failed


def _is_retired_field_configuration_error(exc: _BodyError) -> bool:
    """True for the specific 400 Jira returns for the retired classic API."""
    if exc.status_code != 400:
        return False
    return all(hint in _transport_body(exc) for hint in _RETIRED_FC_HINTS)


def _is_duplicate_member_400(exc: _BodyError) -> bool:
    """True for the exact 400 Jira returns when re-adding a security-level
    member that is already in the level: ``{"errorMessages": ["Issue
    security scheme level member with the type user already exists."],
    "errors": {}}``.

    Only a JSON object whose *every* error message says "already exists"
    (and no per-field errors) counts. Anything else — permission, malformed
    id, unknown payload — must propagate."""
    if exc.status_code != 400:
        return False
    body = _transport_body(exc)
    start = body.find("{")
    if start < 0:
        return False
    try:
        parsed = json.loads(body[start:])
    except (json.JSONDecodeError, TypeError):
        return False
    messages = parsed.get("errorMessages")
    if not isinstance(messages, list) or not messages:
        return False
    if any("already exists" not in str(message) for message in messages):
        return False
    errors = parsed.get("errors")
    return not errors


def _maybe_wrap_retired_field_configuration(exc: _BodyError) -> BaseException:
    """Translate Jira Cloud's retired-field-configuration 400 into a
    ConfigurationError, with a pointer to the replacement Field Schemes API.

    Atlassian retired classic field configurations on Jira Cloud in May
    2026 (RFC-103/104/105 define the replacement Field Schemes API). The
    classic endpoints return 400 with ``Cannot create a new field
    configuration. Please use Field Scheme instead.`` rather than 410 or
    404, so this is a content-shape check, not a status-code one. Any
    other 4xx keeps the original error so the caller still sees
    a real wire error.

    ``create_field_configuration`` already re-probes and retries on the v2
    Field Schemes API before reaching this wrapper. Writes that already
    hold a classic id refuse to reuse that id when the re-probe finds v2.
    This message is the last resort for a tenant where the v2 probe also
    fails.
    """
    if not _is_retired_field_configuration_error(exc):
        return exc
    body = _transport_body(exc)
    return ConfigurationError(
        "Jira Cloud retired classic field configurations in May 2026: "
        f"{body[:200]}. "
        "Use the Field Schemes API instead (see Atlassian's RFC-103/104/105). "
        "stint probes /config/fieldschemes per tenant and routes "
        "automatically; a v2 probe also failed here, so check that the "
        "Field Schemes feature is enabled and the token can administer it."
    )


def _field_scheme_batches(body: dict[str, Any], size: int) -> list[dict[str, Any]]:
    """Split a field-keyed request body under the v2 per-request field cap."""
    items = list(body.items())
    return [dict(items[index : index + size]) for index in range(0, len(items), size)]


def _as_api_int(value: Any) -> Any:
    """Return ``value`` as an int when it is a numeric Jira id.

    Jira's v2 schemas type ids as int64. State stores them as strings, and a
    few tests use opaque ids; keep non-numeric values unchanged rather than
    raising so the dialect stays usable with mocks and older state.
    """
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return value


def _field_scheme_required(field: dict[str, Any]) -> bool:
    """Whether a v2 field-association row marks the field required.

    ``parameters`` is the default across work types; ``workTypeParameters``
    may set it for specific ones. The snapshot shape only carries one bool,
    so treat required on any work type as required.
    """
    parameters = field.get("parameters") or {}
    if parameters.get("isRequired"):
        return True
    return any((wt or {}).get("isRequired") for wt in field.get("workTypeParameters") or [])


_RETIRED_FC_HINTS = ("Cannot create a new field configuration", "use Field Scheme instead")


# Per-item parameter errors the field-schemes API reports for system fields
# whose parameters Jira won't let a caller change. "Cannot have required
# changed" for `summary` means the field already behaves as required — a
# no-op, not a failure (live-tenant observed, 2026-11).
_TOLERABLE_PARAMETER_ERROR_FRAGMENTS = (
    "cannot have required changed",
    "cannot have description changed",
)

# The result tuple of reflect()'s concurrent stage gather, in await order.
# An explicit alias because typeshed's typed gather overloads stop at six
# positional args: sixteen stages collapse to a union of all their result
# types and the unpacking cannot infer itself. A stage return-type change
# must update this alias and the unpacking in reflect() together.
_ReflectedTenant: TypeAlias = tuple[
    ServerInfoSnapshot,
    dict[str, CustomFieldSnapshot],
    dict[str, IssueTypeSnapshot],
    dict[str, ProjectSnapshot],
    dict[str, ScreenSnapshot],
    dict[str, ScreenSchemeSnapshot],
    dict[str, IssueTypeSchemeSnapshot],
    dict[str, IssueTypeScreenSchemeSnapshot],
    dict[str, FieldConfigurationSnapshot],
    dict[str, FieldConfigurationSchemeSnapshot],
    dict[str, SecuritySchemeSnapshot],
    dict[str, PermissionSchemeSnapshot],
    dict[str, NotificationSchemeSnapshot],
    tuple[dict[str, str], dict[str, str]],
    tuple[dict[str, StatusSnapshot], dict[str, WorkflowSnapshot]],
    dict[str, WorkflowSchemeSnapshot],
]

__all__ = [
    "_RETIRED_FC_HINTS",
    "_TOLERABLE_PARAMETER_ERROR_FRAGMENTS",
    "_BodyError",
    "_ReflectedTenant",
    "_anonymous_credentials_problem",
    "_as_api_int",
    "_body",
    "_expect_id",
    "_failed_field_rows",
    "_field_scheme_batches",
    "_field_scheme_required",
    "_is_duplicate_member_400",
    "_is_retired_field_configuration_error",
    "_maybe_wrap_retired_field_configuration",
    "_transport_body",
    "_unassociated_fields_as_hidden",
]
