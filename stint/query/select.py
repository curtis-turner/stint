"""``select(Model).where(...)`` query construction."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Generic, TypeVar

from stint.query.expr import (
    _MATCH_ALL_JQL,
    Column,
    Expression,
    _And,
    _MatchAll,
    rewrite_exact_text_for_search,
)

if TYPE_CHECKING:
    from stint.schema.issuetype import IssueType
    from stint.state.file import StateFile

M = TypeVar("M", bound="IssueType")


@dataclass
class Select(Generic[M]):
    """Buildable query. Compose with ``.where()``, run via ``session.scalars()``."""

    model: type[M]
    filters: list[Expression] = field(default_factory=list)
    limit_n: int | None = None
    order_by_attrs: list[tuple[Column, str]] = field(default_factory=list)
    # [(column, "ASC"|"DESC")] populated by order_by(); resolved to JQL at compile()

    def where(self, *exprs: Expression) -> Select[M]:
        """Add AND-combined filters. Returns a new query; ``self`` is unchanged."""
        return replace(self, filters=[*self.filters, *exprs])

    def limit(self, n: int) -> Select[M]:
        """Cap the result count. Returns a new query; ``self`` is unchanged."""
        return replace(self, limit_n=int(n))

    def order_by(self, column: Column, direction: str = "ASC") -> Select[M]:
        """Sort. Direction is `ASC` or `DESC`. Multiple calls append.
        Returns a new query; ``self`` is unchanged."""
        if not isinstance(column, Column):
            raise TypeError(f"order_by expects a Column (e.g. Bug.c.created), got {type(column).__name__}")
        direction = direction.upper()
        if direction not in ("ASC", "DESC"):
            raise ValueError(f"order_by direction must be ASC or DESC, got {direction!r}")
        # Stash the column itself; resolution happens at compile time.
        return replace(self, order_by_attrs=[*self.order_by_attrs, (column, direction)])

    def compile(self, state: StateFile) -> str:
        """Render the JQL string.

        ``POST /search/jql`` rejects an empty query and a query that is only
        ``ORDER BY``. An unrestricted select is bounded with
        ``created is not EMPTY``, which matches issues that have a created
        timestamp.
        """
        jql_parts: list[str] = []
        if self.filters:
            rewritten = [rewrite_exact_text_for_search(expr) for expr in self.filters]
            kept = [expr for expr in rewritten if not isinstance(expr, _MatchAll)]
            if not kept:
                jql_parts.append(_MATCH_ALL_JQL)
            elif len(kept) == 1:
                jql_parts.append(kept[0].compile(state))
            else:
                jql_parts.append(_And(kept).compile(state))
        else:
            jql_parts.append("created is not EMPTY")
        if self.order_by_attrs:
            obs = []
            for col, direction in self.order_by_attrs:
                obs.append(f"{col.resolve_jql_field(state)} {direction}")
            jql_parts.append("ORDER BY " + ", ".join(obs))
        return " ".join(jql_parts)


def select(model: type[M]) -> Select[M]:
    """Begin a query against `model`."""
    return Select(model=model)
