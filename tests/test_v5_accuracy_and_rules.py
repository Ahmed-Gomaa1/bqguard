"""Tests for v0.5.0: scope-based BQ002 lineage, BQ009–BQ011, presets, ignore audit, and Golden Corpus."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from click.testing import CliRunner

from bqguard.cli import main
from bqguard.config import BQGuardConfig, apply_preset
from bqguard.engine.runner import AnalysisEngine
from bqguard.loaders.metadata_loader import load_metadata_file
from bqguard.models import MetadataCatalog, QueryTarget, Severity, TableMetadata

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = PROJECT_ROOT / "examples"


def _dual_partitioned_catalog() -> MetadataCatalog:
    cat = MetadataCatalog()
    cat.add(
        TableMetadata(
            name="prod.analytics.orders",
            size_gb=1200.0,
            partition_column="created_at",
            partition_data_type="TIMESTAMP",
            cluster_columns=["country_code"],
        )
    )
    cat.add(
        TableMetadata(
            name="prod.analytics.payments",
            size_gb=800.0,
            partition_column="created_at",
            partition_data_type="TIMESTAMP",
            cluster_columns=["payment_method"],
        )
    )
    cat.add(
        TableMetadata(
            name="prod.analytics.dim_countries",
            size_gb=0.002,
        )
    )
    return cat


def test_bq002_scope_lineage_distinguishes_same_column_name_across_joined_tables():
    """Filtering `p.created_at` must NOT hide a missing partition filter on `o.created_at`."""
    sql = """
    SELECT o.order_id, p.amount
    FROM `prod.analytics.orders` o
    JOIN `prod.analytics.payments` p
      ON o.order_id = p.order_id
    WHERE p.created_at >= TIMESTAMP('2026-12-01')
    """
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_dual_partitioned_catalog())
    report = engine.analyze_target(QueryTarget(source_path="join_scope.sql", sql=sql))
    bq002 = [f for f in report.findings if f.rule_id == "BQ002"]
    assert len(bq002) == 1
    assert bq002[0].table == "prod.analytics.orders"


def test_bq002_scope_lineage_traces_aliased_column_through_cte():
    """Outer WHERE filter on aliased CTE column `order_ts` properly satisfies `orders.created_at`."""
    sql = """
    WITH base AS (
      SELECT o.order_id, o.created_at AS order_ts
      FROM `prod.analytics.orders` o
    )
    SELECT order_id
    FROM base
    WHERE order_ts >= TIMESTAMP('2026-12-01')
    """
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_dual_partitioned_catalog())
    report = engine.analyze_target(QueryTarget(source_path="cte_alias.sql", sql=sql))
    assert not any(f.rule_id == "BQ002" for f in report.findings)


def test_bq009_limit_without_where_on_large_table():
    catalog = _dual_partitioned_catalog()
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)

    bad = engine.analyze_target(
        QueryTarget(source_path="limit_bad.sql", sql="SELECT order_id FROM `prod.analytics.orders` LIMIT 100")
    )
    assert any(f.rule_id == "BQ009" for f in bad.findings)

    # Small lookup table with LIMIT should NOT trigger BQ009
    small = engine.analyze_target(
        QueryTarget(source_path="limit_small.sql", sql="SELECT code FROM `prod.analytics.dim_countries` LIMIT 10")
    )
    assert not any(f.rule_id == "BQ009" for f in small.findings)

    # Large table with WHERE filter + LIMIT should NOT trigger BQ009
    good = engine.analyze_target(
        QueryTarget(
            source_path="limit_good.sql",
            sql="SELECT order_id FROM `prod.analytics.orders` WHERE created_at >= TIMESTAMP('2026-12-01') LIMIT 100",
        )
    )
    assert not any(f.rule_id == "BQ009" for f in good.findings)


def test_bq010_dbt_incremental_missing_is_incremental_guard():
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_dual_partitioned_catalog())

    bad_dbt = QueryTarget(
        source_path="models/marts/fct_orders.sql",
        sql="SELECT order_id FROM `prod.analytics.orders` WHERE created_at >= TIMESTAMP('2026-12-01')",
        model_name="fct_orders",
        source_type="dbt",
        dbt_materialized="incremental",
        raw_code="SELECT order_id FROM {{ source('raw', 'orders') }}",
    )
    bad_report = engine.analyze_target(bad_dbt)
    assert any(f.rule_id == "BQ010" and f.severity == Severity.ERROR for f in bad_report.findings)

    good_dbt = bad_dbt.model_copy(
        update={
            "raw_code": (
                "SELECT order_id FROM {{ source('raw', 'orders') }} "
                "{% if is_incremental() %} WHERE created_at >= (SELECT MAX(created_at) FROM {{ this }}) {% endif %}"
            )
        }
    )
    good_report = engine.analyze_target(good_dbt)
    assert not any(f.rule_id == "BQ010" for f in good_report.findings)


def test_bq011_repeated_cte_scan_on_large_table():
    sql = """
    WITH heavy_orders AS (
      SELECT order_id, country_code
      FROM `prod.analytics.orders`
      WHERE created_at >= TIMESTAMP('2026-12-01')
    )
    SELECT a.order_id
    FROM heavy_orders a
    JOIN heavy_orders b ON a.order_id = b.order_id
    """
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_dual_partitioned_catalog())
    report = engine.analyze_target(QueryTarget(source_path="cte_repeat.sql", sql=sql))
    assert any(f.rule_id == "BQ011" for f in report.findings)


def test_presets_inline_ignore_audit_and_metadata_age_in_cli():
    strict_cfg = apply_preset(BQGuardConfig(), "strict")
    assert strict_cfg.min_table_size_gb == 0.1
    assert strict_cfg.get_rule_severity("BQ005") == Severity.ERROR

    lenient_cfg = apply_preset(BQGuardConfig(), "lenient")
    assert lenient_cfg.min_table_size_gb == 10.0
    assert lenient_cfg.get_rule_severity("BQ001") == Severity.WARNING
    assert lenient_cfg.get_rule_severity("BQ008") == Severity.ERROR

    runner = CliRunner()
    # Lenient preset turns BQ001/BQ002/BQ003 into warnings -> exits 0 on bad query!
    res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "sql" / "bad_hourly_checkouts.sql"),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--preset",
            "lenient",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert payload["summary"]["passed"] is True
    assert payload["summary"]["metadata_generated_at"] == "2026-12-03"
    assert payload["summary"]["metadata_age_days"] is not None


def test_inline_ignore_count_tracked_in_report():
    sql = """
    SELECT order_id FROM `prod.analytics.orders`
    WHERE created_at >= TIMESTAMP('2026-12-01')
    -- bqguard: ignore=BQ006 -- reason: deduplication required
    UNION DISTINCT
    SELECT order_id FROM `prod.analytics.payments`
    WHERE created_at >= TIMESTAMP('2026-12-01')
    """
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_dual_partitioned_catalog())
    report = engine.analyze_target(QueryTarget(source_path="ignored.sql", sql=sql))
    assert report.inline_ignored_count == 1
    assert report.inline_ignored_rules == ["BQ006"]


def test_action_yml_is_valid_composite_action():
    action_path = PROJECT_ROOT / "action.yml"
    assert action_path.exists()
    data = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    assert data["runs"]["using"] == "composite"
    assert "metadata" in data["inputs"]
    assert "preset" in data["inputs"]


def test_golden_corpus_precision_and_recall():
    """Curated golden corpus asserting 100% precision & 100% recall across built-in rules."""
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)

    corpus: list[tuple[str, str, set[str]]] = [
        # (name, sql, expected_rule_ids)
        ("clean_sargable", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_small_star", "SELECT * FROM `prod.analytics.dim_countries`", set()),
        ("clean_count_star", "SELECT COUNT(*) FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_unnest", "SELECT e.event_id, x FROM `prod.analytics.user_events` e CROSS JOIN UNNEST(e.tags) x WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_prefix_like", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND event_name LIKE 'checkout%'", set()),
        ("clean_cte_order_limit", "WITH top_e AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') ORDER BY event_timestamp DESC LIMIT 5) SELECT event_id FROM top_e", set()),
        ("clean_union_all", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') UNION ALL SELECT event_id FROM `prod.analytics.legacy_checkouts` WHERE checkout_date >= DATE('2026-12-01')", set()),
        ("catch_bq001", "SELECT * FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", {"BQ001"}),
        ("catch_bq002", "SELECT event_id FROM `prod.analytics.user_events` WHERE country_code = 'EG'", {"BQ002"}),
        ("catch_bq003", "SELECT event_id FROM `prod.analytics.user_events` WHERE DATE(event_timestamp) = '2026-12-03'", {"BQ003"}),
        ("catch_bq004", "SELECT e.event_id FROM `prod.analytics.user_events` e CROSS JOIN `prod.analytics.legacy_checkouts` l WHERE e.event_timestamp >= TIMESTAMP('2026-12-01') AND l.checkout_date >= DATE('2026-12-01')", {"BQ004"}),
        ("catch_bq005", "WITH c AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') ORDER BY event_timestamp DESC) SELECT event_id FROM c", {"BQ005"}),
        ("catch_bq006", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') UNION DISTINCT SELECT event_id FROM `prod.analytics.legacy_checkouts` WHERE checkout_date >= DATE('2026-12-01')", {"BQ006"}),
        ("catch_bq007", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND event_name LIKE '%checkout'", {"BQ007"}),
        ("catch_bq009", "SELECT event_id FROM `prod.analytics.user_events` LIMIT 10", {"BQ002", "BQ009"}),
        ("catch_bq011", "WITH c AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) SELECT a.event_id FROM c a JOIN c b ON a.event_id = b.event_id", {"BQ011"}),
    ]

    tp = fp = fn = 0
    for name, sql, expected in corpus:
        report = engine.analyze_target(QueryTarget(source_path=f"{name}.sql", sql=sql))
        assert report.parse_error is None, f"Parse error in {name}: {report.parse_error}"
        actual = {f.rule_id for f in report.findings}
        tp += len(actual & expected)
        fp += len(actual - expected)
        fn += len(expected - actual)
        assert actual == expected, f"Mismatch in {name}: expected {expected}, got {actual}"

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    assert precision == 1.0
    assert recall == 1.0
