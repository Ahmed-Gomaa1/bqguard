"""Tests for v0.6.0 features: cost before/after, GitHub suggestions, per-column sizes, online playground."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from click.testing import CliRunner

from bqguard.cli import main
from bqguard.config import BQGuardConfig
from bqguard.engine.runner import AnalysisEngine
from bqguard.loaders.metadata_loader import load_metadata_text
from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata
from bqguard.reporters.json_reporter import render_json
from bqguard.reporters.markdown import render_markdown
from bqguard.reporters.terminal import render_terminal


def test_per_column_sizes_and_known_columns_in_bq001() -> None:
    meta_yaml = """
generated_at: "2026-12-04"
tables:
  - name: prod.analytics.user_events
    size_gb: 4500.0
    partition_column: event_timestamp
    partition_data_type: TIMESTAMP
    columns: [event_id, user_id, event_timestamp, payload_json, raw_headers]
    column_sizes_gb:
      payload_json: 2100.0
      raw_headers: 1200.0
      event_id: 80.0
      user_id: 60.0
"""
    catalog = load_metadata_text(meta_yaml)
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    sql = """
SELECT *
FROM `prod.analytics.user_events`
WHERE event_timestamp >= TIMESTAMP('2026-12-01')
"""
    summary = engine.analyze_many([QueryTarget(source_path="q.sql", sql=sql)])
    bq001 = [f for f in summary.reports[0].findings if f.rule_id == "BQ001"]
    assert len(bq001) == 1
    assert "payload_json" in bq001[0].message
    assert "raw_headers" in bq001[0].message
    assert "known columns:" in bq001[0].suggestion
    assert bq001[0].estimated_cost_before_usd is not None
    assert bq001[0].estimated_savings_per_run_usd is not None
    assert bq001[0].estimated_savings_per_run_usd > 0


def test_cost_before_after_deduplicates_per_table_and_projects_monthly() -> None:
    catalog = MetadataCatalog(
        tables={
            "prod.analytics.user_events": TableMetadata(
                name="prod.analytics.user_events",
                size_gb=1024.0,  # 1 TB -> $6.25/run full scan
                partition_column="event_timestamp",
                partition_data_type="TIMESTAMP",
            )
        }
    )
    cfg = BQGuardConfig()
    cfg.cost.price_per_tb_usd = 6.25
    cfg.cost.runs_per_month = 720  # hourly
    engine = AnalysisEngine(config=cfg, catalog=catalog)

    # Both BQ001 and BQ002 hit the same 1 TB table — savings must NOT exceed $6.25/run!
    sql = "SELECT * FROM `prod.analytics.user_events`"
    summary = engine.analyze_many([QueryTarget(source_path="hourly.sql", sql=sql)])
    assert summary.total_estimated_savings_per_run_usd <= 6.25
    assert summary.total_estimated_savings_per_run_usd > 5.0
    assert summary.total_estimated_monthly_savings_usd == round(
        summary.total_estimated_savings_per_run_usd * 720, 2
    )

    term = render_terminal(summary, use_color=False)
    assert "Est. Potential Savings:" in term
    assert "720 runs/mo" in term

    data = json.loads(render_json(summary))
    assert data["summary"]["runs_per_month"] == 720
    assert data["summary"]["total_estimated_monthly_savings_usd"] == summary.total_estimated_monthly_savings_usd


def test_markdown_includes_github_suggestion_block_and_rule_doc_links() -> None:
    catalog = MetadataCatalog(
        tables={
            "prod.analytics.user_events": TableMetadata(
                name="prod.analytics.user_events",
                size_gb=2048.0,
                partition_column="event_timestamp",
                partition_data_type="TIMESTAMP",
            )
        }
    )
    sql = """WITH ordered AS (
  SELECT user_id
  FROM `prod.analytics.user_events`
  WHERE DATE(event_timestamp) = '2026-12-03'
  ORDER BY user_id
)
SELECT user_id FROM ordered
"""
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    summary = engine.analyze_many([QueryTarget(source_path="queries/daily.sql", sql=sql)])
    md = render_markdown(summary)

    assert "Est. Potential Savings" in md
    assert "docs/rules/BQ003.md" in md
    assert "```suggestion" in md
    assert "```diff" in md
    assert "TIMESTAMP('2026-12-03 00:00:00')" in md
    assert "ORDER BY user_id" not in md.split("```suggestion", 1)[1]


def test_cli_runs_per_month_flag(tmp_path: Path) -> None:
    meta_file = tmp_path / "metadata.yaml"
    meta_file.write_text(
        """generated_at: "2026-12-04"
tables:
  - name: analytics.events
    size_gb: 2048.0
    partition_column: event_ts
""",
        encoding="utf-8",
    )
    sql_file = tmp_path / "q.sql"
    sql_file.write_text("SELECT user_id FROM analytics.events\n", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        main,
        [
            "check",
            str(sql_file),
            "--metadata",
            str(meta_file),
            "--runs-per-month",
            "100",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["summary"]["runs_per_month"] == 100
    assert payload["summary"]["total_estimated_monthly_savings_usd"] > 1000.0


def test_online_playground_and_pages_workflow_are_valid() -> None:
    root = Path(__file__).resolve().parents[1]
    playground = root / "docs" / "playground" / "index.html"
    workflow = root / ".github" / "workflows" / "pages.yml"

    assert playground.exists()
    html = playground.read_text(encoding="utf-8")
    assert "loadPyodide" in html
    assert 'micropip.install("bqguard")' in html

    assert workflow.exists()
    wf = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    assert "deploy" in wf["jobs"]
