"""Core data models for bqguard."""

from __future__ import annotations

from datetime import date, datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class Severity(str, Enum):
    """Severity levels for rule findings."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    OFF = "off"


class TableMetadata(BaseModel):
    """Metadata describing a BigQuery table without exposing any table rows/PII."""

    name: str
    size_gb: float = Field(default=0.0, ge=0.0)
    row_count: int | None = None
    partition_column: str | None = None
    partition_type: str | None = None
    partition_data_type: str | None = None
    cluster_columns: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    column_sizes_gb: dict[str, float] = Field(default_factory=dict)
    require_partition_filter: bool = False
    description: str | None = None

    @property
    def normalized_name(self) -> str:
        return normalize_table_name(self.name)

    @property
    def normalized_partition_column(self) -> str | None:
        return self.partition_column.lower() if self.partition_column else None

    @property
    def normalized_partition_data_type(self) -> str | None:
        if not self.partition_data_type:
            return None
        val = self.partition_data_type.strip().upper()
        if val in ("DATE", "DATETIME", "TIMESTAMP"):
            return val
        return None

    @property
    def normalized_cluster_columns(self) -> set[str]:
        return {col.lower() for col in self.cluster_columns}


def normalize_table_name(name: str) -> str:
    """Normalize a BigQuery table identifier (strip backticks/quotes and lowercase)."""
    cleaned = name.strip().replace("`", "").replace('"', "").lower()
    parts = [p.strip() for p in cleaned.split(".") if p.strip()]
    return ".".join(parts)


class MetadataCatalog(BaseModel):
    """In-memory catalog of table metadata with smart 1/2/3-part name lookup."""

    tables: dict[str, TableMetadata] = Field(default_factory=dict)
    generated_at: str | None = None

    def add(self, table: TableMetadata) -> None:
        self.tables[table.normalized_name] = table

    def age_days(self, now: datetime | None = None) -> int | None:
        """Return integer age in days since `generated_at`, or None if unset/unparseable."""
        if not self.generated_at:
            return None
        raw = str(self.generated_at).strip()
        if not raw:
            return None
        ref_now = now or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        try:
            if len(raw) == 10:
                parsed_date = date.fromisoformat(raw)
                parsed_dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=timezone.utc)
            else:
                normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
                parsed_dt = datetime.fromisoformat(normalized)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
            delta = ref_now - parsed_dt
            return max(0, delta.days)
        except ValueError:
            return None

    def merge(self, other: MetadataCatalog) -> None:
        if not self.generated_at and other.generated_at:
            self.generated_at = other.generated_at
        for key, meta in other.tables.items():
            if key not in self.tables:
                self.tables[key] = meta
            else:
                existing = self.tables[key]
                # Enrich missing fields without clobbering richer snapshot values
                self.tables[key] = TableMetadata(
                    name=existing.name,
                    size_gb=existing.size_gb if existing.size_gb > 0 else meta.size_gb,
                    row_count=existing.row_count if existing.row_count is not None else meta.row_count,
                    partition_column=existing.partition_column or meta.partition_column,
                    partition_type=existing.partition_type or meta.partition_type,
                    partition_data_type=existing.partition_data_type or meta.partition_data_type,
                    cluster_columns=existing.cluster_columns or meta.cluster_columns,
                    columns=existing.columns or meta.columns,
                    column_sizes_gb=existing.column_sizes_gb or meta.column_sizes_gb,
                    require_partition_filter=(
                        existing.require_partition_filter or meta.require_partition_filter
                    ),
                    description=existing.description or meta.description,
                )

    def lookup(self, table_name: str) -> TableMetadata | None:
        """Look up metadata by exact name, then by unambiguous dataset.table or table suffix."""
        norm = normalize_table_name(table_name)
        if not norm:
            return None
        if norm in self.tables:
            return self.tables[norm]

        # Try matching suffix (e.g., `dataset.table` against `project.dataset.table`)
        suffix_dot = f".{norm}"
        matches = [meta for key, meta in self.tables.items() if key.endswith(suffix_dot)]
        if len(matches) == 1:
            return matches[0]

        # Reverse suffix: query has `project.dataset.table`, catalog has `dataset.table`
        reverse_matches = [
            meta for key, meta in self.tables.items() if norm.endswith(f".{key}")
        ]
        if len(reverse_matches) == 1:
            return reverse_matches[0]

        return None

    def __len__(self) -> int:
        return len(self.tables)


class QueryTarget(BaseModel):
    """A single SQL query to be analyzed (raw SQL file or compiled dbt model)."""

    source_path: str
    sql: str
    model_name: str | None = None
    source_type: Literal["sql", "dbt"] = "sql"
    dbt_materialized: str | None = None
    raw_code: str | None = None


class Finding(BaseModel):
    """A single cost or performance rule violation."""

    rule_id: str
    rule_name: str
    severity: Severity
    message: str
    suggestion: str
    source_path: str
    line: int | None = None
    table: str | None = None
    column: str | None = None
    snippet: str | None = None
    confidence: Literal["high", "medium", "low"] = "high"
    historical_cost_usd: float | None = None
    estimated_cost_before_usd: float | None = None
    estimated_cost_after_usd: float | None = None
    estimated_savings_per_run_usd: float | None = None


class CostEstimate(BaseModel):
    """Cost estimate returned by BigQuery Dry Run API."""

    bytes_processed: int = 0
    gb_processed: float = 0.0
    tb_processed: float = 0.0
    estimated_cost_usd: float = 0.0
    cache_hit: bool = False
    referenced_tables: list[str] = Field(default_factory=list)
    error: str | None = None


class CostDiff(BaseModel):
    """Comparison of estimated per-run query cost between a git base ref and current PR."""

    base_ref: str
    base_estimated_cost_usd: float = 0.0
    head_estimated_cost_usd: float = 0.0
    delta_usd: float = 0.0
    delta_pct: float | None = None


class QueryReport(BaseModel):
    """Analysis result for a single QueryTarget."""

    target: QueryTarget
    findings: list[Finding] = Field(default_factory=list)
    cost_estimate: CostEstimate | None = None
    cost_diff: CostDiff | None = None
    parse_error: str | None = None
    inline_ignored_count: int = 0
    inline_ignored_rules: list[str] = Field(default_factory=list)
    suggested_fix_sql: str | None = None
    suggested_fix_diff: str | None = None
    suggested_fix_changes: list[str] = Field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == Severity.ERROR)

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == Severity.WARNING)

    @property
    def estimated_savings_per_run_usd(self) -> float:
        """Conservative per-query savings estimate (deduplicated per table to avoid double counting)."""
        by_table: dict[str, float] = {}
        for f in self.findings:
            if f.estimated_savings_per_run_usd and f.estimated_savings_per_run_usd > 0:
                key = (f.table or f.rule_id).lower()
                by_table[key] = max(by_table.get(key, 0.0), f.estimated_savings_per_run_usd)
        return round(sum(by_table.values()), 4)


class AnalysisSummary(BaseModel):
    """Aggregated analysis report across all inspected queries."""

    reports: list[QueryReport] = Field(default_factory=list)
    fail_on: Literal["error", "warning"] = "error"
    metadata_warning: str | None = None
    metadata_age_days: int | None = None
    metadata_generated_at: str | None = None
    baseline_suppressed_count: int = 0
    runs_per_month: int = 30
    pr_cost_diff: CostDiff | None = None
    pr_budget_exceeded_error: str | None = None
    zero_config_mode: bool = False
    auto_detected_dbt_dir: str | None = None

    @property
    def total_estimated_savings_per_run_usd(self) -> float:
        return round(sum(r.estimated_savings_per_run_usd for r in self.reports), 4)

    @property
    def total_estimated_monthly_savings_usd(self) -> float:
        return round(self.total_estimated_savings_per_run_usd * self.runs_per_month, 2)

    @property
    def total_inline_ignored(self) -> int:
        return sum(r.inline_ignored_count for r in self.reports)

    @property
    def total_queries(self) -> int:
        return len(self.reports)

    @property
    def total_errors(self) -> int:
        return sum(r.error_count for r in self.reports) + sum(
            1 for r in self.reports if r.parse_error is not None
        )

    @property
    def total_warnings(self) -> int:
        return sum(r.warning_count for r in self.reports)

    @property
    def total_estimated_cost_usd(self) -> float:
        return round(
            sum(
                r.cost_estimate.estimated_cost_usd
                for r in self.reports
                if r.cost_estimate and not r.cost_estimate.error
            ),
            4,
        )

    @property
    def total_gb_processed(self) -> float:
        return round(
            sum(
                r.cost_estimate.gb_processed
                for r in self.reports
                if r.cost_estimate and not r.cost_estimate.error
            ),
            4,
        )

    @property
    def passed(self) -> bool:
        if self.pr_budget_exceeded_error is not None:
            return False
        if self.fail_on == "warning":
            return self.total_errors == 0 and self.total_warnings == 0
        return self.total_errors == 0
