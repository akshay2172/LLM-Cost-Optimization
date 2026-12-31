# LLM cost gateway | Phase 4

**Find out whether a saved generation actually reduced the bill.** The quickest example runs three requests with one semantic hit. Replay them with a paid retry, then with a missing usage record. The three runs have the same cache hit rate.

The ZIP includes the earlier gateway, Redis lab and model recordings. Extract it into a fresh folder. If you already wrote policies, bring over your own [cache policy](cache_lab/policy.py) and [routing policy](routing_lab/policy.py). Those two modules are unchanged. The HTTP route still accepts explicit models, bypasses cache serving and does no automatic compression. The new accounting path is opt-in.

## 1. Start with the offline replay

Use Python 3.11 or 3.12 in the extracted folder with this README. You can skip the database and API keys for this step.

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
python -m costs demo
python -m costs demo --split dev
python -m pytest -q
```

The [example price book](costs/example_rates.json) uses fictional USD rates per million tokens. No money is spent by the replay. Each scenario uses its own copy of the same workload. Adding the scenarios together would double count the requests.

| Three-request example | Full baseline | Generations | Embeddings | Overhead | Net savings |
| --- | ---: | ---: | ---: | ---: | ---: |
| One hit and two misses | $0.0300 | $0.0200 | $0.0006 | $0.0004 | **+$0.0090** |
| Same requests plus a paid retry | $0.0300 | $0.0300 | $0.0006 | $0.0004 | **−$0.0010** |
| First attempt on the retried request has no usage | $0.0300 | $0.0200 known | $0.0006 | $0.0004 | **Unknown** |

Each baseline generation uses 1,000 input and 1,000 output tokens. At $2 and $8 per million respectively, it costs $0.010. All three requests pay for 1,000 embedding tokens each at $0.20 per million. One returns a stored answer. In the second run, the last miss produces a rejected answer and needs another generation. The extra cost exceeds the savings.

**Exercise.** Change your model decision in `routing_lab/policy.py`. Compare `dev.policy_full` and `dev.policy_retry` with `dev.reference_full`. Inspect regressions using `python -m routing_lab.evaluate --details`. Use `python -m costs demo --split holdout` only after freezing your rule. The lab reports lost correct answers alongside costs. A low bill alone cannot qualify a policy.

## 2. Store the same experiment in PostgreSQL

The PostgreSQL service uses port 55432 and a dedicated volume. The existing Redis compose file remains separate. The loopback credentials below are for this disposable local setup only. Use Docker Desktop or a local PostgreSQL 16+ instance.

```bash
docker compose -f compose.postgres.yaml up -d --wait
```

**Windows PowerShell**

```powershell
$env:COST_DATABASE_URL = 'postgresql://gateway_lab:local_demo@127.0.0.1:55432/gateway'
```

**macOS or Linux**

```bash
export COST_DATABASE_URL='postgresql://gateway_lab:local_demo@127.0.0.1:55432/gateway'
```

**Both platforms**

```bash
python -m costs init
python -m costs demo --split dev --write
python -m costs report --tenant lab
python -m costs report --tenant lab --scenario paid_retry --json
python -m costs report --tenant lab --scenario paid_retry --models
```

`init` creates the `gateway_cost` schema in the specified database. Repeating it checks the recorded migration checksum. It refuses an unmanaged or incompatible existing schema. `demo --write` checks the SQL totals against the Python replay before committing. Replaying identical events is safe. If you change a policy, use a fresh run label such as `python -m costs demo --split dev --label experiment2 --write`. Different example tariffs belong in a separate database when their effective periods overlap.

Inspect [sample analytics queries](costs/sql/analytics.sql) or open the [accounting guide](costs/GUIDE.md) for the schema, equations, audit checks and isolation model. Run the following in a PostgreSQL client connected to the local database.

```sql
SELECT scenario, requests, hits, retries, known_embedding_usd, total_usd,
       net_usd, unknown_calls, missing_baselines
FROM gateway_cost.daily
WHERE tenant_id = 'lab' AND day = DATE '2026-01-15'
ORDER BY scenario;
```

## 3. Meter requests from FastAPI

Set the local outbox path before starting the gateway. The gateway needs no PostgreSQL connection. Use the [Phase 1 API setup](PHASE1.md) if you want to configure a supported provider. With no keys configured the demo makes no provider calls.

**Windows PowerShell**

```powershell
$env:GATEWAY_COST_OUTBOX = 'private/usage.sqlite3'
python -m gateway
```

**macOS or Linux**

```bash
export GATEWAY_COST_OUTBOX='private/usage.sqlite3'
python -m gateway
```

Open [the local API](http://127.0.0.1:8000/docs), authorize with the printed temporary token and send `POST /v1/chat/completions`.

```json
{"model":"demo","messages":[{"role":"user","content":"What does a cache miss cost?"}]}
```

Stop the demo with Ctrl+C and run the following in the same terminal, with both environment variables still set. Alternatively use another terminal with the same working directory and environment.

```bash
python -m costs status
python -m costs flush
python -m costs report --tenant local --scenario live --json
```

You should see one demo request and zero paid attempts. The report leaves net savings unknown until overhead has been supplied for the UTC day. See [the guide](costs/GUIDE.md) for the overhead record and live rate setup.

`flush` moves up to 500 completed events per invocation. Check `ready` and repeat until zero. A `pending` row can be an in-flight call or a reservation that needs investigation. Never retry a provider call simply to fill an accounting gap. This phase does not run a scheduler or expose tenant reports over HTTP.

## 4. Test the full stack

The default suite has 181 standalone tests. Another 26 run with Redis and 13 with PostgreSQL. The PostgreSQL suite creates a random test database and removes only that database on teardown. Its temporary reader-role test needs a local administrator. Use the disposable instance above. Keep production credentials out of this environment.

Start the separate Redis service from the project root.

```bash
docker compose up -d --wait
```

**Windows PowerShell**

```powershell
$env:REDIS_URL = 'redis://127.0.0.1:6379/0'
$env:TEST_COST_DATABASE_URL = $env:COST_DATABASE_URL
python -m pytest -q
```

**macOS or Linux**

```bash
export REDIS_URL='redis://127.0.0.1:6379/0'
export TEST_COST_DATABASE_URL="$COST_DATABASE_URL"
python -m pytest -q
```

The verified full run passed 220 tests. The original three positive cache exercises and one positive routing exercise remain outside this suite so you can implement them yourself. See [the original architecture](DESIGN.md), [gateway](PHASE1.md), [cache calibration](PHASE2.md) and [routing](PHASE3.md) for earlier work. Their test counts refer to the corresponding versions.

To stop the services and keep your data, use `docker compose stop` and `docker compose -f compose.postgres.yaml stop`.
