-- M6. Question: the same mean wind gust per airport and overall as 06_gust_mean_clean.sql,
--        answered from the serving layer.
-- Grain: one row per airport, plus one row 'ALL'.
-- Source: serving_airport_day. The forecast rule, the gust flag filter and the local clock are
--        already applied by build_serving.py, so none of them is repeated here.
-- Non-additive mean: recomputed from its additive parts, SUM(sum_gust_kmh) / SUM(n_gust).
-- Parameters: none.
SELECT iata, SUM(n_hours) AS n_hours, SUM(n_gust) AS n_gust,
       ROUND(SUM(sum_gust_kmh) / SUM(n_gust), 2) AS mean_gust_kmh
FROM serving_airport_day
GROUP BY iata
UNION ALL
SELECT 'ALL', SUM(n_hours), SUM(n_gust), ROUND(SUM(sum_gust_kmh) / SUM(n_gust), 2)
FROM serving_airport_day
ORDER BY iata;