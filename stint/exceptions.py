"""stint error hierarchy."""


class StintError(Exception):
    """Base for all stint errors."""


class ConfigurationError(StintError):
    """Schema is internally inconsistent or references unknown values."""


class RegistryError(StintError):
    """A model is being registered twice or referenced before declaration."""


class ControlFieldViolationError(StintError):
    """Out-of-band writes to declared control fields survived the guard.

    Raised by ``Engine.audit_control_fields`` when the guard did not revert
    every non-allow-listed write it found — the alertable condition of the
    control-field feature, so services can ``except`` it specifically.
    """


# ── Transport-level (HTTP) ────────────────────────────────────────────
class TransportError(StintError):
    """5xx, connection failure, or other unmapped HTTP error.

    ``status_code`` is the HTTP status when the error came from a response;
    ``None`` for connection-level failures with no response.

    ``body`` is the full response body when there was one (untruncated).
    The human-readable message truncates at 200 chars, but dialect helpers
    that classify errors parse the JSON here — multi-item Jira responses
    (per-field parameter denials, per-field association failures) exceed the
    truncated message, so parse ``body``, never the message.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class AuthenticationError(StintError):
    """401 from the backend."""


class PermissionError(StintError):  # noqa: A001 - intentionally shadows builtin in stint namespace
    """403 from the backend. Often a Site Admin / Org Admin requirement."""


class NotFoundError(StintError):
    """404 from the backend."""


class BadRequestError(StintError):
    """400 from the backend.

    ``status_code`` is always 400. ``body`` is the full response body
    (untruncated) so dialect helpers can classify per-field Jira errors
    from the JSON body.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class ConflictError(StintError):
    """409 from the backend.

    ``status_code`` is always 409. ``body`` is the full response body
    (untruncated).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 409,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


# ── State / reflection ────────────────────────────────────────────────
class StateFileError(StintError):
    """Base for state-file problems."""


class StateFileCorruptError(StateFileError):
    """State file exists but cannot be parsed."""


class StateFileWriteError(StateFileError):
    """State file path cannot be written (parent missing, permissions, disk)."""


class ReflectionError(StintError):
    """Reflection produced unexpected or unreadable data."""


class UnsupportedTMPOpError(StintError):
    """The op cannot run because the target project is team-managed and the
    operation is one of the many TMP configuration steps that Atlassian does
    not expose via REST. The error message includes a Jira UI deep link so
    the user can complete the change there."""


class TmpApiError(StintError):
    """A TMP internal endpoint (the fields GraphQL gateway or the gira layout
    reader) returned a GraphQL-level error, or a response shape that doesn't
    match the captured contract. These endpoints are undocumented and
    unsupported by Atlassian; this error means the shape moved -- see
    tmp_spike_conclusion.md. Distinct from TransportError (HTTP-level
    failures), since these calls often return HTTP 200 with a populated
    `errors` array."""


# ── Data plane (M6 writes) ────────────────────────────────────────────
class TransitionError(StintError):
    """No workflow transition leads from the issue's current status to the
    requested one. The message names the statuses that ARE reachable, so a
    sync loop can log what the workflow actually allows."""


class PartialCommitError(StintError):
    """Raised by AsyncSession.commit when some operations succeeded and
    some failed. Jira admin REST has no transactions, so successful work is
    NOT rolled back. The exception carries the per-instance breakdown so the
    caller can decide what to do next.

    Use ``.results`` for the full list of CommitResult; ``.successes`` and
    ``.failures`` for filtered slices.
    """

    def __init__(self, results: list) -> None:
        self.results = results
        successes = [r for r in results if r.success]
        failures = [r for r in results if not r.success]
        msg = f"commit partially failed: {len(successes)} succeeded, {len(failures)} failed."
        if failures:
            first = failures[0]
            msg += f" First failure: {first.operation} on {first.instance!r}: {first.error!r}"
        super().__init__(msg)

    @property
    def successes(self) -> list:
        return [r for r in self.results if r.success]

    @property
    def failures(self) -> list:
        return [r for r in self.results if not r.success]
