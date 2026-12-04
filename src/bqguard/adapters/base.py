"""Base Warehouse Adapter interface and shared models."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel, Field

from bqguard.models import Finding, TableMetadata

SupportedDialect = Literal["bigquery", "snowflake", "databricks"]


class ExplainPruningReport(BaseModel):
    """Partition/micro-partition pruning metrics parsed from a warehouse EXPLAIN plan."""

    dialect: str
    partitions_assigned: int = Field(ge=0)
    partitions_total: int = Field(ge=0)
    bytes_assigned: int | None = None
    pruned_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    pruning_warning: str | None = None

    @property
    def scanned_pct(self) -> float:
        if self.partitions_total <= 0:
            return 0.0
        return round((self.partitions_assigned / self.partitions_total) * 100.0, 2)


class WarehouseAdapter(ABC):
    """Abstract adapter encapsulating warehouse-specific cost, pruning, and metadata logic."""

    dialect: SupportedDialect
    display_name: str
    default_price_per_tb_usd: float = 6.25
    supports_live_dry_run: bool = False
    allowed_cross_join_keywords: tuple[str, ...] = ()

    def gb_to_usd(self, gb: float, price_per_tb_usd: float | None = None) -> float:
        rate = price_per_tb_usd if price_per_tb_usd is not None else self.default_price_per_tb_usd
        return round((max(0.0, gb) / 1024.0) * rate, 4)

    def estimate_finding_cost(
        self,
        finding: Finding,
        meta: TableMetadata,
        price_per_tb_usd: float | None = None,
    ) -> tuple[float, float] | None:
        """Return (before_usd, after_usd) for a static finding, or None if not estimable."""
        if meta.size_gb <= 0:
            return None

        before_gb: float | None = None
        after_gb: float | None = None

        if finding.rule_id in ("BQ002", "BQ003", "BQ009"):
            before_gb = meta.size_gb
            after_gb = round(meta.size_gb / 30.0, 4)
        elif finding.rule_id == "BQ001":
            col_total = sum(meta.column_sizes_gb.values()) if meta.column_sizes_gb else 0.0
            before_gb = max(meta.size_gb, col_total)
            after_gb = round(before_gb * (0.25 if col_total > 0 else 0.50), 4)
        elif finding.rule_id == "BQ011":
            before_gb = meta.size_gb * 2.0
            after_gb = meta.size_gb

        if before_gb is None or after_gb is None:
            return None
        return (
            self.gb_to_usd(before_gb, price_per_tb_usd),
            self.gb_to_usd(after_gb, price_per_tb_usd),
        )

    @abstractmethod
    def sync_metadata_sql(self, dataset: str) -> str:
        """Return a read-only SQL query to export table metadata for this warehouse."""

    def analyze_explain(self, explain_text: str) -> ExplainPruningReport | None:
        """Parse warehouse EXPLAIN output for partition pruning efficiency (if supported)."""
        return None
