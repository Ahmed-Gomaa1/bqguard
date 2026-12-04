"""Databricks SQL warehouse adapter."""

from __future__ import annotations

from bqguard.adapters.base import WarehouseAdapter
from bqguard.loaders.metadata_loader import generate_metadata_sync_sql


class DatabricksAdapter(WarehouseAdapter):
    """Databricks SQL-specific cost, pruning, and metadata adapter."""

    dialect = "databricks"
    display_name = "Databricks SQL"
    default_price_per_tb_usd = 3.50
    supports_live_dry_run = False
    allowed_cross_join_keywords = ("LATERAL VIEW", "EXPLODE")

    def sync_metadata_sql(self, dataset: str) -> str:
        return generate_metadata_sync_sql(dataset, dialect="databricks")
