<p align="left">
  <img src="https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/logo.svg" alt="bqguard logo" width="44" height="44" align="absmiddle" />
  <strong style="font-size: 2rem;"> bqguard</strong>
</p>

[![PyPI version](https://img.shields.io/pypi/v/bqguard.svg)](https://pypi.org/project/bqguard/)
[![VS Code Marketplace](https://img.shields.io/visual-studio-marketplace/v/bqguard.bqguard-vscode?label=VS%20Code)](https://marketplace.visualstudio.com/items?itemName=bqguard.bqguard-vscode)
[![Open VSX](https://img.shields.io/open-vsx/v/bqguard/bqguard-vscode?label=Open%20VSX)](https://open-vsx.org/extension/bqguard/bqguard-vscode)
[![Official MCP Registry](https://img.shields.io/badge/MCP-Official%20Registry-7c3aed.svg)](https://registry.modelcontextprotocol.io/v0/servers?search=bqguard)
[![Glama MCP](https://img.shields.io/badge/Glama-MCP%20Server-10b981.svg)](https://glama.ai/mcp/servers/Ahmed-Gomaa1/bqguard)
[![CI Tests](https://github.com/Ahmed-Gomaa1/bqguard/actions/workflows/ci.yml/badge.svg)](https://github.com/Ahmed-Gomaa1/bqguard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/LICENSE)

**Catch expensive BigQuery, Snowflake, and Databricks SQL mistakes in CI before they merge — offline, with zero warehouse credentials.**

**[Try Live in Browser → bqguard.pages.dev](https://bqguard.pages.dev)** *(zero install, nothing leaves your machine)*

![bqguard GitHub PR Comment & Surgical Auto-Fix Preview](https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/pr-preview.svg)

---

## See It in 10 Seconds

One hourly query with `EXTRACT(YEAR FROM e.event_timestamp) = 2026` disables partition pruning on a 4.39 TB table — billing **$27.47/run (~$19,778/month)**. `bqguard` catches it in CI and applies a **surgical auto-fix** that preserves comments and formatting:

```diff
-  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
+  WHERE e.event_timestamp >= '2026-01-01' AND e.event_timestamp < '2027-01-01'
     AND e.event_name LIKE '%checkout'
-  ORDER BY e.event_timestamp DESC
```

> **Result:** `$27.47` → `$0.46 / run` (**`-98.3%`**, **`~$19.4k/month` saved** at 720 hourly runs) — while ignoring the 2 MB `dim_countries` lookup table.

---

## Quickstart

```bash
pip install bqguard

# 1. Zero-Config check — works immediately on SQL files or compiled dbt projects (no YAML required)
bqguard check .

# 2. Preview or apply surgical AST auto-fixes (BQ003, BQ005)
bqguard check examples/sql/bad_hourly_checkouts.sql --metadata examples/metadata.yaml --fix-dry-run

# 3. Optional: scaffold metadata.yaml to unlock USD cost estimates & partition-size enforcement
bqguard init
```

---

## Why bqguard?

- **Metadata-Aware & Offline by Default:** Reads a lightweight `metadata.yaml` snapshot (or dbt `catalog.json`) — distinguishes a 2 MB lookup table from a 4.5 TB partitioned table with **zero prod credentials** in CI.
- **Surgical AST Auto-Fix (`--fix`):** Patches only offending token spans via `sqlglot`, preserving `--` comments, backticks, indentation, and `;` — and skips timezone-shifted expressions.
- **PR Cost Diff & Monthly Budget Gate:** Compares PR cost vs `--base-ref origin/main` and blocks merges exceeding `--max-pr-monthly-increase-usd`.
- **Multi-Warehouse + dbt Native:** BigQuery-first (`--dry-run` optional), plus Snowflake (`explain-snowflake`), Databricks SQL (`explain-databricks` Delta small files + Liquid Clustering), and `dbt` manifest support.
- **Incremental Rollout:** Baseline existing tech debt (`bqguard baseline`) so teams fail CI only on **new** cost regressions.

---

## 15 Built-in Rules

Full examples & false-positive safeguards: **[Rules Reference](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/README.md)**

| Rule | Name | Default | Fix | Catches |
| :--- | :--- | :---: | :---: | :--- |
| [`BQ001`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ001.md) | `no-select-star` | `error` | — | `SELECT *` on large columnar tables (ignores `COUNT(*)` & small tables) |
| [`BQ002`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ002.md) | `missing-partition-filter` | `error` | — | Large partitioned table read without a `WHERE` filter (CTE & `UNION ALL` aware) |
| [`BQ003`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ003.md) | `non-sargable-predicate` | `error` | **Yes** | Functions/casts wrapping partition or cluster columns (`EXTRACT`, `DATE`, `TO_DATE`) |
| [`BQ004`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ004.md) | `cross-join-risk` | `error` | — | Unconditioned `CROSS JOIN` (allows `UNNEST`, `LATERAL FLATTEN`, `LATERAL VIEW`) |
| [`BQ005`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ005.md) | `order-by-without-limit-in-cte` | `warning` | **Yes** | Wasted `ORDER BY` without `LIMIT` inside CTEs/subqueries |
| [`BQ006`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ006.md) | `union-distinct-cost` | `warning` | — | `UNION DISTINCT` / `UNION` where `UNION ALL` avoids distributed dedup |
| [`BQ007`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ007.md) | `leading-wildcard-like` | `warning` | — | Leading wildcard `LIKE '%...'` on clustered or large (`>= 100 GB`) tables |
| [`BQ008`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ008.md) | `cost-threshold-exceeded` | `error` | — | Optional free BigQuery `--dry-run` exceeding `max_cost_usd` or `max_gb_scanned` |
| [`BQ009`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ009.md) | `limit-does-not-reduce-scan` | `warning` | — | `LIMIT` on a large table without `WHERE` (still bills full scan in BigQuery) |
| [`BQ010`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ010.md) | `dbt-incremental-missing-guard` | `error` | — | dbt `materialized='incremental'` model missing `is_incremental()` guard |
| [`BQ011`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ011.md) | `repeated-cte-scan` | `warning` | — | CTE scanning a large table referenced multiple times |
| [`BQ012`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ012.md) | `unnecessary-select-distinct` | `warning` | — | Redundant `SELECT DISTINCT` with `GROUP BY` or `SELECT DISTINCT *` on large tables |
| [`BQ013`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ013.md) | `unclustered-or-mismatched-join` | `warning` | — | Function/cast-wrapped `JOIN` keys or large joins bypassing `cluster_columns` |
| [`BQ014`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ014.md) | `repeated-subquery-scan` | `warning` | — | Identical subquery reading a large table duplicated 2+ times |
| [`BQ015`](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/BQ015.md) | `dbt-hardcoded-full-refresh` | `error` | — | dbt model hardcoding `full_refresh=true` in `{{ config(...) }}` |

---

## Add to GitHub Actions in 10 Lines

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0

- uses: Ahmed-Gomaa1/bqguard@v0.10.2
  with:
    metadata: metadata.yaml
    changed-only: "true"
    post-inline-review: "true"   # Posts 1-click ```suggestion comments directly on PR diff lines
    format: markdown
    output: bqguard-report.md
```

Also ships with a built-in **MCP Server** (`bqguard mcp` — [Official MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=bqguard) · [Glama.ai](https://glama.ai/mcp/servers/Ahmed-Gomaa1/bqguard) · [docs/MCP.md](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/MCP.md)), an editor extension on [VS Code Marketplace](https://marketplace.visualstudio.com/items?itemName=bqguard.bqguard-vscode) & [Open VSX](https://open-vsx.org/extension/bqguard/bqguard-vscode) (Cursor, Windsurf, Antigravity), **GitLab CI** (`--format gitlab`), **Azure DevOps** & **Bitbucket** templates, **SARIF 2.1.0**, **`pre-commit`**, a **Claude Code Mod** ([`integrations/claude-mod`](https://github.com/Ahmed-Gomaa1/bqguard/tree/main/integrations/claude-mod)), and a local Web UI (`bqguard ui`).

---

## Benchmarks & Verification

| Suite | Result | Notes |
| :--- | :---: | :--- |
| **Curated Golden Corpus (52 queries)** | **`100%` Precision / `100%` Recall** | `26` clean + `26` anti-pattern queries covering all 14 static rules |
| **3 Public dbt Repos (`dbt compile`)** | **`125/125` parsed in `1.18s`** | Real `dbt compile` on `jaffle-shop`, `dbt_stripe`, `dbt_github` (`0` crashes, mocked table sizes — see [BENCHMARK.md](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/BENCHMARK.md)) |
| **Automated Test Suite** | **`86` tests passing** | Verified on Python `3.10`–`3.13` on every PR |

---

## Documentation

- **[CLI, Configuration, Metadata & CI/CD Guide](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/CLI_AND_CONFIG.md)** — all flags, `bqguard.yaml`, `metadata.yaml`, `sync-sql`, SARIF, `pre-commit`, dialect matrix, and tool comparison
- **[Rules Reference (`BQ001`–`BQ015`)](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules/README.md)** — bad/good SQL examples and suppression syntax
- **[Real-World dbt Benchmark](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/BENCHMARK.md)** — transparent methodology and per-finding review
- **[Architecture](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/ARCHITECTURE.md)** — module design and surgical patching internals
- **[MCP Server (`bqguard mcp`)](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/MCP.md)** — [Official MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=bqguard) · [Glama.ai](https://glama.ai/mcp/servers/Ahmed-Gomaa1/bqguard) (Claude Code, Cursor, Windsurf, Antigravity)
- **[VS Code / Cursor Extension](https://marketplace.visualstudio.com/items?itemName=bqguard.bqguard-vscode)** — [VS Code Marketplace](https://marketplace.visualstudio.com/items?itemName=bqguard.bqguard-vscode) · [Open VSX](https://open-vsx.org/extension/bqguard/bqguard-vscode) · [source](https://github.com/Ahmed-Gomaa1/bqguard/tree/main/integrations/vscode-bqguard)
- **[Claude Code Mod](https://github.com/Ahmed-Gomaa1/bqguard/tree/main/integrations/claude-mod)** — offline SQL cost guard inside Claude Code sessions

---

## License

MIT — see [LICENSE](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/LICENSE).

<!-- mcp-name: io.github.Ahmed-Gomaa1/bqguard -->
