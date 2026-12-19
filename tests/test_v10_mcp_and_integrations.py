"""Tests for v0.10.0: Native MCP Server (in-process + live stdio subprocess), VS Code extension manifests, and Enterprise CI templates."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from bqguard.mcp_server import PROTOCOL_VERSION, handle_request

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER = REPO_ROOT / "run_bqguard.py"
EXAMPLES_SQL = REPO_ROOT / "examples" / "sql" / "bad_hourly_checkouts.sql"
EXAMPLES_META = REPO_ROOT / "examples" / "metadata.yaml"


def test_mcp_initialize_ping_and_tools_list() -> None:
    init_resp = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"]["name"] == "bqguard"

    # Notification has no id -> must return None
    assert handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    ping_resp = handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    names = {t["name"] for t in list_resp["result"]["tools"]}
    assert names == {
        "bqguard_check_sql",
        "bqguard_check_path",
        "bqguard_fix_sql",
        "bqguard_list_rules",
    }


def test_mcp_tools_check_fix_and_list_rules() -> None:
    # 1. List rules
    rules_resp = handle_request(
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "bqguard_list_rules", "arguments": {}}}
    )
    assert rules_resp is not None and rules_resp["result"]["isError"] is False
    rules_data = json.loads(rules_resp["result"]["content"][0]["text"])
    assert rules_data["count"] == 15

    # 2. Check SQL with metadata_yaml
    meta_yaml = EXAMPLES_META.read_text(encoding="utf-8")
    bad_sql = EXAMPLES_SQL.read_text(encoding="utf-8")
    check_resp = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "bqguard_check_sql",
                "arguments": {"sql": bad_sql, "dialect": "bigquery", "metadata_yaml": meta_yaml},
            },
        }
    )
    assert check_resp is not None and check_resp["result"]["isError"] is False
    check_data = json.loads(check_resp["result"]["content"][0]["text"])
    rule_ids = {f["rule_id"] for f in check_data["findings"]}
    assert "BQ001" in rule_ids
    assert "BQ003" in rule_ids

    # 3. Fix SQL surgically
    fix_resp = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "bqguard_fix_sql",
                "arguments": {"sql": bad_sql, "dialect": "bigquery", "metadata_yaml": meta_yaml},
            },
        }
    )
    assert fix_resp is not None and fix_resp["result"]["isError"] is False
    fix_data = json.loads(fix_resp["result"]["content"][0]["text"])
    assert fix_data["changed"] is True
    assert "e.event_timestamp >= '2026-01-01'" in fix_data["fixed_sql"]
    assert "ORDER BY e.event_timestamp DESC" not in fix_data["fixed_sql"]
    assert "@@" in fix_data["unified_diff"]


def test_mcp_live_stdio_subprocess_end_to_end() -> None:
    """Spawn `bqguard mcp` as a real subprocess and exchange live JSON-RPC 2.0 messages over stdio."""
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL_VERSION}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "bqguard_check_path",
                "arguments": {
                    "path": str(EXAMPLES_SQL),
                    "metadata_path": str(EXAMPLES_META),
                    "runs_per_month": 720,
                },
            },
        },
    ]
    stdin_payload = "\n".join(json.dumps(m) for m in messages) + "\n"
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "mcp"],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, f"bqguard mcp failed: {proc.stderr}"
    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(responses) == 3  # notification produces no response
    assert responses[0]["id"] == 1 and responses[0]["result"]["serverInfo"]["name"] == "bqguard"
    assert responses[1]["id"] == 2 and len(responses[1]["result"]["tools"]) == 4

    check_payload = json.loads(responses[2]["result"]["content"][0]["text"])
    assert check_payload["passed"] is False
    assert check_payload["total_errors"] >= 2
    assert check_payload["estimated_savings_per_run_usd"] > 20.0


def test_vscode_extension_and_enterprise_ci_manifests_valid() -> None:
    pkg = json.loads((REPO_ROOT / "integrations" / "vscode-bqguard" / "package.json").read_text(encoding="utf-8"))
    assert pkg["name"] == "bqguard-vscode"
    assert "bqguard.fixFile" in {c["command"] for c in pkg["contributes"]["commands"]}
    assert (REPO_ROOT / "integrations" / "vscode-bqguard" / "src" / "extension.ts").is_file()

    azure_ci = (REPO_ROOT / "examples" / "azure-pipelines.yml").read_text(encoding="utf-8")
    assert "bqguard check" in azure_ci
    bb_ci = (REPO_ROOT / "examples" / "bitbucket-pipelines.yml").read_text(encoding="utf-8")
    assert "bqguard check" in bb_ci


def test_utf8_bom_and_fix_with_json_output_regression(tmp_path: Path) -> None:
    """Ensure UTF-8 BOM SQL files parse cleanly and `--fix --format json` emits pure valid JSON on stdout."""
    sql_file = tmp_path / "bom_arabic.sql"
    sql_file.write_bytes(
        "\ufeff-- تقرير المبيعات 🚀\n"
        "SELECT event_id FROM `prod.analytics.user_events` "
        "WHERE EXTRACT(YEAR FROM event_timestamp) = 2026;\n".encode("utf-8")
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "check",
            str(sql_file),
            "--metadata",
            str(EXAMPLES_META),
            "--fix",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, f"Unexpected rc={proc.returncode}, stderr={proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed["reports"][0]["parse_error"] is None
    assert parsed["reports"][0]["findings"] == []
    fixed_text = sql_file.read_text(encoding="utf-8")
    assert "تقرير المبيعات 🚀" in fixed_text
    assert "event_timestamp >=" in fixed_text
