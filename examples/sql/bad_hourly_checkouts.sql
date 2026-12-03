-- Real-world costly query example: triggers BQ001, BQ002, BQ003, BQ005, BQ006, BQ007
WITH sorted_events AS (
  SELECT
    e.*,
    c.country_name
  FROM `prod.analytics.user_events` e
  JOIN `prod.analytics.dim_countries` c
    ON e.country_code = c.code
  WHERE EXTRACT(YEAR FROM e.event_timestamp) = 2026
    AND e.event_name LIKE '%checkout'
  ORDER BY e.event_timestamp DESC
)
SELECT
  event_id,
  user_id,
  event_timestamp,
  country_name
FROM sorted_events
UNION DISTINCT
SELECT
  event_id,
  user_id,
  event_timestamp,
  country_name
FROM `prod.analytics.legacy_checkouts`
