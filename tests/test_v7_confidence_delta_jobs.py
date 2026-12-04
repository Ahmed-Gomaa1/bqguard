"""Tests for v0.7.0 features: Finding confidence, Databricks DESCRIBE DETAIL Delta checks, and JOBS cost ranking."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from bqguard.adapters import DatabricksAdapter, get_adapter
from bqguard.cli import main
from bqguard.config import BQGuardConfig
from bqguard.engine.runner import AnalysisEngine
from bqguard.loaders.jobs_loader import load_jobs_cost_map
from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata
from bqguard.reporters.markdown import render_markdown
from bqguard.reporters.sarif import render_sarif


def test_finding_confidence_high_with_metadata_vs_medium_without() -> None:
    sql = "SELECT * FROM `prod.analytics.user_events`"

    # Without metadata -> BQ001 downgrades to warning + medium confidence
    no_meta_engine = AnalysisEngine(config=BQGuardConfig(), catalog=MetadataCatalog())
    r_no_meta = no_meta_engine.analyze_target(QueryTarget(source_path="q.sql", sql=sql))
    bq001_no_meta = [f for f in r_no_meta.findings if f.rule_id == "BQ001"][0]
    assert bq001_no_meta.confidence == "medium"

    # With metadata -> BQ001 has high confidence
    cat = MetadataCatalog(
        tables={
            "prod.analytics.user_events": TableMetadata(
                name="prod.analytics.user_events",
                size_gb=1200.0,
                partition_column="event_timestamp",
            )
        }
    )
    meta_engine = AnalysisEngine(config=BQGuardConfig(), catalog=cat)
    r_meta = meta_engine.analyze_target(QueryTarget(source_path="q.sql", sql=sql))
    bq001_meta = [f for f in r_meta.findings if f.rule_id == "BQ001"][0]
    assert bq001_meta.confidence == "high"

    sarif = json.loads(render_sarif(meta_engine.analyze_many([QueryTarget(source_path="q.sql", sql=sql)])))
    assert sarif["runs"][0]["results"][0]["properties"]["confidence"] == "high"


def test_databricks_describe_detail_small_files_and_unclustered_delta(tmp_path: Path) -> None:
    adapter = get_adapter("databricks")
    assert isinstance(adapter, DatabricksAdapter)

    # 1. Small files + unclustered large Delta table (JSON)
    bad_detail = json.dumps(
        {
            "format": "delta",
            "name": "main.lakehouse.clickstream",
            "numFiles": 2500,
            "sizeInBytes": 20 * (1024**3),  # 20 GB / 2500 files = ~8.2 MB avg -> small files!
            "partitionColumns": [],
            "clusteringColumns": [],
        }
    )
    bad_rep = adapter.analyze_describe_detail(bad_detail)
    assert bad_rep is not None
    assert bad_rep.num_files == 2500
    assert bad_rep.avg_file_size_mb < 32.0
    assert len(bad_rep.warnings) == 2
    assert any("Small files problem" in w for w in bad_rep.warnings)
    assert any("Liquid Clustering" in w for w in bad_rep.warnings)

    # 2. Healthy clustered Delta table (text key-value)
    good_detail = (
        "name=main.lakehouse.orders format=delta numFiles=40 "
        f"sizeInBytes={4 * (1024**3)} partitionColumns=[] clusteringColumns=[order_date, customer_id]"
    )
    good_rep = adapter.analyze_describe_detail(good_detail)
    assert good_rep is not None
    assert good_rep.warnings == []
    assert good_rep.clustering_columns == ["order_date", "customer_id"]

    # 3. CLI `bqguard explain-databricks`
    bad_file = tmp_path / "bad_delta.json"
    bad_file.write_text(bad_detail, encoding="utf-8")
    good_file = tmp_path / "good_delta.txt"
    good_file.write_text(good_detail, encoding="utf-8")

    runner = CliRunner()
    res_bad = runner.invoke(main, ["explain-databricks", str(bad_file)])
    assert res_bad.exit_code == 1
    assert "Small files problem" in res_bad.output

    res_good = runner.invoke(main, ["explain-databricks", str(good_file), "--format", "json"])
    assert res_good.exit_code == 0
    assert json.loads(res_good.output)["warnings"] == []


def test_jobs_cost_loader_ranks_most_expensive_tables_first(tmp_path: Path) -> None:
    jobs_csv = tmp_path / "jobs_export.csv"
    jobs_csv.write_text(
        "table_name,total_cost_usd\n"
        "prod.analytics.cheap_events,12.50\n"
        "prod.analytics.expensive_orders,4850.00\n",
        encoding="utf-8",
    )
    cost_map = load_jobs_cost_map(jobs_csv)
    assert cost_map["prod.analytics.expensive_orders"] == 4850.0

    catalog = MetadataCatalog(
        tables={
            "prod.analytics.cheap_events": TableMetadata(
                name="prod.analytics.cheap_events",
                size_gb=500.0,
                partition_column="event_ts",
            ),
            "prod.analytics.expensive_orders": TableMetadata(
                name="prod.analytics.expensive_orders",
                size_gb=500.0,
                partition_column="order_ts",
            ),
        }
    )
    # cheap_events appears FIRST in SQL, expensive_orders appears SECOND
    sql = """
SELECT user_id FROM `prod.analytics.cheap_events`
UNION ALL
SELECT user_id FROM `prod.analytics.expensive_orders`
"""
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog, jobs_cost_map=cost_map)
    summary = engine.analyze_many([QueryTarget(source_path="multi.sql", sql=sql)])
    findings = summary.reports[0].findings
    assert len(findings) == 2
    # expensive_orders ($4,850 historical spend) MUST be ranked first!
    assert findings[0].table == "prod.analytics.expensive_orders"
    assert findings[0].historical_cost_usd == 4850.0
    assert findings[1].table == "prod.analytics.cheap_events"

    md = render_markdown(summary)
    assert "30d spend:" in md
    assert "$4,850" in md


def test_pr_preview_svg_asset_exists() -> None:
    root = Path(__file__).resolve().parents[1]
    svg = root / "docs" / "assets" / "pr-preview.svg"
    assert svg.exists()
    content = svg.read_text(encoding="utf-8")
    assert "<svg" in content
    assert "bqguard" in content
