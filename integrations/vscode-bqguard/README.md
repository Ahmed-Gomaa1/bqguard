# bqguard for VS Code, Cursor & Windsurf

Real-time, offline SQL & dbt FinOps diagnostics right inside your editor — powered by [`bqguard`](https://github.com/Ahmed-Gomaa1/bqguard).

## Features

- **Live Diagnostics on Open & Save:** Highlights `BQ001`–`BQ015` cost & partition-pruning issues directly on offending SQL lines with estimated USD savings and clickable rule docs.
- **1-Click Quick Fix (`Ctrl+.` / `Cmd+.`):** Applies surgical AST auto-fixes (`BQ003` non-SARGable predicates, `BQ005` CTE `ORDER BY`) while preserving comments and formatting.
- **Multi-Warehouse:** BigQuery, Snowflake, and Databricks SQL.
- **Zero Cloud Credentials:** Runs 100% offline using your local `bqguard` CLI.

## Prerequisites

```bash
pip install bqguard
```

## Build & Package (`.vsix`)

```bash
cd integrations/vscode-bqguard
npm install
npm run compile
npm run package
```

## Publish to Marketplaces

```bash
# VS Code Marketplace
npx @vscode/vsce publish

# Open VSX Registry (for Cursor & Windsurf)
npx ovsx publish
```
