# LLM cost gateway | Phase 7

**The Redis migration worked. Semantic serving stays off.** Two 384-dimensional encoders returned the same nearest FAQ on all 84 held-out non-exact questions. At a fixed cosine cutoff of 0.92, seven decisions changed. One change would have reused a three-tile answer for a four-tile request.

This cumulative release covers problem 13. It includes the complete Phase 6 gateway and labs. Extract into a new folder. Preserve your own edits to [cache_lab/policy.py](cache_lab/policy.py) and [routing_lab/policy.py](routing_lab/policy.py). Their starter versions and the HTTP gateway are unchanged. All migration work happens in an isolated lab. No request to the gateway can switch indexes, admit an answer or trigger an embedding job.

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

With both service URLs unset, 344 infrastructure tests pass and 88 integration tests skip. With Redis Search and PostgreSQL enabled, 432 pass, including 52 Phase 7 checks. See [PHASE4.md](PHASE4.md) for the dedicated PostgreSQL test setup. The 56 additional safety checks pass. The final two practice suites have four intentionally unmet expectations in the starter. You implement exact reuse, valid paraphrase reuse, admission of an approved FAQ and eligible cheaper-model selection.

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
