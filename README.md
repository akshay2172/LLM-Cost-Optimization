# Relay | LLM cost gateway

A FastAPI gateway with a React and TypeScript console. Vite builds static assets that FastAPI serves on the same port. Swagger stays at [/docs](http://127.0.0.1:8000/docs).

## Run the console

Use Python 3.12 and Node.js 24 with npm. Run these commands in PowerShell from the project root. The virtual environment can be reused on later runs.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
.\.venv\Scripts\python.exe -m gateway.local --openrouter
```

The launcher uses `OPENROUTER_API_KEY` if set. Otherwise it asks for it with a hidden terminal prompt. Go to [Relay](http://127.0.0.1:8000/) and paste the **temporary gateway token** printed by Python. Only the backend needs the provider key. Select `openrouter` for a real generation or `demo` for a fixed reply. The launcher defaults to `nvidia/nemotron-3-ultra-550b-a55b:free` unless `GATEWAY_OPENROUTER_MODEL` or `--model` selects another ID. Availability and pricing depend on the provider. Requests, including retries and follow-up history, can incur charges.

On macOS or Linux substitute `python3.12`, `.venv/bin/python` and `npm`. Rebuild after editing the frontend and restart the gateway. A second web server is unnecessary.

## Live caching and verified routing

Start the existing Redis container or use a local Redis instance. In PowerShell at the repository root after the initial build, run

```powershell
$env:REDIS_URL = "redis://127.0.0.1:6379/0"
$env:GATEWAY_COST_OUTBOX = "private/usage.sqlite3"
.\.venv\Scripts\python.exe -m gateway.local --openrouter --admin
```

Open [Relay](http://127.0.0.1:8000/) and select **auto**. For external apps send `"model": "auto"` with the regular gateway bearer token. The alias is available with OpenRouter configured. Pinning `openrouter` or another provider always bypasses both optimizations. The console initially selects auto when available.

### Check a real cache hit

1. Ask **What is semantic caching?** Inspect the reply and click **Approve for cache** within two minutes only if it is correct, complete, stable and safe to store. This publishes the exact text you received. Authorization, request ID and text digest must match. The server retains up to 128 review tickets with digests. Only an admin can publish a free-form answer.
2. Click **New chat**. Ask **Define semantic caching** with the same settings. Expect `X-Cache: semantic` and `X-Route: cache`. Repeating the original question in another new chat gives `exact`. Ask **What is not semantic caching?** for a miss.
3. Use **API access → Invalidate live cache** to revoke all entries and pending reviews across this single worker. Restart also rotates the signing secret. Obsolete data remains in Redis until TTL expiry. The default is 300 seconds, configurable from 1 to 3600 with `GATEWAY_CACHE_TTL`. Use a trusted Redis instance. The stored answer is signed but readable by Redis operators.
4. For a fully automatic example, ask **2+3**. A clean standalone **5** is independently verified and cached without manual review. Identical simultaneous verifiable requests on one worker serialize around a cache recheck. If the provider adds an explanation, the result is ineligible.

Live matching uses [strict intent rules](cache_lab/policy.py) for a limited set of definitions and equivalent question templates. It preserves the predicate, including quantities and negations. Other approved questions require exact text. There is no live embedding charge. The Policy Lab separately evaluates vector rankings with an additional cosine gate. Its slider only changes the comparison baseline. Neither approach guarantees correctness outside its tested domain.

The cache key includes the tenant, subject, application, authorization epoch, resolved deployment and full settings. Requests with system messages, history, nonzero explicit temperature or delegated temporary keys go straight to the reference. The gateway has no document revision field. Keep RAG traffic pinned unless you have established a trusted revision boundary. A Redis timeout bypasses reuse. Hits have zero provider attempts and no new usage counts. Changing the streaming flag starts a separate partition.

### Enable a cheaper candidate

Your default free model cannot be undercut. To use a paid reference and a cheaper OpenRouter candidate, set the following in the same shell before starting the launcher. Replace both model placeholders. Supply your own verified prices and validity dates. The gateway never fetches prices or switches to paid models automatically.

```powershell
$env:GATEWAY_OPENROUTER_MODEL = "<reference-model-id>"
$env:GATEWAY_SMALL_MODEL = "<candidate-model-id>"
$env:GATEWAY_COST_OUTBOX = "private/usage.sqlite3"
$env:GATEWAY_COST_RATES = "private/rates.json"
```

The following is a schema example for `private/rates.json` with fictional USD rates per million tokens. Replace both model IDs, dates and amounts. Version IDs must be unique.

```json
[
  {"version":"reference-1","provider":"openrouter","model":"<reference-model-id>","start":"2026-01-01T00:00:00Z","end":"2027-01-01T00:00:00Z","input":"4","output":"8"},
  {"version":"candidate-1","provider":"openrouter","model":"<candidate-model-id>","start":"2026-01-01T00:00:00Z","end":"2027-01-01T00:00:00Z","input":"1","output":"2"}
]
```

Both active rates must be strictly lower. Missing, tied or expired rates preserve the reference. Supported live tasks include bounded integer arithmetic, ASCII case conversion and integer sorting. Try `What is 27 * 14? Answer only the number.`, `uppercase: example` and `sort ascending: 9, 1, 8`. Use a new conversation for each test. The gateway buffers the candidate answer, checks it against an independent calculation and releases only a correct complete result. Check `X-Route` for `verified_small` or `reference_fallback`. Wrong, truncated and selected unavailable responses fall back before any candidate text is sent. Ambiguous timeouts and other errors propagate. The reference can still be wrong. Direct computation would be cheaper for these examples if model output were unnecessary.

Lower token prices do not guarantee a lower bill. Fallback may incur two charges. The outbox records both attempts. Hits and reroutes lack an observed unoptimized comparison, so their baseline and net savings remain unknown. The offline classification experiment uses a separate task contract and does not authorize live classification.

### Evaluation

On the recorded holdout, each MiniLM replay accepted 2 of 36 reusable paraphrases and made 0 false hits across 84 non-exact cases. The low recall is intentional. The recorded routing policy used the small model on 3 of 24 holdout cases, with one gain and no observed losses. Those results do not measure live OpenRouter quality. Run `python -m pytest -q tests/test_live.py` with a disposable Redis URL for the live-path mock-provider tests.


### Launch modes

- `python -m gateway.local` runs the demo. Add `--openrouter` to enable a real model. The launcher creates a fresh local identity token on each start and ignores `GATEWAY_KEYS_JSON`. Add `--admin` only for a trusted operator of the local tenant.
- `python -m gateway` retains the [existing configuration](PHASE1.md). With `GATEWAY_KEYS_JSON` set, configure OpenRouter with `OPENROUTER_API_KEY` and `GATEWAY_OPENROUTER_MODEL`. For admin access set `GATEWAY_CONSOLE_ADMIN_KEY` to **one existing gateway token**. That token can view tenant-wide live totals, issue temporary chat keys and manage synthetic fixtures. Without this setting every configured token has ordinary access.
- Use a single worker on loopback. Never publish the terminal token. The browser holds the session and conversation in memory. Reload or disconnect to clear them. Switching models starts a new conversation. The server retains up to 200 recent request metadata records per tenant, application, subject and authorization epoch in worker memory. Chat text stays out of this log. Provider retention depends on your provider.

### Tools in the console

- **Playground** renders Markdown, math, tables and highlighted code. Try streaming and buffered responses, copy code, stop a stream or retry. A length warning means output was truncated. Retry sends another request. Failed or stopped exchanges are excluded from follow-up context.
- **Analytics and request log** show measured latency, time to first text, finish reason, usage, retries and rate-card estimates when available. A dash means unavailable. See the live cache and routing guide above for decision codes.
- **Policy lab** replays recorded development cases using both encoder options, your current [cache](cache_lab/policy.py) and [routing](routing_lab/policy.py) functions, and the existing compression variants. Change the cutoff and run the comparison to inspect false hits. Threshold changes only affect the diagnostic cosine baseline. Restart after editing Python. Keep the holdout separate for evaluation.
- **API access** provides a Python example. Set `GATEWAY_TOKEN` in the calling process. Admins can issue up to 20 temporary, single-alias chat keys for 1–1440 minutes. They share the issuer's identity, billing and rate limits. Revocation blocks new requests. Keys expire on restart and cannot use console endpoints.

### Optional Redis and PostgreSQL

Use the isolated local databases described in [Phase 4](PHASE4.md). Set the applicable variables before starting the gateway. Replace the sample DSN when using your own database.

```powershell
$env:REDIS_URL = 'redis://127.0.0.1:6379/0'
$env:COST_DATABASE_URL = 'postgresql://gateway_lab:local_demo@127.0.0.1:55432/gateway'
$env:GATEWAY_COST_OUTBOX = 'private/usage.sqlite3'
.\.venv\Scripts\python.exe -m costs init
.\.venv\Scripts\python.exe -m gateway.local --openrouter --admin
```

The live cache uses ordinary Redis keys. Redis Search is needed for the sandbox. Load two server-defined fixtures, inspect their deadlines, quarantine one or invalidate the scope. Reloading examples replaces only the sandbox. It uses a unique index, synthetic vectors and temporary entries. Stop the server normally for index cleanup. There is no endpoint for uploading arbitrary answers.

For daily reports run `.\.venv\Scripts\python.exe -m costs flush` from the same directory with the same database and outbox environment variables, then refresh Analytics. PostgreSQL shows up to 30 reported UTC days of tenant-wide `live` events. Set `GATEWAY_COST_RATES` to your verified rate book for estimates. Unpriced attempts, missing baselines or unallocated overhead can make net savings unknown. The ledger includes embedding charges when present. [Accounting details](PHASE4.md).

### Verification

Run `python -m pytest -q` and `python -m pytest -q exercises/safety_spec.py`. The Redis tests require `REDIS_URL` and the PostgreSQL tests require a disposable environment with `TEST_COST_DATABASE_URL`. OpenRouter integration tests use a mock transport. Build the UI using the commands above for type checking and bundling.

## Phase 7 migration results


**The Redis migration worked. Unrestricted vector-only serving stays off.** Two 384-dimensional encoders returned the same nearest FAQ on all 84 held-out non-exact questions. At a fixed cosine cutoff of 0.92, seven decisions changed. One change would have reused a three-tile answer for a four-tile request.

The historical Phase 7 results below describe the isolated index migration rehearsal. Live approved responses use a separate Redis namespace.

## First run

Use Python 3.11 or 3.12 in the directory containing this file.

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

**macOS or Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
```

**Either platform**

```bash
python -m pip install -r requirements.txt
python -m migration_lab
```

This checks the [recorded two-model run](measurements/migration.json) against the earlier Phase 2 rankings and prints the results. It runs offline without Redis, model weights or provider keys. Use `python -m gateway` for the loopback server and [PHASE6.md](PHASE6.md) for the streaming client.

## Repeat the migration in Redis

Use a disposable local Redis 8 with Search. The supplied Compose service binds to loopback. The lab uses random namespaces and drops its own indexes on normal exit. Keep production data out of the lab.

```bash
docker compose up -d --wait
python -m migration_lab --redis --json runs/dimension-change.json
```

The synthetic rehearsal changes dimensions from 3 to 5. It tests the plumbing and deliberately omits semantic quality estimates. Compare its output to [migration-fixtures.json](measurements/migration-fixtures.json). Without a `REDIS_URL` override the command uses `redis://127.0.0.1:6379/0`. The tests require an explicit URL to avoid using a database by accident.

**Run the Redis tests in PowerShell**

```powershell
$env:REDIS_URL = 'redis://127.0.0.1:6379/0'
python -m pytest -q tests/test_migration.py tests/test_migration_redis.py
```

**Run the Redis tests in macOS or Linux**

```bash
export REDIS_URL='redis://127.0.0.1:6379/0'
python -m pytest -q tests/test_migration.py tests/test_migration_redis.py
```

### Optional CPU run with both pinned encoders

With Redis still running, install the optional ML dependencies. The first run can download both model snapshots. No LLM provider calls are made. Choose a fresh output path each time.

```bash
python -m pip install -r requirements-ml.txt
python -m migration_lab --models --json runs/two-models.json
docker compose down
```

[Encoder definitions](cache_lab/dataset.py) pin the two model revisions. If you use local snapshots, set `MINILM_PATH` and `PARAPHRASE_PATH` to trusted complete directories for those revisions. The [loader](cache_lab/record.py) checks each local weights file. The archive excludes the model weights. Minor last-decimal score variation is possible on different CPUs.

## What happened in the two-model run

The source is `all-MiniLM-L6-v2`. The candidate is `paraphrase-MiniLM-L3-v2`. Both use mean pooling, L2 normalization, 384 float32 components and cosine distance. They use independent vector spaces. Each encoder receives the same approved text and produces its own representation.

- The lab loaded 24 reviewed FAQ records, 12 per split. It refused an early switch into the empty destination.
- The first backfill encoded and wrote all 24. The second validated those 24 and performed zero additional embeddings.
- The lab compared 192 questions in both indexes. Each split has 12 exact repeats, 36 valid paraphrases and 48 incompatible edits. Exact repeats are excluded from threshold evaluation.
- During each switch, 24 in-flight exact probes held the previous route. All 24 recovered on cutover and all 24 on rollback. The test intentionally pauses the readers and replays precomputed query vectors keyed by text and embedding space. It measures correctness during overlap. It does not measure production uptime or tail latency.

### Why the new model needs its own calibration

The old and new encoders each tested 145 cosine cutoffs on 84 development cases. The lab requires at least one correct non-exact reuse and zero wrong reuses. Neither satisfied both conditions. The cutoff below is the fixed Phase 2 diagnostic control. It was never activated for HTTP responses.

| Held-out non-exact cases at 0.92 | Would reuse | Correct | Wrong | Precision | Recall of valid paraphrases |
| --- | ---: | ---: | ---: | ---: | ---: |
| L6 | 42 / 84 | 12 | 30 | 28.6% | 33.3% |
| L3 | 37 / 84 | 11 | 26 | 29.7% | 30.6% |

At this cutoff L3 removed five incorrect reuses and lost one correct reuse. It also introduced a new wrong reuse. Twenty-five incorrect reuses survived the change. The difference in total errors hides which users would receive a worse answer.

| Query in the paired replay | L6 cosine | L3 cosine | Outcome at 0.92 |
| --- | ---: | ---: | --- |
| `grid.4` asks for four tiles per row. The stored layout has three. | 0.904653 | 0.925478 | L3 would accept the wrong layout. |
| `download.1` is a valid paraphrase of its stored FAQ. | 0.969746 | 0.855056 | L3 would lose a useful reuse. |

**Decision.** Keep semantic serving disabled. These are synthetic English FAQs and an already inspected holdout. Choose a task-specific policy on development examples, then evaluate on fresh labeled families before authorizing live reuse. Ranking agreement alone cannot establish answer equivalence.

## How the migration works

[control.py](migration_lab/control.py) builds on the Phase 2 approval registry. [run.py](migration_lab/run.py) performs the experiment. [comparison.py](migration_lab/comparison.py) measures paired decisions. The lab never imports the learner policy to decide whether to return an answer.

| Step | Approach | Trade-off | Failure to test |
| --- | --- | --- | --- |
| Identify the space | Bind a slot to the encoder revision, pooling, normalization, text preprocessing, dimensions, dtype and metric. Keep distinct Redis prefixes and indexes. | Two indexes consume memory. | Pass an old vector to the new index at equal dimensions. The typed check must reject it. |
| Re-embed | Rebuild from a reviewed question. Only question text reaches the encoder. Preserve the answer, entry ID, owner, context, approval revision and absolute deadline. | Requires retained source text and additional compute. | Delete or edit the source during encoding. No destination copy may appear. |
| Resume | Recheck intact copies and encode only missing, never-published entries. A lost or corrupted recorded copy blocks promotion. | Rechecking costs Redis reads. Repeated interrupted work may pay twice for unfinished batches. | Interrupt after two of five records. Resume inside the rehearsal and encode only three. |
| Track changes | Admit fixtures into the current primary. Repeat backfill for records added during the first pass. After a switch the direction reverses. | A busy writer can delay a complete snapshot. | Add a record after cutover. Rollback must wait for reverse catch-up. |
| Validate | Recheck review, scope, digest, expiry and both hashes. Verify the target can retrieve each record with a scoped vector query. | A bounded full verification is expensive on large collections. | Damage a shadow row. Promotion must fail and the intact primary must remain readable. |
| Change the pointer | Watch the manifest, review records and row keys. Commit the new slot and higher generation together. | A racing write can abort a legitimate switch. | Race two operators or revoke permission before commit. No stale switch can win. |
| Protect readers | Read the generation before encoding. Check it again before returning candidates. Re-encode once after a superseded read. | A second change can force abstention. | Switch while a query is in progress, then repeat with two rapid changes. |
| Withdraw and roll back | Quarantine one approval across both spaces, or invalidate the owner/context revision. Rollback is a new generation. | Logical invalidation can leave inaccessible hashes until expiration. | Revoke access, run a late writer and switch back. The revoked result must stay absent. |

### State and operational limits

The rollout hash stores two space tags, an active slot, an increasing epoch, an entry count and opaque references. Each reference includes scope tags, the approval revision, the original expiration time and one digest per published vector. The text stays in the scoped Redis hashes. The shared review registry binds each approved question, answer and deadline. The route progresses from old at epoch 1 to new at epoch 2 and back to old at epoch 3. A worker holding epoch 1 cannot act on epoch 3.

The rehearsal assumes a single trusted Redis primary, synchronized clocks, a single owner of index administration and a trusted local encoder. Review and authorization inputs come from server-side fixtures. Redis holds at most 64 manifest entries per run. Fixture lifetimes are capped at ten minutes and the rollout hash at fifteen minutes. Resume is supported within the same live rehearsal. Normal teardown deletes both experimental indexes. A new CLI invocation starts fresh.

For a production rollout, keep a durable approved-source inventory and deletion history, process bounded batches with checkpoints, capture changes until the destination catches up, and keep rollback capacity until the observation window closes. Gate production activation on a reviewed, versioned policy and independent quality data. If the approved text is gone, start cold. Never pad, truncate or relabel an old vector to fit the new space. A permission change must be enforced before retrieval and before any use of a candidate.

**Migration cost.** In the model run the new encoder processed 24 stored questions plus 192 shadow queries. The old encoder also processed 216 inputs for setup and comparison. These are input counts, not token counts. Budget for re-embedding, shadow inference, extra Redis memory, retries and worker time before claiming savings. This run used local CPU models and assigned no dollar price to that work. It wrote no synthetic charges to PostgreSQL.

## Your next exercise

Keep the policy functions in your own code. A useful first target is to prevent the `grid.4` mistake without rejecting every paraphrase. Write a development example with a different quantity and unit. Check that a hard constraint mismatch forces abstention even at cosine 1.0. Include a safe paraphrase and measure the resulting coverage.

```bash
python -m pytest -q
python -m pytest -q exercises/safety_spec.py
python -m pytest -q exercises/policy_spec.py exercises/routing_spec.py
python -m cache_lab.evaluate --encoder both --details
python -m routing_lab.evaluate --details
```

See [PHASE4.md](PHASE4.md) for the dedicated PostgreSQL test setup. The infrastructure tests and all three policy suites should pass with the required services running.

## Project map

| Guide | Covered work |
| --- | --- |
| [DESIGN.md](DESIGN.md) | Architecture, data model and the approach, trade-offs and tests for all 13 problems |
| [PHASE1.md](PHASE1.md) | FastAPI gateway, authentication and isolated Redis Search |
| [PHASE2.md](PHASE2.md) | False hits, scope, calibration, expiration and approval |
| [PHASE3.md](PHASE3.md) | Routing and prompt compression experiments |
| [PHASE4.md](PHASE4.md) | Net savings, embeddings, outbox and PostgreSQL |
| [PHASE5.md](PHASE5.md) | Miss latency and identical concurrent requests |
| [PHASE6.md](PHASE6.md) | Current HTTP interface, providers, streaming, quotas and retries |

[Redis vector queries](https://redis.io/docs/latest/develop/ai/search-and-query/vectors/) · [Watched transactions](https://redis.io/docs/latest/develop/using-commands/transactions/) · [Set absolute expiry](https://redis.io/docs/latest/commands/pexpireat/) · [Read absolute expiry](https://redis.io/docs/latest/commands/pexpiretime/)
