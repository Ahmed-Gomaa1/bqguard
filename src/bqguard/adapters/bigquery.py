"""BigQuery warehouse adapter."""

from __future__ import annotations

from bqguard.adapters.base import WarehouseAdapter
from bqguard.loaders.metadata_loader import generate_metadata_sync_sql


class BigQueryAdapter(WarehouseAdapter):
    """BigQuery-specific cost, pruning, and metadata adapter."""

    dialect = "bigquery"
    display_name = "BigQuery"
    default_price_per_tb_usd = 6.25
    supports_live_dry_run = True
    allowed_cross_join_keywords = ("UNNEST",)

    def sync_metadata_sql(self, dataset: str) -> str:
        return generate_metadata_sync_sql(dataset, dialect="bigquery")
