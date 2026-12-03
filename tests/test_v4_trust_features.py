"""Tests for v0.4.0 trust & adoption features: type/timezone-safe auto-fix, metadata TTL, baseline, SARIF."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from bqguard.cli import main
from bqguard.config import BQGuardConfig
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.loaders.metadata_loader import load_metadata_file
from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata
from bqguard.service import BQGuardError, CheckRequest, run_check

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = PROJECT_ROOT / "examples"


def test_autofix_skips_timezone_shifted_predicates():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)

    tz_date_sql = """
    SELECT e.event_id
    FROM `prod.analytics.user_events` e
    WHERE DATE(e.event_timestamp, 'Africa/Cairo') = '2026-12-03'
    """
    res1 = fixer.fix_target(QueryTarget(source_path="tz1.sql", sql=tz_date_sql))
    assert res1.changed is False

    tz_extract_sql = """
    SELECT e.event_id
    FROM `prod.analytics.user_events` e
    WHERE EXTRACT(YEAR FROM e.event_timestamp AT TIME ZONE 'Africa/Cairo') = 2026
    """
    res2 = fixer.fix_target(QueryTarget(source_path="tz2.sql", sql=tz_extract_sql))
    assert res2.changed is False


def test_autofix_respects_date_and_datetime_partition_data_types():
    catalog = MetadataCatalog()
    catalog.add(
        TableMetadata(
            name="prod.analytics.daily_orders",
            size_gb=500.0,
            partition_column="order_date",
            partition_data_type="DATE",
        )
    )
    catalog.add(
        TableMetadata(
            name="prod.analytics.local_events",
            size_gb=500.0,
            partition_column="event_dt",
            partition_data_type="DATETIME",
        )
    )
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)

    # DATE column wrapped in DATE() -> direct DATE equality
    date_res = fixer.fix_target(
        QueryTarget(
            source_path="date_col.sql",
            sql="SELECT id FROM `prod.analytics.daily_orders` WHERE DATE(order_date) = '2026-12-03'",
        )
    )
    assert date_res.changed is True
    assert date_res.strategy == "surgical"
    assert "order_date = DATE('2026-12-03')" in date_res.fixed_sql

    # DATE column wrapped in EXTRACT(YEAR ...) -> DATE() range
    year_res = fixer.fix_target(
        QueryTarget(
            source_path="date_year.sql",
            sql="SELECT id FROM `prod.analytics.daily_orders` WHERE EXTRACT(YEAR FROM order_date) = 2026",
        )
    )
    assert year_res.changed is True
    assert "DATE('2026-01-01')" in year_res.fixed_sql
    assert "DATE('2027-01-01')" in year_res.fixed_sql

    # DATETIME column wrapped in DATE() -> DATETIME() range
    dt_res = fixer.fix_target(
        QueryTarget(
            source_path="dt_col.sql",
            sql="SELECT id FROM `prod.analytics.local_events` WHERE DATE(event_dt) = '2026-12-03'",
        )
    )
    assert dt_res.changed is True
    assert "DATETIME('2026-12-03 00:00:00')" in dt_res.fixed_sql
    assert "DATETIME('2026-12-04 00:00:00')" in dt_res.fixed_sql


@pytest.mark.parametrize(
    ("target_date", "expected_next"),
    [
        ("2024-02-28", "2024-02-29"),  # leap year Feb 28 -> Feb 29
        ("2024-02-29", "2024-03-01"),  # leap year Feb 29 -> Mar 1
        ("2026-12-31", "2027-01-01"),  # year rollover Dec 31 -> Jan 1
    ],
)
def test_autofix_calendar_boundary_dates(target_date: str, expected_next: str):
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)
    sql = (
        "SELECT e.event_id FROM `prod.analytics.user_events` e "
        f"WHERE DATE(e.event_timestamp) = '{target_date}'"
    )
    res = fixer.fix_target(QueryTarget(source_path="boundary.sql", sql=sql))
    assert res.changed is True
    assert f"TIMESTAMP('{target_date} 00:00:00')" in res.fixed_sql
    assert f"TIMESTAMP('{expected_next} 00:00:00')" in res.fixed_sql


def test_metadata_freshness_ttl_warning_and_strict_failure(tmp_path: Path):
    stale_meta = tmp_path / "stale_metadata.yaml"
    stale_meta.write_text(
        'generated_at: "2020-01-01"\n'
        "tables:\n"
        "  - name: prod.analytics.user_events\n"
        "    size_gb: 4500.0\n"
        "    partition_column: event_timestamp\n",
        encoding="utf-8",
    )

    # Default mode: emits metadata_warning without failing check on a good query
    cfg_warn = BQGuardConfig(max_metadata_age_days=30, fail_on_stale_metadata=False)
    outcome = run_check(
        cfg_warn,
        CheckRequest(
            paths=[str(EXAMPLES_DIR / "sql" / "good_hourly_checkouts.sql")],
            metadata_path=str(stale_meta),
        ),
    )
    assert outcome.summary.passed is True
    assert outcome.summary.metadata_warning is not None
    assert "days old" in outcome.summary.metadata_warning

    # Strict mode: raises BQGuardError when metadata exceeds TTL
    cfg_strict = BQGuardConfig(max_metadata_age_days=30, fail_on_stale_metadata=True)
    with pytest.raises(BQGuardError, match="days old"):
        run_check(
            cfg_strict,
            CheckRequest(
                paths=[str(EXAMPLES_DIR / "sql" / "good_hourly_checkouts.sql")],
                metadata_path=str(stale_meta),
            ),
        )


def test_baseline_suppresses_legacy_even_after_line_shift_and_catches_new_violations(tmp_path: Path):
    sql_file = tmp_path / "legacy.sql"
    sql_file.write_text(
        "SELECT * FROM `prod.analytics.user_events`\n"
        "WHERE event_timestamp >= TIMESTAMP('2026-12-03')\n",
        encoding="utf-8",
    )
    baseline_file = tmp_path / ".bqguard-baseline.json"
    runner = CliRunner()

    # 1. Generate baseline
    gen = runner.invoke(
        main,
        [
            "baseline",
            str(sql_file),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "-o",
            str(baseline_file),
        ],
    )
    assert gen.exit_code == 0
    assert baseline_file.exists()

    # 2. Shift line numbers by adding comments at the top -> still suppressed and PASSES!
    sql_file.write_text(
        "-- Added comment line 1\n"
        "-- Added comment line 2\n"
        "SELECT * FROM `prod.analytics.user_events`\n"
        "WHERE event_timestamp >= TIMESTAMP('2026-12-03')\n",
        encoding="utf-8",
    )
    chk_pass = runner.invoke(
        main,
        [
            "check",
            str(sql_file),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--baseline",
            str(baseline_file),
            "--no-color",
        ],
    )
    assert chk_pass.exit_code == 0
    assert "Suppressed by baseline: 1" in chk_pass.output

    # 3. Introduce a NEW violation (BQ003) -> FAILS on the new violation only!
    sql_file.write_text(
        "-- Added comment line 1\n"
        "SELECT * FROM `prod.analytics.user_events`\n"
        "WHERE DATE(event_timestamp) = '2026-12-03'\n",
        encoding="utf-8",
    )
    chk_fail = runner.invoke(
        main,
        [
            "check",
            str(sql_file),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--baseline",
            str(baseline_file),
            "--format",
            "json",
        ],
    )
    assert chk_fail.exit_code == 1
    payload = json.loads(chk_fail.output)
    assert payload["summary"]["baseline_suppressed_count"] == 1
    new_rules = [f["rule_id"] for f in payload["reports"][0]["findings"]]
    assert new_rules == ["BQ003"]


def test_sarif_output_format_structure():
    runner = CliRunner()
    res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "sql" / "bad_hourly_checkouts.sql"),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--format",
            "sarif",
        ],
    )
    assert res.exit_code == 1
    sarif = json.loads(res.output)
    assert sarif["version"] == "2.1.0"
    assert sarif["$schema"].endswith("sarif-2.1.0.json")
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "bqguard"
    rule_ids = {r["id"] for r in run["tool"]["driver"]["rules"]}
    assert {"BQ001", "BQ002", "BQ003", "BQ004", "BQ005", "BQ006", "BQ007", "BQ008"}.issubset(rule_ids)
    result_rule_ids = {r["ruleId"] for r in run["results"]}
    assert {"BQ001", "BQ002", "BQ003", "BQ005", "BQ006", "BQ007"}.issubset(result_rule_ids)
    assert all(r["locations"][0]["physicalLocation"]["region"]["startLine"] >= 1 for r in run["results"])
