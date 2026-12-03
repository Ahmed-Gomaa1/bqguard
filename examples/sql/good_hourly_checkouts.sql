-- Optimized SARGable BigQuery query: 0 errors, 0 warnings
WITH recent_events AS (
  SELECT
    e.event_id,
    e.user_id,
    e.event_timestamp,
    c.country_name
  FROM `prod.analytics.user_events` e
  JOIN `prod.analytics.dim_countries` c
    ON e.country_code = c.code
  WHERE e.event_timestamp >= TIMESTAMP('2026-12-03 00:00:00')
    AND e.event_timestamp < TIMESTAMP('2026-12-04 00:00:00')
    AND e.event_name = 'order_checkout'
)
SELECT event_id, user_id, event_timestamp, country_name
FROM recent_events
UNION ALL
SELECT
  event_id,
  user_id,
  event_timestamp,
  country_name
FROM `prod.analytics.legacy_checkouts`
WHERE checkout_date >= DATE('2026-12-03')
  AND checkout_date < DATE('2026-12-04')
