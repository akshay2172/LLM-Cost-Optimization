-- Run as an authorized analyst. Keep one scenario per experiment.
-- Use the daily view for complete cost and retain NULL for incomplete windows.
SELECT day, requests, hits, retries, failed, unknown_calls, missing_baselines,
       invoice_calls, estimated_calls, missing_usage,
       baseline_usd, known_calls_usd, overhead_usd, net_usd,
       round(100 * net_usd / nullif(baseline_usd, 0), 2) AS net_pct
FROM gateway_cost.daily
WHERE tenant_id = 'lab' AND scenario = 'paid_retry'
ORDER BY day;

-- The two methods must agree for every fully attributed group. Expect no rows.
SELECT day, scenario, net_usd
FROM gateway_cost.daily
WHERE tenant_id = 'lab' AND net_usd IS NOT NULL
  AND net_usd IS DISTINCT FROM cache_credit_usd + route_credit_usd + compression_credit_usd
    - extra_generation_usd - known_embedding_usd - known_other_usd - overhead_usd;

-- Compare known charges to provider exports on matching dimensions and billing windows.
SELECT day, provider, model, card_version, operation, attempts, unsuccessful,
       known_input_tokens, known_read_tokens, known_write_tokens, known_output_tokens,
       missing_usage, unknown_calls, attempt_usd
FROM gateway_cost.by_model WHERE tenant_id = 'lab' AND scenario = 'paid_retry';

-- Aggregate percentages as a ratio of sums, never a mean of daily percentages.
SELECT tenant_id, scenario, min(day), max(day),
       count(*) FILTER (WHERE net_usd IS NULL) AS incomplete_days,
       CASE WHEN count(net_usd) = count(*) THEN sum(net_usd) END AS period_usd,
       CASE WHEN count(net_usd) = count(*)
            THEN round(100 * sum(net_usd) / nullif(sum(baseline_usd),0),2) END AS period_pct
FROM gateway_cost.daily
WHERE tenant_id = 'lab' AND scenario = 'standard'
GROUP BY tenant_id,scenario;
