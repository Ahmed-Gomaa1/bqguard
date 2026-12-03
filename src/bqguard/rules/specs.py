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
)

SPECS_BY_ID: dict[str, RuleSpec] = {spec.id: spec for spec in RULE_SPECS}
