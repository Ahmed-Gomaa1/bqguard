# bqguard Real-World Public dbt Benchmark (`dbt compile` + `--dbt-dir`)

To validate **real-world parsing reliability, speed, and signal-to-noise ratio** on real production dbt code outside our internal test suite, we ran **real `dbt deps` + `dbt compile`** (`dbt-core 1.12.0` with `dbt-duckdb 1.10.1` `:memory:`) on 3 widely used open-source dbt repositories, then executed `bqguard` directly against each project's compiled `target/manifest.json`:

1. [**`dbt-labs/jaffle-shop`**](https://github.com/dbt-labs/jaffle-shop) — `13` compiled models
2. [**`fivetran/dbt_stripe`**](https://github.com/fivetran/dbt_stripe) — `65` compiled models
3. [**`fivetran/dbt_github`**](https://github.com/fivetran/dbt_github) — `47` compiled models

> **Methodology & Transparency Note (Mocked Metadata):**
> - **All 125 models were compiled by real `dbt compile`** (`0` parse errors across all 125 compiled SQL models).
> - Because these repos were compiled against an empty `:memory:` DuckDB instance (no live warehouse sizes), **table sizes were mocked**: staging/intermediate/tmp models (`stg_*`, `int_*`, `*_tmp`) at `0.2 GB`, mart/fact models at `250 GB`, and raw `source()` tables left uncatalogued (unknown size).
> - **No `partition_column` metadata was mocked**, so partition-pruning rules (`BQ002`, `BQ003`) were **not** exercised by this run (they are verified in our [52-query curated Golden Corpus](https://github.com/Ahmed-Gomaa1/bqguard/blob/main/tests/test_v5_accuracy_and_rules.py)).
> - Treat this benchmark as a **real-world dbt compatibility, speed, and manual-review sanity check**—not a live warehouse precision claim.

---

## Summary Results (`125 / 125` Compiled & Parsed · `0` Parse Errors)

| Repository | Compiled Models | Parse Errors | Analysis Time | Total Findings | Manual Review Classification |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`dbt-labs/jaffle-shop`** | **13 / 13** | **0** | **91.0 ms** | 8 (`BQ001`) | `2` true positives (250 GB marts) · `6` debatable staging `SELECT *` (auto-downgraded to `warning`, `confidence: medium`) |
| **`fivetran/dbt_stripe`** | **65 / 65** | **0** | **683.7 ms** | 19 (`7 BQ001`, `6 BQ004`, `3 BQ013`, `2 BQ005`, `1 BQ011`) | `13` true positives (`BQ001`, `BQ005`, `BQ011`, `BQ013`) · `6` intentional `dbt_utils.date_spine` `CROSS JOIN`s (`BQ004`) |
| **`fivetran/dbt_github`** | **47 / 47** | **0** | **408.3 ms** | 7 (`5 BQ001`, `2 BQ011`) | `7` true positives (`5` mart `SELECT *` + `2` repeated CTE scans in `github__daily_metrics.sql`) |
| **Total** | **125 / 125 (100%)** | **0** | **1,183.0 ms (1.18s)** | **34** | **`22` true positives** (under mocked sizes) · **`12` debatable / intentional dbt idioms** · **`0` crashes** |

---

## Manual Review of Notable Findings

| File | Rule | Classification | Details |
| :--- | :---: | :---: | :--- |
| `fivetran/dbt_github/models/github__daily_metrics.sql` | `BQ011` | **True Positive** | CTE `pull_requests` referenced **3 times** and `github_issues` **2 times**; in BigQuery, unmaterialized CTEs referenced multiple times can trigger redundant table scans. |
| `fivetran/dbt_stripe/models/stripe__customer_overview.sql` | `BQ011` | **True Positive** | CTE `transactions_grouped` (reading `stripe__balance_transactions`) referenced **2 times**. |
| `fivetran/dbt_stripe/models/intermediate/int_stripe__account_daily.sql` | `BQ013` | **True Positive** | JOIN keys wrapped in `CAST(DATE_TRUNC('day', ...) AS DATE)` force per-row conversion and bypass clustered/hash-join optimizations. |
| `fivetran/dbt_stripe/models/intermediate/int_stripe__date_spine.sql` | `BQ005` | **True Positive** | `ORDER BY generated_number` inside `rawdata` CTE without `LIMIT` (wasted distributed sort; auto-fixable via `--fix`). |
| `fivetran/dbt_stripe/models/intermediate/int_stripe__date_spine.sql` | `BQ004` | **Intentional Idiom (`date_spine`)** | `dbt_utils.date_spine` uses power-of-2 `CROSS JOIN` CTEs (`p1`, `p2`, ...) to generate calendar rows—an intentional Cartesian expansion best documented with `-- bqguard: ignore=BQ004 -- reason: dbt_utils.date_spine`. |
| `dbt-labs/jaffle-shop/models/staging/stg_*.sql` | `BQ001` | **Debatable (Staging Idiom)** | `SELECT *` in dbt staging views over uncatalogued sources; `bqguard` automatically downgraded all 6 to `warning` (`confidence: medium`) so CI is never blocked without size metadata. |

---

## Key Takeaways

- **100% Real dbt Compatibility:** All **125 / 125** models compiled via `dbt compile` across 3 popular open-source packages parsed with **0 parse errors** and **0 crashes** in **1.18 seconds** (~9.5 ms/model).
- **Real Actionable FinOps Findings:** Uncovered real `BQ011` (repeated CTE scans), `BQ013` (`CAST(DATE_TRUNC(...))` JOIN keys), and `BQ005` (wasted CTE `ORDER BY`) inside official Fivetran dbt packages.
- **Honest Edge Cases:** Exposed intentional `dbt_utils.date_spine` `CROSS JOIN`s (`BQ004`) and staging `SELECT *` (`BQ001`)—demonstrating why `bqguard`'s unknown-size downgrade and `-- bqguard: ignore=... -- reason: ...` audit comments are essential in real dbt repositories.
