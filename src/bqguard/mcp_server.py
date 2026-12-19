"""Zero-dependency Model Context Protocol (MCP) server over stdio for bqguard.

Exposes bqguard's offline SQL & dbt FinOps guardrail directly to AI coding agents
(Claude Code, Cursor, Windsurf, Antigravity, and any MCP-compatible client).

Run via:
    bqguard mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from bqguard import __version__
from bqguard.config import BQGuardConfig, load_config
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.loaders.metadata_loader import load_metadata_text
from bqguard.models import QueryTarget
from bqguard.rules.specs import RULE_SPECS
from bqguard.service import BQGuardError, CheckRequest, analyze_sql_text, run_check

PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "bqguard_check_sql",
        "description": (
            "Analyze a raw SQL query offline for BigQuery, Snowflake, or Databricks SQL "
            "FinOps anti-patterns (BQ001-BQ015), broken partition pruning, and estimated USD savings. "
            "Requires zero warehouse credentials."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "The SQL query text to analyze.",
                },
                "dialect": {
                    "type": "string",
                    "enum": ["bigquery", "snowflake", "databricks"],
                    "default": "bigquery",
                    "description": "Target SQL warehouse dialect.",
                },
                "metadata_yaml": {
                    "type": "string",
                    "default": "",
                    "description": "Optional offline metadata.yaml content with table sizes and partition/cluster keys.",
                },
                "min_table_size_gb": {
                    "type": "number",
                    "default": 1.0,
                    "description": "Minimum table size in GB before large-table rules trigger.",
                },
            },
            "required": ["sql"],
        },
    },
    {
        "name": "bqguard_check_path",
        "description": (
            "Analyze a local .sql file, directory, or compiled dbt project (auto-detects dbt_project.yml + "
            "target/manifest.json in Zero-Config Mode) for FinOps violations and estimated savings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to a .sql file, directory, or compiled dbt project root.",
                },
                "dialect": {
                    "type": "string",
                    "enum": ["bigquery", "snowflake", "databricks"],
                    "default": "bigquery",
                },
                "metadata_path": {
                    "type": "string",
                    "description": "Optional path to metadata.yaml or metadata.json snapshot.",
                },
                "runs_per_month": {
                    "type": "integer",
                    "default": 30,
                    "description": "Expected monthly query executions for projected savings (e.g. 30 daily, 720 hourly).",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "bqguard_fix_sql",
        "description": (
            "Apply safe, surgical AST auto-fixes (BQ003 non-SARGable predicates, BQ005 wasted ORDER BY in CTEs) "
            "to a SQL query while preserving comments, indentation, backticks, and formatting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "The SQL query text to auto-fix.",
                },
                "dialect": {
                    "type": "string",
                    "enum": ["bigquery", "snowflake", "databricks"],
                    "default": "bigquery",
                },
                "metadata_yaml": {
                    "type": "string",
                    "default": "",
                    "description": "Optional offline metadata.yaml content for type-safe partition rewrites.",
                },
            },
            "required": ["sql"],
        },
    },
    {
        "name": "bqguard_list_rules",
        "description": "List all 15 built-in bqguard FinOps rules (BQ001-BQ015) with default severity and auto-fix support.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def _normalize_dialect(dialect: Any) -> str:
    low = str(dialect or "bigquery").lower()
    return low if low in ("bigquery", "snowflake", "databricks") else "bigquery"


def _call_tool(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Execute an MCP tool call and return (result_dict, is_error)."""
    if name == "bqguard_list_rules":
        rules = [
            {
                "rule_id": spec.id,
                "name": spec.name,
                "default_severity": spec.default_severity.value,
                "auto_fixable": spec.autofix,
                "description": spec.description,
            }
            for spec in RULE_SPECS
        ]
        return {"count": len(rules), "rules": rules}, False

    if name == "bqguard_check_sql":
        sql = arguments.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            return {"error": "Argument 'sql' must be a non-empty string."}, True
        result = analyze_sql_text(
            sql=sql,
            dialect=_normalize_dialect(arguments.get("dialect")),
            metadata_yaml=str(arguments.get("metadata_yaml") or ""),
            min_table_size_gb=float(arguments.get("min_table_size_gb", 1.0)),
        )
        return result, False

    if name == "bqguard_fix_sql":
        sql = arguments.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            return {"error": "Argument 'sql' must be a non-empty string."}, True
        dialect = _normalize_dialect(arguments.get("dialect"))
        catalog = load_metadata_text(str(arguments.get("metadata_yaml") or ""), fmt="yaml")
        cfg = BQGuardConfig(dialect=dialect)  # type: ignore[arg-type]
        fixer = SQLAutoFixer(config=cfg, catalog=catalog)
        fix_res = fixer.fix_target(QueryTarget(source_path="query.sql", sql=sql))
        return {
            "changed": fix_res.changed,
            "changes": fix_res.changes,
            "fixed_sql": fix_res.fixed_sql,
            "unified_diff": fix_res.unified_diff() if fix_res.changed else "",
        }, False

    if name == "bqguard_check_path":
        path = arguments.get("path")
        if not isinstance(path, str) or not path.strip():
            return {"error": "Argument 'path' must be a non-empty string."}, True
        cfg = load_config(None)
        cfg.dialect = _normalize_dialect(arguments.get("dialect"))  # type: ignore[assignment]
        runs = arguments.get("runs_per_month")
        if isinstance(runs, int) and runs > 0:
            cfg.cost.runs_per_month = runs
        req = CheckRequest(
            paths=[path],
            metadata_path=arguments.get("metadata_path") or None,
        )
        try:
            outcome = run_check(cfg, req)
        except BQGuardError as exc:
            return {"error": str(exc)}, True

        summary = outcome.summary
        return {
            "passed": summary.passed,
            "zero_config_mode": summary.zero_config_mode,
            "auto_detected_dbt_dir": summary.auto_detected_dbt_dir,
            "total_queries": summary.total_queries,
            "total_errors": summary.total_errors,
            "total_warnings": summary.total_warnings,
            "estimated_savings_per_run_usd": summary.total_estimated_savings_per_run_usd,
            "estimated_monthly_savings_usd": summary.total_estimated_monthly_savings_usd,
            "reports": [
                {
                    "source_path": r.target.source_path,
                    "source_type": r.target.source_type,
                    "parse_error": r.parse_error,
                    "findings": [f.model_dump(mode="json") for f in r.findings],
                }
                for r in summary.reports
            ],
        }, False

    return {"error": f"Unknown tool: {name}"}, True


def handle_request(message: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = message.get("method")
    msg_id = message.get("id")

    # Notifications (no id) require no response
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "bqguard", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        params = message.get("params") or {}
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        payload, is_error = _call_tool(tool_name, arguments)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                "isError": is_error,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_mcp_stdio(stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    """Run the bqguard MCP JSON-RPC 2.0 server over newline-delimited stdio."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            out_stream.write(json.dumps(err_resp) + "\n")
            out_stream.flush()
            continue

        if not isinstance(message, dict):
            continue

        response = handle_request(message)
        if response is not None:
            out_stream.write(json.dumps(response) + "\n")
            out_stream.flush()
