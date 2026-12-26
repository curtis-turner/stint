"""Expression AST for query construction.

A ``Column`` represents a queryable attribute on an IssueType. Comparing it
to a value (or wrapping it in helper functions) produces an ``Expression``,
which knows how to compile itself to JQL given a state file (to resolve
custom-field aliases to ids).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from stint.exceptions import ConfigurationError
from stint.fields import (
    CascadingSelectField,
    MultiUserField,
    ReadOnlyField,
    TextAreaField,
    TextField,
    UserField,
    _FieldType,
    jira_system_field_jql_name,
)
from stint.query.fields import missing_custom_field_message, resolve_custom_field_id, team_managed_fields

if TYPE_CHECKING:
    from pydantic import BaseModel

    from stint.state.file import StateFile


# ── Quote helpers ────────────────────────────────────────────────────
def _quote(value: Any) -> str:
    """Render a Python value as a JQL literal."""
    if value is None:
        return "EMPTY"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    # JQL date literals: yyyy/MM/dd[ HH:mm]. Python's str(datetime) includes
    # seconds and a timezone offset, which Jira rejects.
    if isinstance(value, datetime):
        return '"' + value.strftime("%Y/%m/%d %H:%M") + '"'
    if isinstance(value, date):
        return '"' + value.isoformat() + '"'
    s = str(value)
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    # JQL string literals want explicit escape sequences; raw control
    # characters (multi-line values) make the server-side parse fail with
    # an opaque 400.
    s = s.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    return '"' + s + '"'


# Lucene specials inside a JQL ~ / !~ operand. JQL unquotes the string
# first, so each backslash is doubled again by _quote: `[` becomes `\\[`.
_LUCENE_SPECIAL = frozenset('\\+-&|!(){}[]^"~*?:')
# Jira has no exact-match operator for text. Candidate search for `!=` /
# `not_in` / `NOT (==)` cannot use `!~` (that is "does not contain"), so
# those predicates compile to a tautology and scalars() post-filters.
_MATCH_ALL_JQL = "created is not EMPTY"


def _escape_lucene(value: str) -> str:
    return "".join(f"\\{ch}" if ch in _LUCENE_SPECIAL else ch for ch in value)


def _quote_text(value: Any) -> str:
    """Quote a text-search operand after Lucene-escaping it."""
    return _quote(_escape_lucene(str(value)))


def _quote_list(values: list[Any]) -> str:
    return "(" + ", ".join(_quote(v) for v in values) + ")"


# ── Field-shape classification (drives operator rewriting) ───────────
# Jira validates operators against the field's TYPE, not its name (live,
# scripts/probe_jql_names.py + the JQL field reference):
#   * text fields (summary/description/environment, Text/TextArea/ReadOnly
#     custom fields) take ~ / !~ / IS only -- "=" is "not supported by the
#     field";
#   * cascading selects take IN/NOT IN with the cascadeOption() function
#     only -- "=", IS, and comparison operators are all rejected.
# Every other shape keeps the operator the user wrote.
_JQL_TEXT_SYSTEM_FIELDS = frozenset({"summary", "description", "environment"})
_JQL_USER_SYSTEM_FIELDS = frozenset({"assignee", "reporter", "creator"})


def _field_type_of(column: Column) -> type[_FieldType] | None:
    """The declared field type of the column's attribute, or None for system fields."""
    from stint.query._meta import custom_field_meta

    field_info = column.model.model_fields.get(column.attr_name)
    if field_info is None:
        return None
    cf = custom_field_meta(field_info)
    return cf.type if cf else None


def _is_cascading(column: Column) -> bool:
    field_type = _field_type_of(column)
    return field_type is not None and issubclass(field_type, CascadingSelectField)


def _is_text(column: Column) -> bool:
    """Text-searched: text custom fields or the text system fields.

    Text custom fields use the Free Text Searcher (TextField, TextAreaField,
    ReadOnlyField); JQL for them takes ~ / !~ / IS only. The system text
    fields (summary, description, environment) behave the same -- live:
    "The operator '=' is not supported by the 'summary' field", while
    `summary ~ "x"` parses.
    """
    field_type = _field_type_of(column)
    if field_type is not None and issubclass(field_type, (TextField, TextAreaField, ReadOnlyField)):
        return True
    return column.attr_name in _JQL_TEXT_SYSTEM_FIELDS


def _is_user(column: Column) -> bool:
    """User-typed: Cloud JQL matches these by accountId, not email."""
    field_type = _field_type_of(column)
    if field_type is not None and issubclass(field_type, (UserField, MultiUserField)):
        return True
    return column.cf_alias is None and column.attr_name in _JQL_USER_SYSTEM_FIELDS


def _user_email_values(column: Column, value: Any) -> list[str]:
    if not _is_user(column):
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    return [item for item in items if isinstance(item, str) and "@" in item]


def _reject_unresolved_user_email(column: Column, value: Any) -> None:
    emails = _user_email_values(column, value)
    if emails:
        raise ConfigurationError(
            f"{column.attr_name} JQL needs an accountId on Cloud; "
            f"session.scalars() resolves emails, or pass the accountId "
            f"(got {emails[0]!r})"
        )


def user_emails_in(expr: Expression) -> set[str]:
    """Emails that session.scalars() must resolve before compiling JQL."""
    if isinstance(expr, _Cmp):
        return set(_user_email_values(expr.column, expr.value))
    if isinstance(expr, (_In, _NotIn)):
        emails: set[str] = set()
        for value in expr.values:
            emails.update(_user_email_values(expr.column, value))
        return emails
    if isinstance(expr, (_And, _Or)):
        emails = set()
        for part in expr.parts:
            emails.update(user_emails_in(part))
        return emails
    if isinstance(expr, _Not):
        return user_emails_in(expr.inner)
    return set()


def _map_user_value(column: Column, value: Any, resolved: dict[str, str]) -> Any:
    if not _is_user(column):
        return value
    if isinstance(value, list):
        return [resolved.get(item, item) if isinstance(item, str) else item for item in value]
    if isinstance(value, str):
        return resolved.get(value, value)
    return value


def rewrite_user_values(expr: Expression, resolved: dict[str, str]) -> Expression:
    """Copy ``expr`` with resolved accountIds in place of user-field emails."""
    if isinstance(expr, _Cmp):
        return replace(expr, value=_map_user_value(expr.column, expr.value, resolved))
    if isinstance(expr, (_In, _NotIn)):
        return replace(expr, values=[_map_user_value(expr.column, value, resolved) for value in expr.values])
    if isinstance(expr, (_And, _Or)):
        return replace(expr, parts=[rewrite_user_values(part, resolved) for part in expr.parts])
    if isinstance(expr, _Not):
        return replace(expr, inner=rewrite_user_values(expr.inner, resolved))
    return expr


def _cascade_parts(value: Any) -> tuple[str | None, str | None]:
    """Split a cascading value into (parent, child); None means "any"/"empty".

    A bare string matches the parent tier only (`cascadeOption("USA")`:
    parent set, any or no child). A 2-tuple is parent+child
    (`cascadeOption("USA", "New York")`). None overall is the empty match
    (`cascadeOption(none)`).
    """
    if value is None:
        return None, None
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ConfigurationError(
                f"cascading select comparisons take a parent string or a (parent, child) pair, got {value!r}."
            )
        return str(value[0]), str(value[1]) if value[1] is not None else None
    return str(value), None


def _cascade_clause(field: str, op: str, value: Any) -> str:
    """Render one cascading comparison: `{field} {in|not in} cascadeOption(...)`.

    IN / NOT IN are the only supported operators for cascading selects
    (JQL field reference; `=`, IS, and comparisons are rejected), so =/!=
    are rewritten and everything else raises. Child "none" and empty tiers
    use the documented `none` keyword.
    """
    parent, child = _cascade_parts(value)
    if op in ("=", "in"):
        keyword = "in"
    elif op in ("!=", "not in"):
        keyword = "not in"
    else:
        raise ConfigurationError(
            f"cascading select comparisons support =, !=, in_() and not_in() only "
            f"(Jira accepts IN/NOT IN with cascadeOption()); got {op!r}."
        )
    if parent is None:
        return f"{field} {keyword} cascadeOption(none)"
    args = _quote(parent) if child is None else f"{_quote(parent)}, {_quote(child)}"
    return f"{field} {keyword} cascadeOption({args})"


# ── Column ───────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Column:
    """One attribute of an IssueType, usable in a query.

    `attr_name` is the Pydantic attribute name (e.g. ``"severity"``).
    `cf_alias` is set when this column is linked to a CustomField, ``None``
    for Jira system fields. The JQL field name is resolved at compile time
    against the state file.
    """

    model: type[BaseModel]
    attr_name: str
    cf_alias: str | None = None  # None → Jira system field name

    def resolve_jql_field(self, state: StateFile) -> str:
        if self.cf_alias is None:
            # System field: map the snake_case attr to the JQL name Jira
            # accepts (fix_versions -> fixVersion, components -> component,
            # ...); raises for fields JQL cannot address (time_tracking).
            return jira_system_field_jql_name(self.attr_name)
        field_id = resolve_custom_field_id(state, self.cf_alias, model=self.model)
        if field_id is None:
            projects = tuple(getattr(self.model, "__projects__", ()) or ())
            project_key = projects[0] if len(projects) == 1 else None
            if project_key and team_managed_fields(state, project_key) is not None:
                detail = missing_custom_field_message(state, self.cf_alias, project_key=project_key)
            else:
                detail = (
                    f"custom-field alias {self.cf_alias!r}, which is not in the "
                    "state file. Run `stint stamp` or `stint upgrade` first."
                )
            raise KeyError(f"Column {self.model.__name__}.{self.attr_name} references {detail}")
        # JQL accepts both forms; the ``cf[N]`` notation is more portable
        # across Jira versions.
        if field_id.startswith("customfield_"):
            num = field_id[len("customfield_") :]
            return f"cf[{num}]"
        return field_id

    # Comparison operators produce Expression nodes
    def __eq__(self, other: Any) -> Expression:  # ty: ignore[invalid-method-override]
        return _Cmp(self, "=", other)

    def __ne__(self, other: Any) -> Expression:  # ty: ignore[invalid-method-override]
        return _Cmp(self, "!=", other)

    def __lt__(self, other: Any) -> Expression:
        return _Cmp(self, "<", other)

    def __le__(self, other: Any) -> Expression:
        return _Cmp(self, "<=", other)

    def __gt__(self, other: Any) -> Expression:
        return _Cmp(self, ">", other)

    def __ge__(self, other: Any) -> Expression:
        return _Cmp(self, ">=", other)

    def in_(self, values: list[Any]) -> Expression:
        return _In(self, list(values))

    def not_in(self, values: list[Any]) -> Expression:
        return _NotIn(self, list(values))

    def contains(self, substring: str) -> Expression:
        """JQL `~` operator: full-text contains. Only valid on text fields."""
        return _Cmp(self, "~", substring)

    def is_null(self) -> Expression:
        return _Cmp(self, "is", None)

    def is_not_null(self) -> Expression:
        return _Cmp(self, "is not", None)

    def __hash__(self) -> int:
        return hash((self.model, self.attr_name))


# ── Expression nodes ─────────────────────────────────────────────────
class Expression:
    """Base. Subclasses implement compile()."""

    def compile(self, state: StateFile) -> str:
        raise NotImplementedError

    def __and__(self, other: Expression) -> Expression:
        return _And([self, other])

    def __or__(self, other: Expression) -> Expression:
        return _Or([self, other])

    def __invert__(self) -> Expression:
        return _Not(self)


@dataclass
class _Cmp(Expression):
    column: Column
    op: str
    value: Any

    def compile(self, state: StateFile) -> str:
        field = self.column.resolve_jql_field(state)
        if _is_cascading(self.column):
            # is/is-not map to the empty match: cascadeOption(none)
            if self.op == "is":
                return _cascade_clause(field, "in", None)
            if self.op == "is not":
                return _cascade_clause(field, "not in", None)
            return _cascade_clause(field, self.op, self.value)
        if self.op in ("is", "is not"):
            return f"{field} {self.op} EMPTY"
        # JQL has no ``= EMPTY``. ``field == None`` is the empty match.
        if self.value is None and self.op in ("=", "!="):
            empty_op = "is" if self.op == "=" else "is not"
            return f"{field} {empty_op} EMPTY"
        if self.value is None:
            raise ConfigurationError(
                f"{field} {self.op} None is not valid JQL; use is_null() or is_not_null() for empty checks"
            )
        _reject_unresolved_user_email(self.column, self.value)
        if self.op in ("~", "!~"):
            return f"{field} {self.op} {_quote_text(self.value)}"
        if self.op in ("=", "!=") and _is_text(self.column):
            # Text fields take ~ / !~ only; = is rejected server-side
            # ("not supported by the field", live). `~` is the candidate
            # query for exact `==`; exact `!=` cannot use `!~`.
            if self.op == "!=":
                return _MATCH_ALL_JQL
            return f"{field} ~ {_quote_text(self.value)}"
        return f"{field} {self.op} {_quote(self.value)}"


@dataclass
class _In(Expression):
    column: Column
    values: list[Any]

    def compile(self, state: StateFile) -> str:
        field = self.column.resolve_jql_field(state)
        if not self.values:
            raise ConfigurationError(f"{field} in_() needs at least one value; Jira rejects an empty list")
        _reject_unresolved_user_email(self.column, self.values)
        if _is_cascading(self.column):
            # cascadeOption is single-valued; multiple cascading matches
            # OR-combine into one clause per value.
            return "(" + " OR ".join(_cascade_clause(field, "in", v) for v in self.values) + ")"
        if _is_text(self.column):
            return "(" + " OR ".join(f"{field} ~ {_quote_text(v)}" for v in self.values) + ")"
        return f"{field} in {_quote_list(self.values)}"


@dataclass
class _NotIn(Expression):
    column: Column
    values: list[Any]

    def compile(self, state: StateFile) -> str:
        field = self.column.resolve_jql_field(state)
        if not self.values:
            raise ConfigurationError(f"{field} not_in() needs at least one value; Jira rejects an empty list")
        _reject_unresolved_user_email(self.column, self.values)
        if _is_cascading(self.column):
            return "(" + " AND ".join(_cascade_clause(field, "not in", v) for v in self.values) + ")"
        if _is_text(self.column):
            # `!~` would drop superstrings; exact not_in is a post-filter.
            return _MATCH_ALL_JQL
        return f"{field} not in {_quote_list(self.values)}"


@dataclass
class _And(Expression):
    parts: list[Expression]

    def compile(self, state: StateFile) -> str:
        rewritten = rewrite_exact_text_for_search(self)
        if rewritten is not self:
            return rewritten.compile(state)
        clauses = [p.compile(state) for p in self.parts if not isinstance(p, _MatchAll)]
        if not clauses:
            return _MATCH_ALL_JQL
        if len(clauses) == 1:
            return clauses[0]
        return "(" + " AND ".join(clauses) + ")"


@dataclass
class _Or(Expression):
    parts: list[Expression]

    def compile(self, state: StateFile) -> str:
        rewritten = rewrite_exact_text_for_search(self)
        if rewritten is not self:
            return rewritten.compile(state)
        if any(isinstance(p, _MatchAll) for p in self.parts):
            return _MATCH_ALL_JQL
        return "(" + " OR ".join(p.compile(state) for p in self.parts) + ")"


@dataclass
class _Not(Expression):
    inner: Expression

    def compile(self, state: StateFile) -> str:
        rewritten = rewrite_exact_text_for_search(self)
        if rewritten is not self:
            return rewritten.compile(state)
        return f"NOT ({self.inner.compile(state)})"


@dataclass
class _MatchAll(Expression):
    """Candidate JQL that matches every created issue. Used when exact
    text inequality cannot be expressed as `!~`.
    """

    def compile(self, state: StateFile) -> str:
        return _MATCH_ALL_JQL


def needs_exact_text_match(expr: Expression) -> bool:
    """True when JQL can only approximate the predicate and scalars()
    must drop non-exact text rows after hydration.
    """
    if isinstance(expr, _Cmp):
        return _is_text(expr.column) and expr.op in ("=", "!=") and expr.value is not None
    if isinstance(expr, (_In, _NotIn)):
        return _is_text(expr.column)
    if isinstance(expr, (_And, _Or)):
        return any(needs_exact_text_match(part) for part in expr.parts)
    if isinstance(expr, _Not):
        return needs_exact_text_match(expr.inner)
    return False


def needs_exact_text_match_filters(filters: list[Expression]) -> bool:
    return any(needs_exact_text_match(expr) for expr in filters)


def rewrite_exact_text_for_search(expr: Expression) -> Expression:
    """Widen exact text predicates to a candidate JQL tree.

    `==` / `in_` become `~` (contains is a superset of equality). `!=` /
    `not_in` / `NOT (==)` become match-all, because `!~` is a subset of
    exact inequality. `NOT` of a widened tree is match-all so search
    cannot drop rows the post-filter would keep.
    """
    if isinstance(expr, _MatchAll):
        return expr
    if isinstance(expr, _Cmp):
        if _is_text(expr.column) and expr.value is not None:
            if expr.op == "=":
                return _Cmp(expr.column, "~", expr.value)
            if expr.op == "!=":
                return _MatchAll()
        return expr
    if isinstance(expr, _In):
        return expr
    if isinstance(expr, _NotIn):
        return _MatchAll() if _is_text(expr.column) else expr
    if isinstance(expr, _And):
        parts = [rewrite_exact_text_for_search(part) for part in expr.parts]
        if all(new is old for new, old in zip(parts, expr.parts, strict=True)):
            return expr
        return _And(parts)
    if isinstance(expr, _Or):
        parts = [rewrite_exact_text_for_search(part) for part in expr.parts]
        if all(new is old for new, old in zip(parts, expr.parts, strict=True)):
            return expr
        return _Or(parts)
    if isinstance(expr, _Not):
        inner = expr.inner
        if isinstance(inner, _Cmp) and _is_text(inner.column) and inner.value is not None:
            if inner.op == "=":
                return _MatchAll()
            if inner.op == "!=":
                return _Cmp(inner.column, "~", inner.value)
        if needs_exact_text_match(inner):
            return _MatchAll()
        return expr
    return expr


def _cascade_matches(actual: Any, op: str, value: Any) -> bool:
    parent, child = _cascade_parts(value)
    positive = op in ("=", "in", "is")
    if parent is None:
        empty = actual is None or actual == (None, None)
        return empty if positive else not empty
    if not isinstance(actual, tuple) or len(actual) != 2:
        matched = False
    elif child is None:
        matched = actual[0] == parent
    else:
        matched = actual == (parent, child)
    if op in ("!=", "not in", "is not"):
        return not matched
    return matched


def _contains_text(actual: Any, needle: Any) -> bool:
    return str(needle).casefold() in str(actual or "").casefold()


def matches(expr: Expression, instance: Any) -> bool:
    """Evaluate ``expr`` against a hydrated instance.

    Used after search when the candidate JQL is a superset of the exact
    text predicate. ``contains()`` is a case-insensitive substring check
    here; a contains-only query skips this and trusts Lucene.
    """
    if isinstance(expr, _Cmp):
        actual = getattr(instance, expr.column.attr_name, None)
        if expr.op == "is" or (expr.op == "=" and expr.value is None):
            return actual is None
        if expr.op == "is not" or (expr.op == "!=" and expr.value is None):
            return actual is not None
        if _is_cascading(expr.column):
            return _cascade_matches(actual, expr.op, expr.value)
        if expr.op == "~":
            return _contains_text(actual, expr.value)
        if expr.op == "!~":
            return not _contains_text(actual, expr.value)
        if expr.op == "=":
            return actual == expr.value
        if expr.op == "!=":
            return actual != expr.value
        try:
            if expr.op == "<":
                return actual < expr.value
            if expr.op == "<=":
                return actual <= expr.value
            if expr.op == ">":
                return actual > expr.value
            if expr.op == ">=":
                return actual >= expr.value
        except TypeError:
            return True
        return True
    if isinstance(expr, _In):
        actual = getattr(instance, expr.column.attr_name, None)
        if _is_cascading(expr.column):
            return any(_cascade_matches(actual, "in", value) for value in expr.values)
        if isinstance(actual, list):
            return any(item in expr.values for item in actual)
        return actual in expr.values
    if isinstance(expr, _NotIn):
        actual = getattr(instance, expr.column.attr_name, None)
        if _is_cascading(expr.column):
            return all(_cascade_matches(actual, "not in", value) for value in expr.values)
        if isinstance(actual, list):
            return all(item not in expr.values for item in actual)
        return actual not in expr.values
    if isinstance(expr, _And):
        return all(matches(part, instance) for part in expr.parts)
    if isinstance(expr, _Or):
        return any(matches(part, instance) for part in expr.parts)
    if isinstance(expr, _Not):
        return not matches(expr.inner, instance)
    return True


def matches_filters(filters: list[Expression], instance: Any) -> bool:
    return all(matches(expr, instance) for expr in filters)


# ── Public combinators ───────────────────────────────────────────────
def and_(*exprs: Expression) -> Expression:
    if not exprs:
        raise ValueError("and_() requires at least one expression")
    if len(exprs) == 1:
        return exprs[0]
    return _And(list(exprs))


def or_(*exprs: Expression) -> Expression:
    if not exprs:
        raise ValueError("or_() requires at least one expression")
    if len(exprs) == 1:
        return exprs[0]
    return _Or(list(exprs))


def not_(expr: Expression) -> Expression:
    return _Not(expr)
