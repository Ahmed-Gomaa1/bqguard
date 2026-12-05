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
    """Curated 52-query Golden Corpus asserting 100% precision & 100% recall across all 14 static rules (BQ001-BQ015 excl. BQ008)."""
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)

    # 26 clean queries (false-positive traps) + 26 anti-pattern queries (all 14 static rules covered)
    sql_corpus: list[tuple[str, str, set[str]]] = [
        # --- 24 CLEAN SQL QUERIES ---
        ("clean_01_sargable_ts", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_02_small_table_star", "SELECT * FROM `prod.analytics.dim_countries`", set()),
        ("clean_03_count_star", "SELECT COUNT(*) FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_04_unnest_cross", "SELECT e.event_id, x FROM `prod.analytics.user_events` e CROSS JOIN UNNEST(e.tags) x WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_05_prefix_like", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND event_name LIKE 'checkout%'", set()),
        ("clean_06_cte_order_limit", "WITH top_e AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') ORDER BY event_timestamp DESC LIMIT 5) SELECT event_id FROM top_e", set()),
        ("clean_07_union_all_both_filtered", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') UNION ALL SELECT event_id FROM `prod.analytics.legacy_checkouts` WHERE checkout_date >= DATE('2026-12-01')", set()),
        ("clean_08_window_order_by", "WITH w AS (SELECT event_id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY event_timestamp DESC) AS rn FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) SELECT event_id FROM w WHERE rn = 1", set()),
        ("clean_09_array_agg_order_by", "WITH a AS (SELECT user_id, ARRAY_AGG(event_name ORDER BY event_timestamp DESC LIMIT 3) AS evs FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') GROUP BY user_id) SELECT user_id, evs FROM a", set()),
        ("clean_10_legit_distinct", "SELECT DISTINCT user_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_11_group_by_no_distinct", "SELECT user_id, COUNT(1) AS cnt FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') GROUP BY user_id", set()),
        ("clean_12_small_distinct_star", "SELECT DISTINCT * FROM `prod.analytics.dim_countries`", set()),
        ("clean_13_small_table_join", "SELECT e.event_id, c.country_name FROM `prod.analytics.user_events` e JOIN `prod.analytics.dim_countries` c ON e.country_code = c.code WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')", set()),
        ("clean_14_cte_pushdown_alias", "WITH base AS (SELECT event_id, event_timestamp AS ts FROM `prod.analytics.user_events`) SELECT event_id FROM base WHERE ts >= TIMESTAMP('2026-12-01')", set()),
        ("clean_15_multilevel_cte_pushdown", "WITH c1 AS (SELECT event_id, event_timestamp AS ts1 FROM `prod.analytics.user_events`), c2 AS (SELECT event_id, ts1 AS ts2 FROM c1) SELECT event_id FROM c2 WHERE ts2 >= TIMESTAMP('2026-12-01')", set()),
        ("clean_16_limit_with_where", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') LIMIT 50", set()),
        ("clean_17_outer_order_by", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') ORDER BY event_timestamp DESC", set()),
        ("clean_18_single_cte_ref", "WITH base AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) SELECT event_id FROM base", set()),
        ("clean_19_small_repeated_subq", "SELECT a.code FROM (SELECT code FROM `prod.analytics.dim_countries`) a JOIN (SELECT code FROM `prod.analytics.dim_countries`) b ON a.code = b.code", set()),
        ("clean_20_non_partition_func", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND LOWER(user_agent) = 'chrome'", set()),
        ("clean_21_between_range", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp BETWEEN TIMESTAMP('2026-12-01') AND TIMESTAMP('2026-12-02')", set()),
        ("clean_22_exact_like_no_leading", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND event_name = 'checkout'", set()),
        ("clean_23_same_table_union_both_filtered", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') UNION ALL SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-11-01')", set()),
        ("clean_24_small_table_limit", "SELECT code FROM `prod.analytics.dim_countries` LIMIT 10", set()),

        # --- 24 ANTI-PATTERN SQL QUERIES (covering BQ001-BQ007, BQ009, BQ011-BQ014) ---
        ("bad_01_bq001_star", "SELECT * FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", {"BQ001"}),
        ("bad_02_bq001_alias_star", "SELECT e.* FROM `prod.analytics.user_events` e WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')", {"BQ001"}),
        ("bad_03_bq002_missing_part", "SELECT event_id FROM `prod.analytics.user_events` WHERE country_code = 'EG'", {"BQ002"}),
        ("bad_04_bq002_union_second_unfiltered", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') UNION ALL SELECT event_id FROM `prod.analytics.user_events`", {"BQ002"}),
        ("bad_05_bq002_self_join_unfiltered_rhs", "SELECT a.event_id FROM `prod.analytics.user_events` a JOIN `prod.analytics.user_events` b ON a.country_code = b.country_code WHERE a.event_timestamp >= TIMESTAMP('2026-12-01')", {"BQ002"}),
        ("bad_06_bq003_date_wrap", "SELECT event_id FROM `prod.analytics.user_events` WHERE DATE(event_timestamp) = '2026-12-03'", {"BQ003"}),
        ("bad_07_bq003_extract_year", "SELECT event_id FROM `prod.analytics.user_events` WHERE EXTRACT(YEAR FROM event_timestamp) = 2026", {"BQ003"}),
        ("bad_08_bq003_reversed_extract", "SELECT event_id FROM `prod.analytics.user_events` WHERE 2026 = EXTRACT(YEAR FROM event_timestamp)", {"BQ003"}),
        ("bad_09_bq003_cast_wrap", "SELECT event_id FROM `prod.analytics.user_events` WHERE CAST(event_timestamp AS DATE) = DATE('2026-12-03')", {"BQ003"}),
        ("bad_10_bq004_cross_join", "SELECT e.event_id FROM `prod.analytics.user_events` e CROSS JOIN `prod.analytics.legacy_checkouts` l WHERE e.event_timestamp >= TIMESTAMP('2026-12-01') AND l.checkout_date >= DATE('2026-12-01')", {"BQ004"}),
        ("bad_11_bq004_comma_join", "SELECT e.event_id FROM `prod.analytics.user_events` e, `prod.analytics.legacy_checkouts` l WHERE e.event_timestamp >= TIMESTAMP('2026-12-01') AND l.checkout_date >= DATE('2026-12-01')", {"BQ004"}),
        ("bad_12_bq005_cte_order_by", "WITH c AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') ORDER BY event_timestamp DESC) SELECT event_id FROM c", {"BQ005"}),
        ("bad_13_bq005_subq_order_by", "SELECT event_id FROM (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') ORDER BY event_timestamp DESC)", {"BQ005"}),
        ("bad_14_bq006_union_distinct", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') UNION DISTINCT SELECT event_id FROM `prod.analytics.legacy_checkouts` WHERE checkout_date >= DATE('2026-12-01')", {"BQ006"}),
        ("bad_15_bq007_leading_wildcard", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND event_name LIKE '%checkout'", {"BQ007"}),
        ("bad_16_bq007_both_wildcards", "SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') AND event_name LIKE '%checkout%'", {"BQ007"}),
        ("bad_17_bq009_limit_no_where", "SELECT event_id FROM `prod.analytics.user_events` LIMIT 10", {"BQ002", "BQ009"}),
        ("bad_18_bq009_limit_in_cte", "WITH s AS (SELECT event_id FROM `prod.analytics.user_events` LIMIT 50) SELECT event_id FROM s", {"BQ002", "BQ009"}),
        ("bad_19_bq011_repeated_cte", "WITH c AS (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) SELECT a.event_id FROM c a JOIN c b ON a.event_id = b.event_id", {"BQ011"}),
        ("bad_20_bq012_distinct_group_by", "SELECT DISTINCT user_id, country_code FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01') GROUP BY user_id, country_code", {"BQ012"}),
        ("bad_21_bq012_distinct_star", "SELECT DISTINCT * FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')", {"BQ001", "BQ012"}),
        ("bad_22_bq013_cast_join_key", "SELECT e.event_id, l.checkout_id FROM `prod.analytics.user_events` e JOIN `prod.analytics.legacy_checkouts` l ON CAST(e.user_id AS STRING) = l.user_id WHERE e.event_timestamp >= TIMESTAMP('2026-12-01') AND l.checkout_date >= DATE('2026-12-01')", {"BQ013"}),
        ("bad_23_bq013_lower_join_key", "SELECT e.event_id, l.checkout_id FROM `prod.analytics.user_events` e JOIN `prod.analytics.legacy_checkouts` l ON LOWER(e.email) = l.email WHERE e.event_timestamp >= TIMESTAMP('2026-12-01') AND l.checkout_date >= DATE('2026-12-01')", {"BQ013"}),
        ("bad_24_bq014_repeated_subquery", "SELECT a.event_id FROM (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) a JOIN (SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) b ON a.event_id = b.event_id", {"BQ014"}),
    ]

    # --- 4 DBT MODELS (2 clean + 2 anti-patterns covering BQ010 & BQ015 -> 52 total!) ---
    dbt_corpus: list[tuple[str, QueryTarget, set[str]]] = [
        (
            "clean_25_dbt_incremental_guarded",
            QueryTarget(
                source_path="models/fct_events_ok.sql",
                model_name="fct_events_ok",
                source_type="dbt",
                dbt_materialized="incremental",
                sql="SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')",
                raw_code="{{ config(materialized='incremental') }}\nSELECT event_id FROM {{ source('a','b') }} {% if is_incremental() %} WHERE event_timestamp > (SELECT MAX(event_timestamp) FROM {{ this }}) {% endif %}",
            ),
            set(),
        ),
        (
            "clean_26_dbt_full_refresh_false",
            QueryTarget(
                source_path="models/fct_events_fr_false.sql",
                model_name="fct_events_fr_false",
                source_type="dbt",
                dbt_materialized="incremental",
                sql="SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')",
                raw_code="{{ config(materialized='incremental', full_refresh=false) }}\nSELECT event_id FROM {{ source('a','b') }} {% if is_incremental() %} WHERE 1=1 {% endif %}",
            ),
            set(),
        ),
        (
            "bad_25_bq010_dbt_missing_guard",
            QueryTarget(
                source_path="models/fct_events_bad_inc.sql",
                model_name="fct_events_bad_inc",
                source_type="dbt",
                dbt_materialized="incremental",
                sql="SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')",
                raw_code="{{ config(materialized='incremental') }}\nSELECT event_id FROM {{ source('a','b') }}",
            ),
            {"BQ010"},
        ),
        (
            "bad_26_bq015_dbt_hardcoded_full_refresh",
            QueryTarget(
                source_path="models/fct_events_bad_fr.sql",
                model_name="fct_events_bad_fr",
                source_type="dbt",
                dbt_materialized="incremental",
                sql="SELECT event_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')",
                raw_code="{{ config(materialized='incremental', full_refresh=true) }}\nSELECT event_id FROM {{ source('a','b') }} {% if is_incremental() %} WHERE 1=1 {% endif %}",
            ),
            {"BQ015"},
        ),
    ]

    assert len(sql_corpus) + len(dbt_corpus) == 52

    tp = fp = fn = 0
    covered_rules: set[str] = set()
    for name, sql, expected in sql_corpus:
        report = engine.analyze_target(QueryTarget(source_path=f"{name}.sql", sql=sql))
        assert report.parse_error is None, f"Parse error in {name}: {report.parse_error}"
        actual = {f.rule_id for f in report.findings}
        covered_rules.update(expected)
        tp += len(actual & expected)
        fp += len(actual - expected)
        fn += len(expected - actual)
        assert actual == expected, f"Mismatch in {name}: expected {expected}, got {actual}"

    for name, target, expected in dbt_corpus:
        report = engine.analyze_target(target)
        assert report.parse_error is None, f"Parse error in {name}: {report.parse_error}"
        actual = {f.rule_id for f in report.findings}
        covered_rules.update(expected)
        tp += len(actual & expected)
        fp += len(actual - expected)
        fn += len(expected - actual)
        assert actual == expected, f"Mismatch in {name}: expected {expected}, got {actual}"

    # Verify ALL 14 static rules (BQ001-BQ015 excl. BQ008 live dry-run) are covered!
    expected_static_rules = {f"BQ{i:03d}" for i in range(1, 16) if i != 8}
    assert covered_rules == expected_static_rules

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    assert precision == 1.0
    assert recall == 1.0
