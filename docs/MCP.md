# bqguard MCP Server (`bqguard mcp`)

`bqguard` ships with a built-in, zero-dependency **Model Context Protocol (MCP)** server over `stdio`, allowing AI coding agents (**Claude Code**, **Cursor**, **Windsurf**, **Antigravity**, and **Claude Desktop**) to check SQL/dbt files for warehouse cost bugs and apply surgical auto-fixes automatically — **100% offline with zero warehouse credentials**.

---

## Install

```bash
pip install bqguard
```

---

## Quick Setup by Client

### Claude Code

```bash
claude mcp add bqguard -- bqguard mcp
```

### Cursor / Windsurf / Claude Desktop (`mcp.json`)

```json
{
  "mcpServers": {
    "bqguard": {
      "command": "bqguard",
      "args": ["mcp"]
    }
  }
}
```

---

## Exposed MCP Tools

| Tool | Description |
| :--- | :--- |
| **`bqguard_check_sql`** | Analyze a raw SQL string offline (`bigquery`, `snowflake`, `databricks`) with optional `metadata_yaml` and return findings + estimated USD savings. |
| **`bqguard_check_path`** | Analyze a local `.sql` file, directory, or compiled dbt project (auto-detects `dbt_project.yml` + `target/manifest.json` in Zero-Config Mode). |
| **`bqguard_fix_sql`** | Apply safe surgical AST auto-fixes (`BQ003`, `BQ005`) while preserving comments, backticks, and formatting, returning the fixed SQL and unified diff. |
| **`bqguard_list_rules`** | List all 15 built-in FinOps rules (`BQ001`–`BQ015`) with default severity and auto-fix capabilities. |
