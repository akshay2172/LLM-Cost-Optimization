-- Apply as the trusted ingest owner. Requires a new schema in PostgreSQL 16+.
CREATE SCHEMA gateway_cost;
REVOKE ALL ON SCHEMA gateway_cost FROM PUBLIC;

CREATE TABLE gateway_cost.rate_cards (
    version text PRIMARY KEY,
    provider text NOT NULL,
    model text NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
    input_per_m numeric(13,6) NOT NULL CHECK (input_per_m >= 0),
    output_per_m numeric(13,6) NOT NULL CHECK (output_per_m >= 0),
    read_per_m numeric(13,6) CHECK (read_per_m >= 0),
    write_per_m numeric(13,6) CHECK (write_per_m >= 0),
    UNIQUE (version, provider, model)
);
CREATE INDEX rate_windows ON gateway_cost.rate_cards (provider, model, starts_at);

CREATE TABLE gateway_cost.requests (
    tenant_id text NOT NULL,
    request_id uuid NOT NULL,
    app_id text NOT NULL,
    scenario text NOT NULL,
    started_at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('ok','failed','truncated','demo')),
    cache_status text NOT NULL CHECK (cache_status IN ('bypass','exact','semantic','miss')),
    baseline_method text NOT NULL CHECK (baseline_method IN
        ('observed','paired','estimated','no_credit','missing')),
    elapsed_ms integer CHECK (elapsed_ms >= 0),
    baseline_correct boolean,
    correct boolean,
    event_digest bytea NOT NULL,
    PRIMARY KEY (tenant_id, request_id),
    CHECK ((baseline_method = 'no_credit') = (status <> 'ok')),
    CHECK ((correct IS NULL) = (baseline_correct IS NULL))
);
CREATE INDEX requests_window ON gateway_cost.requests (tenant_id, scenario, started_at);

CREATE TABLE gateway_cost.cost_lines (
    tenant_id text NOT NULL,
    request_id uuid NOT NULL,
    purpose text NOT NULL CHECK (purpose IN ('actual','baseline','routed_full')),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    operation text NOT NULL CHECK (operation IN
        ('generate','embed','route','validate','compress','shadow')),
    provider text NOT NULL,
    model text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('ok','truncated','failed','rejected')),
    usage_source text NOT NULL CHECK (usage_source IN ('provider','recording','fixture','missing')),
    input_tokens integer CHECK (input_tokens >= 0),
    output_tokens integer CHECK (output_tokens >= 0),
    read_tokens integer CHECK (read_tokens >= 0),
    write_tokens integer CHECK (write_tokens >= 0),
    duration_ms integer CHECK (duration_ms >= 0),
    card_version text,
    basis text NOT NULL CHECK (basis IN ('estimate','invoice','unknown')),
    usd numeric(24,12) CHECK (usd >= 0 AND usd <> 'NaN'),
    PRIMARY KEY (tenant_id, request_id, purpose, ordinal),
    FOREIGN KEY (tenant_id, request_id) REFERENCES gateway_cost.requests,
    FOREIGN KEY (card_version, provider, model) REFERENCES gateway_cost.rate_cards(version, provider, model),
    CHECK ((purpose = 'actual') = (ordinal > 0)),
    CHECK (purpose = 'actual' OR operation = 'generate'),
    CHECK (num_nonnulls(input_tokens, output_tokens, read_tokens, write_tokens)
           = CASE WHEN usage_source = 'missing' THEN 0 ELSE 4 END),
    CHECK (read_tokens::bigint + write_tokens <= input_tokens),
    CHECK ((basis = 'unknown') = (usd IS NULL)),
    CHECK (basis <> 'estimate' OR (card_version IS NOT NULL AND input_tokens IS NOT NULL))
);
CREATE INDEX cost_lines_card ON gateway_cost.cost_lines (card_version, provider, model);
CREATE INDEX cost_lines_model ON gateway_cost.cost_lines (tenant_id, provider, model)
    WHERE purpose = 'actual';

-- An explicit zero means the operator has accounted for that day's incremental overhead.
CREATE TABLE gateway_cost.overhead (
    tenant_id text NOT NULL,
    scenario text NOT NULL,
    day date NOT NULL,
    cache_usd numeric(24,12) NOT NULL CHECK (cache_usd >= 0 AND cache_usd <> 'NaN'),
    compute_usd numeric(24,12) NOT NULL CHECK (compute_usd >= 0 AND compute_usd <> 'NaN'),
    logging_usd numeric(24,12) NOT NULL CHECK (logging_usd >= 0 AND logging_usd <> 'NaN'),
    basis text NOT NULL CHECK (basis IN ('scenario','allocated')),
    PRIMARY KEY (tenant_id, scenario, day)
);

-- Only the trusted CLI owner ingests across tenants. Tenant readers use dedicated roles.
-- No header, request variable, database setting or user-provided filter can select a role.
ALTER TABLE gateway_cost.requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_cost.cost_lines ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_cost.overhead ENABLE ROW LEVEL SECURITY;
CREATE POLICY reader ON gateway_cost.requests FOR SELECT
    USING (current_user::text = 'gw_read_' || tenant_id);
CREATE POLICY reader ON gateway_cost.cost_lines FOR SELECT
    USING (current_user::text = 'gw_read_' || tenant_id);
CREATE POLICY reader ON gateway_cost.overhead FOR SELECT
    USING (current_user::text = 'gw_read_' || tenant_id);

CREATE VIEW gateway_cost.attempts WITH (security_invoker = true) AS
    SELECT * FROM gateway_cost.cost_lines WHERE purpose = 'actual';

-- Aggregate attempts before joining the request or overhead tables.
CREATE VIEW gateway_cost.per_request WITH (security_invoker = true) AS
WITH calls AS (
    SELECT tenant_id, request_id,
        count(*) AS attempts,
        count(*) FILTER (WHERE basis = 'unknown') AS unknown_calls,
        count(*) FILTER (WHERE basis = 'estimate') AS estimated_calls,
        count(*) FILTER (WHERE basis = 'invoice') AS invoice_calls,
        count(*) FILTER (WHERE usage_source = 'missing') AS missing_usage,
        count(*) FILTER (WHERE operation = 'generate') AS generations,
        sum(usd) AS known_calls_usd,
        sum(usd) FILTER (WHERE operation = 'generate') AS known_generation_usd,
        sum(usd) FILTER (WHERE operation = 'embed') AS known_embedding_usd,
        sum(usd) FILTER (WHERE operation NOT IN ('generate','embed')) AS known_other_usd,
        (array_agg(usd ORDER BY ordinal) FILTER (WHERE operation = 'generate'))[1] AS first_usd
    FROM gateway_cost.attempts GROUP BY tenant_id, request_id
), per AS (
    SELECT r.tenant_id, r.request_id, r.app_id, r.scenario, r.started_at,
        (r.started_at AT TIME ZONE 'UTC')::date AS day,
        r.status, r.cache_status, r.cache_status IN ('semantic','exact') AS hit,
        r.baseline_method, r.baseline_correct, r.correct, r.elapsed_ms,
        coalesce(c.attempts,0) AS attempts, coalesce(c.unknown_calls,0) AS unknown_calls,
        coalesce(c.estimated_calls,0) AS estimated_calls, coalesce(c.invoice_calls,0) AS invoice_calls,
        coalesce(c.missing_usage,0) AS missing_usage,
        greatest(0, c.generations - 1) AS retries,
        coalesce(c.known_calls_usd,0) AS known_calls_usd,
        coalesce(c.known_embedding_usd,0) AS known_embedding_usd,
        coalesce(c.known_other_usd,0) AS known_other_usd,
        coalesce(c.known_generation_usd,0) AS known_generation_usd,
        CASE WHEN r.baseline_method = 'no_credit' THEN 0 ELSE b.usd END AS baseline_usd,
        f.usd AS routed_full_usd, c.first_usd
    FROM gateway_cost.requests r
    LEFT JOIN calls c USING (tenant_id,request_id)
    LEFT JOIN gateway_cost.cost_lines b ON b.tenant_id = r.tenant_id
        AND b.request_id = r.request_id AND b.purpose = 'baseline'
    LEFT JOIN gateway_cost.cost_lines f ON f.tenant_id = r.tenant_id
        AND f.request_id = r.request_id AND f.purpose = 'routed_full'
)
SELECT per.*,
    CASE WHEN hit THEN baseline_usd ELSE 0 END AS cache_credit_usd,
    CASE WHEN hit OR status <> 'ok' THEN 0 ELSE baseline_usd - routed_full_usd END AS route_credit_usd,
    CASE WHEN hit OR status <> 'ok' THEN 0 ELSE routed_full_usd - first_usd END AS compression_credit_usd,
    CASE WHEN unknown_calls = 0 THEN known_generation_usd -
        CASE WHEN status = 'ok' AND NOT hit THEN first_usd ELSE 0 END
    END AS extra_generation_usd,
    CASE WHEN unknown_calls = 0 THEN baseline_usd - known_calls_usd END AS before_overhead_usd
FROM per;

-- Missing baselines, unpriced attempts and absent overhead are different problems.
-- Report known amounts separately and leave incomplete savings NULL.
CREATE VIEW gateway_cost.daily WITH (security_invoker = true) AS
WITH totals AS (
    SELECT tenant_id, scenario, day,
        count(*) AS requests, count(*) FILTER (WHERE hit) AS hits,
        count(*) FILTER (WHERE status IN ('failed','truncated')) AS failed,
        sum(retries) AS retries, sum(unknown_calls) AS unknown_calls,
        sum(estimated_calls) AS estimated_calls, sum(invoice_calls) AS invoice_calls,
        sum(missing_usage) AS missing_usage, count(*) - count(baseline_usd) AS missing_baselines,
        count(correct) AS assessed,
        count(*) FILTER (WHERE baseline_correct AND NOT correct) AS quality_losses,
        count(*) FILTER (WHERE NOT baseline_correct AND correct) AS quality_gains,
        sum(known_calls_usd) AS known_calls_usd, sum(known_embedding_usd) AS known_embedding_usd,
        sum(known_generation_usd) AS known_generation_usd, sum(known_other_usd) AS known_other_usd,
        CASE WHEN count(baseline_usd)=count(*) THEN sum(baseline_usd) END AS baseline_usd,
        CASE WHEN count(cache_credit_usd)=count(*) THEN sum(cache_credit_usd) END AS cache_credit_usd,
        CASE WHEN count(route_credit_usd)=count(*) THEN sum(route_credit_usd) END AS route_credit_usd,
        CASE WHEN count(compression_credit_usd)=count(*) THEN sum(compression_credit_usd) END AS compression_credit_usd,
        CASE WHEN count(extra_generation_usd)=count(*) THEN sum(extra_generation_usd) END AS extra_generation_usd
    FROM gateway_cost.per_request GROUP BY tenant_id,scenario,day
), combined AS (
    SELECT tenant_id,scenario,day,coalesce(t.requests,0) AS requests,
        coalesce(t.hits,0) AS hits,coalesce(t.retries,0) AS retries,coalesce(t.failed,0) AS failed,
        coalesce(t.unknown_calls,0) AS unknown_calls, coalesce(t.estimated_calls,0) AS estimated_calls,
        coalesce(t.invoice_calls,0) AS invoice_calls, coalesce(t.missing_usage,0) AS missing_usage,
        coalesce(t.missing_baselines,0) AS missing_baselines,
        coalesce(t.assessed,0) AS assessed,coalesce(t.quality_losses,0) AS quality_losses,
        coalesce(t.quality_gains,0) AS quality_gains,
        coalesce(t.known_calls_usd,0) AS known_calls_usd,coalesce(t.known_embedding_usd,0) AS known_embedding_usd,
        coalesce(t.known_generation_usd,0) AS known_generation_usd,coalesce(t.known_other_usd,0) AS known_other_usd,
        CASE WHEN t.requests IS NULL THEN 0 ELSE t.baseline_usd END AS baseline_usd,
        CASE WHEN t.requests IS NULL THEN 0 ELSE t.cache_credit_usd END AS cache_credit_usd,
        CASE WHEN t.requests IS NULL THEN 0 ELSE t.route_credit_usd END AS route_credit_usd,
        CASE WHEN t.requests IS NULL THEN 0 ELSE t.compression_credit_usd END AS compression_credit_usd,
        CASE WHEN t.requests IS NULL THEN 0 ELSE t.extra_generation_usd END AS extra_generation_usd,
        o.basis AS overhead_basis, o.cache_usd + o.compute_usd + o.logging_usd AS overhead_usd
    FROM totals t FULL JOIN gateway_cost.overhead o USING (tenant_id,scenario,day)
)
SELECT combined.*,
    CASE WHEN unknown_calls = 0 THEN known_calls_usd + overhead_usd END AS total_usd,
    CASE WHEN unknown_calls = 0 THEN baseline_usd - known_calls_usd - overhead_usd END AS net_usd
FROM combined;

CREATE VIEW gateway_cost.by_model WITH (security_invoker = true) AS
SELECT tenant_id, r.scenario, (r.started_at AT TIME ZONE 'UTC')::date AS day,
       a.operation, a.provider, a.model, a.card_version,
       count(*) AS attempts, count(*) FILTER (WHERE a.outcome <> 'ok') AS unsuccessful,
       count(*) FILTER (WHERE a.input_tokens IS NULL) AS missing_usage,
       sum(a.input_tokens) AS known_input_tokens, sum(a.read_tokens) AS known_read_tokens,
       sum(a.write_tokens) AS known_write_tokens, sum(a.output_tokens) AS known_output_tokens,
       count(*) - count(a.usd) AS unknown_calls, sum(a.usd) AS known_usd,
       CASE WHEN count(a.usd)=count(*) THEN sum(a.usd) END AS attempt_usd
FROM gateway_cost.attempts a JOIN gateway_cost.requests r USING (tenant_id, request_id)
GROUP BY 1,2,3,4,5,6,7;
