"""Tests for v0.9.0 features: Zero-Config dbt auto-detect, GitLab Code Quality, and GitHub PR Inline Review."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from bqguard.cli import main
from bqguard.config import BQGuardConfig
from bqguard.reporters.github_review import render_github_review
from bqguard.reporters.gitlab import render_gitlab
from bqguard.reporters.terminal import render_terminal
from bqguard.service import CheckRequest, run_check

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_SQL = REPO_ROOT / "examples" / "sql" / "bad_hourly_checkouts.sql"
EXAMPLES_META = REPO_ROOT / "examples" / "metadata.yaml"
EXAMPLES_DBT = REPO_ROOT / "examples" / "dbt_project"


def test_zero_config_mode_flag_and_terminal_tip(tmp_path: Path) -> None:
    sql_file = tmp_path / "query.sql"
    sql_file.write_text(
        "SELECT * FROM `prod.analytics.user_events` WHERE EXTRACT(YEAR FROM event_timestamp) = 2026",
        encoding="utf-8",
    )
    cfg = BQGuardConfig()
    outcome = run_check(cfg, CheckRequest(paths=[str(sql_file)]))
    assert outcome.summary.zero_config_mode is True
    rendered = render_terminal(outcome.summary, use_color=False)
    assert "Zero-Config Mode" in rendered
    assert "bqguard init" in rendered


def test_zero_config_auto_detects_compiled_dbt_project(tmp_path: Path) -> None:
    # Copy minimal compiled dbt structure into tmp_path with dbt_project.yml + target/manifest.json
    dbt_root = tmp_path / "my_dbt_proj"
    target_dir = dbt_root / "target"
    target_dir.mkdir(parents=True)
    (dbt_root / "dbt_project.yml").write_text("name: demo\nversion: '1.0'\n", encoding="utf-8")
    manifest = {
        "nodes": {
            "model.demo.bad_orders": {
                "resource_type": "model",
                "name": "bad_orders",
                "original_file_path": "models/marts/bad_orders.sql",
                "compiled_code": (
                    "SELECT * FROM `prod.analytics.orders` "
                    "WHERE EXTRACT(YEAR FROM order_date) = 2026"
                ),
                "raw_code": "SELECT * FROM {{ ref('stg_orders') }}",
                "config": {"materialized": "table"},
            }
        }
    }
    (target_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    cfg = BQGuardConfig()
    outcome = run_check(cfg, CheckRequest(paths=[str(dbt_root)]))
    assert outcome.summary.auto_detected_dbt_dir == str(dbt_root)
    assert outcome.summary.total_queries == 1
    assert outcome.summary.reports[0].target.source_type == "dbt"
    assert outcome.summary.reports[0].target.model_name == "bad_orders"
    rule_ids = {f.rule_id for f in outcome.summary.reports[0].findings}
    assert "BQ001" in rule_ids
    assert "BQ003" in rule_ids

    rendered = render_terminal(outcome.summary, use_color=False)
    assert "Auto-detected compiled dbt project" in rendered


def test_gitlab_code_quality_reporter_schema() -> None:
    cfg = BQGuardConfig()
    outcome = run_check(
        cfg,
        CheckRequest(paths=[str(EXAMPLES_SQL)], metadata_path=str(EXAMPLES_META)),
    )
    raw = render_gitlab(outcome.summary)
    issues = json.loads(raw)
    assert isinstance(issues, list)
    assert len(issues) >= 3

    for item in issues:
        assert "description" in item and isinstance(item["description"], str)
        assert "check_name" in item and item["check_name"].startswith("BQ")
        assert "fingerprint" in item and len(item["fingerprint"]) == 32
        assert item["severity"] in ("major", "minor", "info")
        loc = item["location"]
        assert "\\" not in loc["path"]
        assert loc["lines"]["begin"] >= 1

    # CLI integration check for --format gitlab
    runner = CliRunner()
    res = runner.invoke(
        main,
        ["check", str(EXAMPLES_SQL), "--metadata", str(EXAMPLES_META), "--format", "gitlab"],
    )
    assert res.exit_code == 1
    parsed = json.loads(res.output)
    assert len(parsed) == len(issues)


def test_github_inline_review_reporter_with_one_click_suggestions() -> None:
    cfg = BQGuardConfig()
    outcome = run_check(
        cfg,
        CheckRequest(paths=[str(EXAMPLES_SQL)], metadata_path=str(EXAMPLES_META)),
    )
    raw = render_github_review(outcome.summary)
    payload = json.loads(raw)

    assert payload["event"] == "REQUEST_CHANGES"
    assert "bqguard — SQL & dbt FinOps Review" in payload["body"]
    assert isinstance(payload["comments"], list)
    assert len(payload["comments"]) >= 3

    # Ensure BQ003 comment includes a 1-click GitHub ```suggestion block
    bq003_comments = [c for c in payload["comments"] if "BQ003" in c["body"]]
    assert len(bq003_comments) == 1
    assert "```suggestion" in bq003_comments[0]["body"]
    assert "e.event_timestamp >= '2026-01-01'" in bq003_comments[0]["body"]
    assert bq003_comments[0]["side"] == "RIGHT"
    assert "\\" not in bq003_comments[0]["path"]

    # CLI integration check for --format github-review
    runner = CliRunner()
    res = runner.invoke(
        main,
        ["check", str(EXAMPLES_SQL), "--metadata", str(EXAMPLES_META), "--format", "github-review"],
    )
    assert res.exit_code == 1
    cli_payload = json.loads(res.output)
    assert cli_payload["event"] == "REQUEST_CHANGES"
    assert len(cli_payload["comments"]) == len(payload["comments"])
