# CLI, Configuration & Integrations Reference

Complete reference for `bqguard` CLI commands, configuration files, offline metadata snapshots, dialect compatibility, and CI/CD integrations.

---

## CLI Commands

| Command | Description |
| :--- | :--- |
| `bqguard check [PATHS...]` | Analyze raw `.sql` files and/or compiled `dbt` models for cost & performance violations. |
| `bqguard baseline [PATHS...]` | Snapshot current violations into a line-independent JSON baseline file. |
| `bqguard sync-sql --dataset <NAME>` | Print a safe, read-only `INFORMATION_SCHEMA` query to refresh `metadata.yaml`. |
| `bqguard explain-snowflake <FILE>` | Analyze Snowflake `EXPLAIN USING JSON` or `TEXT` output for micro-partition pruning efficiency. |
| `bqguard explain-databricks <FILE>` | Analyze Databricks `DESCRIBE DETAIL` (JSON or text) for Delta Lake small files & Liquid Clustering health. |
| `bqguard init` | Create starter `bqguard.yaml` and `metadata.yaml` files. |
| `bqguard rules` | List all built-in rules (`BQ001`–`BQ015`) and mark `[auto-fix]` capabilities. |
| `bqguard ui` | Launch the local interactive SQL playground bound to `127.0.0.1`. |
| `bqguard mcp` | Run the built-in Model Context Protocol (MCP) server over `stdio` for Claude Code, Cursor, and Windsurf. |

### Key `bqguard check` Options

| Option | Default | Description |
| :--- | :---: | :--- |
| `-c, --config <PATH>` | auto-detect | Path to `bqguard.yaml` (auto-discovers `bqguard.yaml` / `.bqguard.yaml`). |
| `-d, --dialect <NAME>` | `bigquery` | Target warehouse dialect: `bigquery`, `snowflake`, or `databricks`. |
| `--preset <NAME>` | `balanced` | Apply built-in strictness preset: `strict`, `balanced`, or `lenient`. |
| `-m, --metadata <PATH>` | from config | Path to offline table metadata YAML/JSON snapshot. |
| `--dbt-dir <PATH>` | — | Path to a compiled `dbt` project root (or `target/` directory). |
| `--dbt-model <NAME>` | all | Restrict dbt analysis to specific model name(s) (repeatable). |
| `--changed-only` | `false` | Inspect only `.sql` files / dbt models modified in git. |
| `--base-ref <REF>` | — | Git base ref for PR diffs (e.g., `origin/main`). Implies `--changed-only` and computes **PR Cost Diff vs. base branch**. |
| `--baseline <PATH>` | — | Suppress legacy findings recorded in a baseline JSON file. |
| `--jobs-cost <PATH>` | — | Offline CSV/JSON export from `INFORMATION_SCHEMA.JOBS` or `system.billing` to rank findings by real historical spend. |
| `--fix` / `--fix-dry-run` | `false` | Apply or preview safe surgical AST fixes (`BQ003`, `BQ005`). |
| `--runs-per-month <INT>` | `30` | Expected monthly runs per query for projected savings (e.g., `30` daily, `720` hourly). |
| `--max-pr-monthly-increase-usd <FLOAT>` | — | Fail PR if projected monthly cost increase vs `--base-ref` exceeds this USD budget ceiling. |
| `--dry-run` | `false` | Run free BigQuery Dry Run API to estimate exact GB scanned & USD cost (`BQ008`). |
| `--max-cost-usd <FLOAT>` | `5.0` | Override maximum allowed USD cost per query in `--dry-run` mode. |
| `--max-gb <FLOAT>` | — | Override maximum allowed GB scanned per query in `--dry-run` mode. |
| `--fail-on <LEVEL>` | `error` | Exit non-zero on `error` (default) or `warning`. |
| `-f, --format <FMT>` | `terminal` | Output format: `terminal`, `markdown`, `json`, `sarif`, `gitlab` (GitLab Code Quality JSON), or `github-review` (GitHub PR Inline Reviews API JSON). |
| `-o, --output <PATH>` | stdout | Write formatted report to a file (e.g., `bqguard.sarif` or `pr-comment.md`). |

---

## Configuration & Offline Metadata

### `bqguard.yaml`

```yaml
dialect: bigquery            # bigquery | snowflake | databricks
preset: balanced             # strict | balanced | lenient
min_table_size_gb: 1.0       # Tables smaller than this are skipped by high-cost rules
max_metadata_age_days: 30    # Warn when metadata snapshot exceeds this age
fail_on_stale_metadata: false
fail_on: error               # error | warning
metadata_path: metadata.yaml # Resolved relative to this config file's directory

rules:
  BQ001: error
  BQ002: error
  BQ003: error
  BQ004: error
  BQ005: warning
  BQ006: warning
  BQ007: warning
  BQ008: error
  BQ009: warning
  BQ010: error
  BQ011: warning
  BQ012: warning
  BQ013: warning
  BQ014: warning
  BQ015: error

cost:
  price_per_tb_usd: 6.25
  runs_per_month: 30         # 30 = daily, 720 = hourly
  max_cost_usd: 5.0
  warn_cost_usd: 1.0
  # max_gb_scanned: 500
  # max_pr_monthly_increase_usd: 50.0
```

### `metadata.yaml` (Offline Metadata Snapshot)

```yaml
generated_at: "2026-12-04"
tables:
  - name: prod.analytics.user_events
    size_gb: 4500.0
    row_count: 18500000000
    partition_column: event_timestamp
    partition_type: DAY
    partition_data_type: TIMESTAMP # DATE | DATETIME | TIMESTAMP (used for type-safe --fix)
    cluster_columns:
      - country_code
      - event_name
    columns: [event_id, user_id, event_timestamp, country_code, event_name, payload_json]
    column_sizes_gb:               # Optional: highlights heaviest columns in BQ001 & refines SELECT * savings
      payload_json: 2100.0
      raw_headers: 1200.0
      event_id: 80.0
    require_partition_filter: true

  - name: prod.analytics.dim_countries
    size_gb: 0.002
    row_count: 249
```

Refresh your snapshot nightly without giving CI runners production access:

```bash
bqguard sync-sql --dataset prod.analytics --dialect bigquery
bqguard sync-sql --dataset PROD_DW.ANALYTICS --dialect snowflake
bqguard sync-sql --dataset main.lakehouse --dialect databricks
```

### Inline Rule Suppression

Suppress an intentional pattern on the same line or the line immediately above:

```sql
-- bqguard: ignore=BQ006
SELECT event_id FROM table_a
UNION DISTINCT
SELECT event_id FROM table_b
```

---

## Dialect Compatibility Matrix

| Capability | BigQuery | Snowflake | Databricks SQL |
| :--- | :---: | :---: | :---: |
| Static AST rules (`BQ001`–`BQ015`, excl. `BQ008`) | Full | Full | Full |
| Idiomatic array/table expansion allowed | `UNNEST` | `LATERAL FLATTEN` | `LATERAL VIEW EXPLODE` |
| Surgical Auto-Fix (`BQ003`, `BQ005`) | Full | Full (`TO_DATE`, `YEAR`) | Full (`YEAR`, `DATE`) |
| Offline Metadata Snapshot + Per-Column Sizes + TTL | Full | Full | Full |
| `sync-sql` metadata export query | Full | Sizes + `clustering_key` | Table list (pair with `DESCRIBE DETAIL`) |
| Live Dry Run byte/USD cost check (`BQ008`) | Full (free API) | — | — |
| `EXPLAIN` / `DESCRIBE DETAIL` health check | — | Full (`explain-snowflake`) | Full (`explain-databricks` Delta small files + clustering) |
| PR Cost Diff vs. base branch (`--base-ref`) | Full | Full | Full |

---

## CI/CD & Tooling Integrations

### GitHub Code Scanning (SARIF 2.1.0)

```yaml
- name: Run bqguard (SARIF)
  continue-on-error: true
  run: |
    bqguard check --changed-only --base-ref "origin/${{ github.base_ref }}" \
      --metadata metadata.yaml \
      --format sarif \
      --output bqguard.sarif

- name: Upload SARIF to GitHub Code Scanning
  uses: github/codeql-action/upload-sarif@v3
  with:
    sarif_file: bqguard.sarif
```

### GitLab CI (Merge Request Code Quality Widget)

Drop [`examples/gitlab-ci.yml`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/examples/gitlab-ci.yml) into `.gitlab-ci.yml` to display findings automatically inside the GitLab MR Code Quality widget and diff lines:

```yaml
bqguard:
  stage: test
  image: python:3.12-slim
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - pip install --no-cache-dir bqguard
    - bqguard check --changed-only --base-ref "origin/$CI_MERGE_REQUEST_TARGET_BRANCH_NAME" --format gitlab --output gl-code-quality-report.json
  artifacts:
    when: always
    reports:
      codequality: gl-code-quality-report.json
```

### `pre-commit` Hook

```yaml
repos:
  - repo: https://github.com/Ahmed-Gomaa1/bqguard
    rev: v0.10.0
    hooks:
      - id: bqguard
        args: ["--metadata", "metadata.yaml"]
```

### Local Web Playground

```bash
bqguard ui --port 8765
```

Binds strictly to `127.0.0.1` (loopback only) and rejects POST payloads larger than `1,000,000` bytes with HTTP `413`.

### Incremental Adoption via Baselines

```bash
# Snapshot legacy findings once
bqguard baseline examples/sql --metadata examples/metadata.yaml -o .bqguard-baseline.json

# Fail CI only on NEW violations
bqguard check examples/sql --metadata examples/metadata.yaml --baseline .bqguard-baseline.json
```

---

## How bqguard Compares

| Tool | Primary Focus | Prevents Cost *Before* Merge | Metadata-Aware Table Sizes | Offline CI (No Prod Creds) | Surgical Cost Auto-Fix | Pricing |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **SQLFluff** | SQL formatting & style linting | Style only | No | Yes | Style only | Free (OSS) |
| **dbt-checkpoint** | dbt schema, docs & test hygiene | Hygiene only | No | Yes | No | Free (OSS) |
| **Cloud FinOps Dashboards** *(SELECT, Vantage, Billing Alerts)* | Post-execution spend monitoring & anomaly alerts | **No (alerts after spend)** | Yes (live) | No (requires prod access) | No | Paid SaaS |
| **bqguard** | **Pre-execution warehouse cost & pruning guardrails** | **Yes (PR gate + Cost Diff)** | **Yes (`metadata.yaml` / `catalog.json`)** | **Yes (zero prod creds)** | **Yes (`BQ003`, `BQ005`)** | **Free (MIT)** |

---

## Development & Testing

```bash
git clone https://github.com/Ahmed-Gomaa1/bqguard.git
cd bqguard
pip install -e ".[dev]"
pytest -v
```

CI runs across Python `3.10`, `3.11`, `3.12`, and `3.13` on every PR.
