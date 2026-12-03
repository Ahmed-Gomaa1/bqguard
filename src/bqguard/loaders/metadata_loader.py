"""Offline metadata snapshot loader and INFORMATION_SCHEMA sync SQL generator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import yaml

from bqguard.models import MetadataCatalog, TableMetadata


def parse_metadata_document(data: Any) -> MetadataCatalog:
    """Parse a decoded YAML/JSON metadata structure into a MetadataCatalog.

    Supported shapes:
      1. {"tables": [{"name": "proj.ds.tbl", "size_gb": 4500, ...}, ...]}
      2. {"tables": {"proj.ds.tbl": {"size_gb": 4500, ...}}}
      3. [{"name": "proj.ds.tbl", "size_gb": 4500, ...}]
    """
    catalog = MetadataCatalog()
    if data is None:
        return catalog

    if isinstance(data, dict):
        if data.get("generated_at") is not None:
            catalog.generated_at = str(data["generated_at"])
        tables_node = data["tables"] if "tables" in data else data
    else:
        tables_node = data

    if isinstance(tables_node, list):
        for item in tables_node:
            if not isinstance(item, dict) or "name" not in item:
                continue
            catalog.add(TableMetadata.model_validate(item))
    elif isinstance(tables_node, dict):
        for table_name, attrs in tables_node.items():
            attrs_dict = dict(attrs) if isinstance(attrs, dict) else {}
            attrs_dict.setdefault("name", str(table_name))
            catalog.add(TableMetadata.model_validate(attrs_dict))
    else:
        raise ValueError("Unsupported metadata structure: expected a list or mapping.")

    return catalog


def load_metadata_text(text: str, fmt: Literal["yaml", "json"] = "yaml") -> MetadataCatalog:
    """Parse table metadata from a YAML or JSON string."""
    if not text or not text.strip():
        return MetadataCatalog()
    data: Any = json.loads(text) if fmt == "json" else yaml.safe_load(text)
    return parse_metadata_document(data)


def load_metadata_file(path: str | Path) -> MetadataCatalog:
    """Load table metadata from a YAML or JSON snapshot file."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Metadata file not found: {file_path}")

    raw_text = file_path.read_text(encoding="utf-8")
    fmt: Literal["yaml", "json"] = "json" if file_path.suffix.lower() == ".json" else "yaml"
    try:
        return load_metadata_text(raw_text, fmt=fmt)
    except ValueError as exc:
        raise ValueError(f"Unsupported metadata structure in {file_path}") from exc


def generate_metadata_sync_sql(project_dataset: str, dialect: str = "bigquery") -> str:
    """Generate a safe, read-only INFORMATION_SCHEMA query for the chosen dialect.

    Teams can run this once a night (via scheduled query or CI) to refresh
    their offline metadata.yaml without exposing table rows or production
    credentials to Pull Request CI runners.
    """
    cleaned = project_dataset.strip().strip("`").strip('"')
    d = dialect.lower()

    if d == "snowflake":
        parts = cleaned.split(".")
        db = parts[0]
        schema_filter = f"  AND TABLE_SCHEMA = '{parts[1].upper()}'\n" if len(parts) > 1 else ""
        return f"""-- Snowflake read-only metadata sync query (zero row data / zero PII)
SELECT
  LOWER(CONCAT(table_catalog, '.', table_schema, '.', table_name)) AS name,
  ROUND(bytes / POWER(1024, 3), 4) AS size_gb,
  row_count,
  -- Parse clustering_key (e.g. 'LINEAR(event_date, country_code)') into cluster_columns in metadata.yaml
  clustering_key
FROM {db}.INFORMATION_SCHEMA.TABLES
WHERE table_type = 'BASE TABLE'
{schema_filter}ORDER BY bytes DESC;
"""

    if d == "databricks":
        parts = cleaned.split(".")
        catalog = parts[0]
        schema_filter = f"  AND table_schema = '{parts[1]}'\n" if len(parts) > 1 else ""
        return f"""-- Databricks Unity Catalog read-only metadata discovery query (zero row data / zero PII)
-- Note: Pair with DESCRIBE DETAIL <table_name> for sizeInBytes & partitionColumns/clusteringColumns.
SELECT
  CONCAT(table_catalog, '.', table_schema, '.', table_name) AS name,
  table_type,
  data_source_format,
  comment AS description
FROM {catalog}.information_schema.tables
WHERE table_type IN ('MANAGED', 'EXTERNAL')
{schema_filter}ORDER BY table_schema, table_name;
"""

    return f"""-- Run this read-only query in BigQuery and save/convert the result into metadata.yaml
-- Zero row data or PII is ever exported — only table sizes and partition/cluster keys.
WITH storage AS (
  SELECT
    CONCAT(table_catalog, '.', table_schema, '.', table_name) AS name,
    ROUND(total_logical_bytes / POW(1024, 3), 4) AS size_gb,
    total_rows AS row_count
  FROM `{cleaned}.INFORMATION_SCHEMA.TABLE_STORAGE`
),
cols AS (
  SELECT
    CONCAT(table_catalog, '.', table_schema, '.', table_name) AS name,
    MAX(IF(is_partitioning_column = 'YES', column_name, NULL)) AS partition_column,
    ARRAY_AGG(
      IF(clustering_ordinal_position IS NOT NULL, column_name, NULL)
      IGNORE NULLS
      ORDER BY clustering_ordinal_position
    ) AS cluster_columns
  FROM `{cleaned}.INFORMATION_SCHEMA.COLUMNS`
  WHERE is_partitioning_column = 'YES' OR clustering_ordinal_position IS NOT NULL
  GROUP BY 1
),
opts AS (
  SELECT
    CONCAT(table_catalog, '.', table_schema, '.', table_name) AS name,
    LOGICAL_OR(
      option_name = 'require_partition_filter' AND LOWER(option_value) = 'true'
    ) AS require_partition_filter
  FROM `{cleaned}.INFORMATION_SCHEMA.TABLE_OPTIONS`
  GROUP BY 1
)
SELECT
  s.name,
  COALESCE(s.size_gb, 0) AS size_gb,
  s.row_count,
  c.partition_column,
  IFNULL(c.cluster_columns, []) AS cluster_columns,
  COALESCE(o.require_partition_filter, FALSE) AS require_partition_filter
FROM storage s
LEFT JOIN cols c USING (name)
LEFT JOIN opts o USING (name)
ORDER BY s.size_gb DESC;
"""
