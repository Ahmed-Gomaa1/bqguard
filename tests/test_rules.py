"""Unit tests for all bqguard AST rules (BQ001–BQ008) and anti-false-positive behavior."""

from __future__ import annotations

from dataclasses import dataclass

from bqguard.config import BQGuardConfig, CostConfig
from bqguard.engine.runner import AnalysisEngine
from bqguard.estimators.bigquery_dryrun import BigQueryDryRunEstimator
from bqguard.models import MetadataCatalog, QueryTarget, Severity, TableMetadata


def _sample_catalog() -> MetadataCatalog:
    cat = MetadataCatalog()
    cat.add(
        TableMetadata(
            name="prod.analytics.user_events",
            size_gb=4500.0,
            partition_column="event_timestamp",
            partition_type="DAY",
            cluster_columns=["country_code", "event_name"],
            require_partition_filter=True,
        )
    )
    cat.add(
        TableMetadata(
            name="prod.analytics.legacy_checkouts",
            size_gb=120.0,
            partition_column="checkout_date",
            partition_type="DAY",
            cluster_columns=["user_id"],
        )
    )
    cat.add(
        TableMetadata(
            name="prod.analytics.dim_countries",
            size_gb=0.002,
            row_count=249,
        )
    )
    return cat


def _run(sql: str, catalog: MetadataCatalog | None = None, config: BQGuardConfig | None = None):
    engine = AnalysisEngine(
        config=config or BQGuardConfig(),
        catalog=catalog if catalog is not None else _sample_catalog(),
    )
    return engine.analyze_target(QueryTarget(source_path="test.sql", sql=sql))


def test_bq001_flags_select_star_on_large_table_but_skips_small_and_count_star():
    bad = _run(
        """
        SELECT *
        FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-01')
        """
    )
    assert any(f.rule_id == "BQ001" for f in bad.findings)

    small = _run("SELECT * FROM `prod.analytics.dim_countries`")
    assert not any(f.rule_id == "BQ001" for f in small.findings)

    count_star = _run(
        """
        SELECT COUNT(*)
        FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-01')
        """
    )
    assert not any(f.rule_id == "BQ001" for f in count_star.findings)


def test_bq002_flags_missing_partition_filter_and_allows_present_filter():
    missing = _run(
        """
        SELECT event_id, user_id
        FROM `prod.analytics.user_events`
        WHERE country_code = 'EG'
        """
    )
    assert [f.rule_id for f in missing.findings] == ["BQ002"]

    present = _run(
        """
        SELECT event_id, user_id
        FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-01')
          AND country_code = 'EG'
        """
    )
    assert present.findings == []


def test_bq003_flags_non_sargable_extract_and_date_with_concrete_suggestions():
    report_extract = _run(
        """
        SELECT e.event_id
        FROM `prod.analytics.user_events` e
        WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
        """
    )
    bq003 = [f for f in report_extract.findings if f.rule_id == "BQ003"]
    assert len(bq003) == 1
    assert bq003[0].severity == Severity.ERROR
    assert "2026-01-01" in bq003[0].suggestion
    assert "2027-01-01" in bq003[0].suggestion

    report_date = _run(
        """
        SELECT e.event_id
        FROM `prod.analytics.user_events` e
        WHERE DATE(e.event_timestamp) = '2026-12-03'
        """
    )
    bq003_date = [f for f in report_date.findings if f.rule_id == "BQ003"]
    assert len(bq003_date) == 1
    assert "2026-12-04" in bq003_date[0].suggestion


def test_bq003_skips_non_partition_non_cluster_column_when_metadata_known():
    report = _run(
        """
        SELECT e.event_id
        FROM `prod.analytics.user_events` e
        WHERE e.event_timestamp >= TIMESTAMP('2026-12-03')
          AND LOWER(e.browser_name) = 'chrome'
        """
    )
    assert not any(f.rule_id == "BQ003" for f in report.findings)


def test_bq004_flags_cross_and_comma_joins_but_allows_unnest():
    bad_cross = _run(
        """
        SELECT e.event_id, l.event_id
        FROM `prod.analytics.user_events` e
        CROSS JOIN `prod.analytics.legacy_checkouts` l
        WHERE e.event_timestamp >= TIMESTAMP('2026-12-03')
          AND l.checkout_date >= DATE('2026-12-03')
        """
    )
    assert any(f.rule_id == "BQ004" for f in bad_cross.findings)

    bad_comma = _run(
        """
        SELECT e.event_id, l.event_id
        FROM `prod.analytics.user_events` e, `prod.analytics.legacy_checkouts` l
        WHERE e.event_timestamp >= TIMESTAMP('2026-12-03')
          AND l.checkout_date >= DATE('2026-12-03')
        """
    )
    assert any(f.rule_id == "BQ004" for f in bad_comma.findings)

    good_unnest = _run(
        """
        SELECT e.event_id, item
        FROM `prod.analytics.user_events` e
        CROSS JOIN UNNEST(e.items) AS item
        WHERE e.event_timestamp >= TIMESTAMP('2026-12-03')
        """
    )
    assert not any(f.rule_id == "BQ004" for f in good_unnest.findings)


def test_bq005_order_by_without_limit_in_cte():
    bad = _run(
        """
        WITH ranked AS (
          SELECT event_id, event_timestamp
          FROM `prod.analytics.user_events`
          WHERE event_timestamp >= TIMESTAMP('2026-12-03')
          ORDER BY event_timestamp DESC
        )
        SELECT event_id FROM ranked
        """
    )
    assert any(f.rule_id == "BQ005" for f in bad.findings)

    good_with_limit = _run(
        """
        WITH top_ten AS (
          SELECT event_id, event_timestamp
          FROM `prod.analytics.user_events`
          WHERE event_timestamp >= TIMESTAMP('2026-12-03')
          ORDER BY event_timestamp DESC
          LIMIT 10
        )
        SELECT event_id FROM top_ten
        """
    )
    assert not any(f.rule_id == "BQ005" for f in good_with_limit.findings)


def test_bq006_union_distinct_vs_union_all():
    bad = _run(
        """
        SELECT event_id FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-03')
        UNION DISTINCT
        SELECT event_id FROM `prod.analytics.legacy_checkouts`
        WHERE checkout_date >= DATE('2026-12-03')
        """
    )
    assert any(f.rule_id == "BQ006" for f in bad.findings)

    good = _run(
        """
        SELECT event_id FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-03')
        UNION ALL
        SELECT event_id FROM `prod.analytics.legacy_checkouts`
        WHERE checkout_date >= DATE('2026-12-03')
        """
    )
    assert not any(f.rule_id == "BQ006" for f in good.findings)


def test_bq007_leading_wildcard_like_on_clustered_column():
    bad = _run(
        """
        SELECT event_id
        FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-03')
          AND event_name LIKE '%checkout'
        """
    )
    assert any(f.rule_id == "BQ007" for f in bad.findings)

    good_prefix = _run(
        """
        SELECT event_id
        FROM `prod.analytics.user_events`
        WHERE event_timestamp >= TIMESTAMP('2026-12-03')
          AND event_name LIKE 'checkout%'
        """
    )
    assert not any(f.rule_id == "BQ007" for f in good_prefix.findings)


def test_inline_ignore_comment_suppresses_specific_rule():
    sql = """
    SELECT event_id FROM `prod.analytics.user_events`
    WHERE event_timestamp >= TIMESTAMP('2026-12-03')
    -- bqguard: ignore=BQ006
    UNION DISTINCT
    SELECT event_id FROM `prod.analytics.legacy_checkouts`
    WHERE checkout_date >= DATE('2026-12-03')
    """
    report = _run(sql)
    assert not any(f.rule_id == "BQ006" for f in report.findings)


def test_uncompiled_jinja_detected_cleanly():
    report = _run("SELECT * FROM {{ ref('stg_orders') }}")
    assert report.parse_error is not None
    assert "dbt compile" in report.parse_error


def test_bq008_dry_run_cost_threshold_with_mock_client():
    @dataclass
    class _FakeJob:
        total_bytes_processed: int
        cache_hit: bool = False
        referenced_tables: list = None  # type: ignore[assignment]

    class _FakeBQClient:
        def query(self, sql: str, dry_run: bool = True):
            # 2 TB scanned -> $12.50 at $6.25/TB
            return _FakeJob(total_bytes_processed=2 * (1024**4))

    cfg = BQGuardConfig(cost=CostConfig(price_per_tb_usd=6.25, max_cost_usd=5.0))
    estimator = BigQueryDryRunEstimator(cfg.cost, client=_FakeBQClient())
    engine = AnalysisEngine(config=cfg, catalog=_sample_catalog(), estimator=estimator)

    report = engine.analyze_target(
        QueryTarget(
            source_path="heavy.sql",
            sql="SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')",
        )
    )
    assert report.cost_estimate is not None
    assert report.cost_estimate.estimated_cost_usd == 12.5
    bq008 = [f for f in report.findings if f.rule_id == "BQ008"]
    assert len(bq008) == 1
    assert bq008[0].severity == Severity.ERROR
