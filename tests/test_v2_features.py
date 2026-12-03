"""Tests for v0.2 features: auto-fix (--fix/--fix-dry-run), multi-dialect, and git --changed-only."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from click.testing import CliRunner
import sqlglot
from sqlglot import exp

from bqguard.cli import main
from bqguard.config import BQGuardConfig
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.engine.runner import AnalysisEngine
from bqguard.loaders.metadata_loader import load_metadata_file
from bqguard.models import QueryTarget

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = PROJECT_ROOT / "examples"


def test_autofix_rewrites_bq003_and_bq005_and_clears_those_findings():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    sql = """
    WITH sorted_events AS (
      SELECT e.event_id, e.event_timestamp
      FROM `prod.analytics.user_events` e
      WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
      ORDER BY e.event_timestamp DESC
    )
    SELECT event_id, event_timestamp FROM sorted_events
    """
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)
    target = QueryTarget(source_path="query.sql", sql=sql)
    res = fixer.fix_target(target)

    assert res.changed is True
    assert len(res.changes) == 2
    assert "'2026-01-01'" in res.fixed_sql
    assert "'2027-01-01'" in res.fixed_sql
    assert "ORDER BY" not in res.fixed_sql.upper()
    assert "--- a/query.sql" in res.unified_diff()

    # Re-analyzing the fixed SQL should have ZERO findings!
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    after = engine.analyze_target(QueryTarget(source_path="query.sql", sql=res.fixed_sql))
    assert after.parse_error is None
    assert after.findings == []


def test_autofix_preserves_or_precedence_with_parentheses():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    sql = """
    SELECT e.event_id
    FROM `prod.analytics.user_events` e
    WHERE DATE(e.event_timestamp) = '2026-12-03' OR e.country_code = 'EG'
    """
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)
    res = fixer.fix_target(QueryTarget(source_path="or_test.sql", sql=sql))
    assert res.changed is True
    ast = sqlglot.parse_one(res.fixed_sql, read="bigquery")
    where = ast.find(exp.Where).this
    assert isinstance(where, exp.Or)
    assert isinstance(where.this, exp.Paren)
    assert isinstance(where.this.this, exp.And)


def test_cli_fix_dry_run_and_in_place_fix(tmp_path: Path):
    query_file = tmp_path / "fixme.sql"
    original = (
        "SELECT e.event_id\n"
        "FROM `prod.analytics.user_events` e\n"
        "WHERE DATE(e.event_timestamp) = '2026-12-03'\n"
    )
    query_file.write_text(original, encoding="utf-8")

    runner = CliRunner()
    # 1. --fix-dry-run previews diff but does NOT overwrite file
    dry_res = runner.invoke(
        main,
        [
            "check",
            str(query_file),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--fix-dry-run",
            "--no-color",
        ],
    )
    assert dry_res.exit_code == 1
    assert "[DRY-RUN FIX]" in dry_res.output
    assert query_file.read_text(encoding="utf-8") == original

    # 2. --fix writes rewritten query and passes check immediately!
    fix_res = runner.invoke(
        main,
        [
            "check",
            str(query_file),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--fix",
            "--no-color",
        ],
    )
    assert fix_res.exit_code == 0
    assert "[FIXED]" in fix_res.output
    assert "PASSED" in fix_res.output
    updated = query_file.read_text(encoding="utf-8")
    assert "TIMESTAMP('2026-12-03 00:00:00')" in updated
    assert "TIMESTAMP('2026-12-04 00:00:00')" in updated


def test_multi_dialect_snowflake_and_databricks_examples():
    runner = CliRunner()
    meta_path = str(EXAMPLES_DIR / "multi_dialect" / "metadata.yaml")

    # Snowflake: allows LATERAL FLATTEN (no BQ004), catches BQ003 (TO_DATE), BQ005, BQ006 (UNION)
    sf_res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "multi_dialect" / "snowflake_events.sql"),
            "--dialect",
            "snowflake",
            "--metadata",
            meta_path,
            "--format",
            "json",
        ],
    )
    assert sf_res.exit_code == 1
    sf_payload = json.loads(sf_res.output)
    sf_rules = {f["rule_id"] for f in sf_payload["reports"][0]["findings"]}
    assert {"BQ003", "BQ005", "BQ006"}.issubset(sf_rules)
    assert "BQ004" not in sf_rules

    # Databricks: allows LATERAL VIEW EXPLODE (no BQ004), catches BQ003 (YEAR), BQ007 (LIKE '%...')
    dbx_res = runner.invoke(
        main,
        [
            "check",
            str(EXAMPLES_DIR / "multi_dialect" / "databricks_clickstream.sql"),
            "--dialect",
            "databricks",
            "--metadata",
            meta_path,
            "--format",
            "json",
        ],
    )
    assert dbx_res.exit_code == 1
    dbx_payload = json.loads(dbx_res.output)
    dbx_rules = {f["rule_id"] for f in dbx_payload["reports"][0]["findings"]}
    assert {"BQ003", "BQ007"}.issubset(dbx_rules)
    assert "BQ004" not in dbx_rules


def test_sync_sql_all_three_dialects():
    runner = CliRunner()

    bq = runner.invoke(main, ["sync-sql", "--dataset", "prod.analytics", "--dialect", "bigquery"])
    assert bq.exit_code == 0
    assert "IGNORE NULLS" in bq.output

    sf = runner.invoke(main, ["sync-sql", "--dataset", "PROD_DW.ANALYTICS", "--dialect", "snowflake"])
    assert sf.exit_code == 0
    assert "INFORMATION_SCHEMA.TABLES" in sf.output

    dbx = runner.invoke(main, ["sync-sql", "--dataset", "main.lakehouse", "--dialect", "databricks"])
    assert dbx.exit_code == 0
    assert "information_schema.tables" in dbx.output


def test_git_changed_only_and_base_ref(tmp_path: Path):
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(tmp_path), check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "dev@example.com")
    git("config", "user.name", "Dev")

    # Commit 1: an existing bad SQL file on main (should NOT be checked when unchanged!)
    old_bad = tmp_path / "legacy_bad.sql"
    old_bad.write_text("SELECT * FROM `prod.analytics.user_events`\n", encoding="utf-8")
    git("add", "legacy_bad.sql")
    git("commit", "-m", "Initial commit on main")

    # Create feature branch and add a clean new query
    git("checkout", "-b", "feat/clean-query")
    new_good = tmp_path / "new_clean.sql"
    new_good.write_text(
        "SELECT event_id FROM `prod.analytics.user_events` "
        "WHERE event_timestamp >= TIMESTAMP('2026-12-03')\n",
        encoding="utf-8",
    )
    git("add", "new_clean.sql")
    git("commit", "-m", "Add clean query")

    runner = CliRunner()
    # Checking against base-ref `main` should inspect ONLY `new_clean.sql` and PASS!
    res = runner.invoke(
        main,
        [
            "check",
            str(tmp_path),
            "--metadata",
            str(EXAMPLES_DIR / "metadata.yaml"),
            "--changed-only",
            "--base-ref",
            "main",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert payload["summary"]["total_queries"] == 1
    assert payload["reports"][0]["target"]["source_path"].endswith("new_clean.sql")
    assert payload["summary"]["passed"] is True
