"""Schema-plane declarations for Jira Automation rules (``AutomationRule``,
``ControlFieldGuard``) and rule schemes (``AutomationRuleScheme``).

Automation rules are tenant objects scoped to one or more projects, exactly
like permission and workflow schemes: declared, reflected, diffed into ops,
applied, and recorded in state by uuid. A project binds one scheme with
``Project.__automation_rule_scheme__``; every rule in the scheme is scoped to
the bound projects (one multi-project scope, never copies).

Two declarations:

- ``AutomationRule``: a rule authored with typed component builders, or
  captured from a JSON payload file — the export from the Automation UI
  (``GET rule/{uuid}``), with tenant ids replaced by stint references.
  ``refs`` maps reference names to declared objects; the payload addresses
  them as ``{{stint.<kind>.<name>}}`` placeholders that stint substitutes
  at apply time (custom fields from state, role/group ids, user
  accountIds) and fails validation on an unknown reference. The builders
  cover the common shapes; the payload path stays the escape hatch.

- ``ControlFieldGuard``: the revert rule generated from the schema. The
  detect-and-revert control for guarded fields: a guard rule fires on
  "Field value changed" for a guarded field and puts the old value back
  when the writer is not an allowed writer. stint knows the field types,
  the restore value shape per type, and the identities that should be
  allowed — the payload is generated from those, with the same
  ``{{stint.*}}`` placeholders. One rule per guarded field (``fieldChange``
  carries only the first changed value), and every guarded field must sit
  on the issue's Edit screen (Automation's Edit action honors it).

Cross-cutting rule: **never let the guard fight the service.** The rule's
declared actor must be an allowed writer (verified at apply time and by
``engine.check``), and the operator applying the guard is checked too —
``--allow-lockout`` covers the admin-on-behalf setup, recording the choice
on the rule's state mapping so later applies and checks stop flagging it.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from stint.exceptions import ConfigurationError, RegistryError
from stint.fields import (
    CheckboxesField,
    CustomField,
    DateField,
    DateTimeField,
    LabelsField,
    MultiGroupField,
    MultiSelectField,
    MultiUserField,
    MultiVersionField,
    NumberField,
    TextAreaField,
    TextField,
    URLField,
    VersionField,
    jira_system_field_id,
)
from stint.registry import _declaring_module, registry
from stint.schema.roles import Group, User

__all__ = [
    "AutomationRule",
    "AutomationRuleScheme",
    "ControlFieldGuard",
    "build_guard_payload",
    "guard_restore_value",
]

# Kinds of stint reference a payload placeholder can address. The payload
# spells them ``{{stint.<kind>.<name>}}``; ``refs`` maps ``name`` to the
# declared object the placeholder resolves to.
REF_KINDS: frozenset[str] = frozenset({"field", "system", "role", "group", "user"})

# Operation filter on the Field value changed trigger: guard rules only fire
# for edits. Create stays allowed (the create screen is the authoring
# surface), and transition-screen changes are optional and left off by
# default.
_GUARD_TRIGGER_OPERATIONS: list[str] = ["edit"]

# Automation component types, pinned against Atlassian KB rule exports and
# live-tenant echoes (see notes/automation_api_research.md). Kept as
# constants so the generator and the tests can never disagree.
TRIGGER_FIELD_CHANGED = "jira.issue.field.changed"
CONDITION_USER = "jira.user.condition"
CONDITION_COMPARE = "jira.comparator.condition"
CONDITION_IF_BLOCK = "jira.condition.if.block"
ACTION_REFRESH_ISSUE = "jira.issue.refresh.issue"
CONDITION_CONTAINER_BLOCK = "jira.condition.container.block"
ACTION_EDIT_ISSUE = "jira.issue.edit"
ACTION_COMMENT = "jira.issue.comment"
ACTION_EMAIL = "jira.issue.outgoing.email"
ACTION_WEBHOOK = "jira.issue.outgoing.webhook"

# jira.user.condition: schemaVersion 4 with criteria typed "ID" is a
# verified shape (schemaVersion 6 with criteria typed "ACCOUNT_ID"/"NAME"
# crashed create with a 500; 6 with ID criteria also works — the UI writes
# it, measured in the 2026-11-25 harvest — stint keeps 4, verified in the
# live gate's echo/idempotence pass). Checks: USER_IS_NOT and NOT_IN_GROUP
# are confirmed from rule exports; NOT_IN_ROLE is confirmed live (echoed
# verbatim). The `field` value "initiator" (User who triggered the event)
# is confirmed live.
CONDITION_USER_SCHEMA_VERSION = 4
CHECK_USER_IS_NOT = "USER_IS_NOT"
CHECK_NOT_IN_GROUP = "NOT_IN_GROUP"
CHECK_NOT_IN_ROLE = "NOT_IN_ROLE"


def ref_placeholder(kind: str, name: str) -> str:
    """The payload placeholder for one ref: ``{{stint.<kind>.<name>}}``."""
    if kind not in REF_KINDS:
        raise RegistryError(f"unknown stint ref kind {kind!r}; expected one of {sorted(REF_KINDS)}")
    return f"{{{{stint.{kind}.{name}}}}}"


# --- Guard comment template -------------------------------------------------
#
# A ControlFieldGuard may declare its revert-comment as a template. Stint
# placeholders are SINGLE-brace tokens filled at payload-build time; Jira
# smart values are DOUBLE-brace spans that must reach the rule verbatim, so
# they are masked out before token matching. (str.format would rewrite
# {{initiator.accountId}} into {initiator.accountId} — the smart value would
# die — which is why matching is manual.)

GUARD_COMMENT_PLACEHOLDERS: frozenset[str] = frozenset({"field", "field_alias", "guard", "project"})

# The comment when a guard declares none. {field} is the field's display
# name (the schema alias reads like gibberish to issue watchers; system
# fields show their names either way).
DEFAULT_GUARD_COMMENT_TEMPLATE = (
    "Attempted to revert an edit to {field} by "
    "[~accountid:{{initiator.accountId}}]. The automation "
    "audit log shows whether the previous value was put back."
)

_SMART_VALUE_SPAN = re.compile(r"\{\{[^{}]*\}\}")
_GUARD_COMMENT_TOKEN = re.compile(r"\{([a-z_]+)\}")


def validate_guard_comment_template(template: str, *, guard_alias: str) -> None:
    """Reject an unusable guard comment template at declaration time.

    Empty templates, unknown ``{tokens}``, and unbalanced braces outside
    ``{{smart values}}`` all raise — a broken template would otherwise
    reach Jira as literal text (or die silently in Automation's renderer).
    """
    if not template or not template.strip():
        raise RegistryError(f"ControlFieldGuard {guard_alias!r}: comment template is empty")
    remainder = _SMART_VALUE_SPAN.sub("\x00", template)
    problems: list[str] = []
    for match in _GUARD_COMMENT_TOKEN.finditer(remainder):
        token = match.group(1)
        if token not in GUARD_COMMENT_PLACEHOLDERS:
            known = ", ".join(sorted("{" + p + "}" for p in GUARD_COMMENT_PLACEHOLDERS))
            problems.append(f"unknown placeholder {{{token}}} (known: {known})")
    leftover = _GUARD_COMMENT_TOKEN.sub("", remainder).replace("\x00", "")
    if "{" in leftover or "}" in leftover:
        problems.append("unbalanced braces outside {{smart values}}")
    if problems:
        raise RegistryError(f"ControlFieldGuard {guard_alias!r}: bad comment template — " + "; ".join(problems))


def render_guard_comment(
    template: str,
    *,
    field_display: str,
    field_ref: str,
    guard_name: str,
    project: str | None,
    guard_alias: str,
) -> str:
    """Fill the template's ``{placeholders}``; ``{{smart values}}`` verbatim.

    ``project`` is the bound project key; a template using ``{project}``
    without a bound project raises (build time always has the binding via
    the desired-rule expansion, but a direct ``build_payload`` call may
    not).
    """
    remainder = _SMART_VALUE_SPAN.sub("\x00", template)
    uses_project = any(m.group(1) == "project" for m in _GUARD_COMMENT_TOKEN.finditer(remainder))
    if uses_project and project is None:
        raise RegistryError(
            f"ControlFieldGuard {guard_alias!r}: comment template uses {{project}} but the "
            f"payload is built without a bound project — bind the scheme to a Project."
        )
    values = {
        "field": field_display,
        "field_alias": field_ref,
        "guard": guard_name,
        "project": project or "",
    }
    literals = _SMART_VALUE_SPAN.split(template)
    smarts = _SMART_VALUE_SPAN.findall(template)

    def _fill(part: str) -> str:
        return _GUARD_COMMENT_TOKEN.sub(lambda m: str(values[m.group(1)]), part)

    out: list[str] = []
    for i, part in enumerate(literals):
        out.append(_fill(part))
        if i < len(smarts):
            out.append(smarts[i])
    return "".join(out)


def substitute_refs(obj: Any, resolved: dict[str, str]) -> Any:
    """Recursively replace ``{{stint.*}}`` placeholders with resolved values.

    Applies to dict keys too. Placeholders nested inside generated smart
    values (``{{stint.field.x}}`` inside a trigger field entry or a
    restore operation's template) resolve because each placeholder is
    matched literally, wherever it appears. Unknown placeholders are left
    intact — ``unresolved_refs`` reports them so ops can fail loudly
    instead of writing a rule Jira cannot evaluate.
    """
    if isinstance(obj, str):
        out = obj
        for placeholder, value in resolved.items():
            if placeholder in out:
                out = out.replace(placeholder, value)
        return out
    if isinstance(obj, dict):
        return {substitute_refs(k, resolved): substitute_refs(v, resolved) for k, v in obj.items()}
    if isinstance(obj, list):
        return [substitute_refs(item, resolved) for item in obj]
    return obj


def unresolved_refs(obj: Any) -> list[str]:
    """Every ``{{stint.*}}`` placeholder still present after substitution."""
    found: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            found.extend(m.group(0) for m in _PLACEHOLDER_RE.finditer(node))
        elif isinstance(node, dict):
            for k, v in node.items():
                _walk(k)
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return sorted(set(found))


# Placeholder finder shared by substitution validation. The ref name is any
# run of non-brace characters (emails and aliases carry dots/@ signs).
_PLACEHOLDER_RE = re.compile(r"\{\{stint\.[a-z]+\.[^{}]+?\}\}")


# Keys the diff normalization drops from both sides: server-generated ids,
# timestamps, billing/rule metadata, and fields compared through their own
# endpoints (state, scope). Component/trigger ids are canonicalized
# separately (positions), not dropped — parent links reference them.
_SERVER_NOISE_KEYS = frozenset(
    {"created", "updated", "uuid", "id", "tags", "ruleHome", "billingType", "authorAccountId", "collaborators"}
)
# ``name``/``description``/``actor``: the create/update ops' parameters own
# them (the ops override whatever the payload carried — the declaration wins
# — and the echo reports the server's resolved values: the description param
# replaces the payload's, and the actor comes back as the resolved
# accountId). A declared description-only change is invisible to the diff
# (state records no description); any other drift re-sends it.
_PAYLOAD_LEVEL_KEYS = _SERVER_NOISE_KEYS | {"state", "ruleScopeARIs", "projects", "name", "description", "actor"}


def normalized_rule_payload(payload: dict[str, Any], *, is_guard: bool) -> dict[str, Any]:
    """A canonical form of a rule payload for idempotent diffs.

    Drops server-generated noise (ids, timestamps, tags, rule metadata) and
    everything managed by its own op (state, ruleScopeARIs, name,
    description, actor). The component/trigger tree is canonicalized: each
    component's ``id`` is replaced by its position and parent links are
    remapped through it, so a declared payload (id-less) and a reflected
    one (server ids) compare equal when the structure and values match.
    The trigger value's ``eventFilters`` are dropped too — the server
    rewrites them to match the scope (measured live: it returns 201 and
    silently forges filters from ``ruleScopeARIs``), so they are
    server-owned, never stint's. The same for ``eventTypes`` (the echo
    nulls it) and for the user condition's per-criteria ``type`` — the
    server normalizes it per check kind (a sent "ID" for a group check
    echoes back "GROUP_ID").
    """
    import copy

    body = {k: copy.deepcopy(v) for k, v in payload.items() if k not in _PAYLOAD_LEVEL_KEYS}

    def _canonical(node: Any, ids: dict[Any, Any]) -> Any:
        if isinstance(node, list):
            return [_canonical(item, ids) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in ("eventFilters", "eventTypes"):
                continue  # server-owned: rewritten from the scope / nulled
            if key == "schemaVersion":
                continue  # server-owned: the echo nulls it out
            if key == "criteria" and isinstance(value, list):
                # The server normalizes each criterion's type per check kind
                # (a sent "ID" echoes "GROUP_ID" for group checks) — the
                # semantics ride the parent entry's "check" field.
                out[key] = [{k: v for k, v in entry.items() if k != "type"} for entry in value]
                continue
            if key in ("children", "conditions") and value is None:
                out[key] = []  # the echo sends null where create sends []
                continue
            if key == "id" and not isinstance(value, dict):
                continue  # positional canonicalization: ids map to list order
            if key in ("parentId", "conditionParentId"):
                # A null parent (top-level component) stays null; a real id
                # maps to the parent's position.
                out[key] = ids.get(value, value) if value is not None else None
                continue
            out[key] = _canonical(value, ids)
        if "component" in out:
            # Component-like node (triggers included): the echo omits or
            # nulls children / conditions / parent links where create sends
            # them (nulls or []); default all four so the diff compares equal.
            out.setdefault("children", [])
            out.setdefault("conditions", [])
            out.setdefault("parentId", None)
            out.setdefault("conditionParentId", None)
        return out

    def _canonical_components(components: list[Any]) -> list[Any]:
        id_map: dict[Any, Any] = {
            c.get("id"): i for i, c in enumerate(components) if isinstance(c, dict) and c.get("id") is not None
        }
        return [_canonical(c, id_map) for c in components]

    trigger = body.get("trigger")
    if isinstance(trigger, dict):
        body["trigger"] = _canonical(trigger, {})
    components = body.get("components")
    if isinstance(components, list):
        body["components"] = _canonical_components(components)
    return body


def _project_roles(writers: list[Any]) -> list[Any]:
    """The ProjectRole instances in a writers list (narrowed for the checker)."""
    from stint.schema.permissions import ProjectRole

    return [w for w in writers if isinstance(w, ProjectRole)]


def _ref_spec(value: Any) -> tuple[str, str]:
    """A refs value -> (kind, declared value) pair.

    CustomField references resolve to ``customfield_NNNNN`` from state;
    system field names normalize via ``jira_system_field_id`` ("Priority" ->
    "priority"); roles/groups resolve to ids and users to accountIds at
    apply time, like everywhere else stint handles them.
    """
    if isinstance(value, CustomField):
        return "field", value.alias
    if isinstance(value, str):
        return "system", jira_system_field_id(value)
    if type(value).__name__ == "ProjectRole":
        return "role", value.name
    if isinstance(value, Group):
        return "group", value.name
    if isinstance(value, User):
        return "user", value.value
    raise RegistryError(
        f"unsupported refs value {value!r}; use a CustomField, a system field name, ProjectRole, Group, or User"
    )


def _resolve_payload(payload: Path | str, *, alias: str) -> Path:
    """Resolve a payload path: declaring-module directory first, then CWD.

    Schema files live in their own directory with their payload files
    beside them; relative paths in a declaration mean relative to that
    file, so applying does not depend on where stint runs from. Interactive
    (``__main__``) declarations and tests fall through to CWD as before.
    """
    p = Path(payload)
    if p.is_absolute() or p.exists():
        return p
    module = _declaring_module()
    if module:
        module_file = getattr(sys.modules.get(module), "__file__", None)
        if module_file:
            candidate = Path(module_file).parent / p
            if candidate.exists():
                return candidate
    return p


def _load_payload(payload: Path | str, *, alias: str) -> dict[str, Any]:
    path = _resolve_payload(payload, alias=alias)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigurationError(
            f"AutomationRule {alias!r}: cannot read payload {path}: {e}. "
            f"Relative paths resolve against the directory of the file that "
            f"declares the rule, then the working directory."
        ) from e
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ConfigurationError(f"AutomationRule {alias!r}: payload {path} is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ConfigurationError(
            f"AutomationRule {alias!r}: payload {path} must be a JSON object (the rule payload), "
            f"got {type(data).__name__}"
        )
    return data


@dataclass
class AutomationRule:
    """One Jira Automation rule, declared from typed builders or a payload file.

    Registering fields:

    - ``alias``: stable identifier across tenants (state-file key). The
      rule's uuid is recorded in state at apply time.
    - ``name``: Jira display name; the handle rules adopt by on first
      application. Overrides the payload's ``name``.
    - ``payload``: path to the rule JSON (the ``GET rule/{uuid}`` export
      shape, tenant ids replaced by ``{{stint.*}}`` references). Loaded at
      declaration; the rendered migration carries the payload inline, so
      applying never needs the file again. Relative paths resolve against
      the declaring schema file. This is the escape hatch for component
      shapes the typed builders do not cover.
    - ``trigger`` / ``components``: typed builders (``FieldChanged``,
      ``InitiatorNotIn``, ``EditIssue``, ``Comment``, ``IfBlock``). Rendered
      to the pinned wire shapes at declaration. Mutually exclusive with
      ``payload``.
    - ``refs``: reference name -> declared object (CustomField, system
      field name, ProjectRole, Group, User). Every ``{{stint.<kind>.<name>}}``
      placeholder in the payload resolves through this mapping; an unknown
      name fails validation. Typed builders fill missing refs from the
      declared objects they carry.
    - ``enabled``: the rule's run state; applied via the state endpoint,
      overriding the payload's ``state``.
    - ``actor``: "Run rule as" — a User (email or accountId) resolved at
      apply time. Omitted (``None``) means Jira's "Automation for Jira"
      app account. Create requires a real, active actor, so stint always
      sends one (the app account when undeclared).

    The payload is the source of truth for everything else (trigger,
    conditions, actions, labels). The declaration's ``name``,
    ``description``, ``enabled``, and ``actor`` win over the payload's.
    """

    alias: str
    name: str = ""
    description: str = ""
    payload: Path | str = ""
    refs: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    # The rule actor ("Run rule as"): resolved to an accountId at apply
    # time. None uses Jira's "Automation for Jira" app account.
    actor: User | None = None
    trigger: Any = None
    components: list[Any] = field(default_factory=list)
    # Declaring module for scoped autogenerate; recorded by the registry.
    _declared_module: str = field(default="", repr=False, compare=False)
    # Loaded rule JSON (placeholders intact), filled by __post_init__.
    payload_data: dict[str, Any] = field(default_factory=dict, init=False, repr=False, compare=False)

    is_guard: ClassVar[bool] = False

    def __post_init__(self) -> None:
        if not self.alias:
            raise RegistryError("AutomationRule declaration requires a non-empty alias")
        if not self.name:
            self.name = self.alias
        typed = self.trigger is not None or bool(self.components)
        if typed and self.payload:
            raise RegistryError(
                f"AutomationRule {self.alias!r}: declare either typed trigger/components or a payload path, not both"
            )
        if not typed and not self.payload:
            raise RegistryError(
                f"AutomationRule {self.alias!r}: payload path is required "
                f"(the rule JSON exported from the Automation UI, with stint refs in place of tenant ids), "
                f"or declare typed trigger= and components="
            )
        for ref_name, value in self.refs.items():
            if not ref_name or not str(ref_name).strip():
                raise RegistryError(f"AutomationRule {self.alias!r}: ref names must be non-empty")
            _ref_spec(value)  # validates the value type early
        if typed:
            from stint.schema.automation_builders import render_typed_rule

            self.payload_data, self.refs = render_typed_rule(
                alias=self.alias,
                name=self.name,
                description=self.description,
                trigger=self.trigger,
                components=list(self.components),
                refs=self.refs,
            )
        else:
            self.payload_data = _load_payload(self.payload, alias=self.alias)
        module = _declaring_module()
        self._declared_module = module
        registry.register_automation_rule(self)

    def ref_specs(self) -> list[tuple[str, str, str]]:
        """refs as (name, kind, declared value) triples, declaration order."""
        out: list[tuple[str, str, str]] = []
        for ref_name, value in self.refs.items():
            kind, declared = _ref_spec(value)
            out.append((str(ref_name), kind, declared))
        return out


@dataclass
class ControlFieldGuard:
    """The detect-and-revert rule for control fields, generated from the schema.

    A guard rule fires on "Field value changed" for a guarded field, checks
    who made the change, and puts the previous value back when the writer
    is not an allowed writer.

    - ``fields``: the field list to guard (CustomField instances or system
      field names). ``None`` derives the control fields from the bound
      project at autogenerate time (create/view screens minus the edit
      screen). **Every guarded field must be on the issue's Edit screen**:
      Automation's Edit issue action only writes fields ``editmeta``
      exposes, and ``editmeta`` follows the Edit screen — a guard on a
      field off it cannot restore anything (its comment still fires, the
      audit log shows "fields ignored"). ``stint validate`` rejects guards
      whose fields are off the bound Edit screen; put the field on the
      Edit screen and guard it with an explicit ``fields=``.
    - ``allowed_writers``: User emails, Group names, and ProjectRole names
      whose edits pass through. The rule's declared actor must be an
      allowed writer (enforced at apply time and by ``engine.check`` — a
      guard that reverts writes made as its own actor fights itself), and
      the operator applying the guard is checked too: an admin managing
      the guard on the service's behalf passes ``--allow-lockout``, which
      records the choice in state.
    - ``on_violation``: ``"revert"`` (restore the previous value,
      notifications off so watchers are not paged twice) and ``"comment"``
      (note the revert on the issue, mentioning the initiator).
      ``"notify"`` sends the initiator an email after the revert.
      ``"webhook"`` POSTs a web request to ``webhook_url``.
    - ``comment``: the revert-comment TEMPLATE (``"comment"`` in
      ``on_violation``). Stint placeholders are single-brace tokens filled
      at payload-build time: ``{field}`` (the field's display name —
      custom fields no longer show the schema alias), ``{field_alias}``,
      ``{guard}`` (the guard's name), ``{project}`` (the bound project
      key). Jira smart values pass through untouched: write them
      double-braced (``[~accountid:{{initiator.accountId}}]``) and they
      reach the rule verbatim. ``stint validate`` rejects unknown tokens
      and an empty template. Default when omitted: the audit-log wording
      above, with ``{field}`` = display name. The rendered text is part
      of the rule payload, so changing the template produces an
      ``update_automation_rule`` like any other payload change.
    - ``comment_visibility``: a ``Group`` or ``ProjectRole`` restricting
      the revert comment (the comment action's visibility). The role
      resolves to its id and the group to its id at apply time like the
      other refs (shape probed live 2026-12-04,
      scripts/probe_comment_visibility.py). Default None: the comment is
      visible to every viewer.
    - ``conditional_comment``: EXPERIMENTAL — gate the revert comment on
      the restore actually landing (a compare condition between the Edit
      and Comment actions: the field's current value vs the restore
      source, NOT_EQUALS). Default False: the comment always posts, even
      when Automation's Edit action silently skipped the restore. The
      comparator shape is accepted at create (probed 2026-12-08, 8/8
      echo passes) but its RUNTIME semantics are unverified — the
      2026-12-09 campaign could not observe any comment on the probe
      tenant's build, so both the gating and the smart-value rendering
      per field type are unpinned. Pin per tenant with
      scripts/probe_conditional_comment.py before trusting it; the
      restore is unaffected either way (the compare sits after it).
    - ``actor``: "Run rule as". The default (None) is Jira's
      "Automation for Jira" app account, which cannot see issues in a
      project whose security scheme stamps a default security level it is
      not a member of — the guard triggers, posts nothing, and never
      restores (a silent no-op the rule API reports as healthy). Declare a
      real ``actor=User(...)`` that can see the issues; ``engine.check``
      verifies the actor's visibility when a guard is applied. Suppressing
      the revert's notifications (``sendNotifications: false``) also
      requires the actor to hold ``ADMINISTER_PROJECTS``.

    **One rule per guarded field.** ``fieldChange`` on the Field-value-
    changed trigger holds only the FIRST changed value, so a single rule
    restoring N fields would write the first change's old value into all
    of them. Autogenerate therefore expands a multi-field guard into one
    rule per field (alias ``<guard>.<field>``, name suffixed); a
    single-field guard is one rule with the guard's own alias and name.
    The generated payload carries ``{{stint.*}}`` placeholders; refs
    resolve at apply time like a hand-written rule's. "Allow rule trigger"
    stays off so the revert cannot re-trigger the rule.
    """

    alias: str
    name: str = ""
    description: str = ""
    fields: list[CustomField | str] | None = None
    allowed_writers: list[User | Group | Any] = field(default_factory=list)
    on_violation: list[str] = field(default_factory=lambda: ["revert", "comment"])
    comment: str | None = None  # revert-comment template; None = default wording
    comment_visibility: Any = None  # Group | ProjectRole; None = visible to all
    conditional_comment: bool = False  # EXPERIMENTAL: comment only when the restore did not land
    actor: User | None = None  # "Run rule as"; None = Jira's A4J app actor
    enabled: bool = True
    notify_to: list[str] = field(default_factory=lambda: ["initiator"])
    webhook_url: str | None = None
    # Declaring module for scoped autogenerate; recorded by the registry.
    _declared_module: str = field(default="", repr=False, compare=False)

    is_guard: ClassVar[bool] = True

    def __post_init__(self) -> None:
        if not self.alias:
            raise RegistryError("ControlFieldGuard declaration requires a non-empty alias")
        if not self.name:
            self.name = self.alias
        if not self.allowed_writers:
            raise RegistryError(
                f"ControlFieldGuard {self.alias!r}: allowed_writers is required — a guard "
                f"with no allowed writers reverts every edit, including the service "
                f"account's. List at least the service account."
            )
        unknown = [v for v in self.on_violation if v not in ("revert", "comment", "notify", "webhook")]
        if unknown:
            raise RegistryError(
                f"ControlFieldGuard {self.alias!r}: unsupported on_violation entries {unknown}; "
                f"supported: ['revert', 'comment', 'notify', 'webhook']"
            )
        if "revert" not in self.on_violation:
            raise RegistryError(
                f"ControlFieldGuard {self.alias!r}: on_violation must include 'revert' — "
                f"a guard that only comments does not restore control fields"
            )
        if "notify" in self.on_violation:
            if not self.notify_to:
                raise RegistryError(
                    f"ControlFieldGuard {self.alias!r}: on_violation includes 'notify' but notify_to is empty"
                )
            allowed_notify = {"initiator", "assignee", "reporter"}
            for target in self.notify_to:
                if target not in allowed_notify and "@" not in target:
                    raise RegistryError(
                        f"ControlFieldGuard {self.alias!r}: notify_to entries must be "
                        f"'initiator', 'assignee', 'reporter', or an email address, got {target!r}"
                    )
        if "webhook" in self.on_violation:
            if not self.webhook_url or not str(self.webhook_url).startswith(("https://", "http://")):
                raise RegistryError(
                    f"ControlFieldGuard {self.alias!r}: on_violation includes 'webhook' but "
                    f"webhook_url is missing or is not an http(s) URL"
                )
        for writer in self.allowed_writers:
            kind, _ = _ref_spec(writer)
            if kind == "system":
                raise RegistryError(
                    f"ControlFieldGuard {self.alias!r}: allowed_writers entries must be "
                    f"User, Group, or ProjectRole, got {writer!r}"
                )
        if self.comment is not None:
            validate_guard_comment_template(self.comment, guard_alias=self.alias)
        if self.comment_visibility is not None:
            kind = type(self.comment_visibility).__name__
            if kind not in ("Group", "ProjectRole"):
                raise RegistryError(
                    f"ControlFieldGuard {self.alias!r}: comment_visibility must be a Group "
                    f"or ProjectRole (the comment action restricts to one), got "
                    f"{self.comment_visibility!r}"
                )
        module = _declaring_module()
        self._declared_module = module
        registry.register_automation_rule(self)

    def field_refs(self) -> list[str]:
        """The declared field references guarded, explicit or derived.

        Explicit ``fields`` win. Derived fields need the bound project's
        screen declarations, so they resolve at autogenerate time via
        ``audit.declared_control_fields`` — an unbound guard with no
        explicit fields raises here with that explanation.
        """
        if self.fields is not None:
            return [_ref_spec(f)[1] for f in self.fields]
        raise RegistryError(
            f"ControlFieldGuard {self.alias!r}: no explicit fields and no bound project to "
            f"derive control fields from — bind the scheme to a Project or pass fields="
        )

    def writer_specs(self) -> list[tuple[str, str, str]]:
        """allowed_writers as (ref name, kind, declared value) triples.

        Ref names are positional (``writer0``...) and stable for a given
        declaration order, which is all the generated payload needs.
        """
        out: list[tuple[str, str, str]] = []
        for i, writer in enumerate(self.allowed_writers):
            kind, declared = _ref_spec(writer)
            out.append((f"writer{i}", kind, declared))
        return out

    def ref_specs(self) -> list[tuple[str, str, str]]:
        """Every ref the generated payload carries: the allowed writers
        plus, when a comment visibility is declared, its role/group
        (the comment action's ``commentVisibility`` value is a ref
        placeholder — the role id / group id resolve at apply time like
        every other ref)."""
        out = self.writer_specs()
        if self.comment_visibility is not None:
            kind = "role" if type(self.comment_visibility).__name__ == "ProjectRole" else "group"
            out.append(("commentVisibility", kind, self.comment_visibility.name))
        return out

    def build_payload(self, fields: list[CustomField | str], *, project: str | None = None) -> dict[str, Any]:
        """The rule payload with placeholders, for the given declared field refs."""
        return build_guard_payload(self, fields, project=project)


# The Edit-issue restore value type: SMART marks the value as a template
# for the rule runtime to evaluate. The Automation UI itself writes this
# form for a previous-value restore (harvested 2026-11-25 from a UI-built
# rule, see notes/automation_api_research.md): advancedFields with a smart
# value saves but the action silently never executes, and a plain-string
# smart value inside an operation is rejected at create — only this form
# runs (verified live: a select restore lands in ~2s and later actions
# in the rule still fire).
RESTORE_VALUE_TYPE_SMART = "SMART"


def guard_restore_value(kind: str) -> Any:
    """The Edit-issue restore value for one guarded field (operation form).

    Live-measured (2026-11-25, see notes/automation_api_research.md): on
    the Field-value-changed trigger the ``changelog`` smart value is EMPTY
    — the change arrives as ``fieldChange``. ``fieldChange`` holds only the
    FIRST changed value, which is why a multi-field guard generates one
    rule per guarded field (see ``build_guard_payload``).

    The template depends on how the field stores its previous value.
    Every shape below was probed AND round-tripped live on build
    1001.0.0-SNAPSHOT/100297 (2026-12-01, scripts/probe_field_type_matrix.py):

    - ``scalar`` — SMART object ``{"type": "SMART", "value":
      "{{fieldChange.from}}"}``: id-backed fields whose raw ``from`` is a
      valid write value (select/radio: option id; user: accountId;
      system reporter/assignee/priority). A bare string is rejected there
      ("no String-argument constructor ... SimpleValue"). Restores ~3s.
    - ``text`` — bare string ``"{{fieldChange.fromString}}"``: string-
      backed fields whose ``from`` is EMPTY (text/textarea/url/number/
      date/datetime custom; system summary/description/environment/
      duedate). Restoring from ``from`` wipes the field while the rule
      reports success (measured live). The SMART object is rejected for
      these with the generic type-mismatch 400. Restores ~3s for every
      type except date/datetime (below).
    - ``split`` — SMART object with a split template
      ``{"type": "SMART", "value": "{{fieldChange.fromString.split(\", \")}}"}``:
      single-value pickers whose previous value is a NAME (version).
      Restores ~3s.
    - ``multi`` — LIST value ``[{"type": "SMART", "value":
      "{{fieldChange.fromString.split(\", \")}}"}]``: array-typed fields
      (multiselect/checkboxes/multiuser/multigroup/multiversion custom;
      system fixVersions/components). The list form is the only shape
      create accepts for arrays; ``multiversion`` restores with it (~3s),
      the others are accepted-but-dead on build 100297 (see below).

    Build-dependent verdicts on 100297 — accepted forms that did NOT
    restore, pinned per tenant with ``scripts/probe_field_type_matrix.py``:

    - date/datetime: ``text`` accepted, did not restore; ``scalar``
      rejected at create.
    - multiselect/checkboxes/multiuser/multigroup: ``multi`` accepted,
      did not restore (fromString carries display names, which are not
      valid user/group/option write refs).
    - group: every operation form dead (object forms accepted, bare
      strings rejected); SMART ``from`` kept as the accepted form.
    - labels (custom and system): every operation form dead; the
      advancedFields split (``labels_restore_entry``) restores on other
      tenants — the report author verified it 2026-12-01 — but not here.

    ``kind`` selects the template; ``"labels"`` raises here — labels
    restore through advancedFields.
    """
    if kind == "scalar":
        return {"type": RESTORE_VALUE_TYPE_SMART, "value": "{{fieldChange.from}}"}
    if kind == "text":
        return "{{fieldChange.fromString}}"
    if kind == "split":
        return {"type": RESTORE_VALUE_TYPE_SMART, "value": SPLIT_COMMA_FROM_STRING_TEMPLATE}
    if kind == "multi":
        return [{"type": RESTORE_VALUE_TYPE_SMART, "value": SPLIT_COMMA_FROM_STRING_TEMPLATE}]
    raise RegistryError(
        f"unknown guard restore kind {kind!r}: labels restore through the Edit action's "
        f'advancedFields ({{{{fieldChange.fromString.split(" ").asJsonStringArray}}}}), '
        f"not an operation"
    )


SPLIT_COMMA_FROM_STRING_TEMPLATE = '{{fieldChange.fromString.split(", ")}}'

# Custom-field types whose previous value is a string: ``fieldChange.from``
# is empty for them and ``fromString`` carries the old value (measured live
# 2026-12-01, see notes/automation_api_research.md). Number/date/datetime
# join the text fields: their ``from`` is empty too, and the bare-string
# ``fromString`` form is the accepted shape (number restores with it).
_STRING_BACKED_FIELD_TYPES: frozenset[type] = frozenset(
    {TextField, TextAreaField, URLField, NumberField, DateField, DateTimeField}
)

# Array-typed customs: create accepts ONLY a list value for them (the
# SMART-object and bare-string split forms answer the generic
# type-mismatch 400; measured live 2026-12-01).
_ARRAY_FIELD_TYPES: frozenset[type] = frozenset(
    {MultiSelectField, CheckboxesField, MultiUserField, MultiGroupField, MultiVersionField}
)

# Single-value picker whose previous value is a NAME: the split-of-
# fromString SMART object restores it (measured live: version ~3s).
_SPLIT_RESTORE_FIELD_TYPES: frozenset[type] = frozenset({VersionField})

# System text fields: ``from`` is empty, ``fromString`` carries the value.
_SYSTEM_TEXT_FIELDS: frozenset[str] = frozenset({"summary", "description", "environment", "duedate"})

# System array fields: create accepts only the list value form.
# (jira_system_field_id lowercases: "Fix Versions" -> "fixversions")
_SYSTEM_ARRAY_FIELDS: frozenset[str] = frozenset({"fixversions", "components"})


def _custom_field_restore(cf: CustomField) -> Any:
    """Restore value by declared field type (see ``guard_restore_value``).

    String-backed customs restore ``fromString`` (their ``from`` is empty —
    restoring from it wipes the field, measured live). Id-backed scalars
    restore the raw ``from`` (select: option id, user: accountId). Version
    restores the split-of-fromString SMART object (a name). Array-typed
    customs restore the list-of-SMART split form. Labels never reach this
    function: they restore through the Edit action's advancedFields
    (``labels_restore_entry``).
    """
    if cf.type is LabelsField:
        raise RegistryError(
            f"labels field {cf.alias!r} restores through the Edit action's advancedFields "
            f"(labels_restore_entry), not an operation"
        )
    if cf.type in _ARRAY_FIELD_TYPES:
        return guard_restore_value("multi")
    if cf.type in _SPLIT_RESTORE_FIELD_TYPES:
        return guard_restore_value("split")
    if cf.type in _STRING_BACKED_FIELD_TYPES:
        return guard_restore_value("text")
    return guard_restore_value("scalar")


def _notify_recipient(target: str) -> dict[str, str]:
    if target in {"initiator", "assignee", "reporter"}:
        return {"type": "COPY", "value": target}
    return {"type": "FREE", "value": target}


def _notify_email_action(notify_to: list[str], guard_name: str) -> dict[str, Any]:
    """Send-email action accepted live as ``jira.issue.outgoing.email`` schema 5."""
    return {
        "component": "ACTION",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 5,
        "type": ACTION_EMAIL,
        "value": {
            "fromName": "",
            "replyTo": "",
            "to": [_notify_recipient(target) for target in notify_to],
            "cc": [],
            "bcc": [],
            "subject": f"{guard_name}: {{{{issue.key}}}}",
            "body": f"{guard_name} reverted a control-field edit on {{{{issue.key}}}}.",
            "mimeType": "text/html",
            "convertLineBreaks": True,
        },
        "children": [],
        "conditions": [],
        "connectionId": None,
    }


def _webhook_action(url: str) -> dict[str, Any]:
    """Send-web-request action accepted live as ``jira.issue.outgoing.webhook`` schema 1."""
    return {
        "component": "ACTION",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 1,
        "type": ACTION_WEBHOOK,
        "value": {
            "url": url,
            "urlSecure": False,
            "headers": [],
            "sendIssue": True,
            "contentType": "empty",
            "customBody": "",
            "method": "POST",
            "responseEnabled": False,
            "continueOnErrorEnabled": False,
        },
        "children": [],
        "conditions": [],
        "connectionId": None,
    }


def _refresh_issue_action() -> dict[str, Any]:
    """The Re-fetch issue action (``jira.issue.refresh.issue``).

    Re-reads the issue from the database into the rule's context, so
    smart values AFTER it (the compare condition's ``{{issue.<field>}}``)
    see the post-restore state instead of the event-time snapshot. The
    stored value is ``{"delayMs": None}`` (the echo canonicalizes every
    variant to it — probed 2026-12-09, create + echo with the three
    candidate value shapes all accepted, component order preserved)."""
    return {
        "component": "ACTION",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 1,
        "type": ACTION_REFRESH_ISSUE,
        "value": None,
        "children": [],
        "conditions": [],
        "connectionId": None,
    }


def _comment_compare_condition(ref: str, field_obj: Any, operations: list[dict[str, Any]]) -> dict[str, Any]:
    """The compare condition gating the revert comment (EXPERIMENTAL).

    Placed between the restore's Edit action and the Comment action:
    ``first`` reads the field's CURRENT value back off the issue,
    ``second`` is the value the restore writes. NOT_EQUALS keeps the run
    going only when the restore did not land, so the comment fires
    exactly then; a successful restore stops the run at the condition.

    The current-value side addresses the field by ID inside the smart
    value (``{{issue.customfield_NNNNN}}``); for a declared custom field
    the payload still carries the ``{{stint.field.<alias>}}`` placeholder
    nested inside — ``substitute_refs`` replaces it literally at apply
    time, before Jira parses the template. The restore-source side
    mirrors the restore form: the raw previous value
    (``{{fieldChange.from}}``) for id-backed scalar restores, the display
    text (``{{fieldChange.fromString}}``) for string-backed and split
    restores, and fromString for the labels advancedFields path (no
    single restore value exists there).

    Runtime semantics are UNPINNED — the shape is accepted at create
    (2026-12-08, 8/8 echo passes) but the campaign that would have
    verified the gating could not observe any comment on the probe
    tenant's build (see notes/automation_api_research.md §9). Pin per
    tenant with scripts/probe_conditional_comment.py before trusting.
    """
    is_custom = isinstance(field_obj, CustomField)
    field_value = ref_placeholder("field", field_obj.alias) if is_custom else jira_system_field_id(ref)
    restore_value: Any = operations[0]["value"] if operations else None
    if isinstance(restore_value, dict) and restore_value.get("type") == "SMART":
        second = str(restore_value.get("value", "{{fieldChange.fromString}}"))
    else:
        # String-backed restores (bare fromString), split LIST forms, and
        # the labels advancedFields path: compare against the display text.
        second = "{{fieldChange.fromString}}"
    return {
        "component": "CONDITION",
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": 1,
        "type": CONDITION_COMPARE,
        "value": {"first": f"{{{{issue.{field_value}}}}}", "second": second, "operator": "NOT_EQUALS"},
        "children": [],
        "conditions": [],
        "connectionId": None,
    }


def _restore_operation(ref: str, field_obj: Any) -> dict[str, Any]:
    """One Edit-issue ``operations`` entry restoring one guarded field.

    The field is referenced by ID — deterministic, unlike the NAME form
    the Automation UI writes: this tenant carries three select fields all
    named "Severity", and the UI-built rule's edit fails at runtime with
    "We encountered multiple fields with the same name and type". The ID
    form is verified live (2026-11-25): a select restore landed in ~2s,
    authored by the Automation actor, with later actions still firing.

    ``fieldType`` is the field's Jira type key — required for system fields
    too (measured live 2026-11-30: a system-field operation without
    ``fieldType`` answers 500). System fields carry their own id
    ("summary", "reporter", ...); custom fields carry the declared field
    type's id. The value shape depends on the type (see
    ``guard_restore_value`` for the live-probed table): id-backed scalars
    take the SMART ``from`` object; string-backed fields (including the
    system summary/description/environment/duedate) take the bare-string
    ``fromString``; the system arrays fixVersions/components take the
    list-of-SMART split. Labels (custom or system) never restore through
    an operation — ``build_guard_payload`` routes them to advancedFields.
    """
    is_custom = isinstance(field_obj, CustomField)
    field_value = ref_placeholder("field", field_obj.alias) if is_custom else jira_system_field_id(ref)
    system_id = jira_system_field_id(ref)
    if (is_custom and field_obj.type is LabelsField) or (not is_custom and system_id == "labels"):
        raise RegistryError(f"labels field {ref!r} never restores through an operation")
    if is_custom:
        value: Any = _custom_field_restore(field_obj)
        field_type: str = field_obj.type.jira_type_id
    elif system_id in _SYSTEM_TEXT_FIELDS:
        value = guard_restore_value("text")
        field_type = system_id
    elif system_id in _SYSTEM_ARRAY_FIELDS:
        value = guard_restore_value("multi")
        field_type = system_id
    else:
        value = guard_restore_value("scalar")
        field_type = system_id
    return {
        "field": {"type": "ID", "value": field_value},
        "fieldType": field_type,
        "type": "SET",
        "value": value,
    }


def labels_restore_entry(field_value: str) -> dict[str, Any]:
    """The Edit action's ``advancedFields`` entry that restores a labels field.

    Every operation form is a dead end for labels (probed live
    2026-12-01): a SMART object or a bare string answers the generic
    type-mismatch 400, and the create-accepted list-of-SMART
    ``[{"type": "SMART", "value": "{{fieldChange.fromString}}"}]`` form
    silently does nothing at runtime. The split advancedFields form —
    ``{"fields": {"<field>": {{fieldChange.fromString.split(" ")
    .asJsonStringArray}}}}`` — is accepted everywhere and is the form the
    second report verified live as RESTORING on their tenant (2026-12-01);
    on our probe tenant it too silently no-ops (comment fires, no
    changelog entry), matching the 2026-11-25 harvest's "advancedFields
    with a smart value saves but the action silently never executes".

    **Net: a labels restore is build-dependent and must be pinned per
    tenant before trusting a labels guard** — run
    ``scripts/probe_text_labels_restore.py``. On a build where no form
    restores, the guard detects and comments but does not restore labels
    (the violating set stays; the audit log shows the edit skipped). No
    probed form corrupts the field.

    ``field_value`` is the field reference inside the fields object (a
    ``{{stint.field.<alias>}}`` placeholder or a system field id). The
    smart value must survive verbatim inside the JSON string — the value
    of ``advancedFields`` is a JSON-shaped string the rule runtime
    evaluates, so the template is concatenated, not quoted (see
    ``advanced_fields_payload_json``).
    """
    return {field_value: '{{fieldChange.fromString.split(" ").asJsonStringArray}}'}


def advanced_fields_payload_json(entry: dict[str, str]) -> str:
    """Serialize one ``labels_restore_entry`` the way the rule runtime reads it.

    The value of ``advancedFields`` is a JSON-shaped string the rule runtime
    evaluates, so the smart value is CONCATENATED into it, not quoted:
    ``json.dumps`` quotes it and the field would receive the literal string
    ``"[\\"CVE-1\\",\\"CVE-2\\"]"`` instead of the array ``asJsonStringArray``
    renders (reported live 2026-12-04 — the form that restores has the smart
    value unquoted). Spaces pad the smart value so its closing braces stay
    separate from the JSON object's.
    """
    ((field_value, smart_value),) = entry.items()
    return f'{{"fields": {{"{field_value}": {smart_value} }}}}'


def _trigger_field_form(ref: str, field_obj: Any) -> str:
    """The trigger's field reference for one guarded field.

    ``ref``/``field_obj`` come from the guard's field list: a CustomField
    keeps its ``{{stint.field.<alias>}}`` placeholder (resolved at apply
    time); a system field name is inlined in Jira's lowercase id form.
    The id form is verified live (the UI writes a ``fieldName`` form —
    also functional, but the id survives field renames).
    """
    if isinstance(field_obj, CustomField):
        return ref_placeholder("field", field_obj.alias)
    return jira_system_field_id(ref)


def build_guard_payload(
    guard: ControlFieldGuard, fields: list[CustomField | str], *, project: str | None = None
) -> dict[str, Any]:
    """Generate the guard's rule payload (placeholders intact).

    One payload covers exactly the fields given — a multi-field guard is
    expanded by the caller into one payload PER FIELD, alias- and
    name-suffixed: ``fieldChange`` on this trigger holds only the FIRST
    changed value, so an Edit action with one SET per guarded field
    restores every field to the first change's old value (data corruption,
    measured live 2026-11-30). Per-field payloads are the shape the
    changelog verified and the shape the reporter's workaround validated.

    Trigger: Field value changed on exactly the guarded field id, filtered
    to edit operations. Condition: the initiator is not one of the allowed
    writers — the native user condition as the AND of negations (is-not the
    allowed users, not-in the allowed groups, not-in the allowed roles),
    which is De Morgan for "not (any allowed writer)". Actions: one Edit
    issue action restoring that field's previous value — an operation SET
    with the field referenced by id (verified live; the UI's NAME form is
    ambiguous when duplicate field names exist), or, for labels, the
    advancedFields form (see ``labels_restore_entry``) — then the optional
    comment. ``canOtherRuleTrigger`` stays off so the revert cannot
    re-trigger the rule — Automation's loop detection (10 rapid triggers)
    is not a substitute.

    The comment does not claim the restore succeeded — it says a revert was
    ATTEMPTED: Automation's Edit action silently skips fields the issue's
    Edit screen does not expose (editmeta) and still reports the action
    "successful", and a skipped or failed edit leaves the violating value
    in place while the comment still fires (reported live 2026-12-04).
    `engine.check` rejects the ahead-of-time-detectable causes (fields off
    the Edit screen, writer permissions), but the runtime wording stays
    attempt-shaped. A success-conditional comment would need a follow-up
    condition or if-block whose component shape is unverified — worth
    probing live before the comment re-checks the field value. The audit
    log's edit errors are the source of truth for whether the restore
    landed.

    The comment text comes from ``guard.comment`` (a stint template whose
    ``{placeholders}`` fill here — ``{field}`` with this field's display
    name — while ``{{...}}`` smart values pass through verbatim) or the
    default wording above when the guard declares none. An optional
    ``comment_visibility`` (Group/ProjectRole) rides the comment action's
    ``commentVisibility`` as a ref placeholder; the role/group id resolves
    at apply time like every other ref (shape probed live,
    scripts/probe_comment_visibility.py).
    """
    if len(fields) != 1:
        raise RegistryError(
            "build_guard_payload builds ONE rule for ONE guarded field — a multi-field guard "
            "expands to one rule per field (fieldChange holds only the first changed value; "
            "a single rule with one SET per field restores every field to the first change's "
            "old value). Pass exactly one field."
        )
    field_obj = fields[0]
    ref = field_obj.alias if isinstance(field_obj, CustomField) else str(field_obj)
    # The comment names the field watchers see: the display name for a
    # custom field (the schema alias means nothing to them), the name for
    # a system field. The alias stays available as {field_alias}.
    field_display = field_obj.name if isinstance(field_obj, CustomField) else str(field_obj)
    comment_text = render_guard_comment(
        guard.comment if guard.comment is not None else DEFAULT_GUARD_COMMENT_TEMPLATE,
        field_display=field_display,
        field_ref=ref,
        guard_name=guard.name,
        project=project,
        guard_alias=guard.alias,
    )
    trigger_fields = [{"value": _trigger_field_form(ref, field_obj), "type": "field"}]
    # Labels (custom type or the system "labels" field) never restore
    # through an operation: every operation form is rejected or silently
    # dead, so they ride the Edit action's advancedFields split.
    is_labels = (isinstance(field_obj, CustomField) and field_obj.type is LabelsField) or (
        not isinstance(field_obj, CustomField) and jira_system_field_id(str(field_obj)) == "labels"
    )
    operations: list[dict[str, Any]] = []
    advanced_fields: dict[str, Any] | None = None
    if is_labels:
        field_value = (
            ref_placeholder("field", field_obj.alias)
            if isinstance(field_obj, CustomField)
            else jira_system_field_id(ref)
        )
        advanced_fields = labels_restore_entry(field_value)
    else:
        operations.append(_restore_operation(ref, field_obj))

    conditions: dict[str, list[dict[str, Any]]] = {}
    users = [w for w in guard.allowed_writers if isinstance(w, User)]
    groups = [w for w in guard.allowed_writers if isinstance(w, Group)]
    role_names = [w.name for w in _project_roles(guard.allowed_writers)]
    specs = guard.writer_specs()
    if users:
        conditions[CHECK_USER_IS_NOT] = [
            {"type": "ID", "value": ref_placeholder("user", name)} for name, kind, _ in specs if kind == "user"
        ]
    if groups:
        conditions[CHECK_NOT_IN_GROUP] = [
            {"type": "ID", "value": ref_placeholder("group", name)} for name, kind, _ in specs if kind == "group"
        ]
    if role_names:
        conditions[CHECK_NOT_IN_ROLE] = [
            {"type": "ID", "value": ref_placeholder("role", name)} for name, kind, _ in specs if kind == "role"
        ]
    # One condition component per writer kind: this build 500s when
    # different checks mix inside one component's conditions list, while
    # chained components AND implicitly (measured live).
    condition_components: list[dict[str, Any]] = []
    for check, criteria in conditions.items():
        condition_components.append(
            {
                "component": "CONDITION",
                "parentId": None,
                "conditionParentId": None,
                "schemaVersion": CONDITION_USER_SCHEMA_VERSION,
                "type": CONDITION_USER,
                "value": {
                    "conditions": [{"field": "initiator", "check": check, "criteria": criteria}],
                    "operator": "OR",
                },
                "children": [],
                "conditions": [],
                "connectionId": None,
            }
        )

    # Labels restore through advancedFields; every other field restores
    # through an operation. One of those two is always populated.
    actions: list[dict[str, Any]] = [
        {
            "component": "ACTION",
            "parentId": None,
            "conditionParentId": None,
            "schemaVersion": 12,
            "type": ACTION_EDIT_ISSUE,
            "value": {
                "operations": operations,
                "advancedFields": advanced_fields_payload_json(advanced_fields) if advanced_fields else None,
                "sendNotifications": False,
            },
            "children": [],
            "conditions": [],
            "connectionId": None,
        }
    ]
    if guard.conditional_comment and "comment" in guard.on_violation:
        # The compare condition between the restore and the comment:
        # the field's CURRENT value (read back off the issue) vs the
        # value the restore writes. NOT_EQUALS keeps the run going
        # only when the restore did not land, so the comment fires
        # exactly then; a successful restore stops the run here.
        # EXPERIMENTAL: accepted at create on build
        # 1001.0.0-SNAPSHOT (8/8 echo passes) but runtime semantics
        # and the per-type rendering of the current-value side are
        # unpinned — scripts/probe_conditional_comment.py pins them.
        #
        # A Re-fetch issue action MUST precede the compare: inside a
        # rule run {{issue.<field>}} reflects the EVENT-TIME snapshot
        # (the violating value), not the post-restore state (pinned
        # live 2026-12-09: the ladder comment rendered the violating
        # value AFTER the restore had landed) — without the re-fetch
        # the compare is NOT_EQUALS on every run and never gates.
        # Shape verified: create + echo with delayMs null canonical.
        actions.append(_refresh_issue_action())
        actions.append(_comment_compare_condition(ref, field_obj, operations))
    if "comment" in guard.on_violation:
        visibility = None
        if guard.comment_visibility is not None:
            kind = "ROLE" if type(guard.comment_visibility).__name__ == "ProjectRole" else "GROUP"
            visibility = {"type": kind, "value": ref_placeholder(kind.lower(), "commentVisibility")}
        actions.append(
            {
                "component": "ACTION",
                "parentId": None,
                "conditionParentId": None,
                "schemaVersion": 2,
                "type": ACTION_COMMENT,
                "value": {
                    "comment": comment_text,
                    "publicComment": False,
                    "commentVisibility": visibility,
                    "sendNotifications": False,
                    "addCommentOnce": False,
                },
                "children": [],
                "conditions": [],
                "connectionId": None,
            }
        )
    if "notify" in guard.on_violation:
        actions.append(_notify_email_action(guard.notify_to, guard.name))
    if "webhook" in guard.on_violation:
        actions.append(_webhook_action(str(guard.webhook_url)))

    components = list(condition_components)
    components.extend(actions)
    return {
        "name": guard.name,
        "description": guard.description,
        "trigger": {
            "component": "TRIGGER",
            "parentId": None,
            "conditionParentId": None,
            "schemaVersion": 2,
            "type": TRIGGER_FIELD_CHANGED,
            "value": {
                "changeType": "ANY_CHANGE",
                "fields": trigger_fields,
                "actions": list(_GUARD_TRIGGER_OPERATIONS),
            },
            "children": [],
            "conditions": [],
            "connectionId": None,
        },
        "components": components,
        "canOtherRuleTrigger": False,
        "notifyOnError": "FIRSTERROR",
        "labels": [],
        "writeAccessType": "UNRESTRICTED",
    }


@dataclass
class AutomationRuleScheme:
    """A set of automation rules managed together and scoped to the bound
    projects.

    The binding is ``Project.__automation_rule_scheme__`` (authoritative);
    ``project`` is an optional project key hint like other scheme types.
    A scheme bound to several projects produces one multi-project rule
    scope, not copies.
    """

    alias: str
    name: str = ""
    description: str = ""
    rules: list[AutomationRule | ControlFieldGuard] = field(default_factory=list)
    project: str | None = None  # project key hint (non-authoritative)

    def __post_init__(self) -> None:
        if not self.alias:
            raise RegistryError("AutomationRuleScheme declaration requires a non-empty alias")
        if not self.name:
            self.name = self.alias
        names = [rule.name for rule in self.rules]
        if len(set(names)) != len(names):
            raise RegistryError(f"AutomationRuleScheme {self.alias!r}: duplicate rule names {sorted(names)}")
        registry.register_automation_rule_scheme(self)
