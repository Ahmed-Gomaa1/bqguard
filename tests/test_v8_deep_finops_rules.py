"""Tests for v0.8.0 deep FinOps rules (BQ012-BQ015) and PR monthly budget gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

from click.testing import CliRunner

from bqguard.cli import main
from bqguard.config import BQGuardConfig
from bqguard.engine.runner import AnalysisEngine
from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata


def _catalog() -> MetadataCatalog:
    return MetadataCatalog(
        tables={
            "prod.analytics.user_events": TableMetadata(
                name="prod.analytics.user_events",
                size_gb=2000.0,
                partition_column="event_timestamp",
                partition_data_type="TIMESTAMP",
                cluster_columns=["user_id", "country_code"],
            ),
            "prod.analytics.orders": TableMetadata(
                name="prod.analytics.orders",
                size_gb=800.0,
                partition_column="order_date",
                partition_data_type="DATE",
                cluster_columns=["customer_id"],
            ),
            "prod.analytics.dim_countries": TableMetadata(
                name="prod.analytics.dim_countries",
                size_gb=0.002,
            ),
        }
    )


def test_bq012_unnecessary_select_distinct_group_by_and_star() -> None:
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_catalog())

    # 1. Redundant DISTINCT + GROUP BY -> flagged
    sql_gb = """
    SELECT DISTINCT user_id, country_code
    FROM `prod.analytics.user_events`
    WHERE event_timestamp >= TIMESTAMP('2026-12-01')
    GROUP BY user_id, country_code
    """
    r_gb = engine.analyze_target(QueryTarget(source_path="gb.sql", sql=sql_gb))
    assert any(f.rule_id == "BQ012" for f in r_gb.findings)

    # 2. SELECT DISTINCT * on large table -> flagged
    sql_star = """
    SELECT DISTINCT *
    FROM `prod.analytics.user_events`
    WHERE event_timestamp >= TIMESTAMP('2026-12-01')
    """
    r_star = engine.analyze_target(QueryTarget(source_path="star.sql", sql=sql_star))
    assert any(f.rule_id == "BQ012" for f in r_star.findings)

    # 3. Legitimate SELECT DISTINCT user_id (no GROUP BY, no *) -> NOT flagged
    sql_ok = """
    SELECT DISTINCT user_id
    FROM `prod.analytics.user_events`
    WHERE event_timestamp >= TIMESTAMP('2026-12-01')
    """
    r_ok = engine.analyze_target(QueryTarget(source_path="ok.sql", sql=sql_ok))
    assert not any(f.rule_id == "BQ012" for f in r_ok.findings)


def test_bq013_cast_wrapped_and_unclustered_large_table_join() -> None:
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_catalog())

    # 1. Type-cast JOIN key -> flagged
    sql_cast = """
    SELECT e.user_id, o.order_id
    FROM `prod.analytics.user_events` e
    JOIN `prod.analytics.orders` o
      ON CAST(e.user_id AS STRING) = o.customer_id
    WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')
      AND o.order_date >= DATE('2026-12-01')
    """
    r_cast = engine.analyze_target(QueryTarget(source_path="cast_join.sql", sql=sql_cast))
    assert any(f.rule_id == "BQ013" and "CAST" in f.message for f in r_cast.findings)

    # 2. Large-table JOIN bypassing cluster key (`customer_id`) -> flagged
    sql_unclust = """
    SELECT e.user_id, o.order_id
    FROM `prod.analytics.user_events` e
    JOIN `prod.analytics.orders` o
      ON e.user_id = o.legacy_ref_id
    WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')
      AND o.order_date >= DATE('2026-12-01')
    """
    r_unclust = engine.analyze_target(QueryTarget(source_path="unclust.sql", sql=sql_unclust))
    assert any(f.rule_id == "BQ013" and "unclustered" in f.message for f in r_unclust.findings)

    # 3. Clean JOIN using cluster key `customer_id` -> NOT flagged
    sql_clean = """
    SELECT e.user_id, o.order_id
    FROM `prod.analytics.user_events` e
    JOIN `prod.analytics.orders` o
      ON e.user_id = o.customer_id
    WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')
      AND o.order_date >= DATE('2026-12-01')
    """
    r_clean = engine.analyze_target(QueryTarget(source_path="clean.sql", sql=sql_clean))
    assert not any(f.rule_id == "BQ013" for f in r_clean.findings)


def test_bq014_repeated_subquery_scan_on_large_table() -> None:
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_catalog())
    sql = """
    SELECT a.user_id
    FROM (SELECT user_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) a
    JOIN (SELECT user_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')) b
      ON a.user_id = b.user_id
    """
    rep = engine.analyze_target(QueryTarget(source_path="subq.sql", sql=sql))
    assert any(f.rule_id == "BQ014" for f in rep.findings)


def test_bq015_dbt_hardcoded_full_refresh() -> None:
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=_catalog())

    bad_dbt = QueryTarget(
        source_path="models/fct_events.sql",
        model_name="fct_events",
        source_type="dbt",
        dbt_materialized="incremental",
        sql="SELECT user_id FROM `prod.analytics.user_events` WHERE event_timestamp >= TIMESTAMP('2026-12-01')",
        raw_code="{{ config(materialized='incremental', full_refresh=true) }}\nSELECT user_id FROM {{ source('a', 'b') }} {% if is_incremental() %} WHERE 1=1 {% endif %}",
    )
    r_bad = engine.analyze_target(bad_dbt)
    assert any(f.rule_id == "BQ015" for f in r_bad.findings)

    good_dbt = bad_dbt.model_copy(
        update={
            "raw_code": "{{ config(materialized='incremental') }}\nSELECT user_id FROM {{ source('a', 'b') }} {% if is_incremental() %} WHERE 1=1 {% endif %}"
        }
    )
    r_good = engine.analyze_target(good_dbt)
    assert not any(f.rule_id == "BQ015" for f in r_good.findings)


def test_pr_monthly_budget_gate_fails_on_cost_regression(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)

    meta = repo / "metadata.yaml"
    meta.write_text(
        """generated_at: "2026-12-04"
tables:
  - name: prod.analytics.user_events
    size_gb: 2048.0
    partition_column: event_timestamp
    partition_data_type: TIMESTAMP
""",
        encoding="utf-8",
    )
    sql_file = repo / "events.sql"
    # main: clean pruned query (~$0.21/run)
    sql_file.write_text(
        "SELECT user_id FROM `prod.analytics.user_events` "
        "WHERE event_timestamp >= TIMESTAMP('2026-12-01')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "clean base"], cwd=repo, check=True, capture_output=True)

    # PR: accidentally removes partition filter (+$12+/run -> +$360+/mo)
    subprocess.run(["git", "checkout", "-b", "feat/regress"], cwd=repo, check=True, capture_output=True)
    sql_file.write_text(
        "SELECT user_id FROM `prod.analytics.user_events` LIMIT 100\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "events.sql"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "regression"], cwd=repo, check=True, capture_output=True)

    runner = CliRunner()
    res = runner.invoke(
        main,
        [
            "check",
            str(sql_file),
            "--metadata",
            str(meta),
            "--preset",
            "lenient",  # even when rules are warnings only, the PR monthly budget gate MUST fail!
            "--changed-only",
            "--base-ref",
            "main",
            "--runs-per-month",
            "30",
            "--max-pr-monthly-increase-usd",
            "50.0",
            "--format",
            "markdown",
        ],
    )
    assert res.exit_code == 1
    assert "PR Budget Gate Failed:" in res.output


def test_v8_adversarial_edge_cases_and_sarif_15_rules() -> None:
    import json
    from bqguard.reporters.sarif import render_sarif

    from bqguard import __version__

    runner = CliRunner()
    v = runner.invoke(main, ["--version"])
    assert v.exit_code == 0 and __version__ in v.output

    r_rules = runner.invoke(main, ["rules"])
    for i in range(1, 16):
        assert f"BQ{i:03d}" in r_rules.output

    eng = AnalysisEngine(config=BQGuardConfig(), catalog=_catalog())

    # BQ012 skips SELECT DISTINCT * on tiny lookup table
    r_small_dist = eng.analyze_target(
        QueryTarget(source_path="small.sql", sql="SELECT DISTINCT * FROM `prod.analytics.dim_countries`")
    )
    assert not any(f.rule_id == "BQ012" for f in r_small_dist.findings)

    # BQ013 catches LOWER() wrapped JOIN key & skips unclustered JOIN against small lookup table
    r_lower = eng.analyze_target(
        QueryTarget(
            source_path="lower.sql",
            sql=(
                "SELECT e.user_id FROM `prod.analytics.user_events` e "
                "JOIN `prod.analytics.orders` o ON LOWER(e.email) = o.email "
                "WHERE e.event_timestamp >= TIMESTAMP('2026-12-01') AND o.order_date >= DATE('2026-12-01')"
            ),
        )
    )
    assert any(f.rule_id == "BQ013" and "LOWER" in f.message for f in r_lower.findings)

    r_small_join = eng.analyze_target(
        QueryTarget(
            source_path="sjoin.sql",
            sql=(
                "SELECT e.user_id FROM `prod.analytics.user_events` e "
                "JOIN `prod.analytics.dim_countries` d ON e.country = d.code "
                "WHERE e.event_timestamp >= TIMESTAMP('2026-12-01')"
            ),
        )
    )
    assert not any(f.rule_id == "BQ013" for f in r_small_join.findings)

    # BQ014 skips repeated subquery on tiny lookup table
    r_sub_small = eng.analyze_target(
        QueryTarget(
            source_path="ssub.sql",
            sql=(
                "SELECT a.code FROM (SELECT code FROM `prod.analytics.dim_countries`) a "
                "JOIN (SELECT code FROM `prod.analytics.dim_countries`) b ON a.code = b.code"
            ),
        )
    )
    assert not any(f.rule_id == "BQ014" for f in r_sub_small.findings)

    # BQ015 ignores full_refresh=false and catches full_refresh = True (spaces + mixed case)
    r_fr_false = eng.analyze_target(
        QueryTarget(
            source_path="m.sql",
            model_name="m",
            source_type="dbt",
            dbt_materialized="incremental",
            sql="SELECT 1",
            raw_code="{{ config(materialized='incremental', full_refresh=false) }} {% if is_incremental() %} {% endif %}",
        )
    )
    assert not any(f.rule_id == "BQ015" for f in r_fr_false.findings)

    r_fr_true = eng.analyze_target(
        QueryTarget(
            source_path="m.sql",
            model_name="m",
            source_type="dbt",
            dbt_materialized="incremental",
            sql="SELECT 1",
            raw_code="{{ config(materialized='incremental', full_refresh = True) }} {% if is_incremental() %} {% endif %}",
        )
    )
    assert any(f.rule_id == "BQ015" for f in r_fr_true.findings)

    # SARIF 2.1.0 includes all 15 rule specs
    sarif_obj = json.loads(
        render_sarif(
            eng.analyze_many(
                [QueryTarget(source_path="a.sql", sql="SELECT * FROM `prod.analytics.user_events`")]
            )
        )
    )
    assert len(sarif_obj["runs"][0]["tool"]["driver"]["rules"]) == 15

