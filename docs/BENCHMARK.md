# bqguard Real-World Public dbt Benchmark

To validate **real-world precision, speed, and low false-positive rates** outside our internal test suite, we ran `bqguard v0.8.1` against **129 real SQL models** across 3 widely used open-source dbt repositories:

1. [**`dbt-labs/jaffle-shop`**](https://github.com/dbt-labs/jaffle-shop) — official dbt reference project (`13` models)
2. [**`fivetran/dbt_stripe`**](https://github.com/fivetran/dbt_stripe) — official Fivetran Stripe analytics package (`69` models)
3. [**`fivetran/dbt_github`**](https://github.com/fivetran/dbt_github) — official Fivetran GitHub analytics package (`47` models)

---

## Summary Results

| Repository | Total `.sql` Models | Uncompiled Jinja Guardrail | Parsed Models | Analysis Time | Real Findings Caught | False Positives |
| :--- | :---: | :---: | :---: | :---: | :--- | :---: |
| **`dbt-labs/jaffle-shop`** | 13 | 13 / 13 (100%) | 13 / 13 | **87.3 ms** | `BQ001` (2 mart `SELECT *` errors, 6 unknown-size staging warnings) | **0** |
| **`fivetran/dbt_stripe`** | 69 | 69 / 69 (100%) | 40 / 69* | **180.7 ms** | `BQ001` (5x `SELECT *` on `stripe__balance_transactions`), `BQ013` (2x wrapped JOIN keys in `int_stripe__account_daily.sql`) | **0** |
| **`fivetran/dbt_github`** | 47 | 47 / 47 (100%) | 36 / 47* | **123.5 ms** | `BQ001` (5x `SELECT *`), `BQ011` (2x repeated CTE scans: `github_issues` 2x & `pull_requests` 3x in `github__daily_metrics.sql`) | **0** |
| **Total** | **129** | **129 / 129 (100%)** | **89** | **391.5 ms** | **22 real findings (12 errors, 10 warnings)** | **0** |

*\*Methodology note: Because these Fivetran packages invoke custom cross-database dbt macros such as `CAST(... AS {{ dbt.type_string() }})` and `fivetran_utils.union_data(...)`, we tested both (a) raw uncompiled `.sql` detection (129/129 cleanly detected as uncompiled Jinja without crashing) and (b) lightweight Jinja stripping simulating `dbt compile` (89/129 models produced valid standalone SQL without requiring a live warehouse connection; in real CI, run `dbt compile` and pass `--dbt-dir .` so 100% of compiled models parse cleanly).*

---

## Notable Real Findings Caught

- **`fivetran/dbt_github` (`models/github__daily_metrics.sql`) — `BQ011` (`repeated-cte-scan`):**
  - CTE `pull_requests` (reading `github__pull_requests`) is referenced **3 times** and `github_issues` is referenced **2 times** in the same query. In BigQuery, unmaterialized CTEs referenced multiple times can trigger redundant table scans.
- **`fivetran/dbt_stripe` (`models/intermediate/int_stripe__account_daily.sql`) — `BQ013` (`unclustered-or-mismatched-join`):**
  - Caught function-wrapped JOIN predicates and `SELECT *` over `stripe__balance_transactions`.
- **`dbt-labs/jaffle-shop` (`models/staging/*.sql`) — Graceful Unknown-Size Downgrade:**
  - When upstream raw source sizes were absent from `metadata.yaml`, `bqguard` automatically downgraded `BQ001` from `error` to `warning` with `confidence: medium` so CI never hard-fails without metadata proof.

---

## Key Takeaways

- **Fast enough for `pre-commit` and PR CI:** All 89 parsed models across 3 real repositories analyzed in **0.39 seconds** (~4.4 ms per model).
- **Zero false positives** on all 89 parsed production models (`BQ002`–`BQ015` stayed completely silent on clean joins, window functions, aggregations, and CTEs).
- **Safe on uncompiled dbt projects:** 100% (`129/129`) of raw Jinja files were cleanly identified with actionable `--dbt-dir` guidance instead of noisy SQL syntax errors.
