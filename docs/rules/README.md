# bqguard Built-in Rules Reference

Every `bqguard` rule targets a specific warehouse cost driver or performance anti-pattern. Click any rule below to see **why it costs money**, **bad vs. good SQL**, **false-positive safeguards**, and **how to configure or suppress it**.

| Rule | Name | Default | Auto-Fix | Summary |
| :--- | :--- | :---: | :---: | :--- |
| [**`BQ001`**](BQ001.md) | `no-select-star` | `error` | — | Avoid `SELECT *` on large columnar tables |
| [**`BQ002`**](BQ002.md) | `missing-partition-filter` | `error` | — | Require a `WHERE` filter on the partition column |
| [**`BQ003`**](BQ003.md) | `non-sargable-predicate` | `error` | **Yes** | Avoid functions/casts/math wrapping partition or cluster columns |
| [**`BQ004`**](BQ004.md) | `cross-join-risk` | `error` | — | Avoid accidental `CROSS JOIN` or comma joins |
| [**`BQ005`**](BQ005.md) | `order-by-without-limit-in-cte` | `warning` | **Yes** | Avoid wasted `ORDER BY` without `LIMIT` inside CTEs/subqueries |
| [**`BQ006`**](BQ006.md) | `union-distinct-cost` | `warning` | — | Prefer `UNION ALL` over `UNION DISTINCT` |
| [**`BQ007`**](BQ007.md) | `leading-wildcard-like` | `warning` | — | Avoid leading wildcard `LIKE '%...'` on clustered/large columns |
| [**`BQ008`**](BQ008.md) | `cost-threshold-exceeded` | `error` | — | Enforce BigQuery Dry Run byte and USD limits |
| [**`BQ009`**](BQ009.md) | `limit-does-not-reduce-scan` | `warning` | — | Warn when `LIMIT` is used on a large table without `WHERE` |
| [**`BQ010`**](BQ010.md) | `dbt-incremental-missing-guard` | `error` | — | Require `is_incremental()` guard in dbt incremental models |
| [**`BQ011`**](BQ011.md) | `repeated-cte-scan` | `warning` | — | Warn when a CTE reading a large table is referenced multiple times |
| [**`BQ012`**](BQ012.md) | `unnecessary-select-distinct` | `warning` | — | Warn on redundant `SELECT DISTINCT` with `GROUP BY` or `SELECT DISTINCT *` |
| [**`BQ013`**](BQ013.md) | `unclustered-or-mismatched-join` | `warning` | — | Warn on `CAST`/function-wrapped JOIN keys or unclustered large-table JOINs |
| [**`BQ014`**](BQ014.md) | `repeated-subquery-scan` | `warning` | — | Warn when an identical subquery reading a large table is duplicated 2+ times |
| [**`BQ015`**](BQ015.md) | `dbt-hardcoded-full-refresh` | `error` | — | Flag dbt models hardcoding `full_refresh=true` in `config(...)` |
