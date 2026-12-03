"""Optional BigQuery Dry Run API cost estimator (zero-cost byte scan estimation)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from bqguard.models import CostEstimate

if TYPE_CHECKING:
    from bqguard.config import CostConfig

BYTES_PER_GB = 1024**3
BYTES_PER_TB = 1024**4


class CostEstimator(Protocol):
    """Protocol for pluggable query cost estimators (enables easy testing/mocking)."""

    def estimate(self, sql: str) -> CostEstimate: ...


class BigQueryDryRunEstimator:
    """Runs BigQuery dry-run jobs (free) to compute exact bytes scanned and USD cost."""

    def __init__(self, cost_config: CostConfig, client: Any | None = None) -> None:
        self.cost_config = cost_config
        self._client = client

    def _get_client(self) -> tuple[Any | None, Any | None, str | None]:
        if self._client is not None:
            return self._client, None, None
        try:
            from google.cloud import bigquery  # type: ignore[import-not-found]
        except ImportError:
            return (
                None,
                None,
                "google-cloud-bigquery is not installed. Run `pip install 'bqguard[bigquery]'` to enable --dry-run.",
            )
        try:
            client = bigquery.Client(
                project=self.cost_config.project_id,
                location=self.cost_config.location,
            )
            return client, bigquery, None
        except Exception as exc:  # pragma: no cover - requires live GCP env failure
            return None, None, f"Failed to initialize BigQuery client: {exc}"

    def estimate(self, sql: str) -> CostEstimate:
        client, bq_module, init_err = self._get_client()
        if init_err is not None or client is None:
            return CostEstimate(error=init_err or "BigQuery client unavailable.")

        try:
            if bq_module is not None:
                job_config = bq_module.QueryJobConfig(dry_run=True, use_query_cache=False)
                query_job = client.query(sql, job_config=job_config)
            else:
                # Injected/mock client path for testing or custom wrappers
                query_job = client.query(sql, dry_run=True)

            bytes_processed = int(getattr(query_job, "total_bytes_processed", 0) or 0)
            cache_hit = bool(getattr(query_job, "cache_hit", False))
            ref_tables_raw = getattr(query_job, "referenced_tables", None) or []
            ref_tables = [
                f"{t.project}.{t.dataset_id}.{t.table_id}"
                if hasattr(t, "project")
                else str(t)
                for t in ref_tables_raw
            ]

            gb = bytes_processed / BYTES_PER_GB
            tb = bytes_processed / BYTES_PER_TB
            cost_usd = tb * self.cost_config.price_per_tb_usd

            return CostEstimate(
                bytes_processed=bytes_processed,
                gb_processed=round(gb, 4),
                tb_processed=round(tb, 6),
                estimated_cost_usd=round(cost_usd, 4),
                cache_hit=cache_hit,
                referenced_tables=ref_tables,
            )
        except Exception as exc:
            return CostEstimate(error=f"BigQuery dry-run failed: {exc}")
