# bqguard Real-World Public dbt Sanity Check & Benchmark

To verify that `bqguard` runs cleanly without crashing or producing noisy alerts on real-world SQL outside our internal test suite, we scanned **129 `.sql` models** (with **89 parsed models**) across 3 widely used open-source dbt repositories:

1. [**`dbt-labs/jaffle-shop`**](https://github.com/dbt-labs/jaffle-shop) (`13` scanned, `13` parsed)
2. [**`fivetran/dbt_stripe`**](https://github.com/fivetran/dbt_stripe) (`69` scanned, `40` parsed)
3. [**`fivetran/dbt_github`**](https://github.com/fivetran/dbt_github) (`47` scanned, `36` parsed)

> **Transparency Note:** Treat this as a **real-world stability & sanity check, not a production precision claim**:
> - **Synthetic table sizes were used:** Staging/intermediate models (`stg_*`, `int_*`) were mocked at `0.2 GB`, mart/fact models at `250 GB`, and raw `source()` tables were left uncatalogued (unknown size).
> - **No partition columns were mocked**, so partition rules (`BQ002`, `BQ003`) were **not** exercised by this run (they are verified in our 52-query Golden Corpus instead).
> - **40 of 129 models** (in `dbt_stripe` and `dbt_github`) used custom Fivetran macros (`CAST(... AS {{ dbt.type_string() }})`, `fivetran_utils.union_data(...)`) that require a full `dbt compile` with a warehouse/DuckDB adapter; lightweight Jinja stripping was used here, so only the **89 cleanly parsed models** were evaluated by AST rules.

---

## Summary Results (`89` Parsed / `129` Scanned)

| Repository | Scanned `.sql` | Uncompiled Jinja Caught | Parsed Models | Analysis Time | Findings (`Total`) | Manual Review Breakdown |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`dbt-labs/jaffle-shop`** | 13 | 13 / 13 | **13** | **87.3 ms** | 8 (`BQ001`) | 2 mart `SELECT *` (`true positive` under 250 GB assumption), 6 staging `SELECT *` (`debatable / style-cost warning`, auto-downgraded to `warning` + `medium` confidence) |
| **`fivetran/dbt_stripe`** | 69 | 69 / 69 | **40** | **180.7 ms** | 7 (`5 BQ001`, `2 BQ013`) | 5 `SELECT *` on mocked 250 GB `stripe__balance_transactions` (`true positive`), 2 wrapped JOIN keys in `int_stripe__account_daily.sql` (`true positive`) |
| **`fivetran/dbt_github`** | 47 | 47 / 47 | **36** | **123.5 ms** | 7 (`5 BQ001`, `2 BQ011`) | 5 `SELECT *` on mocked 250 GB marts (`true positive`), 2 repeated CTE scans (`pull_requests` 3x, `github_issues` 2x in `github__daily_metrics.sql` — `true positive`) |
| **Total** | **129** | **129 / 129** | **89** | **391.5 ms** | **22** (`12` errors, `10` warnings) | **16 true positives** (under mocked sizes) + **6 debatable staging warnings**, **0 crashes** |

---

## Manual Review of Notable Findings

| File | Rule | Classification | Why |
| :--- | :---: | :---: | :--- |
| `fivetran/dbt_github/models/github__daily_metrics.sql` | `BQ011` | **True Positive** | CTE `pull_requests` is referenced **3 times** and `github_issues` **2 times**; in BigQuery, unmaterialized CTEs referenced multiple times can cause redundant scans. |
| `fivetran/dbt_stripe/models/intermediate/int_stripe__account_daily.sql` | `BQ013` | **True Positive** | Function/cast-wrapped JOIN predicate over a large table prevents hash/cluster join optimizations. |
| `dbt-labs/jaffle-shop/models/staging/stg_*.sql` | `BQ001` | **Debatable (Style/Cost Warning)** | `SELECT *` in dbt staging views is a common idiom when source tables are small. Because source sizes were absent from the mocked catalog, `bqguard` downgraded all 6 to `warning` (`confidence: medium`) rather than blocking CI. |

---

## What This Run Actually Proves

- **Stability & Speed:** `bqguard` processed all 89 parsed production models in **391.5 ms** (~4.4 ms/model) with **0 unhandled crashes** and cleanly flagged **129/129** raw uncompiled Jinja files with actionable `--dbt-dir` guidance.
- **Low Noise:** Across 89 real-world dbt models (including complex joins, aggregations, window functions, and multi-CTE pipelines), no spurious alerts fired for `BQ004`, `BQ005`, `BQ006`, `BQ007`, `BQ009`, `BQ012`, or `BQ014`.
- **Honest Scope:** Partition-pruning rules (`BQ002`, `BQ003`) require real `partition_column` metadata and are tested in our [52-query curated Golden Corpus](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/tests/test_v5_accuracy_and_rules.py).
