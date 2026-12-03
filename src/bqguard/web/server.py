"""Zero-dependency local HTTP server & interactive SQL playground UI for bqguard."""

from __future__ import annotations

import importlib.resources
import json
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from bqguard import __version__
from bqguard.service import analyze_sql_text, fix_sql_text

MAX_POST_BYTES = 1_000_000

PRESETS: dict[str, dict[str, str]] = {
    "bigquery_bad": {
        "label": "BigQuery — Costly Query ($20k/mo)",
        "dialect": "bigquery",
        "sql": """WITH sorted_events AS (
  SELECT e.*, c.country_name
  FROM `prod.analytics.user_events` e
  JOIN `prod.analytics.dim_countries` c
    ON e.country_code = c.code
  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
    AND e.event_name LIKE '%checkout'
  ORDER BY e.event_timestamp DESC
)
SELECT event_id, user_id, event_timestamp, country_name
FROM sorted_events
UNION DISTINCT
SELECT event_id, user_id, event_timestamp, country_name
FROM `prod.analytics.legacy_checkouts`""",
        "metadata": """tables:
  - name: prod.analytics.user_events
    size_gb: 4500.0
    partition_column: event_timestamp
    cluster_columns: [country_code, event_name]
    require_partition_filter: true
  - name: prod.analytics.legacy_checkouts
    size_gb: 120.0
    partition_column: checkout_date
    cluster_columns: [user_id]
  - name: prod.analytics.dim_countries
    size_gb: 0.002""",
    },
    "bigquery_good": {
        "label": "BigQuery — Optimized SARGable Query",
        "dialect": "bigquery",
        "sql": """SELECT
  e.event_id,
  e.user_id,
  e.event_timestamp,
  c.country_name
FROM `prod.analytics.user_events` e
JOIN `prod.analytics.dim_countries` c
  ON e.country_code = c.code
WHERE e.event_timestamp >= TIMESTAMP('2026-12-03 00:00:00')
  AND e.event_timestamp < TIMESTAMP('2026-12-04 00:00:00')
  AND e.event_name = 'order_checkout'""",
        "metadata": """tables:
  - name: prod.analytics.user_events
    size_gb: 4500.0
    partition_column: event_timestamp
    cluster_columns: [country_code, event_name]
  - name: prod.analytics.dim_countries
    size_gb: 0.002""",
    },
    "snowflake_demo": {
        "label": "Snowflake — TO_DATE & LATERAL FLATTEN",
        "dialect": "snowflake",
        "sql": """WITH flattened AS (
  SELECT e.event_id, e.created_at, f.value::STRING AS item_sku
  FROM prod_dw.analytics.web_events e,
       LATERAL FLATTEN(input => e.items) f
  WHERE TO_DATE(e.created_at) = '2026-12-03'
  ORDER BY e.created_at DESC
)
SELECT event_id, item_sku FROM flattened
UNION
SELECT event_id, item_sku FROM prod_dw.analytics.web_events
WHERE created_at >= '2026-12-03 00:00:00'::TIMESTAMP
  AND created_at < '2026-12-04 00:00:00'::TIMESTAMP""",
        "metadata": """tables:
  - name: prod_dw.analytics.web_events
    size_gb: 2800.0
    partition_column: created_at
    cluster_columns: [event_type, country_code]""",
    },
    "databricks_demo": {
        "label": "Databricks SQL — YEAR() & Wildcard",
        "dialect": "databricks",
        "sql": """SELECT c.event_id, tag
FROM main.lakehouse.clickstream c
LATERAL VIEW EXPLODE(c.tags) t AS tag
WHERE YEAR(c.event_ts) = 2026
  AND c.page_url LIKE '%/checkout'""",
        "metadata": """tables:
  - name: main.lakehouse.clickstream
    size_gb: 1950.0
    partition_column: event_ts
    cluster_columns: [tenant_id, page_url]""",
    },
}

HTML_PAGE: str = (
    importlib.resources.files("bqguard.web")
    .joinpath("static/index.html")
    .read_text(encoding="utf-8")
    .replace("__BQGUARD_VERSION__", __version__)
)


def _parse_min_size(payload: dict[str, Any]) -> float:
    raw = payload.get("min_table_size_gb", 1.0)
    if raw is None or raw == "":
        return 1.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return val if val >= 0.0 else 1.0


class _PlaygroundHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # Keep terminal output clean

    def _send_json(
        self,
        data: Any,
        status: int = HTTPStatus.OK,
        close_connection: bool = False,
    ) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/index.html"):
            self._send_html(HTML_PAGE)
        elif self.path == "/api/presets":
            self._send_json(PRESETS)
        else:
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json({"error": "Invalid Content-Length header"}, status=HTTPStatus.BAD_REQUEST)
            return
        if length < 0:
            self._send_json({"error": "Invalid Content-Length header"}, status=HTTPStatus.BAD_REQUEST)
            return
        if length > MAX_POST_BYTES:
            self._send_json({"error": "Request body too large"}, status=413, close_connection=True)
            return

        raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            self._send_json({"error": f"Invalid JSON: {exc}"}, status=HTTPStatus.BAD_REQUEST)
            return

        if not isinstance(payload, dict):
            self._send_json({"error": "Expected JSON object payload"}, status=HTTPStatus.BAD_REQUEST)
            return

        sql = str(payload.get("sql", ""))
        dialect = str(payload.get("dialect", "bigquery"))
        metadata_yaml = str(payload.get("metadata_yaml", ""))
        min_size = _parse_min_size(payload)

        try:
            if self.path == "/api/analyze":
                self._send_json(
                    analyze_sql_text(
                        sql=sql,
                        dialect=dialect,
                        metadata_yaml=metadata_yaml,
                        min_table_size_gb=min_size,
                    )
                )
            elif self.path == "/api/fix":
                self._send_json(
                    fix_sql_text(
                        sql=sql,
                        dialect=dialect,
                        metadata_yaml=metadata_yaml,
                        min_table_size_gb=min_size,
                    )
                )
            else:
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)


def create_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving the bqguard interactive web UI."""
    return ThreadingHTTPServer((host, port), _PlaygroundHandler)


def run_web_ui(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Start the local web playground server and block until Ctrl+C."""
    server = create_server(host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"bqguard Playground running at {url} (Press Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
