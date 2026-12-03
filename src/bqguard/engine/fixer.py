"""Safe AST-based SQL auto-fixer with surgical source patching and verified fallback."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from bqguard.engine import patching
from bqguard.engine.parser import (
    get_cte_names,
    get_select_table_aliases,
    parse_sql,
)
from bqguard.loaders.sql_loader import has_uncompiled_jinja
from bqguard.models import MetadataCatalog, QueryTarget
from bqguard.rules.helpers import (
    classify_filter_column,
    iter_predicate_roots,
    node_line,
)

if TYPE_CHECKING:
    from bqguard.config import BQGuardConfig


@dataclass
class FixResult:
    """Result of running auto-fix on a single QueryTarget."""

    source_path: str
    original_sql: str
    fixed_sql: str
    changes: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    strategy: Literal["surgical", "rerender", "none"] = "none"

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


@dataclass
class _PlannedFix:
    kind: Literal["bq003", "bq005"]
    orig_node: exp.Expression
    replacement_ast: exp.Expression | None
    replacement_text: str
    description: str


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


def _has_timezone_modifier(wrapper: exp.Expression) -> bool:
    """Return True if a date/extract expression specifies a timezone (unsafe to rewrite to UTC)."""
    if wrapper.args.get("zone") is not None:
        return True
    if wrapper.find(exp.AtTimeZone) is not None:
        return True
    return False


def _try_build_sargable_replacement(
    wrapper: exp.Expression,
    rhs: exp.Expression,
    col: exp.Column,
    dialect: str,
    wrap_parens: bool,
    partition_data_type: str | None = None,
) -> tuple[exp.Expression, str] | None:
    """Return (replacement_ast, description) for safe, semantics-preserving SARGable rewrites."""
    if _has_timezone_modifier(wrapper):
        return None

    col_sql = col.sql(dialect=dialect)
    col_type = partition_data_type.upper() if partition_data_type else None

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
            if col_type == "DATE":
                if dialect == "snowflake":
                    start_lit = f"'{year}-01-01'::DATE"
                    end_lit = f"'{year + 1}-01-01'::DATE"
                else:
                    start_lit = f"DATE('{year}-01-01')"
                    end_lit = f"DATE('{year + 1}-01-01')"
            else:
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

            # If metadata confirms the column is already DATE, rewrite to direct equality
            if col_type == "DATE":
                lit = f"'{parsed_d.isoformat()}'::DATE" if dialect == "snowflake" else f"DATE('{parsed_d.isoformat()}')"
                replacement = sqlglot.parse_one(f"{col_sql} = {lit}", read=dialect)
                desc = f"BQ003: Rewrote `{wrapper.sql(dialect=dialect)} = '{raw_date}'` -> `{col_sql} = {lit}`"
                return replacement, desc

            if col_type == "DATETIME":
                if dialect == "snowflake":
                    start_lit = f"'{parsed_d.isoformat()} 00:00:00'::TIMESTAMP_NTZ"
                    end_lit = f"'{next_d.isoformat()} 00:00:00'::TIMESTAMP_NTZ"
                else:
                    start_lit = f"DATETIME('{parsed_d.isoformat()} 00:00:00')"
                    end_lit = f"DATETIME('{next_d.isoformat()} 00:00:00')"
            elif dialect == "snowflake":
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


def _verify_patched_sql(
    patched_sql: str,
    expected_exprs: list[exp.Expression],
    dialect: str,
) -> bool:
    """Verify reparsed patched SQL matches AST-transformed statements without semantic drift."""
    try:
        reparsed = [e for e in sqlglot.parse(patched_sql, read=dialect) if e is not None]
    except ParseError:
        return False
    if len(reparsed) != len(expected_exprs):
        return False
    for got, expected in zip(reparsed, expected_exprs):
        if got.sql(dialect=dialect, comments=False) != expected.sql(dialect=dialect, comments=False):
            return False
    return True


class SQLAutoFixer:
    """Applies safe, deterministic AST fixes for BQ003 (SARGable ranges) and BQ005 (CTE ORDER BY)."""

    def __init__(
        self,
        config: BQGuardConfig | None = None,
        catalog: MetadataCatalog | None = None,
    ) -> None:
        if config is None:
            from bqguard.config import BQGuardConfig

            config = BQGuardConfig()
        self.config = config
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

        planned_by_stmt: list[list[_PlannedFix]] = []
        changes: list[str] = []

        # 1. Plan fixes on the uncopied ASTs (preserving exact token position metadata)
        for expr in parsed.expressions:
            stmt_plans: list[_PlannedFix] = []
            cte_names = get_cte_names(expr)

            if self.config.is_rule_enabled("BQ003"):
                self._plan_bq003(expr, cte_names, parsed, dialect, stmt_plans)
            if self.config.is_rule_enabled("BQ005"):
                self._plan_bq005(expr, parsed, dialect, stmt_plans)

            planned_by_stmt.append(stmt_plans)
            changes.extend(plan.description for plan in stmt_plans)

        if not changes:
            return FixResult(
                source_path=target.source_path,
                original_sql=target.sql,
                fixed_sql=target.sql,
                strategy="none",
            )

        # 2. Build transformed AST copies (used both for verification and rerender fallback)
        transformed_exprs: list[exp.Expression] = []
        for orig_expr, stmt_plans in zip(parsed.expressions, planned_by_stmt):
            cloned = orig_expr.copy()
            orig_to_clone = {id(o): c for o, c in zip(orig_expr.walk(), cloned.walk())}
            for plan in stmt_plans:
                cloned_node = orig_to_clone.get(id(plan.orig_node))
                if cloned_node is None:
                    continue
                if plan.kind == "bq003" and plan.replacement_ast is not None:
                    cloned_node.replace(plan.replacement_ast.copy())
                elif plan.kind == "bq005":
                    cloned_node.set("order", None)
            transformed_exprs.append(cloned)

        # 3. Attempt surgical patching on original SQL text, then verify AST equivalence
        all_plans = [p for stmt_plans in planned_by_stmt for p in stmt_plans]
        surgical_sql = self._try_surgical_patch(target.sql, dialect, all_plans, transformed_exprs)
        if surgical_sql is not None:
            return FixResult(
                source_path=target.source_path,
                original_sql=target.sql,
                fixed_sql=surgical_sql,
                changes=changes,
                strategy="surgical",
            )

        # 4. Verified fallback: full pretty-printed AST rendering
        rewritten_stmts = [e.sql(dialect=dialect, pretty=True) for e in transformed_exprs]
        fixed_sql = ";\n\n".join(rewritten_stmts)
        if target.sql.rstrip().endswith(";"):
            fixed_sql += ";"
        fixed_sql += "\n"
        return FixResult(
            source_path=target.source_path,
            original_sql=target.sql,
            fixed_sql=fixed_sql,
            changes=changes,
            strategy="rerender",
        )

    def _try_surgical_patch(
        self,
        sql: str,
        dialect: str,
        plans: list[_PlannedFix],
        expected_exprs: list[exp.Expression],
    ) -> str | None:
        try:
            tokens = patching.tokenize_sql(sql, dialect=dialect)
        except Exception:
            return None

        patches: list[tuple[int, int, str]] = []
        for plan in plans:
            if plan.kind == "bq003":
                span = patching.predicate_span(plan.orig_node, tokens)
                if span is None:
                    return None
                patches.append((span[0], span[1], plan.replacement_text))
            elif plan.kind == "bq005":
                order_node = plan.orig_node.args.get("order")
                if order_node is None:
                    return None
                span = patching.order_by_span(order_node, tokens, sql=sql)
                if span is None:
                    return None
                patches.append((span[0], span[1], ""))

        try:
            patched = patching.apply_patches(sql, patches)
        except ValueError:
            return None

        if not _verify_patched_sql(patched, expected_exprs, dialect):
            return None
        return patched

    def _plan_bq003(
        self,
        root: exp.Expression,
        cte_names: set[str],
        parsed,
        dialect: str,
        plans: list[_PlannedFix],
    ) -> None:
        min_gb = self.config.min_table_size_gb

        for select in root.find_all(exp.Select):
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            if not physical_tables:
                continue

            for pred_root in iter_predicate_roots(select, include_join_on=True):
                for eq in pred_root.find_all(exp.EQ):
                    for side, other in ((eq.this, eq.expression), (eq.expression, eq.this)):
                        cols = list(side.find_all(exp.Column))
                        if len(cols) != 1:
                            continue
                        col = cols[0]
                        role = classify_filter_column(
                            col, alias_map, physical_tables, self.catalog, min_gb
                        )
                        if role is None:
                            continue

                        line = node_line(side) or parsed.find_line(
                            side.sql(dialect=dialect), fallback_keywords=(col.name,)
                        )
                        if parsed.ignores.is_ignored("BQ003", line):
                            continue

                        wrap_parens = not isinstance(eq.parent, (exp.And, exp.Where, exp.Join, exp.Paren))
                        part_dtype = role.meta.normalized_partition_data_type if role.meta else None
                        built = _try_build_sargable_replacement(
                            side, other, col, dialect, wrap_parens, partition_data_type=part_dtype
                        )
                        if built is None:
                            continue

                        replacement_ast, desc = built
                        plans.append(
                            _PlannedFix(
                                kind="bq003",
                                orig_node=eq,
                                replacement_ast=replacement_ast,
                                replacement_text=replacement_ast.sql(dialect=dialect),
                                description=desc,
                            )
                        )
                        break

    def _plan_bq005(
        self,
        root: exp.Expression,
        parsed,
        dialect: str,
        plans: list[_PlannedFix],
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
                line = node_line(order_clause) or parsed.find_line(
                    order_sql, fallback_keywords=("order by",)
                )
                if parsed.ignores.is_ignored("BQ005", line):
                    continue
                plans.append(
                    _PlannedFix(
                        kind="bq005",
                        orig_node=inner,
                        replacement_ast=None,
                        replacement_text="",
                        description=f"BQ005: Removed wasted `{order_sql}` inside {label}",
                    )
                )
