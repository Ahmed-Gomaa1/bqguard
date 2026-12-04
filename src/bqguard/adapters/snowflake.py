"""Snowflake warehouse adapter with EXPLAIN micro-partition pruning analysis."""

from __future__ import annotations

import json
import re

from bqguard.adapters.base import ExplainPruningReport, WarehouseAdapter
from bqguard.loaders.metadata_loader import generate_metadata_sync_sql

_ASSIGNED_RE = re.compile(r"partitionsAssigned\s*[=:|]\s*(\d+)", re.IGNORECASE)
_TOTAL_RE = re.compile(r"partitionsTotal\s*[=:|]\s*(\d+)", re.IGNORECASE)
_BYTES_RE = re.compile(r"bytesAssigned\s*[=:|]\s*(\d+)", re.IGNORECASE)
_TABULAR_ROW_RE = re.compile(
    r"\bGlobalStats\b.*?partitionsTotal\s*=\s*(\d+).*?partitionsAssigned\s*=\s*(\d+)",
    re.IGNORECASE | re.DOTALL,
)


def parse_snowflake_explain(explain_text: str) -> ExplainPruningReport | None:
    """Parse Snowflake `EXPLAIN USING JSON` or `EXPLAIN USING TEXT/TABULAR` pruning stats."""
    text = explain_text.strip()
    if not text:
        return None

    assigned: int | None = None
    total: int | None = None
    bytes_assigned: int | None = None

    # 1. Try JSON format (EXPLAIN USING JSON ...)
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list) and parsed:
                parsed = parsed[0]
            if isinstance(parsed, dict):
                stats = parsed.get("GlobalStats") or parsed.get("globalStats") or parsed
                if isinstance(stats, dict) and "partitionsTotal" in stats and "partitionsAssigned" in stats:
                    total = int(stats["partitionsTotal"])
                    assigned = int(stats["partitionsAssigned"])
                    if "bytesAssigned" in stats and stats["bytesAssigned"] is not None:
                        bytes_assigned = int(stats["bytesAssigned"])
        except (ValueError, TypeError, KeyError):
            pass

    # 2. Fallback to TEXT / TABULAR format
    if assigned is None or total is None:
        m_assigned = _ASSIGNED_RE.search(text)
        m_total = _TOTAL_RE.search(text)
        if m_assigned and m_total:
            assigned = int(m_assigned.group(1))
            total = int(m_total.group(1))
        else:
            m_row = _TABULAR_ROW_RE.search(text)
            if m_row:
                total = int(m_row.group(1))
                assigned = int(m_row.group(2))

        m_bytes = _BYTES_RE.search(text)
        if m_bytes and bytes_assigned is None:
            bytes_assigned = int(m_bytes.group(1))

    if assigned is None or total is None or total < 0 or assigned < 0:
        return None

    pruned_ratio = 0.0
    if total > 0:
        pruned_ratio = round(max(0.0, min(1.0, 1.0 - (assigned / total))), 4)

    warning: str | None = None
    if total >= 10 and (assigned / total) >= 0.80:
        scanned_pct = round((assigned / total) * 100.0, 1)
        warning = (
            f"Poor Snowflake micro-partition pruning: {assigned}/{total} partitions scanned "
            f"({scanned_pct}% — only {round(pruned_ratio * 100.0, 1)}% pruned). "
            f"Check clustering keys and SARGable WHERE filters."
        )

    return ExplainPruningReport(
        dialect="snowflake",
        partitions_assigned=assigned,
        partitions_total=total,
        bytes_assigned=bytes_assigned,
        pruned_ratio=pruned_ratio,
        pruning_warning=warning,
    )


class SnowflakeAdapter(WarehouseAdapter):
    """Snowflake-specific cost, EXPLAIN pruning, and metadata adapter."""

    dialect = "snowflake"
    display_name = "Snowflake"
    default_price_per_tb_usd = 4.00
    supports_live_dry_run = False
    allowed_cross_join_keywords = ("LATERAL FLATTEN", "FLATTEN")

    def sync_metadata_sql(self, dataset: str) -> str:
        return generate_metadata_sync_sql(dataset, dialect="snowflake")

    def analyze_explain(self, explain_text: str) -> ExplainPruningReport | None:
        return parse_snowflake_explain(explain_text)
