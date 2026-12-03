# bqguard

[![CI Tests](https://github.com/Ahmed-Gomaa1/bqguard/actions/workflows/ci.yml/badge.svg)](https://github.com/Ahmed-Gomaa1/bqguard/actions/workflows/ci.yml)

**BigQuery-first, metadata-aware SQL & dbt FinOps guardrail** (with Snowflake and Databricks SQL AST support) — built for local development, `pre-commit`, GitHub Code Scanning (SARIF), and CI/CD Pull Requests.

`bqguard` catches expensive analytical SQL anti-patterns and broken partition pruning **before** code merges into production—combining AST analysis (`sqlglot`), offline metadata snapshots with freshness TTL checks (zero prod credentials in CI), `dbt` compiled model support, incremental baseline adoption (`--baseline`), surgical AST auto-fixing (`--fix`), git diff scanning (`--changed-only`), and optional free BigQuery Dry Run cost estimation (`--dry-run`).

## Key Features (v0.4)

- **Metadata-Aware with Freshness TTL:** Reads an offline `metadata.yaml` (or `dbt catalog.json`) containing only table sizes, `partition_data_type`, and partition/cluster keys—ignoring tiny lookup tables while warning when `generated_at` exceeds `max_metadata_age_days`.
- **Type-Safe & Timezone-Safe Surgical Auto-Fix (`--fix` / `--fix-dry-run`):** Patches only affected predicate or `ORDER BY` byte spans in-place (preserving `--` comments, indentation, and `;`), verifies AST equivalence, skips timezone-shifted `DATE(ts, 'tz')` / `AT TIME ZONE` expressions, and respects `DATE` / `DATETIME` / `TIMESTAMP` column types.
- **Baseline Support (`bqguard baseline` / `--baseline`):** Adopt `bqguard` on existing legacy repositories in one day—suppress known legacy violations with line-independent fingerprints and fail CI only on **newly introduced** issues.
- **SARIF 2.1.0 Reporting (`--format sarif`):** Integrates directly with GitHub Code Scanning for inline PR annotations alongside terminal, Markdown PR comments, and JSON reports.
- **Git Changed-Only Mode (`--changed-only` / `--base-ref`):** Scans only `.sql` files and `dbt` models modified in your working tree or Pull Request branch.
- **dbt-Native:** Reads `target/manifest.json` + compiled SQL + `target/catalog.json` and maps findings back to the original model file path.
- **Local Web Playground (`bqguard ui`):** Zero-dependency local UI bound strictly to `127.0.0.1` with a 1 MB POST payload guard.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the architecture diagram and design decisions.

## Quickstart

```bash
# Install locally (editable)
pip install -e .

# Or run directly without installing
python run_bqguard.py check examples/sql --metadata examples/metadata.yaml

# Optional: enable BigQuery Dry Run API support
pip install -e ".[bigquery]"

# Preview surgical auto-fixes as a unified diff without modifying files
bqguard check examples/sql/bad_hourly_checkouts.sql --metadata examples/metadata.yaml --fix-dry-run

# Apply surgical auto-fixes in place
bqguard check path/to/query.sql --metadata metadata.yaml --fix

# Snapshot legacy violations into a baseline, then fail only on NEW violations
bqguard baseline examples/sql --metadata examples/metadata.yaml -o .bqguard-baseline.json
bqguard check examples/sql --metadata examples/metadata.yaml --baseline .bqguard-baseline.json

# Export SARIF 2.1.0 for GitHub Code Scanning
bqguard check examples/sql --metadata examples/metadata.yaml --format sarif -o bqguard.sarif

# Check Snowflake or Databricks SQL
bqguard check examples/multi_dialect/snowflake_events.sql --dialect snowflake --metadata examples/multi_dialect/metadata.yaml
bqguard check examples/multi_dialect/databricks_clickstream.sql --dialect databricks --metadata examples/multi_dialect/metadata.yaml

# Check only SQL files modified in git (local or against origin/main in CI)
bqguard check --changed-only --metadata metadata.yaml
bqguard check --changed-only --base-ref origin/main --format markdown

# Check a compiled dbt project and generate a GitHub PR Markdown report
bqguard check --dbt-dir examples/dbt_project --format markdown

# Generate safe read-only INFORMATION_SCHEMA query to refresh metadata.yaml
bqguard sync-sql --dataset prod.analytics --dialect bigquery
bqguard sync-sql --dataset PROD_DW.ANALYTICS --dialect snowflake
bqguard sync-sql --dataset main.lakehouse --dialect databricks

# Launch the interactive local Web Playground (binds to 127.0.0.1 only)
bqguard ui --port 8765
```

## Dialect Compatibility Matrix

`bqguard` is **BigQuery-first** with static AST rule support for Snowflake and Databricks SQL:

| Capability | BigQuery | Snowflake | Databricks SQL |
| :--- | :---: | :---: | :---: |
| Static AST rules (`BQ001`–`BQ007`) | Full | Full | Full |
| Idiomatic array/table expansion allowed | `UNNEST` | `LATERAL FLATTEN` | `LATERAL VIEW EXPLODE` |
| Surgical Auto-Fix (`BQ003`, `BQ005`) | Full | Full (`TO_DATE`, `YEAR`) | Full (`YEAR`, `DATE`) |
| Offline Metadata Snapshot + Freshness TTL | Full | Full | Full |
| `sync-sql` size + partition/cluster export | Full | Sizes + `clustering_key` | Table list (pair with `DESCRIBE DETAIL`) |
| Live Dry Run byte/USD cost check (`BQ008`) | Full (free API) | — | — |

## How `bqguard` Compares

| Tool | Primary Focus | Metadata-Aware Table Sizes | Offline CI (No Prod Creds) | Cost / Dry-Run Guardrail |
| :--- | :--- | :---: | :---: | :---: |
| **SQLFluff** | SQL formatting & style linting | No | Yes | No |
| **dbt-checkpoint** | dbt schema/docs/test hygiene | No | Yes | No |
| **bqguard** | **Warehouse cost & pruning guardrails** | **Yes (`metadata.yaml` / `catalog.json`)** | **Yes** | **Yes (`--dry-run` + `BQ008`)** |

## Using with `pre-commit`

Add this to your repository's `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/Ahmed-Gomaa1/bqguard
    rev: v0.4.0
    hooks:
      - id: bqguard
        args: ["--metadata", "metadata.yaml"]
```

## Inline Rule Suppression

Suppress a specific rule on a single line or the next line when an operation is genuinely intentional:

```sql
-- bqguard: ignore=BQ006
SELECT id FROM table_a
UNION DISTINCT
SELECT id FROM table_b
```

## Built-in Rules

| Rule | Name | Default | Auto-Fix | Description |
| :--- | :--- | :---: | :---: | :--- |
| `BQ001` | `no-select-star` | `error` | — | Flags `SELECT *` on large columnar tables (skips small tables & `COUNT(*)`, warns when size unknown) |
| `BQ002` | `missing-partition-filter` | `error` | — | Flags queries reading large partitioned tables without a `WHERE` filter on the partition key |
| `BQ003` | `non-sargable-predicate` | `error` | Yes | Flags functions/casts/math wrapping partition or cluster columns + type/timezone-safe range fix |
| `BQ004` | `cross-join-risk` | `error` | — | Flags unconditioned `CROSS JOIN` / comma joins (allows `UNNEST`, `LATERAL FLATTEN`, `LATERAL VIEW`) |
| `BQ005` | `order-by-without-limit-in-cte` | `warning` | Yes | Flags wasted `ORDER BY` without `LIMIT` inside CTEs or subqueries |
| `BQ006` | `union-distinct-cost` | `warning` | — | Flags `UNION DISTINCT` / `UNION` where `UNION ALL` avoids expensive deduplication |
| `BQ007` | `leading-wildcard-like` | `warning` | — | Flags `LIKE '%...'` on clustered or large table columns |
| `BQ008` | `cost-threshold-exceeded` | `error` | — | Flags queries exceeding `max_cost_usd` / `max_gb_scanned` in BigQuery `--dry-run` mode |
