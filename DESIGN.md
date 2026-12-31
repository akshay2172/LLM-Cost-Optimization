# LLM gateway design

## Assumptions and boundaries

- A trusted application knows the authenticated tenant, application, user and permission revision. One local bearer credential represents one such principal. A shared service key alone cannot establish end-user isolation. Production must authenticate the caller and verify current entitlements on every request.
- Start with English, text-only chat and explicit model selection. Only reviewed, stable, read-only tasks are potential candidates for reuse. Requests that act on external state, need live data, depend on secrets, or request variety bypass reuse. Never replay a tool action.
- The demo has no retrieval endpoint. A future retriever must supply authorized, ordered, immutable chunk references, exact content digests and permission versions. If the authorization check is unavailable, deny protected access. If freshness alone is uncertain, bypass reuse.
- One async FastAPI process is enough for development. Assume one region and a small candidate set. Redis is disposable. PostgreSQL will hold the accounting record. No cost, throughput, latency or quality target below is a measured production result.
- The reference workload uses the requested full prompt and the same pinned baseline model without gateway optimizations. Record the baseline selection rule before each experiment.

## Target architecture

1. Authenticate and authorize. Validate the supported request subset and resolve the model alias to a server-controlled deployment. Enforce the tenant quota and deadline.
2. Resolve the context and reuse eligibility. For eligible requests, try an exact lookup first. If it misses, embed only the latest user message. Query a filtered Redis vector index. A candidate must pass the ownership, context, freshness, admission and answer-equivalence checks before reuse.
3. On a miss, coordinate identical requests by exact key. The leader rechecks the cache. Later, only requests explicitly allowing automatic model selection can use your router. Apply optional compression only where it passes the quality tests.
4. Call one provider adapter. Normalize text or events, terminal reason, usage, request ID, errors and timing. On successful completion, validate the answer before publishing it to Redis. Emit separate attempt records even for failures.
5. A durable event queue or outbox feeds idempotent PostgreSQL writes. Keep dashboard queries, evaluation, invalidation sweeps and re-embedding out of the request path. Celery is an option for these jobs. Next.js can read tenant-scoped aggregates later. Use low-cardinality metrics for Prometheus.

**This phase** runs steps 1 and 4 for text requests with explicit selection. A separate command exercises the Redis boundary in step 2 on synthetic data. It never sends candidates to the HTTP client. The remaining steps describe the target.

## Identity and scope

The sandbox computes two opaque tags using a keyed digest of deterministic JSON. Preserve case, punctuation, Unicode, numbers, order and role boundaries. Sort object keys, never arrays. Fields absent from the supported contract must be rejected or handled before caching.

| Value | Inputs | Purpose |
| --- | --- | --- |
| Owner | Tenant, application, subject, authorization epoch | Partition every lookup including exact keys and duplicate suppression. |
| Context | Version, ordered system and prior messages, provider, resolved model revision, generation settings, ordered document references, template and policy revisions, locale | Require equal conditions before comparing wording. Include tool definitions, schema and any new output controls when supported. |
| Exact key, planned | Owner, context, original final user message and reuse policy version | Deduplicate identical work without embeddings. Only use it for approved, eligible entries. |
| Vector space | Encoder artifact revision, pooling, preprocessing, normalization, dimensions, metric | Separate incompatible indexes even if their dimensions coincide. |

The final user turn stays out of the context digest so paraphrases can meet. It stays in the exact key. If the final turn contains both retrieved evidence and a question, first separate them in a trusted adapter or skip semantic caching. For future auto mode, require a compatible model class and router policy version. A budget answer cannot satisfy a pinned premium request.

### Redis

The lab uses one index per disposable run and embedding space. Each hash has owner and context TAG fields and a FLOAT32 vector with COSINE distance. The remaining fields hold a reviewed fixture question, answer, provenance and expiry. Each key has a TTL. Search includes both tags inside the KNN query. Recheck labels and expiry on read. In production, use a persistent index per version, random entry IDs, restricted network access, authenticated connections, encryption as appropriate and a short retention policy. Treat questions, answers and vectors as sensitive. Opaque tags do not encrypt payloads.

FLAT is suitable for establishing exact nearest-neighbor recall on a small dataset. Benchmark HNSW against it only if size or latency justifies approximate retrieval. For cosine distance d, similarity is 1 − d. At 0.92 similarity, distance must be at most 0.08. Passing the distance check only qualifies a candidate for further review.

### PostgreSQL proposal

| Relation | Key and useful columns |
| --- | --- |
| requests | PK (tenant_id, request_id), app_id, pseudonymous_subject, started_at, status, requested_model, resolved_model, cache_status, decision_reason, score, threshold_version, policy_version, space_id, baseline_method, baseline_usd, total_ms, first_token_ms, embedding_ms, lookup_ms, wait_ms |
| attempts | PK (tenant_id, request_id, attempt_no), FK requests, operation, provider, model_revision, provider_request_id, outcome, raw_usage_json, input_tokens, cached_input_tokens, output_tokens, usage_source, duration_ms, rate_card_id, charged_usd |
| rate_cards | PK rate_card_id, provider, model_revision, tier, effective_from, effective_to, currency, rate_components_json. Preserve historical prices and avoid overlapping intervals. |
| overhead | PK (tenant_id, window_start, component), window_end, cost_usd, allocation_method. Include cache, local compute and incremental logging cost once. |
| evaluations | PK evaluation_id, tenant_id, request_id or fixture_id, split, task, decision, reuse_is_correct, quality_score, evaluator_version, reviewed_at |

Use UTC timestamptz, integer token counts and NUMERIC(24,12) for USD. Missing usage or price is unknown. Keep raw usage limited to allowlisted accounting fields. Never log bearer keys, raw prompts, documents or answers. Enforce tenant-scoped foreign keys, row-level security for analytics readers and indexes on (tenant_id, started_at) and (tenant_id, resolved_model, started_at). Aggregate attempts per request before joining request-level costs. Duplicate events must not create duplicate charges.

## Thirteen engineering decisions

| # | Approach | Cost or risk | Test that would change the decision |
| --- | --- | --- | --- |
| 1. False hits | Restrict reusable intents. Compare entity, polarity, action, quantifier, number, unit, operator and date constraints. Abstain on ambiguity or unsupported language. | Conservative rules lose valid paraphrases. A bag of matching numbers can still have reversed roles. | Give near-identical questions different amounts, actors and scopes. Require a miss even at a synthetic score of 1.0. Include valid paraphrases. |
| 2. Threshold | Replay top-k retrieval and the full decision policy on labeled questions. Select the highest saving operating point within a predeclared false-hit budget. | A higher threshold can reduce savings. Different encoders and task families shift scores. | Group by intent family, keep evaluation separate, compare against exact-only, and report uncertainty and hard-negative failures. |
| 3. Context | Fingerprint the effective request excluding only the latest question. | Long, changing histories reduce overlap. | Vary one field at a time, including document order, revision and model mapping. Changing only JSON key order must preserve context. |
| 4. Isolation | Derive identity from verified credentials. Enforce both tags before retrieval and recheck after. Revalidate authorization on every access. | Less sharing. Stricter tenants may require isolated infrastructure. | Use the same user ID in two tenants, two users in one tenant and a revoked role. Put the closest vector in the wrong partition and test k=1. |
| 5. Staleness | Bypass live queries. Bound TTL by source expiry. Bump a content or permission epoch on changes, then purge obsolete data. Guard against a late writer. | More misses after invalidation. TTL alone leaves a stale window. | Revoke access or change a document mid-generation. Its old answer must not reappear. Check expiry and explicit eviction. |
| 6. Admission | Initially allow only reviewed fixtures. Later require trusted provenance, complete successful text, task-specific validation and review for uncertain answers. Support quarantine. | Validators cost time and cannot establish truth in general. | Submit a plausible wrong answer, unsupported citation, partial stream and instruction-bearing document. None should populate a reusable entry. |
| 7. Routing | Respect pinned models. For opt-in auto selection, enforce capability and privacy requirements first. Use a small rule set trained on task outcomes and escalate uncertain cases. | Some escalations pay twice. Model behavior drifts. | Blindly compare against the baseline per task, using unit tests for code and a rubric otherwise. Predeclare a maximum quality drop and measure paired cost including retries. |
| 8. Compression | Start with exact duplicate evidence. Preserve instructions, quoted text, citations, chronology and the latest turn. | Apparently redundant evidence can carry distinct provenance or constraints. | Compare paired answers with compression on and off. Include conflicting revisions, amounts, negation and rare facts. Measure tokens, citations and correctness. |
| 9. Savings | Compare an unoptimized matched baseline to all generation, embedding, validation, routing, compression and infrastructure costs. | Counterfactual output lengths are estimates unless observed. | Reconcile a tiny ledger, including a hit, paid retry, failed call, missing usage and a negative-savings interval. Compare totals with provider billing. |
| 10. Miss latency | Try exact first. Preload the encoder, use bounded workers outside the event loop, reuse connections and time-box cache operations. If Redis fails, continue only after authorization. | Tight deadlines lose hits. Background work still consumes capacity. | Compare p50/p95/p99 of forced misses against a direct gateway under identical load. Track time to first token separately and inject a slow cache. |
| 11. Concurrent misses | Coalesce only identical eligible requests in one authorized scope. Start in process. For workers, use an expiring owner-checked lease, recheck after acquisition and fence stale writers. | Waiting adds tail latency. Leader failure can cause duplicate calls. | Send 100 simultaneous identical requests to a counting stub. Expect one healthy call per scope. Kill the leader, bound follower wait and verify recovery. |
| 12. Provider variation | Map each adapter to text deltas, usage, finish and typed errors. Honor retry hints within a deadline. Never restart after emitting output or blindly replay an ambiguous charge. | Capability parity is limited. Some streams lack terminal usage. | Replay fixtures with disconnections, truncated text, unsupported settings, 429 and delayed final usage. Assert no partial cache write and no invented token count. |
| 13. Encoder migration | Create a separate index and recalibrate. Re-embed only retained, still-approved inputs, or cold-start. Shadow the new index and switch by configuration with rollback. | Extra memory and compute, or a cold cache. | Test different dimensions and equal dimensions with distinct model versions. Verify no cross-search, no resurrection after eviction, and rollback before retiring the old index. |

## How to score a future experiment

Use the direction “would this stored answer fully satisfy this new request under this context?” Label actual candidate answers. Seed only earlier entries. Split by intent family or time to avoid near-duplicate leakage. Keep synthetic adversarial cases separate from traffic-weighted evaluation. Sweep thresholds on development data, freeze the policy, then evaluate once on held-out families. Never choose the threshold on the final test set.

- Hit ratio = served hits / all requests. Also report eligible hit ratio and the share of requests bypassed.
- False-hit share = incorrect served hits / served hits. Precision = 1 − that share. Report zero served hits as undefined precision. Also track incorrect accepts / all labeled unsafe opportunities.
- A shadow candidate does not count as a served hit or avoided call. A high similarity alone never establishes equivalence.
- With zero errors in n independent, representative accepted hits, the one-sided 95% binomial upper bound is 1 − 0.05^(1/n). A handful of passing examples is weak evidence. Track error severity and treat authorization failures as release blockers.
- Net savings = sum of baseline costs − sum of actual attempt charges − incremental overhead for the same period. Include embeddings on misses, retries and shadow evaluation. Assign local model compute once. Respect provider-specific cached-input billing. Report estimates, missing-cost coverage and measured charges separately.
- Example in USD, purely illustrative. Three baseline calls at 0.010 each, two actual generations at 0.010 each, three embeddings at 0.0002 each and 0.0004 of overhead yield 0.009 saved. A further 0.010 retry turns that into a 0.001 loss. Never add routing savings and cache savings on top of the same baseline.

## References

- [Redis vector search and filters](https://redis.io/docs/latest/develop/ai/search-and-query/vectors/)
- [OWASP multi-tenant isolation](https://cheatsheetseries.owasp.org/cheatsheets/Multi_Tenant_Security_Cheat_Sheet.html)
- [Sentence Transformers encoding](https://www.sbert.net/docs/package_reference/sentence_transformer/model.html)
- [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
- [Gemini GenerateContent](https://ai.google.dev/api/generate-content)
- [Claude Messages](https://platform.claude.com/docs/en/api/messages/create)
