"""Resolve a custom-field alias to the Jira field id the data plane uses.

Company-managed ids live in ``state.custom_fields``. Team-managed ids are
project-scoped and live in ``state.tmp_projects[key].fields``. Session
keeps using the public issue API; this module only chooses the id.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from stint.exceptions import ConfigurationError

if TYPE_CHECKING:
    from stint.state.file import StateFile, TmpProjectState


def project_key_from_issue_key(issue_key: str | None) -> str | None:
    """Project key from a Jira issue key (``VM-12`` → ``VM``)."""
    if not issue_key or "-" not in issue_key:
        return None
    return issue_key.rsplit("-", 1)[0]


def team_managed_fields(state: StateFile, project_key: str) -> dict[str, str] | None:
    """Alias → field id for a team-managed project, or None if it is not one.

    An empty dict means the project is team-managed and apply/stamp has not
    recorded any fields yet. Callers must not fall back to ``custom_fields``.
    """
    record = _tmp_record(state, project_key)
    if record is not None:
        return record.fields
    project = _project(state, project_key)
    if project is not None and project.style == "team-managed":
        return {}
    return None


def resolve_custom_field_id(
    state: StateFile,
    alias: str,
    *,
    project_key: str | None = None,
    model: type | None = None,
) -> str | None:
    """Field id for ``alias``, or None when state has not recorded it.

    A team-managed project reads only that project's map. Falling back to
    ``state.custom_fields`` would send a company-managed id, or another
    project's id, on a field this project does not own.
    """
    if project_key:
        tmp_fields = team_managed_fields(state, project_key)
        if tmp_fields is not None:
            return tmp_fields.get(alias)
        mapping = state.custom_fields.get(alias)
        return mapping.id if mapping is not None else None

    projects = _model_projects(model)
    if len(projects) == 1:
        return resolve_custom_field_id(state, alias, project_key=projects[0])
    if projects:
        return _unique_id(alias, projects, [resolve_custom_field_id(state, alias, project_key=key) for key in projects])

    mapping = state.custom_fields.get(alias)
    if mapping is not None:
        return mapping.id
    ids = [record.fields[alias] for record in state.tmp_projects.values() if alias in record.fields]
    return _unique_id(alias, tuple(state.tmp_projects), ids)


def custom_field_ids_for_alias(
    state: StateFile,
    alias: str,
    *,
    project_key: str | None = None,
    model: type | None = None,
) -> list[str]:
    """Every field id a read of ``alias`` may need.

    A search can return issues from more than one project. Request each
    recorded id so hydration can pick the one that belongs to the issue.
    """
    projects = _model_projects(model)
    if project_key or len(projects) == 1:
        field_id = resolve_custom_field_id(state, alias, project_key=project_key, model=model)
        return [field_id] if field_id else []

    ids: list[str] = []
    mapping = state.custom_fields.get(alias)
    if mapping is not None:
        ids.append(mapping.id)
    records = [_tmp_record(state, key) for key in projects] if projects else list(state.tmp_projects.values())
    for record in records:
        if record is None:
            continue
        field_id = record.fields.get(alias)
        if field_id and field_id not in ids:
            ids.append(field_id)
    return ids


def missing_custom_field_message(state: StateFile, alias: str, *, project_key: str | None) -> str:
    """Actionable text when ``alias`` has no recorded field id."""
    if project_key and team_managed_fields(state, project_key) is not None:
        return (
            f"custom-field alias {alias!r} is not recorded for team-managed project {project_key!r}. "
            "Run `stint apply` or `stint stamp` for that project first."
        )
    return f"custom-field alias {alias!r} is not in state. Run `stint stamp` or `stint upgrade` first."


def _model_projects(model: type | None) -> tuple[str, ...]:
    if model is None:
        return ()
    return tuple(getattr(model, "__projects__", ()) or ())


def _unique_id(alias: str, projects: tuple[str, ...], ids: Sequence[str | None]) -> str | None:
    found = {field_id for field_id in ids if field_id is not None}
    if len(found) == 1:
        return found.pop()
    if len(found) > 1:
        where = f"projects {list(projects)}" if projects else "team-managed projects"
        raise ConfigurationError(
            f"custom-field alias {alias!r} resolves to different field ids across {where}. "
            "Query or write one project at a time."
        )
    return None


def _tmp_record(state: StateFile, project_key: str) -> TmpProjectState | None:
    direct = state.tmp_projects.get(project_key)
    if direct is not None:
        return direct
    folded = project_key.casefold()
    for key, record in state.tmp_projects.items():
        if key.casefold() == folded:
            return record
    return None


def _project(state: StateFile, project_key: str):
    direct = state.projects.get(project_key)
    if direct is not None:
        return direct
    folded = project_key.casefold()
    for key, project in state.projects.items():
        if key.casefold() == folded:
            return project
    return None
