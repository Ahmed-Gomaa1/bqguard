# bqguard Architecture (v0.8.0)

`bqguard` is structured around a thin interface layer (CLI + local Web UI + Pyodide browser playground), a shared application service layer, pluggable input loaders, a warehouse adapter layer, a `sqlglot`-powered AST analysis and surgical auto-fix engine, line-independent baseline fingerprinting, and a single rule-specification registry.

## Architecture Overview

```mermaid
flowchart LR
    CLI["CLI (cli.py)"] --> SVC["Service Layer (service.py)"]
    WEB["Local Web UI (web/server.py) &amp; Pyodide Playground"] --> SVC

    SVC --> LOADERS["Loaders: sql / dbt / git / metadata"]
    SVC --> ENGINE["Engine: parser / runner / fixer + patching"]
    SVC --> BASELINE["Baseline Fingerprinting (baseline.py)"]

    ENGINE --> RULES["Rules: specs / helpers (scope lineage) / builtin (BQ001-BQ015)"]
    ENGINE --> ADAPTERS["Warehouse Adapters: BigQuery / Snowflake (EXPLAIN) / Databricks (Delta)"]
    ENGINE --> EST["Estimators: bigquery_dryrun"]

    SVC --> REP["Reporters: terminal / markdown (+ GitHub suggestions) / json / sarif"]
```

## Module Responsibilities

- **`cli.py`, `web/server.py` (`web/static/index.html`), & `docs/playground/index.html`**: Thin presentation layers. Parse CLI flags or HTTP JSON payloads (or run client-side via Pyodide WebAssembly), enforce request size limits (`413`), delegate to `service.py`, and render terminal, Markdown, JSON, SARIF, or browser responses.
- **`service.py`**: Shared orchestration boundary (`CheckRequest`, `CheckOutcome`, `build_catalog`, `collect_targets`, `check_metadata_freshness`, `run_check`, `analyze_sql_text`, `fix_sql_text`). Computes `main` vs. PR Cost Diff when `--base-ref` is provided and applies optional baselines.
- **`adapters/`**:
  - `base.py`: `WarehouseAdapter` ABC and `ExplainPruningReport` model.
  - `bigquery.py`: `BigQueryAdapter` (`UNNEST`, `$6.25/TB` default, live dry-run support).
  - `snowflake.py`: `SnowflakeAdapter` (`LATERAL FLATTEN`, `parse_snowflake_explain` for `EXPLAIN USING JSON`/`TEXT` micro-partition pruning).
  - `databricks.py`: `DatabricksAdapter` (`LATERAL VIEW EXPLODE`, `parse_databricks_describe_detail` for Delta Lake small files & Liquid Clustering health, Unity Catalog metadata sync SQL).
- **`loaders/`**:
  - `sql_loader.py`: Recursive `.sql` discovery and uncompiled Jinja detection.
  - `dbt_loader.py`: Reads `target/manifest.json` (compiled SQL, raw code, materialization) and `target/catalog.json`.
  - `git_loader.py`: Resolves modified `.sql` files in the working tree or vs `--base-ref`, and fetches base-branch file snapshots via `get_file_at_ref` for PR Cost Diffs and PR Monthly Budget Gate enforcement.
  - `jobs_loader.py`: Loads offline CSV/JSON spend exports from `INFORMATION_SCHEMA.JOBS` / `system.billing` to rank findings by real historical cost.
  - `metadata_loader.py`: Parses YAML/JSON metadata snapshots (including `partition_data_type`, `columns`, `column_sizes_gb`, and `generated_at` TTL) and generates read-only `INFORMATION_SCHEMA` sync queries.
- **`rules/`**:
  - `specs.py`: Single source of truth (`RULE_SPECS`, `SPECS_BY_ID`) for rule IDs, names, descriptions, default severities, and auto-fix capabilities (`BQ001`–`BQ015`).
  - `helpers.py`: Shared AST helpers including `sqlglot.optimizer.scope`-based per-table-instance WHERE lineage (`collect_filtered_table_node_columns`), column classification, and exact token line resolution.
  - `builtin.py`: High-signal cost, pruning, join, subquery, and dbt rules (`BQ001`–`BQ007`, `BQ009`–`BQ015`).
- **`engine/`**:
  - `parser.py`: Dialect-aware `sqlglot` parsing, CTE/alias resolution, and `-- bqguard: ignore=... -- reason: ...` directive extraction.
  - `runner.py`: Executes enabled AST rules, tracks inline ignore audit counts, attaches adapter-driven before/after USD cost estimates, precomputes surgical fix suggestions for PRs, and evaluates optional BigQuery Dry Run thresholds (`BQ008`).
  - `patching.py` & `fixer.py`: Token-level surgical span computation (`predicate_span`, `order_by_span`, `apply_patches`) with `DATE`/`DATETIME`/`TIMESTAMP` type awareness, timezone-shift safety, `OR`/`NOT` precedence wrapping, AST-equivalence verification, and verified re-render fallback.
- **`baseline.py`**: Line-independent SHA-256 fingerprinting with duplicate-count tracking for incremental adoption in legacy repos.
- **`estimators/bigquery_dryrun.py` & `reporters/`**: Optional zero-cost BigQuery Dry Run API integration and `terminal`, `markdown` (with GitHub ` ```suggestion ` blocks and rule doc links), `json`, and `sarif` (SARIF 2.1.0) formatters.

## Design Decisions

### 1. Offline Metadata Snapshots Instead of Production CI Credentials
Requiring live production warehouse credentials on Pull Request CI runners creates security and compliance friction, while linting SQL without table sizes causes noisy false positives on tiny lookup tables. `bqguard` reads an offline `metadata.yaml` (or dbt `catalog.json`) containing only table sizes, optional per-column sizes, row counts, and partition/cluster keys—zero customer rows or PII—paired with a configurable freshness TTL (`max_metadata_age_days`).

### 2. Surgical Auto-Fix with Mandatory AST Verification Fallback
Pretty-printing an entire SQL AST with `sqlglot` rewrites every line, converts `--` comments to `/* ... */`, and strips original statement formatting, producing noisy PR diffs. `SQLAutoFixer` computes exact character spans from `sqlglot` token offsets (`engine/patching.py`) to patch only the offending predicate or `ORDER BY` clause, then re-parses the patched SQL and compares every statement against an AST-transformed reference copy (`comments=False`). If verification or span resolution fails for any edge case, it falls back cleanly to pretty-printed rendering.

### 3. Warehouse Adapter & Multi-Dialect Strategy
`bqguard` leverages `sqlglot`'s dialect-specific parsers and tokenizers (`bigquery`, `snowflake`, `databricks`) alongside dedicated `WarehouseAdapter` classes—recognizing dialect-idiomatic array/table expansions (`UNNEST`, `LATERAL FLATTEN`, `LATERAL VIEW EXPLODE`) without false positives, supporting Snowflake `EXPLAIN` micro-partition pruning analysis, and keeping BigQuery's free Dry Run API (`--dry-run`) cleanly scoped to `BigQueryAdapter`.
