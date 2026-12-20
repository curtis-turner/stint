"""Env config loader: ``--env prod`` reads connection params from a YAML file.

Search order:
  1. ``$STINT_CONFIG_DIR/<env>.yaml`` (if env var set)
  2. ``./.stint/<env>.yaml``    (project-local; usually .gitignored)
  3. ``~/.stint/envs/<env>.yaml`` (user-global)

Recognized keys (all optional; CLI flags override):
  url, dialect, auth, token_env, user_env, verify_ssl

``resolve_connection`` merges the config into the CLI flag values: any
parameter the caller left unset falls back to the config, explicit flags
always win. ``verify_ssl`` must be a real YAML boolean.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

import yaml

from stint.exceptions import ConfigurationError

CONFIG_KEYS = ("url", "dialect", "auth", "token_env", "user_env", "verify_ssl")
_STRING_KEYS = ("url", "dialect", "auth", "token_env", "user_env")

# Repo convention shared by the docs' snippets: migrations live in `migrations/`.
DEFAULT_MIGRATIONS_DIR = "migrations"

LiteralStr = TypeVar("LiteralStr", bound=str)

# Connection enums. Defined once here; CLI modules import these so the param
# annotations and the resolved values share a single source of truth.
AuthMode = Literal["pat", "basic", "api-token"]
DialectName = Literal["jira_cloud", "jira_cloud_tmp"]

_AUTH_MODES: tuple[AuthMode, ...] = ("pat", "basic", "api-token")
_DIALECT_NAMES: tuple[DialectName, ...] = ("jira_cloud", "jira_cloud_tmp")


def default_state_path(state: str | None, env: str | None) -> str:
    """Resolve the state-file path: an explicit ``--state`` wins outright.

    Otherwise it defaults to ``state/<env>.yaml`` — the convention the
    docs and examples use — when ``--env`` is known. With neither there is
    nothing to derive the path from, so that is an error (only ``check``
    allows calling without ``--env``).
    """
    if state:
        return state
    if env:
        return f"state/{env}.yaml"
    raise ConfigurationError(
        "--state is required when --env is not given (no environment name to derive the path from)."
    )


def _validate_literal(value: str | None, allowed: tuple[LiteralStr, ...], field: str) -> LiteralStr | None:
    """Confirm a config-sourced string is one of `allowed`, narrowing to its type, else raise."""
    if value is None:
        return None
    if value not in allowed:
        raise ConfigurationError(f"invalid {field} {value!r}; expected one of {sorted(allowed)}")
    return cast("LiteralStr", value)


def find_env_config(env_name: str) -> Path | None:
    """Return the first existing config file matching this env name, or None."""
    for candidate in _candidate_paths(env_name):
        if candidate.is_file():
            return candidate
    return None


def _candidate_paths(env_name: str) -> list[Path]:
    paths: list[Path] = []
    custom = os.environ.get("STINT_CONFIG_DIR")
    if custom:
        paths.append(Path(custom) / f"{env_name}.yaml")
    paths.append(Path.cwd() / ".stint" / f"{env_name}.yaml")
    paths.append(Path.home() / ".stint" / "envs" / f"{env_name}.yaml")
    return paths


def load_env_config(env_name: str) -> dict[str, Any]:
    """Read the YAML file for `env_name`. Empty dict if no config found.
    Raises ConfigurationError on malformed YAML or unknown keys."""
    path = find_env_config(env_name)
    if path is None:
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigurationError(f"env config {path!s} is not valid YAML: {e}") from e
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"env config {path!s} must be a mapping, got {type(raw).__name__}")
    unknown = set(raw) - set(CONFIG_KEYS)
    if unknown:
        raise ConfigurationError(
            f"env config {path!s} has unknown keys {sorted(map(str, unknown))}; recognized: {list(CONFIG_KEYS)}"
        )
    if "verify_ssl" in raw and not isinstance(raw["verify_ssl"], bool):
        # L23: YAML strings are truthy — `verify_ssl: "no"` would have been
        # treated as TLS-verify-ON, silently opposite of the user's intent.
        raise ConfigurationError(
            f"env config {path!s}: verify_ssl must be true or false "
            f"(got {type(raw['verify_ssl']).__name__}; quote nothing — "
            f"YAML booleans are bare yes/no/true/false)"
        )
    for key in _STRING_KEYS:
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            raise ConfigurationError(f"env config {path!s}: {key} must be a string (got {type(raw[key]).__name__})")
    return raw


def resolve_connection(
    *,
    env: str | None,
    url: str | None,
    auth: AuthMode | None,
    dialect: DialectName | None,
    token_env: str | None,
    user_env: str | None,
    no_verify_ssl: bool,
) -> tuple[str | None, AuthMode | None, DialectName | None, str, str, bool]:
    """Merge env-config values for any connection params the caller did not set.

    ``auth`` / ``dialect`` sourced from YAML are validated against their allowed
    values, so a config typo raises instead of leaking an invalid string.

    ``token_env`` / ``user_env`` are returned as concrete strings (never None):
    the YAML value wins over the default when no CLI flag is set, but
    something has to be returned for the env-var lookup.
    """
    cfg = load_env_config(env) if env else {}
    if not cfg:
        return url, auth, dialect, token_env or "STINT_TOKEN", user_env or "STINT_USER", no_verify_ssl
    if not url:
        url = cfg.get("url")
    if not auth:
        auth = _validate_literal(cfg.get("auth"), _AUTH_MODES, "auth")
    if not dialect:
        dialect = _validate_literal(cfg.get("dialect"), _DIALECT_NAMES, "dialect")
    if token_env is None:
        token_env = cfg.get("token_env") or "STINT_TOKEN"
    if user_env is None:
        user_env = cfg.get("user_env") or "STINT_USER"
    if "verify_ssl" in cfg and not cfg["verify_ssl"] and not no_verify_ssl:
        no_verify_ssl = True
    return url, auth, dialect, token_env, user_env, no_verify_ssl


def require_resolved_connection(*, env: str | None, url: str | None, auth: AuthMode | None) -> tuple[str, AuthMode]:
    """Return (url, auth) once both are present; raise SystemExit listing what is missing.

    Returning the values lets callers rebind ``url, auth`` to their non-optional
    types, so the connection params flow into ``create_engine`` / ``_build_auth``
    without a separate None-check at each call site.
    """
    if url and auth:
        return url, auth
    missing = [k for k, v in (("url", url), ("auth", auth)) if not v]
    label = env or "<env>"
    raise SystemExit(
        f"missing required connection params: {missing}. "
        f"Provide via --{'/--'.join(missing)} or place a config at "
        f"./.stint/{label}.yaml or ~/.stint/envs/{label}.yaml."
    )
