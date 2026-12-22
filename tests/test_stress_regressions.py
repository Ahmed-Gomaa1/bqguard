"""Permanent regression tests for adversarial edge cases found during v0.5.0 stress testing."""

from __future__ import annotations

from pathlib import Path

from bqguard.baseline import apply_baseline, load_baseline, save_baseline
from bqguard.config import BQGuardConfig
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.engine.runner import AnalysisEngine
from bqguard.models import AnalysisSummary, MetadataCatalog, QueryTarget, TableMetadata


def _make_catalog() -> MetadataCatalog:
    return MetadataCatalog(
        tables={
            "analytics.user_events": TableMetadata(
                name="analytics.user_events",
                size_gb=1200.0,
                partition_column="event_timestamp",
                partition_data_type="TIMESTAMP",
                cluster_columns=["user_id", "event_type"],
                require_partition_filter=True,
            ),
            "analytics.orders": TableMetadata(
                name="analytics.orders",
                size_gb=500.0,
                partition_column="order_date",
                partition_data_type="DATE",
                cluster_columns=["customer_id"],
            ),
        }
    )


def _analyze(sql: str, config: BQGuardConfig | None = None):
    analyzer = AnalysisEngine(config=config or BQGuardConfig(), catalog=_make_catalog())
    return analyzer.analyze_target(QueryTarget(source_path="test.sql", sql=sql))


def test_bq002_catches_unfiltered_second_branch_of_union_all_same_table() -> None:
    sql = """
SELECT user_id FROM analytics.user_events
WHERE event_timestamp >= TIMESTAMP('2026-12-01')
UNION ALL
SELECT user_id FROM analytics.user_events
"""
    result = _analyze(sql)
    bq002 = [f for f in result.findings if f.rule_id == "BQ002"]
    assert len(bq002) == 1
    assert bq002[0].line == 5


def test_bq002_passes_when_both_union_branches_filter_partition() -> None:
    sql = """
SELECT user_id FROM analytics.user_events
WHERE event_timestamp >= TIMESTAMP('2026-12-01')
UNION ALL
SELECT user_id FROM analytics.user_events
WHERE event_timestamp >= TIMESTAMP('2026-11-01')
"""
    result = _analyze(sql)
    assert not [f for f in result.findings if f.rule_id == "BQ002"]


def test_bq002_catches_unfiltered_side_of_self_join() -> None:
    sql = """
SELECT a.user_id, b.event_type
FROM analytics.user_events a
JOIN analytics.user_events b
  ON a.user_id = b.user_id
WHERE a.event_timestamp >= TIMESTAMP('2026-12-01')
"""
    result = _analyze(sql)
    bq002 = [f for f in result.findings if f.rule_id == "BQ002"]
    assert len(bq002) == 1
    assert bq002[0].line == 4


def test_bq002_traces_three_level_aliased_cte_chain() -> None:
    sql = """
WITH c1 AS (
  SELECT user_id, event_timestamp AS ts1 FROM analytics.user_events
),
c2 AS (
  SELECT user_id, ts1 AS ts2 FROM c1
),
c3 AS (
  SELECT user_id, ts2 AS final_ts FROM c2
)
SELECT user_id FROM c3
WHERE final_ts >= TIMESTAMP('2026-12-01')
"""
    result = _analyze(sql)
    assert not [f for f in result.findings if f.rule_id == "BQ002"]


def test_bq003_surgical_fix_preserves_not_operator_and_wraps_parens() -> None:
    sql = """-- Keep comment
SELECT user_id
FROM analytics.user_events
WHERE NOT DATE(event_timestamp) = '2026-12-03'
"""
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=_make_catalog())
    res = fixer.fix_target(QueryTarget(source_path="q.sql", sql=sql))
    assert res.changed
    assert res.strategy == "surgical"
    assert "-- Keep comment" in res.fixed_sql
    assert "WHERE NOT (event_timestamp >= TIMESTAMP('2026-12-03 00:00:00') AND event_timestamp < TIMESTAMP('2026-12-04 00:00:00'))" in res.fixed_sql

    # Strict idempotency on second run
    res2 = fixer.fix_target(QueryTarget(source_path="q.sql", sql=res.fixed_sql))
    assert not res2.changed
    assert res2.strategy == "none"


def test_bq003_reversed_extract_equality_fixes_surgically() -> None:
    sql = """SELECT e.user_id
FROM analytics.user_events e
WHERE 2026 = EXTRACT(YEAR FROM e.event_timestamp)
"""
    result = _analyze(sql)
    assert [f.rule_id for f in result.findings] == ["BQ003"]

    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=_make_catalog())
    fixed = fixer.fix_target(QueryTarget(source_path="q.sql", sql=sql))
    assert fixed.changed
    assert fixed.strategy == "surgical"
    assert "e.event_timestamp >= '2026-01-01' AND e.event_timestamp < '2027-01-01'" in fixed.fixed_sql


def test_bq005_ignores_window_and_array_agg_order_by_and_preserves_comments() -> None:
    safe_sql = """
WITH ranked AS (
  SELECT
    user_id,
    ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY event_timestamp DESC) AS rn,
    ARRAY_AGG(event_type ORDER BY event_timestamp DESC LIMIT 5) AS recent_types
  FROM analytics.user_events
  WHERE event_timestamp >= TIMESTAMP('2026-12-01')
  GROUP BY user_id, event_timestamp
)
SELECT user_id, rn FROM ranked WHERE rn = 1
"""
    assert not [f for f in _analyze(safe_sql).findings if f.rule_id == "BQ005"]

    fixable_sql = """WITH ordered_cte AS (
  SELECT user_id, event_timestamp
  FROM analytics.user_events
  WHERE event_timestamp >= TIMESTAMP('2026-12-01') -- keep this comment
  ORDER BY event_timestamp DESC
)
SELECT user_id FROM ordered_cte
"""
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=_make_catalog())
    fixed = fixer.fix_target(QueryTarget(source_path="q.sql", sql=fixable_sql))
    assert fixed.changed
    assert fixed.strategy == "surgical"
    assert "-- keep this comment" in fixed.fixed_sql
    assert "ORDER BY" not in fixed.fixed_sql


def test_multistatement_surgical_fix_is_idempotent_and_clean() -> None:
    sql = """-- Statement 1
WITH c AS (
  SELECT user_id
  FROM analytics.user_events
  WHERE DATE(event_timestamp) = '2026-12-03'
  ORDER BY user_id
)
SELECT user_id FROM c;

-- Statement 2
SELECT customer_id
FROM analytics.orders
WHERE EXTRACT(YEAR FROM order_date) = 2026;
"""
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=_make_catalog())
    res1 = fixer.fix_target(QueryTarget(source_path="multi.sql", sql=sql))
    assert res1.changed
    assert res1.strategy == "surgical"
    assert "-- Statement 1" in res1.fixed_sql
    assert "-- Statement 2" in res1.fixed_sql
    assert res1.fixed_sql.count(";") == 2

    res2 = fixer.fix_target(QueryTarget(source_path="multi.sql", sql=res1.fixed_sql))
    assert not res2.changed
    assert res2.strategy == "none"

    after = _analyze(res1.fixed_sql)
    assert after.findings == []


def test_bq006_reports_distinct_lines_and_baseline_handles_duplicates(tmp_path: Path) -> None:
    sql_one = """SELECT user_id FROM analytics.user_events WHERE event_timestamp >= TIMESTAMP('2026-12-01')
UNION DISTINCT
SELECT user_id FROM analytics.user_events WHERE event_timestamp >= TIMESTAMP('2026-11-01')
"""
    sql_two = sql_one + """UNION DISTINCT
SELECT user_id FROM analytics.user_events WHERE event_timestamp >= TIMESTAMP('2026-10-01')
"""
    res_one = _analyze(sql_one)
    res_two = _analyze(sql_two)
    bq006_two = [f for f in res_two.findings if f.rule_id == "BQ006"]
    assert len(bq006_two) == 2
    assert bq006_two[0].line != bq006_two[1].line

    baseline_path = tmp_path / ".bqguard-baseline.json"
    summary_one = AnalysisSummary(reports=[res_one])
    summary_two = AnalysisSummary(reports=[res_two])
    save_baseline(summary_one, baseline_path)
    loaded = load_baseline(baseline_path)
    filtered = apply_baseline(summary_two, loaded)
    assert filtered.baseline_suppressed_count == 1
    remaining_bq006 = [f for f in filtered.reports[0].findings if f.rule_id == "BQ006"]
    assert len(remaining_bq006) == 1


def test_bq009_catches_limit_in_cte_without_where() -> None:
    sql = """WITH sample AS (
  SELECT user_id FROM analytics.user_events LIMIT 50
)
SELECT user_id FROM sample
"""
    result = _analyze(sql)
    assert any(f.rule_id == "BQ009" for f in result.findings)


def test_ignore_file_rule_specificity() -> None:
    sql = """-- bqguard: ignore-file=BQ006
SELECT * FROM analytics.user_events
WHERE event_timestamp >= TIMESTAMP('2026-12-01')
UNION DISTINCT
SELECT * FROM analytics.user_events
WHERE event_timestamp >= TIMESTAMP('2026-11-01')
"""
    result = _analyze(sql)
    rule_ids = {f.rule_id for f in result.findings}
    assert "BQ006" not in rule_ids
    assert "BQ001" in rule_ids
