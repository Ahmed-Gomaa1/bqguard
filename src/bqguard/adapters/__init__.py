"""Warehouse adapter registry for BigQuery, Snowflake, and Databricks SQL."""

from __future__ import annotations

from bqguard.adapters.base import ExplainPruningReport, WarehouseAdapter
from bqguard.adapters.bigquery import BigQueryAdapter
from bqguard.adapters.databricks import (
    DatabricksAdapter,
    DeltaHealthReport,
    parse_databricks_describe_detail,
)
from bqguard.adapters.snowflake import SnowflakeAdapter, parse_snowflake_explain

ADAPTERS: dict[str, WarehouseAdapter] = {
    "bigquery": BigQueryAdapter(),
    "snowflake": SnowflakeAdapter(),
    "databricks": DatabricksAdapter(),
}


def get_adapter(dialect: str) -> WarehouseAdapter:
    """Return the registered WarehouseAdapter for a SQL dialect (defaults to BigQuery)."""
    return ADAPTERS.get(dialect.strip().lower(), ADAPTERS["bigquery"])


__all__ = [
    "ADAPTERS",
    "BigQueryAdapter",
    "DatabricksAdapter",
    "DeltaHealthReport",
    "ExplainPruningReport",
    "SnowflakeAdapter",
    "WarehouseAdapter",
    "get_adapter",
    "parse_databricks_describe_detail",
    "parse_snowflake_explain",
]
