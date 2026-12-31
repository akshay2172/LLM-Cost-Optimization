# Problem 9 | What did this request save?

A gateway should compare two ways to serve the **same request**. Fix the reference model, full prompt and baseline rule before the experiment. If a request fails or is truncated, the lab gives it zero avoided-call credit and keeps the charges. A fully formatted wrong answer can still appear cheap. Inspect quality losses before approving a change.

## Reconcile costs in two ways

1. For each tenant, scenario and UTC day, sum the baseline dollars once per request. Subtract every actual attempt charge and the overhead allocation for that day. Divide net dollars by baseline dollars only when the complete baseline is positive.
2. Check which decision produced the difference. For a hit, assign the baseline to cache reuse. For a successful generation, call the full reference cost **B**, the initial selected model on the original prompt **F**, and its actual first attempt **C**. Assign **B − F** to routing and **F − C** to compression. Deduct subsequent generations, all failed-request generations, every non-generation operation and the day's overhead. The two methods should agree.

If F is missing, routing and compression attribution may be unknown even when the overall net is available. A retried request can cost more than its baseline. Keep negative savings visible. Compute the percentage for a month from the sums over complete days, with a separate check for missing dates.

### Check one combined routing and compression example

The [sample event](samples/event.json) and [overhead](samples/overhead.json) are synthetic. Run these from the project root after initializing the database.

```bash
python -m costs load event costs/samples/event.json
python -m costs load overhead costs/samples/overhead.json
python -m costs report --tenant lab --scenario sample --json
```

The reference costs $0.0100. The full small-model prompt would cost $0.0025, so routing earns $0.0075. The compact request costs $0.0023, so compression earns another $0.0002. Subtract $0.0002 for embedding, a simulated $0.0001 invoice for classification and $0.0004 of infrastructure. The result is **$0.0070**. The classifier has an amount but no token count, so missing usage is one while unpriced calls are zero.

## Price a single attempt

`input_tokens` includes read and write tokens. Each token belongs to exactly one input category. A provider cache read is still an upstream operation. A gateway cache hit may avoid generation completely.

```text
ordinary = input_tokens - read_tokens - write_tokens
USD = (ordinary × input_rate + read_tokens × read_rate
       + write_tokens × write_rate + output_tokens × output_rate) / 1,000,000
```

[The calculator](ledger.py) uses Decimal, six decimal places for rates and twelve for money. A confirmed `invoice_usd` takes precedence over estimates, including a confirmed zero charge. Unknown usage, a missing deployment price or a required unpriced component leaves the line unpriced unless an invoice amount is supplied. A card applies to the exact configured provider and revision at request start, inclusive of its start instant and exclusive of its end. Supply explicit offsets. Rates are a single USD schedule per deployment. Card versions are unique, and the importer rejects overlapping periods.

For real metering, create a private copy of [the rate file](example_rates.json) using your contract, exact configured model IDs and effective periods. Set `GATEWAY_COST_RATES` to its path in the gateway process alongside `GATEWAY_COST_OUTBOX`. Restart after changing the file. Use quoted decimal strings. No live provider tariffs ship with the project. The example book only matches provider `lab`. Without a matching rate the outbox retains counts and flags the price as unknown.

| Adapter | Text usage used for the estimate | Limit |
| --- | --- | --- |
| OpenAI | Total prompt tokens include cached reads. The completion count already includes reasoning tokens. | Explicit cache writes and audio or image billing dimensions are unsupported. |
| Anthropic | Ordinary input, cache read and cache creation counts are disjoint. Add them for total input. | One write tariff per revision. Mixed cache lifetimes with different write prices need an expanded contract. |
| Gemini | Cached content is a subset of prompt input. Count candidates plus thought tokens for generation. | The adapter declines to price tool-use input. |

The supported subset assumes absent optional counters represent zero. The [capture module](capture.py) rejects malformed counts and withholds a matching price when the response identifies a different deployment revision. Confirm that the provider reports the required categories. Batch pricing, long-context bands, tiered discounts, regional charges, storage fees and provider-specific invoice rounding require additional data. Do not infer an invoice from these estimates.

## Follow the data

| Component | What to inspect |
| --- | --- |
| [FastAPI](../gateway/api.py) and [provider adapters](../gateway/providers.py) | Only accepted calls get a reservation. A request ID is generated by the server. The billed deployment comes from its configuration. |
| [Local outbox](outbox.py) | SQLite reserves an ID before dispatch. A completed event contains only metering fields. PostgreSQL can be down during the call. |
| [Ingest worker](postgres.py) | The worker writes a bounded batch in one transaction. PostgreSQL commits before the local acknowledgement. Duplicate IDs with changed payloads stop the batch. |
| [Database migration](sql/001_ledger.sql) | `requests` holds one outcome per tenant and request. `cost_lines` holds actual operations and separately marked comparison quotes. `rate_cards` preserves prices. `overhead` holds one allocation per tenant, scenario and UTC day. |
| [Reports](sql/analytics.sql) | `attempts` contains only actual operations. `per_request` groups them before joining the baseline. `daily` deducts overhead once, even on a day with no calls. `by_model` groups actual charges by revision, rate version and operation. |

The gateway stores neither the user subject nor prompts, documents, answers, bearer tokens or raw upstream payloads in the ledger. Use opaque tenant and app identifiers. The local path must be private and persistent. The outbox uses a local file and two durable writes for each metered call. Both are offloaded from the event loop. They still add latency. A full or unavailable disk can block dispatch. No production latency claim follows from these tests.

A failed reservation returns 503 before the provider call. When the final write fails after dispatch, the gateway preserves the provider result and records a reconciliation alert with the request ID. An unresolved reservation stays in SQLite. The worker never resends the original prompt. If the process crashes after PostgreSQL commit but before acknowledgement, re-running `flush` safely delivers the existing event again.

## Record overhead and inspect coverage

Include incremental Redis, local compute and logging or storage costs only once. If a local compressor is included in compute overhead, omit any separate charge for that same work. If an external compression model is paid per token, record an actual `compress` operation. The same principle applies to shadow calls, evaluation, validation, routing and embeddings.

For the local no-provider demo, save a JSON object as `private/overhead.json`, use the exact day from `report`, and replace the three amounts with your allocation. The example assumes zero incremental expense for that day.

```json
{
  "tenant": "local",
  "scenario": "live",
  "day": "2026-01-15",
  "cache_usd": "0",
  "compute_usd": "0",
  "logging_usd": "0",
  "basis": "allocated"
}
```

```bash
python -m costs load overhead private/overhead.json
python -m costs report --tenant local --scenario live --json
```

An absent overhead row leaves the total and net unknown. An explicit allocation with no requests gives a negative net if the allocation is positive. `python -m costs load event private/event.json` accepts a trusted, complete [Event](ledger.py) for offline ingestion. Supplying different data under an existing ID is rejected. The demo provides no automatic invoice import or retroactive correction workflow. Keep provider exports and reconcile differences before using the report for billing.

Before treating a period as complete, check the following.

- Run `python -m costs status` on each gateway host. Investigate persistent pending rows and drain ready rows. Reports cover committed events only. The SQL database cannot observe an unflushed event.
- Check the expected calendar days and request count against independent traffic logs. A day with neither an event nor an allocation is absent. Verify `unknown_calls`, `missing_usage`, `missing_baselines`, `overhead_basis` and the estimate versus invoice counts.
- Compare provider exports against `by_model` with matching windows and units. Inspect missing or duplicated events, rate changes and retry charges. A billed attempt can have unknown tokens.
- Investigate any regression by task. For live pinned requests using `observed`, the successful call is its own baseline. There is no assumed automatic routing benefit. Demo requests contain no paid operations.

## Isolation and limits

The CLI owner is a trusted cross-tenant operator. Its `--tenant` option is a filter. The gateway has no report endpoint and needs no database password. Use the local administrator only to install the demonstration. In a real deployment use separate restricted ingestion and reporting credentials.

The [reader example](sql/reader.sql) binds a non-owner role named `gw_read_lab` to tenant `lab`. Grant role membership only to the authorized analyst. Activate the role before querying. A dedicated login with that exact role name and the same permissions also works. This convention is suitable only for short, unique, provisioned tenant identifiers that fit PostgreSQL role names. For general tenant IDs use an explicit protected mapping. Do not grant membership to other tenants' roles or grant owner, elevated role management, superuser or BYPASSRLS privileges to readers.

The tenant tables use row-level policies. Invoker views retain the reader's restrictions. Rate cards and the migration marker have no analyst grants. Schema owners and privileged roles can see all tenants. The database test checks a restricted role across all seven reader relations.

## Phase 3 comparison

[The replay](examples.py) uses recorded token counts from the two local models. The price book assigns hypothetical rates of $2 input and $8 output per million for the reference model, and $0.50 input and $2 output for the small model. Compact prompts incur $0.000003 per request in assumed CPU cost. Every other incremental overhead in this model comparison is set to zero. These rows model a tariff-based deployment using the recorded requests. The synthetic cache scenario is independent.

| Held-out option | Total estimated USD | Net USD | Previously correct answers lost | New correct answers |
| --- | ---: | ---: | ---: | ---: |
| Reference, original | 0.005652 | 0 | 0 | 0 |
| Reference, compact | 0.004808 | 0.000844 | 0 | 1 |
| Small, original | 0.001397 | 0.004255 | 4 | 4 |
| Small, compact | 0.001252 | 0.004400 | 5 | 4 |

All four comparisons use the original reference as the baseline. Reference compression lost two correct answers on the development split. Twenty-four held-out examples and fictional tariffs cannot establish a safe live policy. Keep using the paired quality checks from [Phase 3](../PHASE3.md).

## Technical references

- [PostgreSQL row security policies](https://www.postgresql.org/docs/16/ddl-rowsecurity.html) and [invoker views](https://www.postgresql.org/docs/16/sql-createview.html)
- [PostgreSQL exact numeric types](https://www.postgresql.org/docs/16/datatype-numeric.html)
- [OpenAI Chat Completions usage](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
- [Anthropic Messages usage](https://platform.claude.com/docs/en/api/messages/create)
- [Gemini generation usage](https://ai.google.dev/api/generate-content)
