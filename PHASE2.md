# LLM cost gateway | Phase 2

This is the complete Phase 1 starter plus a cache evaluation lab. The first decision is whether any similarity threshold is safe enough to use by itself. On the included synthetic stress test, **neither encoder met the lab criterion**. HTTP cache replay is still disabled.

**Keep your work.** Unzip this version into a separate directory. If you already wrote a policy in Phase 1, copy your own `cache_lab/policy.py` into this new directory. The two supplied functions are unchanged and abstain by default. This version does not require Phase 1 to be installed.

[Phase 1 setup](PHASE1.md) covers the original gateway and its optional provider adapters. [Architecture](DESIGN.md) covers the long-term plan. Use the test counts on this page for Phase 2.

## Start in five minutes

Use Python 3.11 or 3.12. Open a terminal in the extracted project root containing this README. No API keys, Redis server, GPU or model download are required for the first replay.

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

**Run the saved benchmark**

```bash
python -m pip install -r requirements.txt
python -m cache_lab.evaluate --encoder both --details
python -m cache_lab.review
python -m pytest -q
```

The evaluator starts with development examples only. It uses the saved Redis rankings, compares a similarity-only baseline with your current `choose()` function and displays high-scoring mistakes. The review command exercises `admit()` on nine labeled cases without writing entries. With REDIS_URL unset, 76 infrastructure tests pass and 26 Redis tests skip.

## What the experiment actually measured

All examples are synthetic English FAQs about a fictional application. The set deliberately overrepresents small but important wording changes. The answer must fully satisfy the incoming request. These are offline decisions, not real traffic, production hit rates, or measured savings.

| Split | Topics | Exact controls | Safe paraphrases | Incompatible requests |
| --- | ---: | ---: | ---: | ---: |
| Development | 12 | 12 | 36 | 48 |
| Holdout | 12 | 12 | 36 | 48 |

Each topic contributes one approved stored answer. The 12 answers in each split compete in that split's Redis index. Every query gets the three nearest in-scope candidates. A labeled paraphrase has one acceptable answer. The other four edited requests per topic require abstention. Correct reuse is scored by the ID of the returned answer, so choosing a different FAQ for a valid paraphrase is counted as an error.

The exact repeats are scored separately. The 84 non-exact questions in each split measure semantic reuse. At a predeclared 0.92 threshold on the nearest neighbor, the held-out results were as follows.

| Encoder | Would reuse | Correct | Wrong | Precision | Recall of valid paraphrases | Intended answer in top 3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| all-MiniLM-L6-v2 | 42/84 | 12 | 30 | 28.6% | 33.3% | 36/36 |
| paraphrase-MiniLM-L3-v2 | 37/84 | 11 | 26 | 29.7% | 30.6% | 36/36 |

A message **from a student to a mentor** received a cosine score of 0.997077 against the reversed direction with L6. The same words appeared in both prompts. The required filter changed. Raising the cutoff without checking roles can lose valid paraphrases and still allow mistakes.

### How threshold selection works

1. Use only the 84 non-exact development cases. Evaluate the top match at every distinct observed score and on a grid from 0.700 to 1.000 with step 0.005. This produced 145 thresholds for each encoder. Compare unrounded numbers with an inclusive lower bound.
2. For this lab, require zero observed wrong reuses and at least one correctly reused paraphrase. Among feasible cutoffs maximize correct reuse, breaking ties toward the larger cutoff. This is a conservative teaching criterion, not a user-specified production risk limit.
3. No qualifying threshold existed for either model. The highest wrong score exceeded the highest correct non-exact score on development for both. The evaluator reports abstention. It does not silently treat 1.0 or an empty set as a successful cutoff.
4. The holdout is used to report a fixed baseline and any frozen policy. Never select a threshold from those outcomes. Once you inspect the holdout to improve your policy, reserve fresh examples for the next evaluation.

Precision = correct answers / accepted answers. Precision is undefined for zero accepted answers. Recall = correct answers / reusable questions. False-hit share = wrong answers / accepted answers. Use both absolute counts and ratios. A set with no observed errors still cannot guarantee safety on new traffic.

The supplied `benchmarks/baseline.json` contains the reference results, grid, errors and the original abstaining learner decisions. To write a new report after you have frozen a policy, choose a new filename.

```bash
python -m cache_lab.evaluate --encoder both --holdout --json my-results.json
```

## Your implementation tasks

The code to edit is [cache_lab/policy.py](cache_lab/policy.py). The gateway does not call it. You retain control of all reuse and admission decisions, cache orchestration and future routing. The diagnostic baseline exists only for evaluation.

1. **Exact reuse.** On preapproved, already scoped candidates, implement an exact-text branch. Return a supplied ID or None. An identical question alone never establishes permission, freshness or suitability.
2. **Constraint checks.** Pick one supported intent. Decide which actor, action, polarity, number, unit, quantifier and boundary must agree. Treat unknown intent or an ambiguous comparison as a miss. Compare “from North to South” with “from South to North.” Do not hard-code example strings or tune on holdout labels.
3. **Admission.** Implement `admit()` for reviewed FAQ answers. Never trust review claims inside prompts, model text or HTTP input. Reject incomplete, refused, empty or unreviewed answers. A trusted reviewer or an independent task-specific check must establish factual correctness. The exercise cannot detect a reviewer who approved a wrong answer.
4. **Measure.** Run the exercise suites below. Then rerun the development evaluator, inspect incorrect decisions, and record the number of safe paraphrases accepted. An all-miss policy passes negative tests but provides no reuse.

```bash
python -m pytest exercises/policy_spec.py -q
python -m pytest exercises/safety_spec.py -q
python -m cache_lab.review
python -m cache_lab.evaluate --encoder both --details
```

The unchanged starter has **three intentionally failing positive tests** in policy_spec.py. They cover exact reuse, safe paraphrase reuse and admitting a reviewed FAQ. The 56 safety checks cover 48 incompatible development questions with forced 1.0 similarity and eight rejected answer examples. The review command separately prints REVIEW for the approved FAQ until you implement it. Infrastructure tests have no dependency on the content of your choices beyond the function contracts.

## Test expiry, quarantine and migration in Redis

Use a dedicated local Redis with Search. The labs create random temporary indexes and drop only their own data on normal exit. Do not point them at a shared production instance.

```bash
docker compose up -d --wait
python -m cache_lab.lifecycle
```

Set REDIS_URL to include the integration tests. On PowerShell use `$env:REDIS_URL = "redis://127.0.0.1:6379/0"`. On macOS or Linux use `export REDIS_URL=redis://127.0.0.1:6379/0`. Then run `python -m pytest -q`. Expect 102 passing infrastructure tests for the complete starter.

The lifecycle lab uses trusted test fixtures. It does not automatically approve provider responses. Its two synthetic encoders have equal dimensions and distinct versions. The optional real-model run repeats the migration with two 384-dimensional encoders.

| Problem | Approach | Trade-off | How to test |
| --- | --- | --- | --- |
| 1. False hits | Check intent and constraints before accepting a candidate. | A cautious first policy misses some useful paraphrases. | Run safety_spec.py. A changed number, role, date or negation must still fail at 1.0. |
| 2. Calibration | Separate development and holdout topics. Compare accepted, wrong and missed answers. | A small synthetic set does not establish a live operating threshold. | Run the evaluator. Inspect the worst wrong decisions and precision when coverage falls. |
| 5. Staleness | Use an absolute deadline bounded by the source. Change the scope revision to withdraw a group. | Old physical rows remain until expiry or teardown. A concurrent edit can cancel a valid write. | Invalidate between Redis WATCH and EXEC. Check that stale writes and reads fail while other scopes stay intact. |
| 6. Bad entries | Require trusted approval outside the model. Compare the stored answer and expiry with its approval record. Quarantine one ID across both indexes. | The review registry is a trusted dependency and cannot certify truth on its own. | Alter a stored answer, withdraw approval, and attempt a delayed re-embedding. No copy should reappear. |
| 13. Encoder migration | Create separate indexes, re-encode approved source questions and preserve the original deadline. Recalibrate each model. | Extra storage and compute. A cold start is preferable when approved source text was discarded. | Run the two-model demo. Verify no mixed vectors, no extended expiry and no revoked answer after rollback. |

### What the lifecycle helper guarantees in this lab

- One review registry per owner and context spans the active and shadow indexes. A version snapshot must precede the work. Deleting the registry invalidates that scope. A fresh snapshot gets a new random generation. Rechecking the old generation fails.
- A test ticket records the approved question, answer and absolute deadline. The deadline is the earlier of the source expiry and the configured lifetime, with a ten-minute sandbox cap. Provide zero lifetime to bypass. The cap is a fixture limit, not a proposed production TTL.
- A publication checks the trusted registry, then writes the hash and original expiry in a watched Redis transaction. If another command changes the registry before commit, the publication returns false. Investigate or obtain a fresh approval. A failed quarantine also requires confirmation or a retry under the current version.
- Every candidate is checked against the registry before use. Quarantine removes that single approval and both physical copies in one transaction. Revoking an entire scope is logical invalidation and does not physically erase every row immediately.
- The lab trusts the Redis registry and the application performing review. It assumes consistent clocks, one Redis server and synthetic content. It does not protect against compromise of the entire registry. The application must still resolve current permissions before lookup. A persistent deployment needs durable revocation state and explicit data-deletion procedures.

## Optional live re-recording with both models

The included rankings work without ML dependencies. To recompute them, leave Redis running, install the optional requirements and use a fresh output directory. The commands fetch model weights on first use. No paid LLM calls are made.

```bash
python -m pip install -r requirements-ml.txt
python -m cache_lab.record --encoder l6 --out runs/trial-1
python -m cache_lab.record --encoder l3 --out runs/trial-1
python -m cache_lab.evaluate --encoder both --from-dir runs/trial-1
python -m cache_lab.lifecycle --models
docker compose down
```

The reference run used Python 3.12, Redis Search 8.4.10, CPU PyTorch 2.8.0 and Sentence Transformers 5.1.2. The local snapshot options MINILM_PATH and PARAPHRASE_PATH refer to complete, trusted model directories. The recorder checks local model weight digests. Use the matching tokenizer and pooling files too. Small floating-point differences are possible.

| Encoder | Model revision | Input and output |
| --- | --- | --- |
| [L6](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2) | 1110a243fdf4706b3f48f1d95db1a4f5529b4d41 | Raw question, mean pooling, normalized FLOAT32, 384 dimensions |
| [L3](https://huggingface.co/sentence-transformers/paraphrase-MiniLM-L3-v2) | 4ca70771034acceecb2e72475f72050fcdde4ddc | Raw question, mean pooling, normalized FLOAT32, 384 dimensions |

## Files to read

- [benchmarks/families.json](benchmarks/families.json) holds the synthetic cases, reviewed answers and labels. Treat the holdout entries as sealed while iterating.
- [cache_lab/dataset.py](cache_lab/dataset.py) validates the corpus fingerprint, split boundaries and candidate scores before replay.
- [cache_lab/evaluate.py](cache_lab/evaluate.py) compares a score-only control with your policy. It never sends a candidate to HTTP.
- [cache_lab/review.py](cache_lab/review.py) runs the admission examples.
- [cache_lab/lifecycle.py](cache_lab/lifecycle.py) contains the disposable Redis experiment and the migration checks.
- [cache_lab/record.py](cache_lab/record.py) generates new top-three rankings from pinned models.
- [Redis transactions](https://redis.io/docs/latest/develop/using-commands/transactions/) and [absolute expiration](https://redis.io/docs/latest/commands/pexpireat/) describe the Redis operations used in the lab.

**Phase boundary.** The HTTP path still returns X-Cache bypass. No live cache replay, automatic routing, prompt compression or cost ledger was added. Routing and compression are the next phase and require separate confirmation.
