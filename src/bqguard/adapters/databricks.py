"""Databricks SQL & Delta Lake warehouse adapter with DESCRIBE DETAIL health analysis."""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, Field

from bqguard.adapters.base import WarehouseAdapter
from bqguard.loaders.metadata_loader import generate_metadata_sync_sql

_NUM_FILES_RE = re.compile(r"numFiles\s*[=:|]\s*(\d+)", re.IGNORECASE)
_SIZE_BYTES_RE = re.compile(r"sizeInBytes\s*[=:|]\s*(\d+)", re.IGNORECASE)
_FORMAT_RE = re.compile(r"format\s*[=:|]\s*([a-zA-Z0-9_]+)", re.IGNORECASE)
_NAME_RE = re.compile(r"name\s*[=:|]\s*([a-zA-Z0-9_.\-`]+)", re.IGNORECASE)


class DeltaHealthReport(BaseModel):
    """Delta Lake storage & file-skipping health parsed from `DESCRIBE DETAIL <table>`."""

    table_name: str | None = None
    format: str = "delta"
    num_files: int = Field(ge=0)
    size_in_bytes: int = Field(ge=0)
    size_gb: float = Field(default=0.0, ge=0.0)
    avg_file_size_mb: float = Field(default=0.0, ge=0.0)
    partition_columns: list[str] = Field(default_factory=list)
    clustering_columns: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _parse_str_list(val: object) -> list[str]:
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    if isinstance(val, str):
        cleaned = val.strip().strip("[]")
        if not cleaned:
            return []
        return [p.strip().strip("'\"") for p in cleaned.split(",") if p.strip().strip("'\"")]
    return []


def parse_databricks_describe_detail(detail_text: str) -> DeltaHealthReport | None:
    """Parse Databricks `DESCRIBE DETAIL <table>` (JSON or key-value text) for Delta health issues."""
    text = detail_text.strip()
    if not text:
        return None

    table_name: str | None = None
    fmt = "delta"
    num_files: int | None = None
    size_in_bytes: int | None = None
    partition_cols: list[str] = []
    clustering_cols: list[str] = []

    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list) and parsed:
                parsed = parsed[0]
            if isinstance(parsed, dict):
                lower_map = {str(k).lower(): v for k, v in parsed.items()}
                if "numfiles" in lower_map and "sizeinbytes" in lower_map:
                    num_files = int(lower_map["numfiles"])
                    size_in_bytes = int(lower_map["sizeinbytes"])
                    if lower_map.get("name"):
                        table_name = str(lower_map["name"])
                    if lower_map.get("format"):
                        fmt = str(lower_map["format"]).lower()
                    partition_cols = _parse_str_list(lower_map.get("partitioncolumns"))
                    clustering_cols = _parse_str_list(lower_map.get("clusteringcolumns"))
        except (ValueError, TypeError):
            pass

    if num_files is None or size_in_bytes is None:
        m_files = _NUM_FILES_RE.search(text)
        m_bytes = _SIZE_BYTES_RE.search(text)
        if m_files and m_bytes:
            num_files = int(m_files.group(1))
            size_in_bytes = int(m_bytes.group(1))
            m_fmt = _FORMAT_RE.search(text)
            if m_fmt:
                fmt = m_fmt.group(1).lower()
            m_name = _NAME_RE.search(text)
            if m_name:
                table_name = m_name.group(1).strip("`")
            m_part = re.search(r"partitionColumns\s*[=:|]\s*(\[[^\]]*\])", text, re.IGNORECASE)
            if m_part:
                partition_cols = _parse_str_list(m_part.group(1))
            m_clust = re.search(r"clusteringColumns\s*[=:|]\s*(\[[^\]]*\])", text, re.IGNORECASE)
            if m_clust:
                clustering_cols = _parse_str_list(m_clust.group(1))

    if num_files is None or size_in_bytes is None or num_files < 0 or size_in_bytes < 0:
        return None

    size_gb = round(size_in_bytes / (1024**3), 4)
    avg_mb = round((size_in_bytes / num_files) / (1024**2), 2) if num_files > 0 else 0.0

    warnings: list[str] = []
    tbl_label = table_name or "Delta table"

    # 1. Small Files Problem: >= 100 files and avg file size < 32 MB
    if num_files >= 100 and avg_mb < 32.0:
        warnings.append(
            f"Small files problem on `{tbl_label}`: {num_files:,} files averaging {avg_mb:.1f} MB "
            f"(< 32 MB target). Run `OPTIMIZE {table_name or '<table>'}` or enable Auto Compaction."
        )

    # 2. Missing Liquid Clustering / Partitioning / Z-Order on large Delta table (>= 10 GB)
    if size_gb >= 10.0 and not partition_cols and not clustering_cols:
        warnings.append(
            f"Large unclustered Delta table `{tbl_label}` ({size_gb:,.1f} GB) has no `clusteringColumns` "
            f"or `partitionColumns` — data skipping will degrade. Enable Liquid Clustering "
            f"(`ALTER TABLE {table_name or '<table>'} CLUSTER BY (...)`) or `OPTIMIZE ... ZORDER BY`."
        )

    return DeltaHealthReport(
        table_name=table_name,
        format=fmt,
        num_files=num_files,
        size_in_bytes=size_in_bytes,
        size_gb=size_gb,
        avg_file_size_mb=avg_mb,
        partition_columns=partition_cols,
        clustering_columns=clustering_cols,
        warnings=warnings,
    )


class DatabricksAdapter(WarehouseAdapter):
    """Databricks SQL & Delta Lake cost, file-skipping, and metadata adapter."""

    dialect = "databricks"
    display_name = "Databricks SQL"
    default_price_per_tb_usd = 3.50
    supports_live_dry_run = False
    allowed_cross_join_keywords = ("LATERAL VIEW", "EXPLODE")

    def sync_metadata_sql(self, dataset: str) -> str:
        return generate_metadata_sync_sql(dataset, dialect="databricks")

    def analyze_describe_detail(self, detail_text: str) -> DeltaHealthReport | None:
        return parse_databricks_describe_detail(detail_text)
