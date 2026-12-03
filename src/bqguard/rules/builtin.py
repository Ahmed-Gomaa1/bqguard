"""Built-in high-signal BigQuery FinOps and performance rules (BQ001–BQ007)."""

from __future__ import annotations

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

# Column name suffixes/patterns commonly used as partition keys when no metadata is supplied
_LIKELY_PARTITION_HINTS = (
    "_date",
    "_dt",
    "_at",
    "_ts",
    "_timestamp",
    "timestamp",
    "event_date",
    "created_date",
    "order_date",
    "partition_date",
    "date",
    "dt",
)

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


def _resolve_column_table(
    col: exp.Column,
    alias_map: dict[str, str],
    physical_tables: list[str],
) -> str | None:
    """Resolve a column AST node to its underlying physical BigQuery table name."""
    if col.table:
        tbl_ref = col.table.lower()
        if tbl_ref in alias_map:
            return alias_map[tbl_ref]
    if len(physical_tables) == 1:
        return physical_tables[0]
    return None


def _is_likely_partition_name(col_name: str) -> bool:
    low = col_name.lower()
    return low in _LIKELY_PARTITION_HINTS or any(low.endswith(h) for h in _LIKELY_PARTITION_HINTS)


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
    """BQ001: Flag SELECT * on large BigQuery columnar tables."""

    rule_id = "BQ001"
    rule_name = "no-select-star"
    description = "Avoid SELECT * on large columnar tables in BigQuery."

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        cte_sources = build_cte_source_map(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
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

            alias_map, physical_tables = get_select_table_aliases(select, cte_names)

            # Also check if SELECT * reads from a CTE backed by large physical tables
            from_clause = select.args.get("from_")
            if from_clause is not None and isinstance(from_clause.this, exp.Table):
                src_name = table_full_name(from_clause.this)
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
            if large_metas:
                biggest = max(large_metas, key=lambda m: m.size_gb)
                tbl_label = biggest.name
                size_detail = f" ({_format_size(biggest.size_gb)})"
                sev_override = None
            else:
                tbl_label = physical_tables[0]
                size_detail = " (size unknown — supply metadata.yaml for size-aware filtering)"
                # Downgrade to warning if metadata wasn't supplied so it's less noisy
                base_sev = ctx.config.get_rule_severity(self.rule_id)
                sev_override = Severity.WARNING if base_sev == Severity.ERROR and len(ctx.catalog) > 0 else None

            if tbl_label.lower() in reported_tables:
                continue
            reported_tables.add(tbl_label.lower())

            # Pick the star expression for line lookup
            star_sql = star_exprs[0].sql(dialect="bigquery")
            line = ctx.parsed.find_line(
                f"select {star_sql}",
                fallback_keywords=(star_sql, "select *"),
            )

            findings.append(
                ctx.make_finding(
                    self.rule_id,
                    self.rule_name,
                    message=(
                        f"`SELECT {star_sql}` reads every column from columnar table "
                        f"`{tbl_label}`{size_detail}, inflating bytes billed."
                    ),
                    suggestion=(
                        "Explicitly list only the columns required by downstream consumers "
                        "(or use `SELECT * EXCEPT (...)` only when genuinely needed)."
                    ),
                    severity_override=sev_override,
                    line=line,
                    table=tbl_label,
                    snippet=f"SELECT {star_sql}",
                )
            )

        return findings


class MissingPartitionFilterRule(BaseRule):
    """BQ002: Flag queries reading a large partitioned table without filtering its partition column."""

    rule_id = "BQ002"
    rule_name = "missing-partition-filter"
    description = "Require a filter on the partition column of large partitioned tables."

    def check(self, ctx: RuleContext) -> list[Finding]:
        if len(ctx.catalog) == 0:
            return []

        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb

        # Collect all column names referenced in ANY WHERE or JOIN ON clause in the statement
        # (handles simple predicate pushdown through CTEs without false positives)
        filtered_columns_global: set[str] = set()
        for clause in list(ctx.expression.find_all(exp.Where)) + [
            j.args["on"] for j in ctx.expression.find_all(exp.Join) if j.args.get("on") is not None
        ]:
            for col in clause.find_all(exp.Column):
                if col.name:
                    filtered_columns_global.add(col.name.lower())

        reported_tables: set[str] = set()
        for select in ctx.expression.find_all(exp.Select):
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            if not physical_tables:
                continue

            # Columns filtered specifically in this SELECT's WHERE / JOIN ON
            local_filtered: set[str] = set()
            where = select.args.get("where")
            if where is not None:
                for col in where.find_all(exp.Column):
                    if col.name:
                        local_filtered.add(col.name.lower())
            for join in select.args.get("joins") or []:
                on_clause = join.args.get("on")
                if on_clause is not None:
                    for col in on_clause.find_all(exp.Column):
                        if col.name:
                            local_filtered.add(col.name.lower())

            for tbl in physical_tables:
                if tbl in reported_tables:
                    continue
                meta = ctx.catalog.lookup(tbl)
                if meta is None or not meta.normalized_partition_column:
                    continue
                if meta.size_gb < min_gb and not meta.require_partition_filter:
                    continue

                part_col = meta.normalized_partition_column
                # Check local scope first, then global (for outer CTE predicate pushdown)
                if part_col in local_filtered or part_col in filtered_columns_global:
                    continue

                reported_tables.add(tbl)
                line = ctx.parsed.find_line(meta.name, fallback_keywords=(tbl.split(".")[-1], "from"))
                findings.append(
                    ctx.make_finding(
                        self.rule_id,
                        self.rule_name,
                        message=(
                            f"Table `{meta.name}` ({_format_size(meta.size_gb)}) is partitioned by "
                            f"`{meta.partition_column}`, but no filter on `{meta.partition_column}` was found."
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

    rule_id = "BQ003"
    rule_name = "non-sargable-predicate"
    description = "Avoid wrapping partition or cluster columns in functions, casts, or math inside filters."

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb
        seen_keys: set[tuple[str, str]] = set()

        for select in ctx.expression.find_all(exp.Select):
            alias_map, physical_tables = get_select_table_aliases(select, cte_names)
            if not physical_tables:
                continue

            predicate_roots: list[exp.Expression] = []
            where = select.args.get("where")
            if where is not None:
                predicate_roots.append(where)
            for join in select.args.get("joins") or []:
                on_clause = join.args.get("on")
                if on_clause is not None:
                    predicate_roots.append(on_clause)

            for root in predicate_roots:
                for comp in root.find_all(*_BINARY_PREDICATE_TYPES):
                    # Check both sides (e.g., `EXTRACT(YEAR FROM ts) = 2026` or `2026 = EXTRACT(...)`)
                    for side, other in ((comp.this, comp.expression), (comp.expression, comp.this)):
                        if not isinstance(side, _NON_SARGABLE_EXPR_TYPES):
                            continue
                        wrapped_cols = list(side.find_all(exp.Column))
                        if not wrapped_cols:
                            continue

                        for col in wrapped_cols:
                            col_name = col.name
                            if not col_name:
                                continue
                            resolved_tbl = _resolve_column_table(col, alias_map, physical_tables)
                            meta = ctx.catalog.lookup(resolved_tbl) if resolved_tbl else None

                            # Metadata-aware false-positive filtering
                            is_partition = False
                            is_cluster = False
                            severity_override: Severity | None = None

                            if meta is not None:
                                if meta.size_gb < min_gb and not meta.require_partition_filter:
                                    continue
                                is_partition = meta.normalized_partition_column == col_name.lower()
                                is_cluster = col_name.lower() in meta.normalized_cluster_columns
                                if not (is_partition or is_cluster):
                                    # Column is neither partitioned nor clustered on a known table -> skip!
                                    continue
                                if is_cluster and not is_partition:
                                    severity_override = Severity.WARNING
                            else:
                                # No metadata: only flag date/time wrappers/casts on likely partition columns
                                if not _is_likely_partition_name(col_name):
                                    continue
                                severity_override = Severity.WARNING

                            dialect = ctx.config.dialect
                            engine_name = _dialect_label(dialect)
                            comp_sql = comp.sql(dialect=dialect)
                            dedup_key = (col_name.lower(), comp_sql)
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)

                            col_sql = col.sql(dialect=dialect)
                            role_label = (
                                "partition column"
                                if is_partition
                                else ("clustered column" if is_cluster else "likely partition column")
                            )
                            table_label = meta.name if meta else resolved_tbl
                            line = ctx.parsed.find_line(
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
                                    severity_override=severity_override,
                                    line=line,
                                    table=table_label,
                                    column=col_name,
                                    snippet=comp_sql,
                                )
                            )

        return findings


class CrossJoinRiskRule(BaseRule):
    """BQ004: Flag CROSS JOIN and implicit comma joins (while allowing idiomatic UNNEST)."""

    rule_id = "BQ004"
    rule_name = "cross-join-risk"
    description = "Avoid accidental CROSS JOIN or comma joins between tables (UNNEST is allowed)."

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

            line = ctx.parsed.find_line(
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

    rule_id = "BQ005"
    rule_name = "order-by-without-limit-in-cte"
    description = "Avoid ORDER BY without LIMIT inside CTEs or subqueries (wasted distributed sort)."

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []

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
                order_sql = order_clause.sql(dialect="bigquery")
                line = ctx.parsed.find_line(order_sql, fallback_keywords=("order by",))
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

    rule_id = "BQ006"
    rule_name = "union-distinct-cost"
    description = "Prefer UNION ALL over UNION DISTINCT unless deduplication is required."

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        dialect = ctx.config.dialect
        union_label = "UNION DISTINCT" if dialect == "bigquery" else "UNION"

        for union in ctx.expression.find_all(exp.Union):
            if union.args.get("distinct", True):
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

    rule_id = "BQ007"
    rule_name = "leading-wildcard-like"
    description = "Avoid leading wildcard LIKE '%...' patterns on clustered columns."

    def check(self, ctx: RuleContext) -> list[Finding]:
        findings: list[Finding] = []
        cte_names = get_cte_names(ctx.expression)
        min_gb = ctx.config.min_table_size_gb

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

                resolved_tbl = _resolve_column_table(col, alias_map, physical_tables)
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

                like_sql = like_expr.sql(dialect="bigquery")
                line = ctx.parsed.find_line(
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


ALL_RULES: list[BaseRule] = [
    NoSelectStarRule(),
    MissingPartitionFilterRule(),
    NonSargablePredicateRule(),
    CrossJoinRiskRule(),
    OrderByWithoutLimitInCTERule(),
    UnionDistinctRule(),
    LeadingWildcardLikeRule(),
]
