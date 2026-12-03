-- Snowflake example: LATERAL FLATTEN is allowed (no BQ004 false positive),
-- while TO_DATE(e.created_at) = '2026-12-03' triggers BQ003 and UNION triggers BQ006.
WITH flattened AS (
  SELECT
    e.event_id,
    e.created_at,
    f.value::STRING AS item_sku
  FROM prod_dw.analytics.web_events e,
       LATERAL FLATTEN(input => e.items) f
  WHERE TO_DATE(e.created_at) = '2026-12-03'
  ORDER BY e.created_at DESC
)
SELECT event_id, item_sku FROM flattened
UNION
SELECT event_id, item_sku FROM prod_dw.analytics.web_events
WHERE created_at >= '2026-12-03 00:00:00'::TIMESTAMP
  AND created_at < '2026-12-04 00:00:00'::TIMESTAMP
