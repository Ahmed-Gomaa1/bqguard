"""Automated HTTP tests for the bqguard local interactive Web Playground."""

from __future__ import annotations

import http.client
import json
import threading

from bqguard.web.server import PRESETS, create_server


def _request(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8")
    finally:
        conn.close()


def test_web_playground_endpoints_end_to_end():
    server = create_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. GET / serves HTML page
        status, body = _request(port, "GET", "/")
        assert status == 200
        assert "bqguard" in body
        assert "Analyze SQL" in body

        # 2. GET /api/presets returns demo queries
        status, raw_presets = _request(port, "GET", "/api/presets")
        assert status == 200
        presets = json.loads(raw_presets)
        assert "bigquery_bad" in presets
        assert "snowflake_demo" in presets
        assert "databricks_demo" in presets

        # 3. POST /api/analyze detects findings on costly preset
        bad = PRESETS["bigquery_bad"]
        status, raw_analysis = _request(
            port,
            "POST",
            "/api/analyze",
            {
                "sql": bad["sql"],
                "dialect": bad["dialect"],
                "metadata_yaml": bad["metadata"],
            },
        )
        assert status == 200
        analysis = json.loads(raw_analysis)
        assert analysis["passed"] is False
        rule_ids = {f["rule_id"] for f in analysis["findings"]}
        assert {"BQ001", "BQ002", "BQ003", "BQ005", "BQ006", "BQ007"}.issubset(rule_ids)
        assert "bqguard" in analysis["markdown"]

        # 4. POST /api/fix applies safe BQ003/BQ005 AST rewrites and returns unified diff
        status, raw_fixed = _request(
            port,
            "POST",
            "/api/fix",
            {
                "sql": bad["sql"],
                "dialect": bad["dialect"],
                "metadata_yaml": bad["metadata"],
            },
        )
        assert status == 200
        fixed = json.loads(raw_fixed)
        assert fixed["changed"] is True
        assert len(fixed["changes"]) == 2
        assert "'2026-01-01'" in fixed["fixed_sql"]
        assert "--- a/playground.sql" in fixed["diff"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
