"""Single source of truth for built-in bqguard rule metadata."""

from __future__ import annotations

from dataclasses import dataclass

from bqguard.models import Severity


@dataclass(frozen=True)
class RuleSpec:
    """Metadata specification for a bqguard analysis rule."""

    id: str
    name: str
    description: str
    default_severity: Severity
    autofix: bool = False


RULE_SPECS: tuple[RuleSpec, ...] = (
    RuleSpec(
        id="BQ001",
        name="no-select-star",
        description="Avoid SELECT * on large columnar tables in BigQuery.",
        default_severity=Severity.ERROR,
    ),
    RuleSpec(
        id="BQ002",
        name="missing-partition-filter",
        description="Require a filter on the partition column of large partitioned tables.",
        default_severity=Severity.ERROR,
    ),
    RuleSpec(
        id="BQ003",
        name="non-sargable-predicate",
        description="Avoid wrapping partition or cluster columns in functions, casts, or math inside filters.",
        default_severity=Severity.ERROR,
        autofix=True,
    ),
    RuleSpec(
        id="BQ004",
        name="cross-join-risk",
        description="Avoid accidental CROSS JOIN or comma joins between tables (UNNEST is allowed).",
        default_severity=Severity.ERROR,
    ),
    RuleSpec(
        id="BQ005",
        name="order-by-without-limit-in-cte",
        description="Avoid ORDER BY without LIMIT inside CTEs or subqueries (wasted distributed sort).",
        default_severity=Severity.WARNING,
        autofix=True,
    ),
    RuleSpec(
        id="BQ006",
        name="union-distinct-cost",
        description="Prefer UNION ALL over UNION DISTINCT unless deduplication is required.",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ007",
        name="leading-wildcard-like",
        description="Avoid leading wildcard LIKE '%...' patterns on clustered columns.",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ008",
        name="cost-threshold-exceeded",
        description="Flag queries whose BigQuery Dry Run cost/bytes exceed configured limits.",
        default_severity=Severity.ERROR,
    ),
    RuleSpec(
        id="BQ009",
        name="limit-does-not-reduce-scan",
        description="Warn when LIMIT is used on a large table without a WHERE/partition filter (LIMIT does not reduce bytes billed in BigQuery).",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ010",
        name="dbt-incremental-missing-guard",
        description="Flag dbt incremental models that do not guard source scans with is_incremental().",
        default_severity=Severity.ERROR,
    ),
    RuleSpec(
        id="BQ011",
        name="repeated-cte-scan",
        description="Warn when a CTE reading a large table is referenced multiple times (BigQuery may re-evaluate it per reference).",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ012",
        name="unnecessary-select-distinct",
        description="Warn on redundant SELECT DISTINCT with GROUP BY or expensive SELECT DISTINCT * on large tables.",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ013",
        name="unclustered-or-mismatched-join",
        description="Warn on type-cast/function-wrapped JOIN keys or large-table JOINs that bypass cluster keys.",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ014",
        name="repeated-subquery-scan",
        description="Warn when an identical subquery reading a large table is duplicated multiple times in one query.",
        default_severity=Severity.WARNING,
    ),
    RuleSpec(
        id="BQ015",
        name="dbt-hardcoded-full-refresh",
        description="Flag dbt models that hardcode full_refresh=true inside config(...), silently forcing full rebuilds.",
        default_severity=Severity.ERROR,
    ),
)

SPECS_BY_ID: dict[str, RuleSpec] = {spec.id: spec for spec in RULE_SPECS}
