"""Tests for v0.3.0 architecture refactoring, surgical patching, line accuracy, and rule fixes."""

from __future__ import annotations

import http.client
import threading
from pathlib import Path

from bqguard.config import BQGuardConfig, DEFAULT_RULE_SEVERITIES, load_config
from bqguard.engine import patching
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.engine.runner import AnalysisEngine
from bqguard.loaders.metadata_loader import load_metadata_file
from bqguard.models import MetadataCatalog, QueryTarget, Severity, TableMetadata
from bqguard.rules.builtin import ALL_RULES
from bqguard.rules.specs import RULE_SPECS, SPECS_BY_ID
from bqguard.service import CheckRequest, analyze_sql_text, run_check
from bqguard.web.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = PROJECT_ROOT / "examples"


def test_rule_specs_registry_consistency():
    assert {spec.id for spec in RULE_SPECS} == set(SPECS_BY_ID.keys())
    for rule in ALL_RULES:
        assert rule.rule_id in SPECS_BY_ID
        spec = SPECS_BY_ID[rule.rule_id]
        assert rule.rule_name == spec.name
        assert rule.description == spec.description

    for rule_id, sev in DEFAULT_RULE_SEVERITIES.items():
        assert rule_id in SPECS_BY_ID
        assert sev == SPECS_BY_ID[rule_id].default_severity

    autofix_ids = {spec.id for spec in RULE_SPECS if spec.autofix}
    assert autofix_ids == {"BQ003", "BQ005"}


def test_line_accuracy_for_bq003_and_bq002():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    sql = (
        "-- Header comment\n"
        "SELECT e.event_id\n"
        "FROM `prod.analytics.user_events` AS e\n"
        "WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026\n"
        "UNION ALL\n"
        "SELECT l.event_id\n"
        "FROM `prod.analytics.legacy_checkouts` AS l\n"
    )
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    report = engine.analyze_target(QueryTarget(source_path="lines.sql", sql=sql))

    bq003 = [f for f in report.findings if f.rule_id == "BQ003"]
    bq002 = [f for f in report.findings if f.rule_id == "BQ002"]
    assert len(bq003) == 1
    assert bq003[0].line == 4
    assert len(bq002) == 1
    assert bq002[0].line == 7


def test_inline_ignore_works_on_exact_same_line():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    sql = (
        "SELECT e.event_id\n"
        "FROM `prod.analytics.user_events` e\n"
        "WHERE e.country_code = 'EG'\n"
        "  AND DATE(e.event_timestamp) = '2026-12-03' -- bqguard: ignore=BQ003\n"
    )
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    report = engine.analyze_target(QueryTarget(source_path="ignore_same_line.sql", sql=sql))
    assert not any(f.rule_id == "BQ003" for f in report.findings)


def test_surgical_autofix_preserves_comments_untouched_lines_and_semicolon():
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    sql = (
        "-- header comment stays intact\n"
        "WITH sorted_events AS (\n"
        "  SELECT e.event_id, e.event_timestamp -- inline comment preserved\n"
        "  FROM `prod.analytics.user_events` e\n"
        "  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026\n"
        "  ORDER BY e.event_timestamp DESC\n"
        ")\n"
        "SELECT event_id, event_timestamp FROM sorted_events;\n"
    )
    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)
    res = fixer.fix_target(QueryTarget(source_path="surgical.sql", sql=sql))

    assert res.changed is True
    assert res.strategy == "surgical"
    assert "-- header comment stays intact" in res.fixed_sql
    assert "-- inline comment preserved" in res.fixed_sql
    assert res.fixed_sql.rstrip().endswith(";")

    orig_lines = sql.splitlines()
    fixed_lines = res.fixed_sql.splitlines()
    assert fixed_lines[0] == orig_lines[0]
    assert fixed_lines[1] == orig_lines[1]
    assert fixed_lines[2] == orig_lines[2]
    assert fixed_lines[3] == orig_lines[3]
    assert "e.event_timestamp >= '2026-01-01' AND e.event_timestamp < '2027-01-01'" in fixed_lines[4]
    assert "ORDER BY" not in res.fixed_sql
    assert fixed_lines[-1] == orig_lines[-1]


def test_autofix_falls_back_to_rerender_when_span_unavailable(monkeypatch):
    catalog = load_metadata_file(EXAMPLES_DIR / "metadata.yaml")
    sql = (
        "SELECT e.event_id\n"
        "FROM `prod.analytics.user_events` e\n"
        "WHERE DATE(e.event_timestamp) = '2026-12-03';\n"
    )
    monkeypatch.setattr(patching, "predicate_span", lambda node, tokens: None)

    fixer = SQLAutoFixer(config=BQGuardConfig(), catalog=catalog)
    res = fixer.fix_target(QueryTarget(source_path="fallback.sql", sql=sql))

    assert res.changed is True
    assert res.strategy == "rerender"
    assert res.fixed_sql.rstrip().endswith(";")

    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    after = engine.analyze_target(QueryTarget(source_path="fallback.sql", sql=res.fixed_sql))
    assert after.parse_error is None
    assert not any(f.rule_id == "BQ003" for f in after.findings)


def test_bq001_downgrades_to_warning_with_empty_catalog():
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=MetadataCatalog())
    report = engine.analyze_target(
        QueryTarget(source_path="unknown.sql", sql="SELECT * FROM `proj.ds.unknown_table`")
    )
    bq001 = [f for f in report.findings if f.rule_id == "BQ001"]
    assert len(bq001) == 1
    assert bq001[0].severity == Severity.WARNING


def test_bq002_ignores_partition_column_used_only_in_join_on():
    catalog = MetadataCatalog()
    catalog.add(
        TableMetadata(
            name="prod.analytics.user_events",
            size_gb=4500.0,
            partition_column="event_timestamp",
        )
    )
    catalog.add(
        TableMetadata(
            name="prod.analytics.sessions",
            size_gb=50.0,
        )
    )
    sql = """
    SELECT e.event_id
    FROM `prod.analytics.user_events` e
    JOIN `prod.analytics.sessions` s
      ON e.event_timestamp = s.started_at
    WHERE s.country_code = 'EG'
    """
    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    report = engine.analyze_target(QueryTarget(source_path="join_only.sql", sql=sql))
    assert any(f.rule_id == "BQ002" for f in report.findings)


def test_load_config_resolves_relative_metadata_path(tmp_path: Path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    meta_file = cfg_dir / "meta.yaml"
    meta_file.write_text("tables: []\n", encoding="utf-8")
    cfg_file = cfg_dir / "bqguard.yaml"
    cfg_file.write_text("metadata_path: meta.yaml\n", encoding="utf-8")

    loaded = load_config(cfg_file)
    assert loaded.metadata_path == str(meta_file)


def test_service_run_check_and_analyze_sql_text():
    cfg = BQGuardConfig()
    outcome = run_check(
        cfg,
        CheckRequest(
            paths=[str(EXAMPLES_DIR / "sql" / "good_hourly_checkouts.sql")],
            metadata_path=str(EXAMPLES_DIR / "metadata.yaml"),
        ),
    )
    assert outcome.summary.passed is True
    assert outcome.summary.total_queries == 1

    web_res = analyze_sql_text(
        sql="SELECT * FROM `prod.analytics.dim_countries`",
        dialect="bigquery",
        metadata_yaml=(EXAMPLES_DIR / "metadata.yaml").read_text(encoding="utf-8"),
        min_table_size_gb=0.0,
    )
    assert set(["passed", "findings", "markdown"]).issubset(web_res.keys())
    # min_table_size_gb=0.0 must NOT fall back to 1.0 (0.002 GB >= 0.0 -> BQ001 triggers)
    assert any(f["rule_id"] == "BQ001" for f in web_res["findings"])


def test_web_server_rejects_oversized_post_with_413():
    server = create_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            # Send only headers with oversized Content-Length to avoid Linux loopback BrokenPipeError
            # when the server immediately rejects with 413 before reading the body.
            conn.putrequest("POST", "/api/analyze")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(1_000_050))
            conn.endheaders()
            resp = conn.getresponse()
            assert resp.status == 413
            assert b"Request body too large" in resp.read()
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
