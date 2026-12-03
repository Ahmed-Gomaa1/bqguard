"""Zero-dependency local HTTP server & interactive SQL playground UI for bqguard."""

from __future__ import annotations

import json
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import yaml

from bqguard import __version__
from bqguard.config import BQGuardConfig
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.engine.runner import AnalysisEngine
from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata
from bqguard.reporters.markdown import render_markdown

PRESETS: dict[str, dict[str, str]] = {
    "bigquery_bad": {
        "label": "BigQuery — Costly Query ($20k/mo)",
        "dialect": "bigquery",
        "sql": """WITH sorted_events AS (
  SELECT *
  FROM `prod.analytics.user_events` e
  JOIN `prod.analytics.dim_countries` c
    ON e.country_code = c.code
  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
    AND e.event_name LIKE '%checkout'
  ORDER BY e.event_timestamp DESC
)
SELECT *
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


def _parse_metadata_yaml(raw_yaml: str) -> MetadataCatalog:
    catalog = MetadataCatalog()
    if not raw_yaml or not raw_yaml.strip():
        return catalog
    data = yaml.safe_load(raw_yaml)
    if not data:
        return catalog
    tables_node = data.get("tables", data) if isinstance(data, dict) else data
    if isinstance(tables_node, list):
        for item in tables_node:
            if isinstance(item, dict) and "name" in item:
                catalog.add(TableMetadata.model_validate(item))
    elif isinstance(tables_node, dict):
        for name, attrs in tables_node.items():
            row = dict(attrs) if isinstance(attrs, dict) else {}
            row.setdefault("name", str(name))
            catalog.add(TableMetadata.model_validate(row))
    return catalog


def _analyze_payload(payload: dict[str, Any]) -> dict[str, Any]:
    sql = str(payload.get("sql", "")).strip()
    dialect = str(payload.get("dialect", "bigquery")).lower()
    if dialect not in ("bigquery", "snowflake", "databricks"):
        dialect = "bigquery"
    min_size = float(payload.get("min_table_size_gb", 1.0) or 1.0)
    raw_meta = str(payload.get("metadata_yaml", ""))

    catalog = _parse_metadata_yaml(raw_meta)
    cfg = BQGuardConfig(dialect=dialect, min_table_size_gb=min_size)  # type: ignore[arg-type]
    engine = AnalysisEngine(config=cfg, catalog=catalog)
    target = QueryTarget(source_path="playground.sql", sql=sql)
    summary = engine.analyze_many([target])
    report = summary.reports[0]

    return {
        "passed": summary.passed,
        "dialect": dialect,
        "error_count": summary.total_errors,
        "warning_count": summary.total_warnings,
        "parse_error": report.parse_error,
        "findings": [f.model_dump(mode="json") for f in report.findings],
        "markdown": render_markdown(summary),
    }


def _fix_payload(payload: dict[str, Any]) -> dict[str, Any]:
    sql = str(payload.get("sql", "")).strip()
    dialect = str(payload.get("dialect", "bigquery")).lower()
    if dialect not in ("bigquery", "snowflake", "databricks"):
        dialect = "bigquery"
    min_size = float(payload.get("min_table_size_gb", 1.0) or 1.0)
    raw_meta = str(payload.get("metadata_yaml", ""))

    catalog = _parse_metadata_yaml(raw_meta)
    cfg = BQGuardConfig(dialect=dialect, min_table_size_gb=min_size)  # type: ignore[arg-type]
    fixer = SQLAutoFixer(config=cfg, catalog=catalog)
    res = fixer.fix_target(QueryTarget(source_path="playground.sql", sql=sql))

    return {
        "changed": res.changed,
        "changes": res.changes,
        "fixed_sql": res.fixed_sql,
        "diff": res.unified_diff(),
        "skipped_reason": res.skipped_reason,
    }


HTML_PAGE = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>bqguard v{__version__} — SQL Cost &amp; Performance Playground</title>
<style>
  :root {{
    --bg: #0f172a; --panel: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8;
    --accent: #38bdf8; --green: #22c55e; --red: #ef4444; --amber: #f59e0b;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5;
  }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding: 14px 24px; border-bottom: 1px solid var(--border); background: #0b1220;
  }}
  header h1 {{ margin: 0; font-size: 1.15rem; display: flex; align-items: center; gap: 10px; }}
  .badge {{ font-size: 0.72rem; padding: 2px 8px; border-radius: 999px; background: #1e3a5f; color: var(--accent); }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }}
  select, button {{
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 12px; font-size: 0.88rem; cursor: pointer;
  }}
  button.primary {{ background: #0284c7; border-color: #0284c7; font-weight: 600; }}
  button.primary:hover {{ background: #0369a1; }}
  button.fix-btn {{ background: #15803d; border-color: #15803d; font-weight: 600; }}
  button.fix-btn:hover {{ background: #166534; }}
  main {{
    display: grid; grid-template-columns: 1.1fr 0.9fr; gap: 16px;
    padding: 18px 24px; max-width: 1500px; margin: 0 auto;
  }}
  @media (max-width: 980px) {{ main {{ grid-template-columns: 1fr; }} }}
  .card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 14px 16px; display: flex; flex-direction: column; gap: 10px;
  }}
  .card h2 {{ margin: 0; font-size: 0.92rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
  textarea {{
    width: 100%; background: #0b1220; color: #e2e8f0; border: 1px solid var(--border);
    border-radius: 8px; padding: 12px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.86rem; resize: vertical;
  }}
  #sql-input {{ min-height: 280px; }}
  #meta-input {{ min-height: 155px; }}
  .status-bar {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 14px; border-radius: 8px; font-weight: 600; font-size: 0.92rem;
  }}
  .status-pass {{ background: rgba(34, 197, 94, 0.14); border: 1px solid var(--green); color: #86efac; }}
  .status-fail {{ background: rgba(239, 68, 68, 0.14); border: 1px solid var(--red); color: #fca5a5; }}
  .finding {{
    border: 1px solid var(--border); border-left: 4px solid var(--amber);
    background: #0f172a; border-radius: 8px; padding: 10px 12px; font-size: 0.88rem;
  }}
  .finding.error {{ border-left-color: var(--red); }}
  .finding-head {{ display: flex; gap: 8px; align-items: center; margin-bottom: 4px; }}
  .pill {{ font-size: 0.72rem; font-weight: 700; padding: 2px 7px; border-radius: 4px; text-transform: uppercase; }}
  .pill.error {{ background: rgba(239,68,68,0.2); color: #fca5a5; }}
  .pill.warning {{ background: rgba(245,158,11,0.2); color: #fcd34d; }}
  .fix-hint {{ color: var(--accent); margin-top: 5px; font-size: 0.84rem; }}
  pre {{
    margin: 0; background: #0b1220; border: 1px solid var(--border); border-radius: 8px;
    padding: 12px; overflow-x: auto; font-size: 0.8rem; color: #cbd5e1; white-space: pre-wrap;
  }}
  .tabs {{ display: flex; gap: 8px; }}
  .tab {{ padding: 5px 10px; font-size: 0.82rem; opacity: 0.7; }}
  .tab.active {{ opacity: 1; border-color: var(--accent); color: var(--accent); }}
  .hidden {{ display: none; }}
</style>
</head>
<body>
<header>
  <h1>bqguard <span class="badge">v{__version__} Playground</span></h1>
  <div class="controls">
    <select id="preset-select" title="Load demo query"></select>
    <select id="dialect-select" title="SQL Dialect">
      <option value="bigquery">BigQuery</option>
      <option value="snowflake">Snowflake</option>
      <option value="databricks">Databricks SQL</option>
    </select>
    <button class="primary" id="btn-analyze">Analyze SQL</button>
    <button class="fix-btn" id="btn-fix">Auto-Fix (BQ003/BQ005)</button>
  </div>
</header>

<main>
  <section style="display:flex;flex-direction:column;gap:16px;">
    <div class="card">
      <h2>SQL Query</h2>
      <textarea id="sql-input" spellcheck="false"></textarea>
    </div>
    <div class="card">
      <h2>Offline Metadata Snapshot (YAML — zero row data / PII)</h2>
      <textarea id="meta-input" spellcheck="false"></textarea>
    </div>
  </section>

  <section style="display:flex;flex-direction:column;gap:16px;">
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <h2>Guardrail Report</h2>
        <div class="tabs">
          <button class="tab active" data-tab="findings">Findings</button>
          <button class="tab" data-tab="diff">Auto-Fix Diff</button>
          <button class="tab" data-tab="markdown">PR Markdown</button>
        </div>
      </div>
      <div id="status-box" class="status-bar status-pass">Ready — click Analyze SQL</div>
      <div id="tab-findings" style="display:flex;flex-direction:column;gap:10px;"></div>
      <div id="tab-diff" class="hidden"><pre id="diff-out">Click "Auto-Fix" to preview and apply safe AST rewrites.</pre></div>
      <div id="tab-markdown" class="hidden"><pre id="md-out"></pre></div>
    </div>
  </section>
</main>

<script>
let PRESETS = {{}};
const sqlEl = document.getElementById('sql-input');
const metaEl = document.getElementById('meta-input');
const dialectEl = document.getElementById('dialect-select');
const presetEl = document.getElementById('preset-select');
const statusBox = document.getElementById('status-box');
const findingsEl = document.getElementById('tab-findings');
const diffOut = document.getElementById('diff-out');
const mdOut = document.getElementById('md-out');

function switchTab(name) {{
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  ['findings', 'diff', 'markdown'].forEach(t => {{
    document.getElementById('tab-' + t).classList.toggle('hidden', t !== name);
  }});
}}
document.querySelectorAll('.tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

function esc(s) {{
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}}

async function loadPresets() {{
  const res = await fetch('/api/presets');
  PRESETS = await res.json();
  presetEl.innerHTML = '';
  for (const [key, item] of Object.entries(PRESETS)) {{
    const opt = document.createElement('option');
    opt.value = key; opt.textContent = item.label;
    presetEl.appendChild(opt);
  }}
  applyPreset('bigquery_bad');
}}

function applyPreset(key) {{
  const p = PRESETS[key];
  if (!p) return;
  dialectEl.value = p.dialect;
  sqlEl.value = p.sql;
  metaEl.value = p.metadata;
  diffOut.textContent = 'Click "Auto-Fix" to preview and apply safe AST rewrites.';
  analyze();
}}

async function analyze() {{
  const res = await fetch('/api/analyze', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify({{
      sql: sqlEl.value,
      dialect: dialectEl.value,
      metadata_yaml: metaEl.value,
    }})
  }});
  const data = await res.json();
  if (data.error) {{
    statusBox.className = 'status-bar status-fail';
    statusBox.textContent = 'Error: ' + data.error;
    return;
  }}
  statusBox.className = 'status-bar ' + (data.passed ? 'status-pass' : 'status-fail');
  statusBox.textContent = (data.passed ? 'PASSED' : 'FAILED')
    + ' — ' + data.error_count + ' error(s), ' + data.warning_count + ' warning(s) [' + data.dialect + ']';

  mdOut.textContent = data.markdown || '';
  if (data.parse_error) {{
    findingsEl.innerHTML = '<div class="finding error"><strong>PARSE ERROR</strong><div>' + esc(data.parse_error) + '</div></div>';
    return;
  }}
  if (!data.findings.length) {{
    findingsEl.innerHTML = '<div class="finding" style="border-left-color:#22c55e;">No cost or performance issues detected.</div>';
    return;
  }}
  findingsEl.innerHTML = data.findings.map(f => `
    <div class="finding ${{f.severity}}">
      <div class="finding-head">
        <span class="pill ${{f.severity}}">${{esc(f.severity)}}</span>
        <strong>${{esc(f.rule_id)}}</strong>
        <span style="color:#94a3b8;">${{esc(f.rule_name)}} (L${{f.line ?? '?'}})</span>
      </div>
      <div>${{esc(f.message)}}</div>
      <div class="fix-hint"><strong>Fix:</strong> ${{esc(f.suggestion)}}</div>
    </div>
  `).join('');
}}

async function runAutoFix() {{
  const res = await fetch('/api/fix', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify({{
      sql: sqlEl.value,
      dialect: dialectEl.value,
      metadata_yaml: metaEl.value,
    }})
  }});
  const data = await res.json();
  if (!data.changed) {{
    diffOut.textContent = data.skipped_reason || 'No safe auto-fixable issues (BQ003/BQ005) found.';
    switchTab('diff');
    return;
  }}
  sqlEl.value = data.fixed_sql;
  diffOut.textContent = data.changes.map(c => '+ ' + c).join('\\n') + '\\n\\n' + data.diff;
  await analyze();
  switchTab('diff');
}}

presetEl.addEventListener('change', () => applyPreset(presetEl.value));
document.getElementById('btn-analyze').addEventListener('click', analyze);
document.getElementById('btn-fix').addEventListener('click', runAutoFix);
loadPresets();
</script>
</body>
</html>
"""


class _PlaygroundHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # Keep terminal output clean

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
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
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            self._send_json({"error": f"Invalid JSON: {exc}"}, status=HTTPStatus.BAD_REQUEST)
            return

        try:
            if self.path == "/api/analyze":
                self._send_json(_analyze_payload(payload))
            elif self.path == "/api/fix":
                self._send_json(_fix_payload(payload))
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
