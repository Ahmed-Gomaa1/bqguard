# bqguard — SQL & dbt FinOps Guardrail

[![VS Code](https://img.shields.io/visual-studio-marketplace/v/bqguard.bqguard-vscode?label=VS%20Code)](https://marketplace.visualstudio.com/items?itemName=bqguard.bqguard-vscode)
[![Open VSX](https://img.shields.io/open-vsx/v/bqguard/bqguard-vscode?label=Open%20VSX)](https://open-vsx.org/extension/bqguard/bqguard-vscode)
[![PyPI](https://img.shields.io/pypi/v/bqguard.svg)](https://pypi.org/project/bqguard/)
[![MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/LICENSE)

Catch expensive **BigQuery**, **Snowflake**, and **Databricks SQL** bugs while you type — 100% offline, with zero warehouse credentials.

![bqguard Quick Fix inside VS Code](https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/vscode-quickfix-live.png)

## Why use bqguard?

One innocent SQL filter can disable partition pruning and scan terabytes on every run:

```diff
- WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026   -- Scans 4.39 TB ($27.47/run)
+ WHERE e.event_timestamp >= '2026-01-01'             -- Scans 73 GB ($0.46/run, -98.3%)
+   AND e.event_timestamp < '2027-01-01'
```

- **Works Instantly (Zero Setup):** Ships with a built-in Zero-Python engine that highlights bugs & applies Quick Fixes immediately on install — plus a **1-click automatic installer** for the full `sqlglot` Python AST engine.
- **15 FinOps rules (`BQ001`–`BQ015`):** `SELECT *`, missing partition filters, non-SARGable predicates, risky `CROSS JOIN`, wasted CTE `ORDER BY`, `UNION DISTINCT`, dbt `full_refresh=true`, and more.
- **1-Click Quick Fix (`Ctrl+.` / `Cmd+.`):** Surgical auto-fix that keeps comments & formatting intact, plus 1-click `-- bqguard: ignore=BQxxx`.
- **Zero-Config & Metadata-Aware:** Works immediately on any `.sql` file. Add `metadata.yaml` (or dbt `catalog.json`) to ignore small tables and estimate USD savings.
- **100% Offline:** Never connects to your warehouse and requires zero cloud credentials.

## Quick Start

1. Install this extension and open any `.sql` file — **warnings and 1-click Quick Fixes work immediately with zero `pip install` required!**
2. *(Optional)* Click **Install Full Engine (1-Click)** when prompted (or run `pip install bqguard`) to unlock the full Python `sqlglot` AST engine and compiled dbt manifest checks.
3. *(Optional)* Run `bqguard init` in your repo to add table sizes & partition keys (`metadata.yaml`).

## Settings

| Setting | Default | Description |
| :--- | :---: | :--- |
| `bqguard.dialect` | `bigquery` | `bigquery`, `snowflake`, or `databricks` |
| `bqguard.metadataPath` | `""` | Path to `metadata.yaml` (auto-detected if empty) |
| `bqguard.executablePath` | `bqguard` | Custom CLI path (auto-detected across PATH & venvs) |
| `bqguard.checkOnSave` | `true` | Re-run checks automatically when saving `.sql` files |

## Links

- **Try in browser (no install):** [bqguard.pages.dev](https://bqguard.pages.dev)
- **Full docs, CI Actions & MCP Server:** [github.com/Ahmed-Gomaa1/bqguard](https://github.com/Ahmed-Gomaa1/bqguard)
- **Report an issue:** [GitHub Issues](https://github.com/Ahmed-Gomaa1/bqguard/issues)
