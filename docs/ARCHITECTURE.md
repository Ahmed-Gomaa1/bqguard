# bqguard Architecture (v0.3.0)

`bqguard` is structured around a thin interface layer (CLI + local Web UI), a shared application service layer, pluggable input loaders, a `sqlglot`-powered AST analysis and surgical auto-fix engine, and a single rule-specification registry.

## Architecture Overview

```mermaid
flowchart LR
    CLI["CLI (cli.py)"] --> SVC["Service Layer (service.py)"]
    WEB["Web UI (web/server.py + static/index.html)"] --> SVC

    SVC --> LOADERS["Loaders: sql / dbt / git / metadata"]
    SVC --> ENGINE["Engine: parser / runner / fixer + patching"]

    ENGINE --> RULES["Rules: specs / helpers / builtin"]
    ENGINE --> EST["Estimators: bigquery_dryrun"]

    SVC --> REP["Reporters: terminal / markdown / json"]
```

## Module Responsibilities

- **`cli.py` & `web/server.py` (`web/static/index.html`)**: Thin presentation adapters. Parse flags or HTTP JSON payloads, enforce request limits, delegate to `service.py`, and render terminal, Markdown, JSON, or browser responses.
- **`service.py`**: Shared orchestration boundary (`CheckRequest`, `CheckOutcome`, `build_catalog`, `collect_targets`, `run_check`, `analyze_sql_text`, `fix_sql_text`). Ensures CLI and Web UI share identical validation, metadata resolution, auto-fixing, and analysis behavior.
- **`loaders/`**:
  - `sql_loader.py`: Recursive `.sql` discovery and uncompiled Jinja detection.
  - `dbt_loader.py`: Reads `target/manifest.json`, compiled model SQL, and `target/catalog.json`.
  - `git_loader.py`: Resolves modified `.sql` files in the working tree or vs `--base-ref`.
  - `metadata_loader.py`: Parses YAML/JSON metadata snapshots (`parse_metadata_document`, `load_metadata_text`, `load_metadata_file`) and generates read-only `INFORMATION_SCHEMA` sync queries.
- **`rules/`**:
  - `specs.py`: Single source of truth (`RULE_SPECS`, `SPECS_BY_ID`) for rule IDs, names, descriptions, default severities, and auto-fix capabilities (`BQ001`–`BQ008`).
  - `helpers.py`: Public AST helpers (`resolve_column_table`, `is_likely_partition_name`, `iter_predicate_roots`, `classify_filter_column`, `node_position`, `node_line`) shared by rules and the auto-fixer.
  - `builtin.py`: High-signal cost and SARGability rules (`BQ001`–`BQ007`).
- **`engine/`**:
  - `parser.py`: Dialect-aware `sqlglot` parsing, CTE/alias resolution, and `-- bqguard: ignore` directive extraction.
  - `runner.py`: Executes enabled AST rules, filters inline ignores, and evaluates optional Dry Run thresholds (`BQ008`).
  - `patching.py` & `fixer.py`: Token-level surgical span computation (`predicate_span`, `order_by_span`, `apply_patches`) with AST-equivalence verification and verified re-render fallback.
- **`estimators/bigquery_dryrun.py` & `reporters/`**: Optional zero-cost BigQuery Dry Run API integration and terminal/Markdown/JSON output formatters.

## Design Decisions

### 1. Offline Metadata Snapshots Instead of Production CI Credentials
Requiring live production warehouse credentials on Pull Request CI runners creates security and compliance friction, while linting SQL without table sizes causes noisy false positives on tiny lookup tables. `bqguard` reads an offline `metadata.yaml` (or dbt `catalog.json`) containing only table sizes, row counts, and partition/cluster keys—zero customer rows or PII.

### 2. Surgical Auto-Fix with Mandatory AST Verification Fallback
Pretty-printing an entire SQL AST with `sqlglot` rewrites every line, converts `--` comments to `/* ... */`, and strips original statement formatting, producing noisy PR diffs. `SQLAutoFixer` computes exact character spans from `sqlglot` token offsets (`engine/patching.py`) to patch only the offending predicate or `ORDER BY` clause, then re-parses the patched SQL and compares every statement against an AST-transformed reference copy (`comments=False`). If verification or span resolution fails for any edge case, it falls back cleanly to pretty-printed rendering.

### 3. Multi-Dialect Strategy
`bqguard` leverages `sqlglot`'s dialect-specific parsers and tokenizers (`bigquery`, `snowflake`, `databricks`) while keeping rule semantics uniform—recognizing dialect-idiomatic array/table expansions (`UNNEST`, `LATERAL FLATTEN`, `LATERAL VIEW EXPLODE`) without false positives. Live Dry Run byte/USD estimation (`--dry-run`) remains BigQuery-specific because BigQuery exposes free `totalBytesProcessed` dry-run estimates.
