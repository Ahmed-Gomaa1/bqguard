# bqguard Claude Code Mod (`bqguard-sql-cost-guard`)

An **offline SQL & dbt FinOps Guard Mod** for [Claude Code](https://code.claude.com/docs/en/plugins/mods/overview) — designed to complement warehouse-connected mods on [datamods.ai](https://datamods.ai) with **zero warehouse scan cost** and **zero production credentials**.

## What It Does

1. **Guards `dbt run`, `dbt build`, and `bq query` calls** — runs `bqguard check --changed-only --format json` offline before execution and blocks if any high-severity FinOps errors (`BQ001`–`BQ015`) are present.
2. **Checks `.sql` files on every edit** — surfaces partition-pruning bugs, `SELECT *` on large tables, non-SARGable filters (`EXTRACT(YEAR FROM ts) = ...`), and redundant `ORDER BY` in CTEs right in the Claude Code status line and toast notifications.
3. **Zero warehouse queries** — runs 100% locally via `sqlglot` AST + your offline `metadata.yaml` (or dbt `catalog.json`). Works across **BigQuery, Snowflake, and Databricks SQL**.

## Prerequisites

```bash
pip install bqguard
```

Optional (for table-size & partition awareness):

```bash
bqguard init
```

## Install in Claude Code

Point Claude Code at `integrations/claude-mod` (or install from GitHub once published as a plugin):

```bash
claude plugin marketplace add Ahmed-Gomaa1/bqguard
claude plugin install bqguard-sql-cost-guard@bqguard
```

## Why Pair This with `datamods.ai`?

- **Zero per-edit warehouse cost:** Never bills BigQuery scans while Claude iterates on SQL.
- **Multi-warehouse:** BigQuery, Snowflake, and Databricks SQL out of the box.
- **Same rules in CI:** The exact same 15 rules (`BQ001`–`BQ015`) and `bqguard.yaml` run locally in Claude Code, in `pre-commit`, and in your GitHub Actions PR gate.
