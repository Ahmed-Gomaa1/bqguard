"""Tests for dbt/metadata loaders, reporters, and CLI commands."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from bqguard.cli import main
from bqguard.loaders.dbt_loader import load_dbt_project
from bqguard.loaders.metadata_loader import load_metadata_file

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = PROJECT_ROOT / "examples"


def test_load_metadata_snapshot_and_suffix_lookup():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    assert len(catalog) == 3

    exact = catalog.lookup("prod.analytics.user_events")
    assert exact is not None
    assert exact.size_gb == 4500.0
    assert exact.partition_column == "event_timestamp"

    # 2-part unambiguous suffix lookup
    by_suffix = catalog.lookup("analytics.user_events")
    assert by_suffix is not None
    assert by_suffix.name == "prod.analytics.user_events"


def test_load_dbt_project_extracts_compiled_models_and_catalog_metadata():
    targets, catalog = load_dbt_project(EXAMPLES_DIR / "dbt_project")
    assert len(targets) == 1
    assert targets[0].source_path == "models/marts/fct_daily_orders.sql"
    assert targets[0].source_type == "dbt"

    meta = catalog.lookup("prod.analytics.user_events")
    assert meta is not None
    assert meta.size_gb > 4000
    assert meta.partition_column == "event_timestamp"


def test_cli_check_bad_vs_good_sql_exit_codes_and_formats():
    runner = CliRunner()

    # Bad query -> exit code 1, flags BQ001/BQ002/BQ003/BQ005/BQ006/BQ007
    bad_res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "sql" / "bad_hourly_checkouts.sql"),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--format",
            "json",
        ],
    )
    assert bad_res.exit_code == 1
    payload = json.loads(bad_res.output)
    assert payload["summary"]["passed"] is False
    rule_ids = {f["rule_id"] for f in payload["reports"][0]["findings"]}
    assert {"BQ001", "BQ002", "BQ003", "BQ005", "BQ006", "BQ007"}.issubset(rule_ids)

    # Good query -> exit code 0, zero findings
    good_res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "sql" / "good_hourly_checkouts.sql"),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--format",
            "markdown",
        ],
    )
    assert good_res.exit_code == 0
    assert "**Status:** `PASSED`" in good_res.output

    # Small table + UNNEST -> exit code 0, zero false positives
    small_res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "sql" / "small_table_and_unnest.sql"),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--no-color",
        ],
    )
    assert small_res.exit_code == 0
    assert "PASSED" in small_res.output


def test_cli_dbt_project_check_and_sync_sql():
    runner = CliRunner()

    dbt_res = runner.invoke(
        main,
        [
            "check",
            "--dbt-dir",
            str(EXAMPLES_DIR / "dbt_project"),
            "--format",
            "markdown",
        ],
    )
    assert dbt_res.exit_code == 1
    assert "models/marts/fct_daily_orders.sql" in dbt_res.output
    assert "BQ001" in dbt_res.output
    assert "BQ003" in dbt_res.output

    sync_res = runner.invoke(main, ["sync-sql", "--dataset", "prod.analytics"])
    assert sync_res.exit_code == 0
    assert "INFORMATION_SCHEMA.TABLE_STORAGE" in sync_res.output
