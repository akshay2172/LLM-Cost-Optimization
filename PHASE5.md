# LLM cost gateway | Phase 5

**One hundred overlapping requests used one synthetic upstream call on two healthy workers.** When the owner process died after dispatch, the waiting worker recovered after its lease expired. The upstream started twice in that case. Budget for that possibility.

This release covers problems 10 and 11 in an isolated FastAPI lab. The ZIP contains all previous files, with the prior README saved as [PHASE4.md](PHASE4.md). Extract it into a fresh folder. Bring over any local edits to your [cache policy](cache_lab/policy.py) and [routing policy](routing_lab/policy.py). Those modules and your existing HTTP gateway have not changed. The lab calls no paid providers, serves no cached answers and writes no charges into the previous ledger.

## Read the measurements first

From the directory containing this README, use Python 3.11 or 3.12.

```bash
python -m latency_lab.results
```

This command needs only the standard library. It verifies the stored sample counts, outcomes and nearest-rank quantiles. All 6,400 measured requests were forced misses across 16 experimental conditions. Each condition had 400 successful responses and 400 stub dispatches. The synchronized bursts were separate.

### The trade-off on a miss

These measurements are from a single run with two concurrent requests, two CPU encoder threads, a **100 ms** optional lookup budget and a 20 ms upstream sleep.

| Mode | p50 ms | p95 ms | p99 ms | Searches completed |
| --- | ---: | ---: | ---: | ---: |
| Direct control | 22.78 | 26.84 | 32.62 | — |
| Local singleflight | 23.72 | 29.35 | 39.80 | — |
| Inline lookup | 58.49 | 85.21 | 105.97 | 400/400 |
| Inline lookup with Redis lease | 60.78 | 86.62 | 101.72 | 398/400 |
| Background lookup | 25.82 | 35.22 | 48.75 | 170/400 |

Local singleflight added 2.51 ms to the observed p95 compared with the direct control. The inline lookup added 58.37 ms. Background search left the response path earlier, but 221 probes found no free capacity and nine timed out. It provides calibration evidence only and cannot avoid the current generation.

In a separate run with the same concurrency and a **25 ms** budget, only 34 of 400 inline searches completed. Under four concurrent requests and a single embedding worker, only nine completed. A lower median can conceal skipped work. The tests with an injected 60 ms delay timed out the optional probe on all 400 requests per run. They still issued one stub call per request.

**Decision.** Keep live semantic replay off. Choose an acceptable latency increase and a minimum useful search completion rate before tuning. Retest on the target hardware, workload and index. Use background sampling for evaluation only when its CPU cost is acceptable.

### Sharing and recovery

| Controlled experiment | Requests completed | Upstream starts |
| --- | ---: | ---: |
| 100 independent requests | 100 | 100 |
| 100 identical requests on one event loop | 100 | 1 |
| 50 identical requests on each of two processes | 100 | 1 |
| Owner terminated after dispatch, one surviving waiter | 1 of 2 | 2 |

The crash run measured **809.17 ms** from starting owner termination until the parent received the survivor's result. Its lease lasted 800 ms. A fresh owner must finish under its own token. Previous owners cannot release a replacement's lease or publish a stale receipt.

## Run your own experiments

### Install the base dependencies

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

**Both platforms**

```bash
python -m pip install -r requirements.txt
python -m latency_lab --samples 40
python -m pytest -q
```

The first benchmark runs local-only controls and the synchronized burst. The suite passes 223 tests with Redis and PostgreSQL unset. An additional 48 integration tests are skipped in that configuration.

### Add a disposable local Redis with Search

```bash
docker compose up -d --wait
python -m latency_lab --redis --deferred --samples 80 --json runs/synthetic.json
python -m latency_lab.workers --json runs/workers.json
```

The CLI uses `redis://127.0.0.1:6379/0` by default or the `REDIS_URL` environment variable. Use only a disposable development instance. The commands write to new output files and refuse to overwrite existing ones. The first command after startup uses inexpensive synthetic vectors to exercise the plumbing. The worker command spawns two independent processes for each trial and deliberately terminates a synthetic owner in the second trial. It leaves existing services alone.

For Redis integration tests, set `$env:REDIS_URL = 'redis://127.0.0.1:6379/0'` in PowerShell or `export REDIS_URL='redis://127.0.0.1:6379/0'` in Bash. Run `python -m pytest tests/test_lease.py -q`. The full release passed 271 tests with Redis and PostgreSQL, including 51 new Phase 5 tests. For the PostgreSQL test configuration and local API, see [Phase 4](PHASE4.md). The earlier positive policy exercises remain separate.

### Optional measured MiniLM path

The included metrics used the local checkpoint from Phase 2. Install `python -m pip install -r requirements-ml.txt` in a suitable environment with CPU PyTorch. The recording used PyTorch 2.8.0+cpu, Sentence Transformers 5.1.2 and Transformers 4.57.6. The optional ML stack can be large. Model files are excluded from the ZIP.

If you already have a local copy of [the pinned model](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41), use its folder instead of `models/minilm`. Otherwise, the following optional preparation step in the Python interpreter downloads the public weights and configuration only. The lab itself loads files locally, checks the weights digest, disables Hugging Face telemetry and uses no remote model code.

```python
from huggingface_hub import snapshot_download

snapshot_download(
    repo_id="sentence-transformers/all-MiniLM-L6-v2",
    revision="1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
    local_dir="models/minilm",
    allow_patterns=[
        "model.safetensors",
        "config.json",
        "modules.json",
        "config_sentence_transformers.json",
        "sentence_bert_config.json",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.txt",
        "1_Pooling/config.json",
    ],
)
```

With Redis running, use these commands to repeat the three workloads.

```bash
python -m latency_lab --redis --model-dir models/minilm --json runs/misses.json
python -m latency_lab --redis --model-dir models/minilm --concurrency 4 --workers 1 --json runs/pressure.json
python -m latency_lab --redis --model-dir models/minilm --budget-ms 100 --deferred --json runs/background.json
```

The measured CPU path uses a preloaded model, normalized 384-dimensional vectors, a Redis FLAT cosine index with 128 generated fixtures, and three candidates per completed search. Each client sends its next request after receiving the preceding response. The benchmark warms each mode, then varies mode order across ten blocks with a fixed seed. It uses nearest-rank p50, p95 and p99. Each p99 is the 396th sorted observation of 400. The measurements include the in-process HTTP client and FastAPI request cycle. They exclude public network latency, the live cost outbox, streaming and real provider inference. The command records raw durations and aggregate probe outcomes. The tail figures describe this environment. Production latency remains unverified.

## What to inspect

| Concern | Implementation and evidence |
| --- | --- |
| Scope and cancellation | [Local singleflight](latency_lab/flight.py) and [scope tests](tests/test_flight.py) |
| Async embeddings, timeouts and capacity | [Bounded probes](latency_lab/probe.py) and [probe tests](tests/test_latency_probe.py) |
| Distributed ownership | [Redis scripts](latency_lab/lease.py), [worker driver](latency_lab/workers.py) and [lease tests](tests/test_lease.py) |
| Experiment design | [Method and trade-offs](latency_lab/GUIDE.md), [FastAPI harness](latency_lab/service.py) and [benchmark](latency_lab/benchmark.py) |
| Raw measurements | [25 ms](measurements/misses.json), [capacity pressure](measurements/pressure.json), [100 ms and background](measurements/background.json) and [worker handoff](measurements/workers.json) |

**Your exercise.** Run the test for cancelling the first waiter in `tests/test_flight.py`. Explain why the second caller still gets a response. Then run the same short benchmark with one and two encoder workers at a fixed concurrency. Decide whether the better p95 also improved search coverage. Your hit decision and admission rules remain yours to implement.

Earlier references include [the system design](DESIGN.md), [Phase 1](PHASE1.md), [Phase 2](PHASE2.md), [Phase 3](PHASE3.md) and [Phase 4](PHASE4.md). Historical guides report the test counts for their own releases.
