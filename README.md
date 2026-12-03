# bqguard

**SQL & dbt FinOps and Performance Guardrail** for **BigQuery, Snowflake, and Databricks** — built for local development, `pre-commit`, and CI/CD Pull Requests.

`bqguard` catches expensive SQL anti-patterns and broken partition pruning **before** code merges into production—combining AST analysis (`sqlglot`), offline metadata snapshots (zero prod credentials in CI), `dbt` compiled model support, safe AST auto-fixing (`--fix`), git diff scanning (`--changed-only`), and optional free BigQuery Dry Run cost estimation (`--dry-run`).

## Key Features (v0.3)

- **Metadata-Aware (Low False Positives):** Reads an offline `metadata.yaml` (or `dbt catalog.json`) containing only table sizes and partition/cluster keys—so `SELECT *` on a 2 MB lookup table is ignored while `SELECT *` on a 4.5 TB event table blocks the PR.
- **SARGability & Partition Pruning Aware:** Detects functions, casts, and math wrapping partition/cluster columns (`EXTRACT(YEAR FROM ts) = 2026`, `DATE(ts) = '...'`, `TO_DATE(ts) = '...'`, `YEAR(ts) = 2026`) and suggests—or auto-fixes—SARGable range predicates.
- **Surgical AST Auto-Fix (`--fix` / `--fix-dry-run`):** Patches only the affected predicate or `ORDER BY` byte spans in-place—preserving `--` comments, indentation, backticks, and statement separators—with AST equivalence verification and automatic fallback rendering.
- **Git Changed-Only Mode (`--changed-only` / `--base-ref`):** Scans only `.sql` files and `dbt` models modified in your working tree or Pull Request branch.
- **Multi-Dialect (`--dialect`):** Supports `bigquery` (default), `snowflake` (allows `LATERAL FLATTEN`), and `databricks` (allows `LATERAL VIEW EXPLODE`).
- **dbt-Native:** Reads `target/manifest.json` + compiled SQL + `target/catalog.json` and maps findings back to the original model file path.
- **Optional BigQuery Dry Run (`--dry-run`):** Estimates exact bytes scanned and USD cost (`BQ008`) for free using Google's Dry Run API.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full architecture diagram and design decisions.

## Quickstart

```bash
# Install locally (editable)
pip install -e .

# Or run directly without installing
python run_bqguard.py check examples/sql --metadata examples/metadata.yaml

# Optional: enable BigQuery Dry Run API support
pip install -e ".[bigquery]"

# Check raw BigQuery SQL files with offline metadata snapshot
bqguard check examples/sql --metadata examples/metadata.yaml

# Preview safe auto-fixes as a unified diff without modifying files
bqguard check examples/sql/bad_hourly_checkouts.sql --metadata examples/metadata.yaml --fix-dry-run

# Apply safe auto-fixes in place
bqguard check path/to/query.sql --metadata metadata.yaml --fix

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

# Launch the interactive local Web Playground in your browser
bqguard ui --port 8765
```

## Using with `pre-commit`

Add this to your repository's `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/Ahmed-Gomaa1/bqguard
    rev: v0.3.0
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
| `BQ001` | `no-select-star` | `error` | — | Flags `SELECT *` on large columnar tables (skips small tables & `COUNT(*)`) |
| `BQ002` | `missing-partition-filter` | `error` | — | Flags queries reading large partitioned tables without filtering the partition key |
| `BQ003` | `non-sargable-predicate` | `error` | Yes | Flags functions/casts/math wrapping partition or cluster columns + SARGable range fix |
| `BQ004` | `cross-join-risk` | `error` | — | Flags unconditioned `CROSS JOIN` / comma joins (allows `UNNEST`, `LATERAL FLATTEN`, `LATERAL VIEW`) |
| `BQ005` | `order-by-without-limit-in-cte` | `warning` | Yes | Flags wasted `ORDER BY` without `LIMIT` inside CTEs or subqueries |
| `BQ006` | `union-distinct-cost` | `warning` | — | Flags `UNION DISTINCT` / `UNION` where `UNION ALL` avoids expensive deduplication |
| `BQ007` | `leading-wildcard-like` | `warning` | — | Flags `LIKE '%...'` on clustered or large table columns |
| `BQ008` | `cost-threshold-exceeded` | `error` | — | Flags queries exceeding `max_cost_usd` / `max_gb_scanned` in `--dry-run` mode |
