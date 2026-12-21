# bqguard — SQL & dbt FinOps Guardrail for VS Code, Cursor & Windsurf

[![VS Code Marketplace](https://img.shields.io/visual-studio-marketplace/v/bqguard.bqguard-vscode?label=VS%20Code)](https://marketplace.visualstudio.com/items?itemName=bqguard.bqguard-vscode)
[![Open VSX](https://img.shields.io/open-vsx/v/bqguard/bqguard-vscode?label=Open%20VSX)](https://open-vsx.org/extension/bqguard/bqguard-vscode)
[![PyPI version](https://img.shields.io/pypi/v/bqguard.svg)](https://pypi.org/project/bqguard/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/LICENSE)

**Catch expensive BigQuery, Snowflake, and Databricks SQL mistakes while you type — 100% offline, with zero warehouse credentials.**

**[Try Live in Browser → bqguard.pages.dev](https://bqguard.pages.dev)** *(zero install, nothing leaves your machine)*

![bqguard VS Code & Cursor Extension Preview](https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/vscode-hero.jpg)

---

## See It Working Inside VS Code

Hover over any flagged SQL line to inspect the exact rule, estimated USD savings per run, and clickable documentation — then press **`Ctrl+.`** (`Cmd+.` on macOS) or click the lightbulb for a **1-click surgical auto-fix** or **inline suppression**:

![bqguard Live Hover Tooltip & Quick Fix in VS Code](https://raw.githubusercontent.com/Ahmed-Gomaa1/bqguard/main/docs/assets/vscode-quickfix-live.png)

---

## Key Features

- **15 AST FinOps Rules (`BQ001`–`BQ015`):** Catches `SELECT *` on large columnar tables, missing partition filters, non-SARGable predicates (`EXTRACT(YEAR FROM ts) = 2026`, `DATE(ts)`), unconditioned `CROSS JOIN` (allows `UNNEST` / `LATERAL FLATTEN`), wasted `ORDER BY` in CTEs, `UNION DISTINCT`, leading wildcard `LIKE`, repeated CTE/subquery scans, redundant `SELECT DISTINCT`, and hardcoded dbt `full_refresh=true`.
- **1-Click Surgical Auto-Fix (`Ctrl+.` / `Cmd+.`):** Rewrites non-SARGable filters (`BQ003`) and removes wasted CTE `ORDER BY` (`BQ005`) while preserving comments, indentation, backticks, and `;`.
- **1-Click Inline Ignore:** Suppress any intentional rule with `-- bqguard: ignore=BQxxx` directly from the Quick Fix menu.
- **Zero-Config + Metadata-Aware:** Works immediately on any `.sql` file with zero setup. Add a lightweight offline `metadata.yaml` (or dbt `catalog.json`) to skip small lookup tables (e.g. `2 MB`) and show exact USD cost savings on terabyte tables.
- **Multi-Warehouse:** Supports **BigQuery**, **Snowflake**, and **Databricks SQL**.
- **Zero-Hassle CLI Discovery:** Automatically finds `bqguard` on `PATH`, inside `.venv` / `venv`, Windows Python `Scripts`, macOS Homebrew / `~/.local/bin`, or `python -m bqguard`.

---

## Quick Setup (30 Seconds)

1. Install this extension from **VS Code Marketplace** or **Open VSX** (Cursor, Windsurf, Antigravity).
2. Install the open-source Python CLI (Python 3.10+):
   ```bash
   pip install bqguard
   ```
3. Open any `.sql` file — diagnostics and Quick Fixes appear automatically on open and save!
4. *(Optional)* Run `bqguard init` in your repo root to create `bqguard.yaml` and `metadata.yaml` for table-size & partition awareness.

---

## Commands

Open the Command Palette (`Ctrl+Shift+P` / `Cmd+Shift+P`):

| Command | Description |
| :--- | :--- |
| **`bqguard: Check Current SQL File`** | Run an immediate FinOps check on the active `.sql` editor. |
| **`bqguard: Apply Safe Auto-Fix (BQ003/BQ005)`** | Surgically fix non-SARGable predicates and wasted CTE `ORDER BY` clauses. |
| **`bqguard: Open Online Playground`** | Launch `https://bqguard.pages.dev` in your browser. |

---

## Extension Settings

| Setting | Default | Description |
| :--- | :---: | :--- |
| `bqguard.dialect` | `bigquery` | Target SQL dialect: `bigquery`, `snowflake`, or `databricks`. |
| `bqguard.metadataPath` | `""` | Optional path to `metadata.yaml` / `metadata.json` (auto-discovered from `bqguard.yaml` when empty). |
| `bqguard.executablePath` | `bqguard` | Custom path to the `bqguard` CLI binary (auto-discovered by default). |
| `bqguard.checkOnSave` | `true` | Automatically run `bqguard` whenever a `.sql` file is saved. |

---

## Full Ecosystem

- **CLI & CI/CD:** GitHub Actions (with 1-click inline PR suggestions), GitLab Code Quality (`--format gitlab`), Azure DevOps, Bitbucket Pipelines, SARIF 2.1.0, and `pre-commit` — [GitHub Repository](https://github.com/Ahmed-Gomaa1/bqguard)
- **Built-in MCP Server (`bqguard mcp`):** Connect AI coding agents directly via [Official MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=bqguard) or [Glama.ai](https://glama.ai/mcp/servers/Ahmed-Gomaa1/bqguard)
- **Instant Browser Playground:** [bqguard.pages.dev](https://bqguard.pages.dev)
- **Issues & Feedback:** [GitHub Issues](https://github.com/Ahmed-Gomaa1/bqguard/issues)
