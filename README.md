<p align="left">
  <img src="https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/logo.svg" alt="bqguard logo" width="48" height="48" align="absmiddle" />
  <strong style="font-size: 2rem;"> bqguard</strong>
</p>

[![PyPI version](https://img.shields.io/pypi/v/bqguard.svg)](https://pypi.org/project/bqguard/)
[![CI Tests](https://github.com/Ahmed-Gomaa1/bqguard/actions/workflows/ci.yml/badge.svg)](https://github.com/Ahmed-Gomaa1/bqguard/actions/workflows/ci.yml)
[![Golden Corpus Precision](https://img.shields.io/badge/precision-100%25%20(52--query%20corpus)-brightgreen.svg)](#golden-corpus-accuracy)
[![Golden Corpus Recall](https://img.shields.io/badge/recall-100%25%20(52--query%20corpus)-brightgreen.svg)](#golden-corpus-accuracy)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/LICENSE)

**BigQuery-first, metadata-aware SQL & dbt FinOps guardrail** (with Snowflake and Databricks SQL/Delta Lake support) — built for local development, `pre-commit`, GitHub Code Scanning (SARIF), and CI/CD Pull Requests.

> **Who is this for?** Data Engineers, Analytics Engineers (dbt), and FinOps/Platform teams running **BigQuery, Snowflake, or Databricks** who want to block accidental terabyte scans and broken partition pruning **at Pull Request time**—without handing production warehouse credentials to CI runners.

Try it right now with zero install: **[Live Online Playground (bqguard.pages.dev)](https://bqguard.pages.dev)**

![bqguard GitHub PR Comment & Surgical Auto-Fix Preview](https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/pr-preview.svg)

`bqguard` is a **preventive, pre-execution guardrail**: it catches expensive analytical SQL anti-patterns and broken partition pruning **before** code merges into production or runs against your warehouse. By default, static checks run completely offline with zero production credentials; optional `--dry-run` cost enforcement uses read-only BigQuery dry-run permissions when explicitly enabled.

---

## Table of Contents

- [Why bqguard?](#why-bqguard)
- [Real-World Example](#real-world-example)
- [Architecture](#architecture)
- [Installation](#installation)
- [Quickstart](#quickstart)
- [CLI Reference](#cli-reference)
- [Configuration & Offline Metadata](#configuration--offline-metadata)
- [Built-in Rules](#built-in-rules)
- [Dialect Compatibility Matrix](#dialect-compatibility-matrix)
- [CI/CD & Tooling Integration](#cicd--tooling-integration)
- [Local Web Playground](#local-web-playground)
- [How bqguard Compares](#how-bqguard-compares)
- [Scope & Notes](#scope--notes)
- [Development & Testing](#development--testing)
- [License](#license)

---

## Why bqguard?

Traditional SQL linters check formatting and style, but cannot tell a **2 MB lookup table** from a **4.5 TB partitioned event table**. Meanwhile, cloud FinOps dashboards only alert *after* an expensive query has already run in production.

`bqguard` bridges that gap at Pull Request time:

- **Metadata-Aware with Offline CI by Default:** Reads an offline `metadata.yaml` snapshot (or `dbt catalog.json`) containing only table sizes, `partition_data_type`, and partition/cluster keys—zero customer rows, zero PII, zero prod credentials in default CI, and built-in freshness TTL warnings (`max_metadata_age_days`).
- **AST-Powered (`sqlglot`) with Exact Line Numbers:** Understands CTEs, table aliases, subqueries, and dialect-specific syntax—ignoring small tables, `COUNT(*)`, `UNNEST`, `LATERAL FLATTEN`, and `LATERAL VIEW EXPLODE`.
- **Type-Safe & Timezone-Safe Surgical Auto-Fix (`--fix`):** Patches only the exact token byte spans of offending predicates and CTE `ORDER BY` clauses—preserving `--` comments, indentation, backticks, and `;`—verifies AST equivalence before accepting a patch, and skips timezone-shifted expressions (`DATE(ts, 'tz')`, `AT TIME ZONE`).
- **Incremental Adoption via Baselines (`--baseline`):** Snapshot legacy findings with line-independent fingerprints so existing repositories can block **new** cost regressions on day one.
- **Enterprise CI Ready:** Outputs Terminal, GitHub PR Markdown comments, JSON, and **SARIF 2.1.0** for GitHub Code Scanning, plus optional free **BigQuery Dry Run** byte/USD enforcement (`--dry-run`, requiring read-only BigQuery job/metadata credentials only when enabled).

---

## Real-World Example

Consider an hourly BigQuery query against a **4.5 TB** table (`prod.analytics.user_events`, partitioned by `event_timestamp`) and a **2 MB** lookup table (`prod.analytics.dim_countries`):

```sql
-- examples/sql/bad_hourly_checkouts.sql
WITH sorted_events AS (
  SELECT
    e.*,
    c.country_name
  FROM `prod.analytics.user_events` e
  JOIN `prod.analytics.dim_countries` c
    ON e.country_code = c.code
  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
    AND e.event_name LIKE '%checkout'
  ORDER BY e.event_timestamp DESC
)
SELECT
  event_id,
  user_id,
  event_timestamp,
  country_name
FROM sorted_events
UNION DISTINCT
SELECT
  event_id,
  user_id,
  event_timestamp,
  country_name
FROM `prod.analytics.legacy_checkouts`
```

Without a guardrail, `EXTRACT(YEAR FROM e.event_timestamp)` disables partition pruning and `SELECT *` inside the CTE scans every column—billing **4.5 TB (~$27.47/run, ~$19.4k/month** on an hourly schedule of 720 runs/month).

Running `bqguard check examples/sql/bad_hourly_checkouts.sql --metadata examples/metadata.yaml --fix-dry-run` catches every issue in under a second (while ignoring the 2 MB `dim_countries` table) and produces a **surgical diff** that preserves comments and formatting:

```diff
--- a/examples/sql/bad_hourly_checkouts.sql
+++ b/examples/sql/bad_hourly_checkouts.sql
@@ -4,9 +4,8 @@
   FROM `prod.analytics.user_events` e
   JOIN `prod.analytics.dim_countries` c
     ON e.country_code = c.code
-  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
+  WHERE e.event_timestamp >= '2026-01-01' AND e.event_timestamp < '2027-01-01'
     AND e.event_name LIKE '%checkout'
-  ORDER BY e.event_timestamp DESC
 )
 SELECT
   event_id,
```

### Example GitHub PR Comment (Real Output)

```markdown
## bqguard — BigQuery Cost & Performance Report

**Status:** `FAILED` | **Queries:** `1` | **Errors:** `2` | **Warnings:** `1`
**PR Cost Diff vs `origin/main`:** `$27.47` -> `$0.46` **`-$27.01 / run (-98.3%)`**
**Est. Potential Savings (deduplicated per table):** ~`$27.01 / run` (~`$19,447 / month` at `720` runs/mo)

| Severity | Confidence | Rule | Line | Est. Savings / Run | Finding |
| :--- | :---: | :--- | :---: | :---: | :--- |
| `ERROR` | `high` | [`BQ003`](docs/rules/BQ003.md) | 9 | ~`$26.55` (`$27.47` -> `$0.92`) | Non-SARGable `EXTRACT(YEAR FROM e.event_timestamp) = 2026` breaks partition pruning |
| `ERROR` | `high` | [`BQ001`](docs/rules/BQ001.md) | 3 | ~`$20.60` (`$27.47` -> `$6.87`) | `SELECT e.*` reads `4.39 TB`. Heaviest columns: `payload_json` (2.05 TB), `raw_headers` (1.17 TB) |
| `WARN` | `high` | [`BQ005`](docs/rules/BQ005.md) | 11 | - | `ORDER BY` inside CTE `sorted_events` has no `LIMIT` |
```
*(Note: `BQ001` and `BQ003` overlap on the same `4.5 TB` table, so `bqguard` deduplicates savings per table and caps total per-query savings at `$27.01/run` rather than double-counting.)*

---

## Golden Corpus Accuracy

Every CI run executes a **52-query curated Golden Corpus** ([tests/test_v5_accuracy_and_rules.py](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/tests/test_v5_accuracy_and_rules.py)) covering **all 14 static rules** (`BQ001`–`BQ015`, excl. live dry-run `BQ008`) alongside false-positive traps (`COUNT(*)`, small tables, `UNNEST`, `OVER (... ORDER BY)`, `ARRAY_AGG(... ORDER BY)`, multi-level CTE pushdown, `SELECT DISTINCT` without `GROUP BY`, clean dbt incrementals), plus a **real-world sanity check across 3 public dbt repos** ([docs/BENCHMARK.md](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/BENCHMARK.md)):

| Benchmark | Result | Details |
| :--- | :---: | :--- |
| **Curated Golden Corpus (52 queries)** | **`100.0%` Precision / `100.0%` Recall** | `26` clean queries (`0` FP) + `26` anti-pattern queries (`0` FN) covering all 14 static rules (`BQ001`–`BQ015` excl. `BQ008`) |
| **3 Public dbt Repos (`dbt compile`)** | **125/125 parsed (`0` parse errors) in 1.18s** | Real `dbt compile` on `jaffle-shop` (13), `dbt_stripe` (65), `dbt_github` (47) with mocked table sizes (`34` manually reviewed findings: `22` TP, `12` debatable/date_spine idioms, `0` crashes) — see [docs/BENCHMARK.md](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/BENCHMARK.md) |
| **Automated Test Suite** | **77 tests** | Verified across Python `3.10`, `3.11`, `3.12`, and `3.13` on every PR |

---

## Architecture

`bqguard` uses a layered architecture where both the CLI and local Web UI delegate to a single application service layer:

```mermaid
flowchart LR
    CLI["CLI (cli.py)"] --> SVC["Service Layer (service.py)"]
    WEB["Web UI (web/server.py + static/index.html)"] --> SVC

    SVC --> LOADERS["Loaders: sql / dbt / git / metadata"]
    SVC --> ENGINE["Engine: parser / runner / fixer + patching"]
    SVC --> BASELINE["Baseline Fingerprinting (baseline.py)"]

    ENGINE --> RULES["Rules: specs / helpers / builtin"]
    ENGINE --> EST["Estimators: bigquery_dryrun"]

    SVC --> REP["Reporters: terminal / markdown / json / sarif"]
```

For full module responsibilities and design rationale, see [docs/ARCHITECTURE.md](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/ARCHITECTURE.md).

---

## Installation

**Requirements:** Python `3.10+`

```bash
# Install directly from PyPI
pip install bqguard

# Optional: enable live BigQuery Dry Run cost estimation (--dry-run)
pip install "bqguard[bigquery]"
```

For local development from source:

```bash
git clone https://github.com/Ahmed-Gomaa1/bqguard.git
cd bqguard
pip install -e ".[dev]"
```

**No-install option:** You can also run directly from the repository root without installing:

```bash
python run_bqguard.py check examples/sql --metadata examples/metadata.yaml
```

---

## Quickstart

```bash
# 1. Scaffold starter bqguard.yaml and metadata.yaml in your project
bqguard init

# 2. Check SQL files against your offline metadata snapshot
bqguard check examples/sql --metadata examples/metadata.yaml

# 3. Preview surgical auto-fixes (unified diff, no files modified)
bqguard check examples/sql/bad_hourly_checkouts.sql --metadata examples/metadata.yaml --fix-dry-run

# 4. Apply surgical auto-fixes in place
bqguard check path/to/query.sql --metadata metadata.yaml --fix

# 5. Check a compiled dbt project and generate a GitHub PR Markdown report
bqguard check --dbt-dir examples/dbt_project --format markdown

# 6. Snapshot existing violations into a baseline, then fail only on NEW violations
bqguard baseline examples/sql --metadata examples/metadata.yaml -o .bqguard-baseline.json
bqguard check examples/sql --metadata examples/metadata.yaml --baseline .bqguard-baseline.json

# 7. Launch the local interactive Web Playground
bqguard ui --port 8765
```

---

## CLI Reference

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
| `-f, --format <FMT>` | `terminal` | Output format: `terminal`, `markdown` (includes GitHub ` ```suggestion ` blocks & rule doc links), `json`, or `sarif`. |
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

## Built-in Rules

See the full [Rules Reference](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/README.md) for bad/good SQL examples, false-positive safeguards, and suppression guides for every rule.

| Rule | Name | Default | Auto-Fix | Description & False-Positive Safeguards |
| :--- | :--- | :---: | :---: | :--- |
| [**`BQ001`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ001.md) | `no-select-star` | `error` | — | Flags `SELECT *` on large columnar tables. Ignores `COUNT(*)`, skips tables `< min_table_size_gb`, and downgrades to `warning` when table size is unknown. |
| [**`BQ002`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ002.md) | `missing-partition-filter` | `error` | — | Flags queries reading large partitioned tables without a `WHERE` filter on the partition column (scope-based CTE lineage, per-instance `UNION ALL` / self-join checks, ignores `JOIN ON`-only references). |
| [**`BQ003`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ003.md) | `non-sargable-predicate` | `error` | **Yes** | Flags functions, casts, or math wrapping partition/cluster columns (e.g., `EXTRACT(YEAR FROM ts) = 2026`, `DATE(ts) = '...'`, `TO_DATE(...)`). Auto-fix is type-aware and skips timezone-shifted calls. |
| [**`BQ004`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ004.md) | `cross-join-risk` | `error` | — | Flags unconditioned `CROSS JOIN` / comma joins. Explicitly allows `UNNEST` (BigQuery), `LATERAL FLATTEN` (Snowflake), and `LATERAL VIEW` (Databricks), and skips tiny broadcast tables (`< 10 MB`). |
| [**`BQ005`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ005.md) | `order-by-without-limit-in-cte` | `warning` | **Yes** | Flags wasted `ORDER BY` without `LIMIT` inside CTEs or subqueries (does not touch window `OVER (... ORDER BY ...)` or `ARRAY_AGG`). |
| [**`BQ006`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ006.md) | `union-distinct-cost` | `warning` | — | Flags `UNION DISTINCT` (BigQuery) / `UNION` (Snowflake, Databricks) where `UNION ALL` avoids expensive distributed deduplication. |
| [**`BQ007`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ007.md) | `leading-wildcard-like` | `warning` | — | Flags leading wildcard `LIKE '%...'` patterns on clustered or large (`>= 100 GB`) table columns. |
| [**`BQ008`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ008.md) | `cost-threshold-exceeded` | `error` | — | Flags queries whose free BigQuery Dry Run estimate exceeds `max_cost_usd`, `max_gb_scanned`, or `warn_cost_usd`. |
| [**`BQ009`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ009.md) | `limit-does-not-reduce-scan` | `warning` | — | Warns when `LIMIT` is used on a large table without a `WHERE` filter (`LIMIT` does not reduce bytes billed in BigQuery). |
| [**`BQ010`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ010.md) | `dbt-incremental-missing-guard` | `error` | — | Flags `dbt` models configured as `materialized='incremental'` that omit an `is_incremental()` guard. |
| [**`BQ011`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ011.md) | `repeated-cte-scan` | `warning` | — | Warns when a CTE reading a large table is referenced multiple times (BigQuery may re-evaluate it per reference). |
| [**`BQ012`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ012.md) | `unnecessary-select-distinct` | `warning` | — | Warns on redundant `SELECT DISTINCT` with `GROUP BY` or expensive `SELECT DISTINCT *` on large tables. |
| [**`BQ013`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ013.md) | `unclustered-or-mismatched-join` | `warning` | — | Warns on `CAST`/function-wrapped JOIN keys or large-table JOINs bypassing declared `cluster_columns`. |
| [**`BQ014`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ014.md) | `repeated-subquery-scan` | `warning` | — | Warns when an identical subquery reading a large table is duplicated 2+ times in one query. |
| [**`BQ015`**](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ015.md) | `dbt-hardcoded-full-refresh` | `error` | — | Flags `dbt` models that hardcode `full_refresh=true` inside `{{ config(...) }}`, silently forcing full rebuilds. |

---

## Dialect Compatibility Matrix

`bqguard` is **BigQuery-first**, with static AST rule and auto-fix support for Snowflake and Databricks SQL:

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

## CI/CD & Tooling Integration

### 1. Official GitHub Action (`action.yml`)
Drop `bqguard` into any Pull Request workflow in a few lines:

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0

- uses: Ahmed-Gomaa1/bqguard@v0.8.1
  with:
    metadata: metadata.yaml
    preset: balanced
    changed-only: "true"
    format: markdown
    output: bqguard-report.md
```

A full PR-commenting workflow is also included in [.github/workflows/bqguard-pr.yml](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/.github/workflows/bqguard-pr.yml).

### 2. GitHub Code Scanning (SARIF 2.1.0)
Upload SARIF findings directly to GitHub's **Security / Files changed** annotations:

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

### 3. `pre-commit` Hook
Add to your repository's `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/Ahmed-Gomaa1/bqguard
    rev: v0.8.1
    hooks:
      - id: bqguard
        args: ["--metadata", "metadata.yaml"]
```

---

## Local & Online Web Playground

Try `bqguard` directly in your browser with **zero installation** (100% client-side via Pyodide WebAssembly, with Light & Midnight Blue themes):
- **Live Online Playground:** https://bqguard.pages.dev

Or run the local interactive browser UI with built-in BigQuery, Snowflake, and Databricks presets, live metadata editing, PR Markdown preview, and surgical Auto-Fix diffs:

```bash
bqguard ui --port 8765
```

**Security:** By default, `bqguard ui` binds strictly to `127.0.0.1` (loopback only — never exposed to the local network) and rejects POST payloads larger than `1,000,000` bytes with HTTP `413`.

---

## How bqguard Compares

| Tool | Primary Focus | Prevents Cost *Before* Merge | Metadata-Aware Table Sizes | Offline CI (No Prod Creds) | Surgical Cost Auto-Fix | Pricing |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **SQLFluff** | SQL formatting & style linting | Style only | No | Yes | Style only | Free (OSS) |
| **dbt-checkpoint** | dbt schema, docs & test hygiene | Hygiene only | No | Yes | No | Free (OSS) |
| **Cloud FinOps Dashboards** *(SELECT, Vantage, Billing Alerts)* | Post-execution spend monitoring & anomaly alerts | **No (alerts after spend)** | Yes (live) | No (requires prod access) | No | Paid SaaS |
| **bqguard** | **Pre-execution warehouse cost & pruning guardrails** | **Yes (PR gate + Cost Diff)** | **Yes (`metadata.yaml` / `catalog.json`)** | **Yes (zero prod creds)** | **Yes (`BQ003`, `BQ005`)** | **Free (MIT)** |

---

## Scope & Notes

- **Pre-Execution Guardrail:** `bqguard` runs before query execution in local dev and CI. Pair offline `metadata.yaml` with `--jobs-cost` (`INFORMATION_SCHEMA.JOBS` / `system.billing` CSV/JSON export) to rank findings by real historical spend without granting CI production access.
- **Warehouse-Specific Inspection:** Live byte/USD dry-run gating (`--dry-run` / `BQ008`) is BigQuery-only; Snowflake supports micro-partition pruning checks via `bqguard explain-snowflake`; Databricks supports Delta Lake `DESCRIBE DETAIL` small-files & Liquid Clustering checks via `bqguard explain-databricks`.

---

## Development & Testing

```bash
# Run the full test suite (77 tests covering BQ001-BQ015, 52-query Golden Corpus, dbt jaffle-shop benchmark, confidence scoring, warehouse adapters, Snowflake EXPLAIN, Databricks Delta health, JOBS spend ranking, PR cost diff & monthly budget gate, GitHub suggestions, surgical patching, dbt, git, baseline, SARIF, and Web UI)
pytest -v
```

CI runs automatically via [.github/workflows/ci.yml](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/.github/workflows/ci.yml) across Python `3.10`, `3.11`, `3.12`, and `3.13`.

---

## License

MIT — see [LICENSE](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/LICENSE).
