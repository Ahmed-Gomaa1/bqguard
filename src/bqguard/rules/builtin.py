"""Built-in high-signal SQL FinOps and performance rules (BQ001–BQ007)."""

from __future__ import annotations

import re
from datetime import date, timedelta

from sqlglot import exp

from bqguard.engine.parser import (
    build_cte_source_map,
    get_cte_names,
    get_select_table_aliases,
    table_full_name,
)
from bqguard.models import Finding, Severity, TableMetadata
from bqguard.rules.base import BaseRule, RuleContext
from bqguard.rules.helpers import (
    classify_filter_column,
    collect_filtered_table_node_columns,
    iter_predicate_roots,
    node_line,
    resolve_column_table,
)
from bqguard.rules.specs import SPECS_BY_ID

# Functions/wrappers that break SARGability and prevent partition/cluster pruning
_NON_SARGABLE_EXPR_TYPES = (
    exp.Extract,
    exp.Date,
    exp.TsOrDsToDate,
    exp.DateTrunc,
    exp.TimestampTrunc,
    exp.TimeToStr,
    exp.StrToDate,
    exp.StrToTime,
    exp.Cast,
    exp.TryCast,
    exp.Year,
    exp.Month,
    exp.Day,
    exp.Lower,
    exp.Upper,
    exp.Substring,
    exp.Coalesce,
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.Anonymous,
)

_DIALECT_LABELS: dict[str, str] = {
    "bigquery": "BigQuery",
    "snowflake": "Snowflake",
    "databricks": "Databricks SQL",
}


def _dialect_label(dialect: str) -> str:
    return _DIALECT_LABELS.get(dialect.lower(), dialect)


_BINARY_PREDICATE_TYPES = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
)


def _format_size(size_gb: float) -> str:
    if size_gb >= 1024:
        return f"{size_gb / 1024:.2f} TB"
    if size_gb >= 1:
        return f"{size_gb:,.1f} GB"
    return f"{size_gb * 1024:.1f} MB"


def _find_select_keyword_line(lines: list[str], from_line: int | None) -> int | None:
    """Scan backwards from a FROM table line to locate its SELECT keyword line."""
    if from_line is None or not lines:
        return from_line
    idx = min(from_line, len(lines))
    while idx >= 1:
        if re.search(r"\bselect\b", lines[idx - 1], re.IGNORECASE):
            return idx
        idx -= 1
    return from_line


def _select_all_table_nodes(select: exp.Select, cte_names: set[str]) -> list[tuple[str, exp.Table]]:
    """Return all (normalized physical table name, AST Table node) instances in this SELECT."""
    nodes: list[tuple[str, exp.Table]] = []
    sources: list[exp.Expression] = []
    from_clause = select.args.get("from_")
    if from_clause is not None and from_clause.this is not None:
        sources.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if join.this is not None:
            sources.append(join.this)
    for src in sources:
        if isinstance(src, exp.Table):
            fqn = table_full_name(src)
            if fqn and fqn not in cte_names:
                nodes.append((fqn, src))
    return nodes


def _select_table_nodes(select: exp.Select, cte_names: set[str]) -> dict[str, exp.Table]:
    """Map normalized physical table name -> first AST Table node in this SELECT."""
    nodes: dict[str, exp.Table] = {}
    for fqn, src in _select_all_table_nodes(select, cte_names):
        if fqn not in nodes:
            nodes[fqn] = src
    return nodes


def _suggest_sargable_rewrite(
    wrapper: exp.Expression,
    rhs: exp.Expression,
    col_sql: str,
    dialect: str = "bigquery",
) -> str:
    """Generate a concrete, copy-pasteable SARGable rewrite when recognizable."""
    engine_name = _dialect_label(dialect)

    # Pattern 1: EXTRACT(YEAR FROM col) = 2026
    if isinstance(wrapper, exp.Extract):
        part = wrapper.this.name.upper() if wrapper.this else ""
        if part == "YEAR" and isinstance(rhs, exp.Literal) and rhs.is_number:
            try:
                year = int(rhs.this)
                return (
                    f"Rewrite as a SARGable range: "
                    f"`{col_sql} >= '{year}-01-01' AND {col_sql} < '{year + 1}-01-01'`"
                )
            except ValueError:
                pass

    # Pattern 2: YEAR(col) = 2026
    if isinstance(wrapper, exp.Year) and isinstance(rhs, exp.Literal) and rhs.is_number:
        try:
            year = int(rhs.this)
            return (
                f"Rewrite as a SARGable range: "
                f"`{col_sql} >= '{year}-01-01' AND {col_sql} < '{year + 1}-01-01'`"
            )
        except ValueError:
            pass

    # Pattern 3: DATE(col) = '2026-12-03' or TO_DATE(col) = '2026-12-03'
    if isinstance(wrapper, (exp.Date, exp.TsOrDsToDate)) and isinstance(rhs, exp.Literal) and rhs.is_string:
        raw_date = str(rhs.this)
        try:
            parsed_d = date.fromisoformat(raw_date)
            next_d = parsed_d + timedelta(days=1)
            if dialect == "snowflake":
                return (
                    f"Rewrite as a SARGable range: "
                    f"`{col_sql} >= '{parsed_d.isoformat()} 00:00:00'::TIMESTAMP "
                    f"AND {col_sql} < '{next_d.isoformat()} 00:00:00'::TIMESTAMP`"
                )
            return (
                f"Rewrite as a SARGable range: "
                f"`{col_sql} >= TIMESTAMP('{parsed_d.isoformat()} 00:00:00') "
                f"AND {col_sql} < TIMESTAMP('{next_d.isoformat()} 00:00:00')`"
            )
        except ValueError:
            pass

    # Pattern 4: CAST / SAFE_CAST
    if isinstance(wrapper, (exp.Cast, exp.TryCast)):
        return (
            f"Avoid casting `{col_sql}` in the filter; cast the comparison literal "
            f"(`{rhs.sql(dialect=dialect)}`) to match the column's native type instead."
        )

    # Pattern 5: Arithmetic on column
    if isinstance(wrapper, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        return (
            f"Keep `{col_sql}` unwrapped on one side of the comparison and move "
            f"the arithmetic operation to the constant/RHS side."
        )

    return (
        f"Keep `{col_sql}` unwrapped (no functions/casts) and rewrite the filter "
        f"using a direct range (`>=` and `<`) or equality predicate so {engine_name} can prune partitions."
    )


class NoSelectStarRule(BaseRule):
    """BQ001: Flag SELECT * on large columnar tables."""

    spec = SPECS_BY_ID["BQ001"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        cte_sources = build_cte_source_map(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
        dialect = ctx.config.dialect
        reported_tables: set[str] = set()

        for select in ctx.expression.find_all(exp.Select):
            star_exprs: list[exp.Expression] = []
            for proj in select.expressions:
                # Direct `SELECT *` or `SELECT alias.*` (NOT COUNT(*))
                if isinstance(proj, exp.Star):
                    star_exprs.append(proj)
                elif isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                    star_exprs.append(proj)

            if not star_exprs:
                continue

            _alias_map, physical_tables = get_select_table_aliases(select, cte_names)

            # Also check if SELECT * reads from a CTE backed by large physical tables
            from_clause = select.args.get("from_")
            from_source = from_clause.this if from_clause is not None else None
            if isinstance(from_source, exp.Table):
                src_name = table_full_name(from_source)
                if src_name in cte_names:
                    for backed in cte_sources.get(src_name, []):
                        if backed not in physical_tables:
                            physical_tables.append(backed)

            if not physical_tables:
                continue

            # Determine if we should skip because all referenced tables are small
            resolved_metas: list[tuple[str, TableMetadata | None]] = [
                (tbl, ctx.catalog.lookup(tbl)) for tbl in physical_tables
            ]
            known_metas = [m for _, m in resolved_metas if m is not None]
            large_metas = [m for m in known_metas if m.size_gb >= min_gb]

            if known_metas and not large_metas:
                # Every referenced table is known and smaller than min_table_size_gb -> no false positive!
                continue

            # Choose the most impactful table to report
            biggest: TableMetadata | None = None
            if large_metas:
                biggest = max(large_metas, key=lambda m: m.size_gb)
                tbl_label = biggest.name
                size_detail = f" ({_format_size(biggest.size_gb)})"
                sev_override = None
            else:
                tbl_label = physical_tables[0]
                size_detail = " (size unknown — supply metadata.yaml for size-aware filtering)"
                # Downgrade to warning whenever table size is unknown so it doesn't block noisily
                base_sev = ctx.config.get_rule_severity(self.rule_id)
                sev_override = Severity.WARNING if base_sev == Severity.ERROR else None

            if tbl_label.lower() in reported_tables:
                continue
            reported_tables.add(tbl_label.lower())

            star_sql = star_exprs[0].sql(dialect=dialect)
            from_line = node_line(from_source)
            line = _find_select_keyword_line(ctx.parsed.lines, from_line)
            if line is None:
                line = ctx.parsed.find_line(
                    f"select {star_sql}",
                    fallback_keywords=(star_sql, "select *"),
                )

            col_detail = ""
            if biggest is not None and biggest.column_sizes_gb:
                top_cols = sorted(
                    biggest.column_sizes_gb.items(), key=lambda kv: kv[1], reverse=True
                )[:3]
                formatted_cols = ", ".join(f"`{c}` ({_format_size(sz)})" for c, sz in top_cols)
                col_detail = f" Heaviest columns: {formatted_cols}."

            suggestion = (
                "Explicitly list only the columns required by downstream consumers "
                "(or use `SELECT * EXCEPT (...)` only when genuinely needed)."
            )
            if biggest is not None and biggest.columns:
                preview_cols = ", ".join(biggest.columns[:12])
                suffix = ", ..." if len(biggest.columns) > 12 else ""
                suggestion = (
                    f"Explicitly select only needed columns from `{tbl_label}` "
                    f"(known columns: `{preview_cols}{suffix}`)."
                )

            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"`SELECT {star_sql}` reads every column from columnar table "
                        f"`{tbl_label}`{size_detail}, inflating bytes billed.{col_detail}"
                    ),
                    suggestion=suggestion,
                    severity_override=sev_override,
                    line=line,
                    table=tbl_label,
                    snippet=f"SELECT {star_sql}",
                )
            )

        return findings


class MissingPartitionFilterRule(BaseRule):
    """BQ002: Flag queries reading a large partitioned table without filtering its partition column."""

    spec = SPECS_BY_ID["BQ002"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        if len(ctx.catalog) == 0:
            return []

        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb

        # True per-table-instance WHERE lineage via sqlglot.optimizer.scope
        filtered_node_cols = collect_filtered_table_node_columns(ctx.expression)

        reported_node_ids: set[int] = set()
        for select in ctx.expression.find_all(exp.Select):
            table_instances = _select_all_table_nodes(select, cte_names)
            if not table_instances:
                continue

            for tbl, tbl_node in table_instances:
                node_id = id(tbl_node)
                if node_id in reported_node_ids:
                    continue
                meta = ctx.catalog.lookup(tbl)
                if meta is None or not meta.normalized_partition_column:
                    continue
                if meta.size_gb < min_gb and not meta.require_partition_filter:
                    continue

                part_col = meta.normalized_partition_column
                if (node_id, part_col) in filtered_node_cols:
                    continue

                reported_node_ids.add(node_id)
                line = node_line(tbl_node) or ctx.parsed.find_line(
                    meta.name, fallback_keywords=(tbl.split(".")[-1], "from")
                )
                findings.append(
                    ctx.make_finding(
                        self.rule_id,
                        self.rule_name,
                        message=(
                            f"Table `{meta.name}` ({_format_size(meta.size_gb)}) is partitioned by "
                            f"`{meta.partition_column}`, but no WHERE filter on `{meta.partition_column}` was found."
                        ),
                        suggestion=(
                            f"Add a SARGable range predicate on `{meta.partition_column}` "
                            f"(e.g., `WHERE {meta.partition_column} >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)`)."
                        ),
                        line=line,
                        table=meta.name,
                        column=meta.partition_column,
                    )
                )

        return findings


class NonSargablePredicateRule(BaseRule):
    """BQ003: Flag non-SARGable predicates (functions/casts/math on partition or cluster columns)."""

    spec = SPECS_BY_ID["BQ003"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
        dialect = ctx.config.dialect
        engine_name = _dialect_label(dialect)
        seen_keys: set[tuple[str, str]] = set()

        for select in ctx.expression.find_all(exp.Select):
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            if not physical_tables:
                continue

            for root in iter_predicate_roots(select, include_join_on=True):
                for comp in root.find_all(*_BINARY_PREDICATE_TYPES):
                    # Check both sides (e.g., `EXTRACT(YEAR FROM ts) = 2026` or `2026 = EXTRACT(...)`)
                    for side, other in ((comp.this, comp.expression), (comp.expression, comp.this)):
                        if not isinstance(side, _NON_SARGABLE_EXPR_TYPES):
                            continue
                        wrapped_cols = list(side.find_all(exp.Column))
                        if not wrapped_cols:
                            continue

                        for col in wrapped_cols:
                            role = classify_filter_column(
                                col, alias_map, physical_tables, ctx.catalog, min_gb
                            )
                            if role is None:
                                continue

                            col_name = col.name
                            comp_sql = comp.sql(dialect=dialect)
                            dedup_key = (col_name.lower(), comp_sql)
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)

                            col_sql = col.sql(dialect=dialect)
                            role_label = (
                                "partition column"
                                if role.is_partition
                                else ("clustered column" if role.is_cluster else "likely partition column")
                            )
                            line = node_line(side) or ctx.parsed.find_line(
                                side.sql(dialect=dialect),
                                fallback_keywords=(col_sql, col_name, "where"),
                            )

                            findings.append(
                                ctx.make_finding(
                                    self.rule_id,
                                    self.rule_name,
                                    message=(
                                        f"Non-SARGable predicate `{comp_sql}` wraps {role_label} "
                                        f"`{col_name}` in `{side.sql(dialect=dialect)}`, preventing "
                                        f"{engine_name} partition/cluster pruning."
                                    ),
                                    suggestion=_suggest_sargable_rewrite(side, other, col_sql, dialect=dialect),
                                    severity_override=role.severity_override,
                                    line=line,
                                    table=role.table_label,
                                    column=col_name,
                                    snippet=comp_sql,
                                )
                            )

        return findings


class CrossJoinRiskRule(BaseRule):
    """BQ004: Flag CROSS JOIN and implicit comma joins (while allowing idiomatic UNNEST)."""

    spec = SPECS_BY_ID["BQ004"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        dialect = ctx.config.dialect

        for join in ctx.expression.find_all(exp.Join):
            kind = (join.kind or "").upper()
            on_clause = join.args.get("on")
            using_clause = join.args.get("using")

            # Idiomatic BigQuery UNNEST, Snowflake LATERAL FLATTEN, and Databricks LATERAL VIEW are safe
            if isinstance(join.this, (exp.Unnest, exp.Lateral)):
                continue

            is_cross = kind == "CROSS"
            is_unconditioned_inner = kind in ("", "INNER") and on_clause is None and using_clause is None
            if not (is_cross or is_unconditioned_inner):
                continue

            target_sql = join.this.sql(dialect=dialect) if join.this else "<table>"
            tbl_name = table_full_name(join.this) if isinstance(join.this, exp.Table) else None

            # Skip if joining against a known tiny table (< 10 MB) — often intentional broadcast
            if tbl_name:
                meta = ctx.catalog.lookup(tbl_name)
                if meta is not None and meta.size_gb < 0.01:
                    continue

            line = node_line(join.this) or ctx.parsed.find_line(
                f"cross join {target_sql}",
                fallback_keywords=("cross join", target_sql),
            )
            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"Unconditioned CROSS JOIN / comma join with `{target_sql}` can cause "
                        f"a Cartesian row explosion and massive slot/shuffle cost."
                    ),
                    suggestion=(
                        "Replace with an explicit `INNER JOIN ... ON <key>` or `LEFT JOIN ... ON <key>`, "
                        "or add `-- bqguard: ignore=BQ004` if a Cartesian product is intentional."
                    ),
                    line=line,
                    table=tbl_name,
                    snippet=join.sql(dialect=dialect),
                )
            )

        return findings


class OrderByWithoutLimitInCTERule(BaseRule):
    """BQ005: Flag ORDER BY without LIMIT inside CTEs or subqueries."""

    spec = SPECS_BY_ID["BQ005"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        dialect = ctx.config.dialect

        containers: list[tuple[str, exp.Expression]] = []
        for cte in ctx.expression.find_all(exp.CTE):
            containers.append((f"CTE `{cte.alias}`", cte.this))
        for subq in ctx.expression.find_all(exp.Subquery):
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
                line = node_line(order_clause) or ctx.parsed.find_line(
                    order_sql, fallback_keywords=("order by",)
                )
                findings.append(
                    ctx.make_finding(
                        self.rule_id,
                        self.rule_name,
                        message=(
                            f"`{order_sql}` inside {label} has no `LIMIT`. BigQuery does not "
                            f"guarantee row order across query stages, so this sort wastes compute."
                        ),
                        suggestion=(
                            f"Remove `ORDER BY` from {label}, add a `LIMIT`, or move `ORDER BY` "
                            f"to the outermost `SELECT`."
                        ),
                        line=line,
                        snippet=order_sql,
                    )
                )

        return findings


class UnionDistinctRule(BaseRule):
    """BQ006: Flag UNION DISTINCT where UNION ALL may be sufficient."""

    spec = SPECS_BY_ID["BQ006"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        dialect = ctx.config.dialect
        union_label = "UNION DISTINCT" if dialect == "bigquery" else "UNION"

        # Find all non-comment UNION keyword lines in source order for nth-occurrence mapping
        union_lines: list[int] = []
        for idx, raw_line in enumerate(ctx.parsed.lines, start=1):
            stripped = raw_line.strip()
            if stripped.startswith("--"):
                continue
            if re.search(r"\bunion\b", raw_line, re.IGNORECASE):
                union_lines.append(idx)

        distinct_unions = [u for u in ctx.expression.find_all(exp.Union) if u.args.get("distinct", True)]
        for union_idx, _union in enumerate(distinct_unions):
            if union_idx < len(union_lines):
                line: int | None = union_lines[union_idx]
            elif union_lines:
                line = union_lines[-1]
            else:
                line = ctx.parsed.find_line(union_label.lower(), fallback_keywords=("union",))

            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"`{union_label}` forces a full distributed shuffle and deduplication "
                        f"across all columns of both branches."
                    ),
                    suggestion=(
                        "Use `UNION ALL` if the input branches are already disjoint or duplicates "
                        "are acceptable; otherwise document intent with `-- bqguard: ignore=BQ006`."
                    ),
                    line=line,
                    snippet=union_label,
                )
            )

        return findings


class LeadingWildcardLikeRule(BaseRule):
    """BQ007: Flag leading wildcard LIKE '%...' on clustered or large table columns."""

    spec = SPECS_BY_ID["BQ007"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
        dialect = ctx.config.dialect

        for select in ctx.expression.find_all(exp.Select):
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            where = select.args.get("where")
            if where is None:
                continue

            for like_expr in where.find_all(exp.Like, exp.ILike):
                pattern = like_expr.expression
                if not (isinstance(pattern, exp.Literal) and pattern.is_string):
                    continue
                pattern_val = str(pattern.this)
                if not pattern_val.startswith("%"):
                    continue

                col = like_expr.this
                if not isinstance(col, exp.Column) or not col.name:
                    continue

                resolved_tbl = resolve_column_table(col, alias_map, physical_tables)
                meta = ctx.catalog.lookup(resolved_tbl) if resolved_tbl else None
                is_clustered = False

                if meta is not None:
                    if meta.size_gb < min_gb:
                        continue
                    is_clustered = col.name.lower() in meta.normalized_cluster_columns
                    # If table has cluster columns defined and this column isn't one of them,
                    # only warn if table is very large (>= 100 GB) to reduce noise
                    if meta.cluster_columns and not is_clustered and meta.size_gb < 100:
                        continue

                like_sql = like_expr.sql(dialect=dialect)
                line = node_line(like_expr) or ctx.parsed.find_line(
                    pattern_val,
                    fallback_keywords=(col.name, "like"),
                )
                role = "clustered column" if is_clustered else "column"
                findings.append(
                    ctx.make_finding(
                        self.rule_id,
                        self.rule_name,
                        message=(
                            f"Leading wildcard `{like_sql}` on {role} `{col.name}` disables "
                            f"prefix/cluster pruning and forces full string scanning."
                        ),
                        suggestion=(
                            "Prefer exact match (`=`), prefix match (`LIKE 'prefix%'`), or a "
                            "BigQuery Search Index (`SEARCH(...)`) if substring matching is required."
                        ),
                        line=line,
                        table=meta.name if meta else resolved_tbl,
                        column=col.name,
                        snippet=like_sql,
                    )
                )

        return findings


class LimitWithoutFilterRule(BaseRule):
    """BQ009: Warn when LIMIT is applied to a large table with no WHERE filter."""

    spec = SPECS_BY_ID["BQ009"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        if len(ctx.catalog) == 0:
            return []

        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb

        for select in ctx.expression.find_all(exp.Select):
            limit_clause = select.args.get("limit")
            if limit_clause is None or select.args.get("where") is not None:
                continue

            _alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            if not physical_tables:
                continue

            large_metas = [
                m
                for tbl in physical_tables
                if (m := ctx.catalog.lookup(tbl)) is not None and m.size_gb >= min_gb
            ]
            if not large_metas:
                continue

            biggest = max(large_metas, key=lambda m: m.size_gb)
            line = node_line(limit_clause) or ctx.parsed.find_line("limit", fallback_keywords=("limit",))
            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"`LIMIT` on large table `{biggest.name}` ({_format_size(biggest.size_gb)}) "
                        f"without a `WHERE` filter does NOT reduce bytes billed in BigQuery."
                    ),
                    suggestion=(
                        "Add a partition/cluster `WHERE` filter or use `TABLESAMPLE SYSTEM (...)` / "
                        "BigQuery table preview instead of relying on `LIMIT` to control scan cost."
                    ),
                    line=line,
                    table=biggest.name,
                    snippet=limit_clause.sql(dialect=ctx.config.dialect),
                )
            )

        return findings


class DbtIncrementalMissingGuardRule(BaseRule):
    """BQ010: Flag dbt incremental models missing an `is_incremental()` guard."""

    spec = SPECS_BY_ID["BQ010"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        if ctx.target.source_type != "dbt" or ctx.target.dbt_materialized != "incremental":
            return []
        if not ctx.target.raw_code:
            return []
        if re.search(r"\bis_incremental\s*\(\s*\)", ctx.target.raw_code):
            return []

        return [
            ctx.make_finding(
                self.rule_id,
                self.rule_name,
                message=(
                    f"dbt model `{ctx.target.model_name or ctx.target.source_path}` is configured as "
                    f"`materialized='incremental'` but has no `is_incremental()` guard in its source SQL."
                ),
                suggestion=(
                    "Wrap a partition watermark filter inside `{% if is_incremental() %} "
                    "WHERE <partition_col> >= (SELECT MAX(<partition_col>) FROM {{ this }}) {% endif %}`."
                ),
                line=1,
            )
        ]


class RepeatedCteScanRule(BaseRule):
    """BQ011: Warn when a CTE reading a large table is referenced multiple times."""

    spec = SPECS_BY_ID["BQ011"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        cte_nodes: dict[str, exp.CTE] = {}
        for cte in ctx.expression.find_all(exp.CTE):
            if cte.alias:
                cte_nodes[cte.alias.lower()] = cte
        if not cte_nodes:
            return []

        cte_sources = build_cte_source_map(ctx.expression)
        min_gb = ctx.config.min_table_size_gb

        # Count references to each CTE name across all Table nodes
        ref_counts: dict[str, int] = {name: 0 for name in cte_nodes}
        for tbl in ctx.expression.find_all(exp.Table):
            fqn = table_full_name(tbl)
            if fqn in ref_counts:
                ref_counts[fqn] += 1

        findings: list[Finding] = []
        for cte_name, count in ref_counts.items():
            if count < 2:
                continue
            backed_tables = cte_sources.get(cte_name, [])
            if not backed_tables:
                continue

            known_metas = [m for t in backed_tables if (m := ctx.catalog.lookup(t)) is not None]
            large_metas = [m for m in known_metas if m.size_gb >= min_gb]
            if known_metas and not large_metas:
                continue
            if not known_metas and count < 3:
                continue

            biggest = max(large_metas, key=lambda m: m.size_gb) if large_metas else None
            tbl_desc = f"`{biggest.name}` ({_format_size(biggest.size_gb)})" if biggest else f"`{backed_tables[0]}`"
            cte_node = cte_nodes[cte_name]
            line = node_line(cte_node) or ctx.parsed.find_line(cte_name, fallback_keywords=("with",))
            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"CTE `{cte_name}` (reading {tbl_desc}) is referenced {count} times; "
                        f"BigQuery does not guarantee CTE materialization and may re-evaluate it per reference."
                    ),
                    suggestion=(
                        f"Materialize `{cte_name}` as a `CREATE TEMP TABLE` / dbt intermediate model, "
                        f"or restructure the query to scan {tbl_desc} once."
                    ),
                    line=line,
                    table=biggest.name if biggest else backed_tables[0],
                    snippet=f"CTE {cte_name} ({count}x)",
                )
            )

        return findings


_JOIN_WRAP_TYPES = (
    exp.Cast,
    exp.TryCast,
    exp.Lower,
    exp.Upper,
    exp.Trim,
    exp.Substring,
    exp.Coalesce,
)

_DBT_FULL_REFRESH_RE = re.compile(
    r"\{\{\s*config\s*\([^}]*\bfull_refresh\s*=\s*true\b[^}]*\)\s*\}\}",
    re.IGNORECASE | re.DOTALL,
)


class UnnecessarySelectDistinctRule(BaseRule):
    """BQ012: Flag redundant SELECT DISTINCT with GROUP BY or expensive SELECT DISTINCT *."""

    spec = SPECS_BY_ID["BQ012"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb

        for select in ctx.expression.find_all(exp.Select):
            if select.args.get("distinct") is None:
                continue

            _alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            known_metas = [m for t in physical_tables if (m := ctx.catalog.lookup(t)) is not None]
            large_metas = [m for m in known_metas if m.size_gb >= min_gb]
            biggest = max(large_metas, key=lambda m: m.size_gb) if large_metas else None
            tbl_label = biggest.name if biggest else (physical_tables[0] if physical_tables else None)

            has_group_by = select.args.get("group") is not None
            has_star = any(
                isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star))
                for p in select.expressions
            )

            line = node_line(select.args.get("distinct")) or node_line(select) or ctx.parsed.find_line(
                "select distinct", fallback_keywords=("distinct",)
            )

            if has_group_by:
                findings.append(
                    ctx.make_finding(
                        self.rule_id,
                        self.rule_name,
                        message=(
                            "`SELECT DISTINCT` is redundant when combined with `GROUP BY` — "
                            "`GROUP BY` already returns unique rows per group, so `DISTINCT` adds an extra shuffle."
                        ),
                        suggestion="Remove `DISTINCT` and rely on `GROUP BY` alone.",
                        line=line,
                        table=tbl_label,
                        snippet="SELECT DISTINCT ... GROUP BY",
                    )
                )
            elif has_star:
                if known_metas and not large_metas:
                    continue
                size_note = f" ({_format_size(biggest.size_gb)})" if biggest else ""
                findings.append(
                    ctx.make_finding(
                        self.rule_id,
                        self.rule_name,
                        message=(
                            f"`SELECT DISTINCT *` deduplicates across every column of "
                            f"`{tbl_label or 'table'}`{size_note}, causing a massive distributed hash shuffle."
                        ),
                        suggestion=(
                            "Select only the required columns and deduplicate by primary key "
                            "(e.g., `QUALIFY ROW_NUMBER() OVER (PARTITION BY id ORDER BY updated_at DESC) = 1`)."
                        ),
                        line=line,
                        table=tbl_label,
                        snippet="SELECT DISTINCT *",
                    )
                )

        return findings


class UnclusteredOrMismatchedJoinRule(BaseRule):
    """BQ013: Flag type-cast/wrapped JOIN keys or large-table JOINs bypassing cluster columns."""

    spec = SPECS_BY_ID["BQ013"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
        dialect = ctx.config.dialect

        for select in ctx.expression.find_all(exp.Select):
            joins = select.args.get("joins") or []
            if not joins:
                continue
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            seen_wrapped: set[str] = set()

            for join in joins:
                on_clause = join.args.get("on")
                if on_clause is None:
                    continue

                # 1. Detect CAST / SAFE_CAST / LOWER / UPPER / TRIM wrapping JOIN keys
                for eq in on_clause.find_all(exp.EQ):
                    for side in (eq.this, eq.expression):
                        if not isinstance(side, _JOIN_WRAP_TYPES):
                            continue
                        cols = list(side.find_all(exp.Column))
                        if len(cols) != 1:
                            continue
                        col = cols[0]
                        resolved_tbl = resolve_column_table(col, alias_map, physical_tables)
                        meta = ctx.catalog.lookup(resolved_tbl) if resolved_tbl else None
                        if meta is not None and meta.size_gb < min_gb:
                            continue
                        key_sig = f"{resolved_tbl}:{col.name.lower()}"
                        if key_sig in seen_wrapped:
                            continue
                        seen_wrapped.add(key_sig)

                        side_sql = side.sql(dialect=dialect)
                        line = node_line(side) or node_line(on_clause) or ctx.parsed.find_line(
                            side_sql, fallback_keywords=(col.name, "on")
                        )
                        findings.append(
                            ctx.make_finding(
                                self.rule_id,
                                self.rule_name,
                                message=(
                                    f"JOIN key `{col.sql(dialect=dialect)}` is wrapped in `{side_sql}`, "
                                    f"forcing per-row conversion and preventing clustered/hash-join optimizations."
                                ),
                                suggestion=(
                                    "Align join key data types upstream (in staging/dbt models) so both sides "
                                    "join directly without `CAST`, `LOWER`, or string transforms."
                                ),
                                line=line,
                                table=meta.name if meta else resolved_tbl,
                                column=col.name,
                                snippet=eq.sql(dialect=dialect),
                            )
                        )

                # 2. Detect large joined table with declared cluster_columns where JOIN ON ignores them
                join_tbl = join.this
                if not isinstance(join_tbl, exp.Table):
                    continue
                fqn = table_full_name(join_tbl)
                if not fqn or fqn in cte_names:
                    continue
                meta = ctx.catalog.lookup(fqn)
                if meta is None or meta.size_gb < min_gb or not meta.normalized_cluster_columns:
                    continue

                # Check if at least one other large table is in this SELECT
                other_large = any(
                    (m := ctx.catalog.lookup(t)) is not None
                    and m.normalized_name != meta.normalized_name
                    and m.size_gb >= min_gb
                    for t in physical_tables
                )
                if not other_large:
                    continue

                join_cols_for_tbl: set[str] = set()
                for col in on_clause.find_all(exp.Column):
                    resolved = resolve_column_table(col, alias_map, physical_tables)
                    if resolved and (resolved == fqn or (ctx.catalog.lookup(resolved) == meta)):
                        join_cols_for_tbl.add(col.name.lower())

                allowed_keys = set(meta.normalized_cluster_columns)
                if meta.normalized_partition_column:
                    allowed_keys.add(meta.normalized_partition_column)

                if join_cols_for_tbl and not (join_cols_for_tbl & allowed_keys):
                    line = node_line(on_clause) or node_line(join_tbl) or ctx.parsed.find_line(
                        meta.name, fallback_keywords=("join", "on")
                    )
                    cluster_list = ", ".join(f"`{c}`" for c in meta.cluster_columns)
                    used_list = ", ".join(f"`{c}`" for c in sorted(join_cols_for_tbl))
                    findings.append(
                        ctx.make_finding(
                            self.rule_id,
                            self.rule_name,
                            message=(
                                f"JOIN on large table `{meta.name}` ({_format_size(meta.size_gb)}) uses unclustered "
                                f"column(s) {used_list}, bypassing its cluster keys ({cluster_list})."
                            ),
                            suggestion=(
                                f"Include a cluster key ({cluster_list}) in the JOIN condition if semantically valid, "
                                f"or re-cluster `{meta.name}` on the primary join key."
                            ),
                            line=line,
                            table=meta.name,
                            column=sorted(join_cols_for_tbl)[0],
                            snippet=on_clause.sql(dialect=dialect),
                        )
                    )

        return findings


class RepeatedSubqueryScanRule(BaseRule):
    """BQ014: Flag identical subqueries reading large tables duplicated 2+ times."""

    spec = SPECS_BY_ID["BQ014"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
        dialect = ctx.config.dialect

        grouped: dict[str, list[exp.Subquery]] = {}
        for subq in ctx.expression.find_all(exp.Subquery):
            inner = subq.this
            if inner is None:
                continue
            norm_sql = inner.sql(dialect=dialect, comments=False).strip().lower()
            if not norm_sql:
                continue
            grouped.setdefault(norm_sql, []).append(subq)

        findings: list[Finding] = []
        for _norm_sql, nodes in grouped.items():
            if len(nodes) < 2:
                continue

            # Check if subquery reads at least one large physical table
            sample = nodes[0]
            large_metas: list[TableMetadata] = []
            for tbl in sample.find_all(exp.Table):
                fqn = table_full_name(tbl)
                if not fqn or fqn in cte_names:
                    continue
                meta = ctx.catalog.lookup(fqn)
                if meta is not None and meta.size_gb >= min_gb:
                    large_metas.append(meta)

            if not large_metas:
                continue

            biggest = max(large_metas, key=lambda m: m.size_gb)
            line = node_line(nodes[1]) or node_line(nodes[0]) or 1
            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"Identical subquery reading `{biggest.name}` ({_format_size(biggest.size_gb)}) "
                        f"is duplicated {len(nodes)} times, risking redundant scans and higher maintenance cost."
                    ),
                    suggestion=(
                        "Hoist the repeated subquery into a single CTE or `CREATE TEMP TABLE` / "
                        "dbt staging model so it is defined and materialized once."
                    ),
                    line=line,
                    table=biggest.name,
                    snippet=f"Repeated subquery ({len(nodes)}x)",
                )
            )

        return findings


class DbtHardcodedFullRefreshRule(BaseRule):
    """BQ015: Flag dbt models that hardcode full_refresh=true in config(...)."""

    spec = SPECS_BY_ID["BQ015"]

    def check(self, ctx: RuleContext) -> list[Finding]:
        if ctx.target.source_type != "dbt" or not ctx.target.raw_code:
            return []

        m = _DBT_FULL_REFRESH_RE.search(ctx.target.raw_code)
        if not m:
            return []

        line = ctx.target.raw_code[: m.start()].count("\n") + 1
        model_label = ctx.target.model_name or ctx.target.source_path
        return [
            ctx.make_finding(
                self.rule_id,
                self.rule_name,
                message=(
                    f"dbt model `{model_label}` hardcodes `full_refresh=true` in `config(...)`, "
                    f"forcing a full table rebuild on every scheduled run."
                ),
                suggestion=(
                    "Remove `full_refresh=true` from model config and pass `--full-refresh` on the CLI "
                    "only when an intentional backfill is needed."
                ),
                line=line,
                snippet="full_refresh=true",
            )
        ]


ALL_RULES: list[BaseRule] = [
    NoSelectStarRule(),
    MissingPartitionFilterRule(),
    NonSargablePredicateRule(),
    CrossJoinRiskRule(),
    OrderByWithoutLimitInCTERule(),
    UnionDistinctRule(),
    LeadingWildcardLikeRule(),
    LimitWithoutFilterRule(),
    DbtIncrementalMissingGuardRule(),
    RepeatedCteScanRule(),
    UnnecessarySelectDistinctRule(),
    UnclusteredOrMismatchedJoinRule(),
    RepeatedSubqueryScanRule(),
    DbtHardcodedFullRefreshRule(),
]
