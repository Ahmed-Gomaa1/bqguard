-- Databricks SQL example: LATERAL VIEW EXPLODE is allowed,
-- while YEAR(c.event_ts) = 2026 triggers BQ003 and LIKE '%/checkout' triggers BQ007.
SELECT
  c.event_id,
  tag
FROM main.lakehouse.clickstream c
LATERAL VIEW EXPLODE(c.tags) t AS tag
WHERE YEAR(c.event_ts) = 2026
  AND c.page_url LIKE '%/checkout'
