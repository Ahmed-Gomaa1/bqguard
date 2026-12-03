"""Safe AST-based SQL auto-fixer for deterministic performance rewrites (BQ003, BQ005)."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import date, timedelta

import sqlglot
from sqlglot import exp

from bqguard.config import BQGuardConfig
from bqguard.engine.parser import (
    get_cte_names,
    get_select_table_aliases,
    parse_sql,
)
from bqguard.loaders.sql_loader import has_uncompiled_jinja
from bqguard.models import MetadataCatalog, QueryTarget
from bqguard.rules.builtin import _is_likely_partition_name, _resolve_column_table


@dataclass
class FixResult:
    """Result of running auto-fix on a single QueryTarget."""

    source_path: str
    original_sql: str
    fixed_sql: str
    changes: list[str] = field(default_factory=list)
    skipped_reason: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.changes) and self.fixed_sql != self.original_sql

    def unified_diff(self) -> str:
        if not self.changed:
            return ""
        diff_lines = difflib.unified_diff(
            self.original_sql.splitlines(keepends=True),
            self.fixed_sql.splitlines(keepends=True),
            fromfile=f"a/{self.source_path}",
            tofile=f"b/{self.source_path}",
        )
        return "".join(diff_lines)


def _build_range_predicate(
    col_sql: str,
    start_expr: str,
    end_expr: str,
    dialect: str,
    wrap_parens: bool = False,
) -> exp.Expression:
    raw = f"{col_sql} >= {start_expr} AND {col_sql} < {end_expr}"
    if wrap_parens:
        raw = f"({raw})"
    return sqlglot.parse_one(raw, read=dialect)


def _try_build_sargable_replacement(
    wrapper: exp.Expression,
    rhs: exp.Expression,
    col: exp.Column,
    dialect: str,
    wrap_parens: bool,
) -> tuple[exp.Expression, str] | None:
    """Return (replacement_ast, description) for safe, semantics-preserving SARGable rewrites."""
    col_sql = col.sql(dialect=dialect)

    # 1. EXTRACT(YEAR FROM col) = 2026  OR  YEAR(col) = 2026
    is_extract_year = (
        isinstance(wrapper, exp.Extract)
        and wrapper.this is not None
        and wrapper.this.name.upper() == "YEAR"
    )
    is_year_fn = isinstance(wrapper, exp.Year)
    if (is_extract_year or is_year_fn) and isinstance(rhs, exp.Literal) and rhs.is_number:
        try:
            year = int(rhs.this)
            start_lit = f"'{year}-01-01'"
            end_lit = f"'{year + 1}-01-01'"
            replacement = _build_range_predicate(col_sql, start_lit, end_lit, dialect, wrap_parens)
            desc = (
                f"BQ003: Rewrote `{wrapper.sql(dialect=dialect)} = {year}` -> "
                f"`{col_sql} >= {start_lit} AND {col_sql} < {end_lit}`"
            )
            return replacement, desc
        except ValueError:
            return None

    # 2. DATE(col) = 'YYYY-MM-DD'  OR  TO_DATE(col) = 'YYYY-MM-DD'
    if isinstance(wrapper, (exp.Date, exp.TsOrDsToDate)) and isinstance(rhs, exp.Literal) and rhs.is_string:
        raw_date = str(rhs.this)
        try:
            parsed_d = date.fromisoformat(raw_date)
            next_d = parsed_d + timedelta(days=1)
            if dialect == "snowflake":
                start_lit = f"'{parsed_d.isoformat()} 00:00:00'::TIMESTAMP"
                end_lit = f"'{next_d.isoformat()} 00:00:00'::TIMESTAMP"
            else:
                start_lit = f"TIMESTAMP('{parsed_d.isoformat()} 00:00:00')"
                end_lit = f"TIMESTAMP('{next_d.isoformat()} 00:00:00')"
            replacement = _build_range_predicate(col_sql, start_lit, end_lit, dialect, wrap_parens)
            desc = (
                f"BQ003: Rewrote `{wrapper.sql(dialect=dialect)} = '{raw_date}'` -> "
                f"`{col_sql} >= {start_lit} AND {col_sql} < {end_lit}`"
            )
            return replacement, desc
        except ValueError:
            return None

    return None


class SQLAutoFixer:
    """Applies safe, deterministic AST fixes for BQ003 (SARGable ranges) and BQ005 (CTE ORDER BY)."""

    def __init__(
        self,
        config: BQGuardConfig | None = None,
        catalog: MetadataCatalog | None = None,
    ) -> None:
        self.config = config or BQGuardConfig()
        self.catalog = catalog or MetadataCatalog()

    def fix_target(self, target: QueryTarget) -> FixResult:
        if target.source_type == "dbt":
            return FixResult(
                source_path=target.source_path,
                original_sql=target.sql,
                fixed_sql=target.sql,
                skipped_reason="Auto-fix only modifies raw .sql files (not compiled dbt models).",
            )

        if has_uncompiled_jinja(target.sql):
            return FixResult(
                source_path=target.source_path,
                original_sql=target.sql,
                fixed_sql=target.sql,
                skipped_reason="Skipped file containing uncompiled Jinja templates.",
            )

        dialect = self.config.dialect
        parsed = parse_sql(target.sql, dialect=dialect)
        if parsed.parse_error or not parsed.expressions:
            return FixResult(
                source_path=target.source_path,
                original_sql=target.sql,
                fixed_sql=target.sql,
                skipped_reason=parsed.parse_error or "No SQL statements found.",
            )

        changes: list[str] = []
        rewritten_stmts: list[str] = []

        for expr in parsed.expressions:
            cloned = expr.copy()
            cte_names = get_cte_names(cloned)

            # 1. Fix BQ003: Non-SARGable equality predicates on partition/cluster columns
            if self.config.is_rule_enabled("BQ003"):
                self._fix_bq003(cloned, cte_names, parsed, dialect, changes)

            # 2. Fix BQ005: ORDER BY without LIMIT inside CTEs / subqueries
            if self.config.is_rule_enabled("BQ005"):
                self._fix_bq005(cloned, parsed, dialect, changes)

            rewritten_stmts.append(cloned.sql(dialect=dialect, pretty=True))

        if not changes:
            return FixResult(
                source_path=target.source_path,
                original_sql=target.sql,
                fixed_sql=target.sql,
            )

        fixed_sql = ";\n\n".join(rewritten_stmts) + "\n"
        return FixResult(
            source_path=target.source_path,
            original_sql=target.sql,
            fixed_sql=fixed_sql,
            changes=changes,
        )

    def _fix_bq003(
        self,
        root: exp.Expression,
        cte_names: set[str],
        parsed,
        dialect: str,
        changes: list[str],
    ) -> None:
        min_gb = self.config.min_table_size_gb

        for select in root.find_all(exp.Select):
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            if not physical_tables:
                continue

            predicate_roots: list[exp.Expression] = []
            where = select.args.get("where")
            if where is not None:
                predicate_roots.append(where)
            for join in select.args.get("joins") or []:
                if join.args.get("on") is not None:
                    predicate_roots.append(join.args["on"])

            for pred_root in predicate_roots:
                # Snapshot list before mutating AST nodes
                eq_nodes = list(pred_root.find_all(exp.EQ))
                for eq in eq_nodes:
                    for side, other in ((eq.this, eq.expression), (eq.expression, eq.this)):
                        cols = list(side.find_all(exp.Column))
                        if len(cols) != 1:
                            continue
                        col = cols[0]
                        if not col.name:
                            continue

                        # Check metadata/name eligibility (mirrors BQ003 rule logic)
                        resolved_tbl = _resolve_column_table(col, alias_map, physical_tables)
                        meta = self.catalog.lookup(resolved_tbl) if resolved_tbl else None
                        if meta is not None:
                            if meta.size_gb < min_gb and not meta.require_partition_filter:
                                continue
                            is_part_or_cluster = (
                                meta.normalized_partition_column == col.name.lower()
                                or col.name.lower() in meta.normalized_cluster_columns
                            )
                            if not is_part_or_cluster:
                                continue
                        elif not _is_likely_partition_name(col.name):
                            continue

                        line = parsed.find_line(side.sql(dialect=dialect), fallback_keywords=(col.name,))
                        if parsed.ignores.is_ignored("BQ003", line):
                            continue

                        wrap_parens = isinstance(eq.parent, exp.Or)
                        built = _try_build_sargable_replacement(side, other, col, dialect, wrap_parens)
                        if built is None:
                            continue

                        replacement_ast, desc = built
                        eq.replace(replacement_ast)
                        changes.append(desc)
                        break

    def _fix_bq005(
        self,
        root: exp.Expression,
        parsed,
        dialect: str,
        changes: list[str],
    ) -> None:
        containers: list[tuple[str, exp.Expression]] = []
        for cte in root.find_all(exp.CTE):
            containers.append((f"CTE `{cte.alias}`", cte.this))
        for subq in root.find_all(exp.Subquery):
            if isinstance(subq.parent, exp.CTE):
                continue
            label = f"subquery `{subq.alias}`" if subq.alias else "subquery"
            containers.append((label, subq.this))

        for label, inner in containers:
            if not isinstance(inner, exp.Select):
                continue
            order_clause = inner.args.get("order")
            limit_clause = inner.args.get("limit")
            if order_clause is not None and limit_clause is None:
                order_sql = order_clause.sql(dialect=dialect)
                line = parsed.find_line(order_sql, fallback_keywords=("order by",))
                if parsed.ignores.is_ignored("BQ005", line):
                    continue
                inner.set("order", None)
                changes.append(f"BQ005: Removed wasted `{order_sql}` inside {label}")
