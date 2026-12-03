-- Demonstrates anti-false-positive design:
-- 1) SELECT * on small lookup table `dim_countries` (2 MB) is NOT flagged.
-- 2) Idiomatic BigQuery CROSS JOIN UNNEST(...) is NOT flagged.
SELECT
  c.*
FROM `prod.analytics.dim_countries` c
CROSS JOIN UNNEST(c.supported_currencies) AS currency
WHERE c.is_active = TRUE
