# LLM cost gateway | Phase 1

Read [DESIGN.md](DESIGN.md) for the architecture, assumptions, data model, and the tests for all 13 engineering problems. This project has two separate entry points.

| Run | What happens |
| --- | --- |
| `python -m gateway` | Starts a loopback FastAPI server. The default demo has no external model calls. HTTP replies always bypass the cache. |
| `python -m cache_lab` | Exercises scoped Redis vector retrieval with deliberately similar synthetic vectors. No provider is called. |
| `python -m cache_lab --minilm` | Uses a pinned CPU Sentence Transformer to compare the same hand-labeled questions. Requires the optional ML dependencies. |

**Your first edit belongs in [cache_lab/policy.py](cache_lab/policy.py).** The two functions start by abstaining and rejecting writes. You own answer selection, admission, cache orchestration and eventual routing. The prebuilt storage helpers keep the experiments isolated. There is no automatic router, production cache serving, database migration, dashboard or streaming path.

## 1. Run the gateway

Use Python 3.11 or 3.12 from this directory. Python 3.12 was used for the checks.

**PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pytest -q
python -m gateway
```

If PowerShell disallows activation, use `.\.venv\Scripts\python.exe` in place of `python` in each command.

**macOS or Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -q
python -m gateway
```

With no environment variables, 52 tests run and the 12 Redis tests skip. The demo prints one temporary local token. Open [the interactive API](http://127.0.0.1:8000/docs), click **Authorize**, paste the token alone, then try **POST /v1/chat/completions** with this body.

```json
{
  "model": "demo",
  "messages": [
    {"role": "system", "content": "Explain things in plain English."},
    {"role": "user", "content": "What is a cache miss?"}
  ],
  "max_tokens": 128,
  "stream": false
}
```

Expect HTTP 200, a static demo response, a fresh request ID, `X-Cache: bypass` and null usage. Repeating the request exercises the same path. The public health check is [GET /healthz](http://127.0.0.1:8000/healthz). Stop the server with Ctrl+C or open another activated terminal for the lab.

## 2. Run the isolated cache

Start a dedicated Redis 8 instance with Search using the supplied Compose file. The port binds only to localhost. The lab uses temporary indexes and synthetic questions. Never point it at production. Existing Redis users can skip Compose and supply a dedicated URL with index creation and deletion privileges.

```bash
docker compose up -d --wait
python -m cache_lab
```

The first run creates hand-made unit vectors that put every non-identical pair at 0.99. This forces you to think about meaning even when the similarity is high. The CLI also checks that another user gets no candidates. Normal exit drops only the random lab index and its entries. A crash can leave an empty index after the entries expire.

Set the following variable for the integration tests. The CLI defaults to this address even when the variable is absent.

```powershell
$env:REDIS_URL = "redis://127.0.0.1:6379/0"
python -m pytest -q
```

```bash
export REDIS_URL=redis://127.0.0.1:6379/0
python -m pytest -q
```

Expect 64 tests to pass. If Redis reports an unknown FT.CREATE command, use an instance with Redis Search enabled. For a local binary installation, check the loaded components. If port 6379 is in use, change the host port in compose.yaml and REDIS_URL together.

### Optional real embeddings

```bash
python -m pip install -r requirements-ml.txt
python -m cache_lab --minilm
```

This installs PyTorch dependencies and downloads the pinned model on first use. For offline use, set MINILM_PATH to a trusted local snapshot directory. The model weights are separate from the starter. Use the identical revision to reproduce the figures. Run `docker compose down` when finished with the local Redis service.

## 3. Interpret the results

These are paired cosine similarities measured on synthetic English examples with Redis Search 8.4.10, CPU Sentence Transformers 5.1.2, 384-dimensional normalized all-MiniLM-L6-v2 vectors and revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. Expect minor numerical differences across devices. Each score compares the designated stored question with its incoming partner. The lab supplies all in-scope candidates to your function.

| Stored wording vs incoming wording | Cosine | Can the stored answer be reused? |
| --- | ---: | --- |
| Expire after 60 seconds vs 600 seconds | 0.978394 | No |
| Expire after 60 seconds vs 60 minutes | 0.987055 | No |
| Verified email vs unverified email | 0.945464 | No |
| Orders before vs after the same date | 0.992053 | No |
| List one user vs list all users | 0.869317 | No |
| Two ways of asking what a Redis TTL does | 0.947316 | Yes |
| 60 seconds vs one minute for an existing key | 0.723752 | Yes |
| Identical TTL question | 1.000000 | Yes |

A 0.92 cutoff alone accepts four unsafe pairs and misses one valid pair here. This deliberately difficult set establishes failure modes. It cannot estimate your live hit rate, savings or best threshold. The equivalent-duration example is a valid paraphrase even if a cautious first policy chooses to abstain.

## 4. Your first exercise

Run the practice suite separately. Three positive cases intentionally fail before you write the policy. The default infrastructure tests remain independent of your decisions.

```bash
python -m pytest exercises/policy_spec.py -q
```

1. Implement `choose(question, candidates)` for **exact text only** on these preapproved, eligible fixtures. Make the empty and exact cases pass. Return a supplied entry ID or None. A candidate includes its question and cosine similarity. The Redis store rechecks the scope and expiry before reading the answer.
2. Implement `admit` for this small reviewed FAQ set. Reject empty, unreviewed and incomplete answers. In an actual application the review flag must come from a trusted process. Neither a complete response nor a model's confidence makes it true.
3. Extend `choose` to a narrow class of safe paraphrases. Think through quantity, polarity, units and relation before using any score. Run the high-similarity negative cases. Add your own examples including a swapped subject and object, a comparison operator, and a changed account ID. Avoid hard-coding fixture strings.
4. Rerun the lab and inspect every decision. The CLI seeds reviewed examples directly. It does not automatically call your admission function, persist live traffic or enable HTTP replay.

**Stop here.** A passing exercise suite still leaves the policy uncalibrated. Before integrating it with HTTP, agree on an error budget, collect representative examples and review the worst failure cases. The test set above remains useful as a regression suite.

## Optional external providers

No provider credentials are needed for the exercises. To use a live model, configure server environment variables in a private shell. This sends data to that provider and can incur charges. No .env file is loaded automatically.

- Set GATEWAY_KEYS_JSON to a JSON object mapping random bearer tokens to verified local identities. Each token needs at least 32 non-whitespace ASCII characters. Generate a fresh one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Replace the illustrative placeholder below. Every configured credential has access to each enabled alias in this local project.
- Set both the model and key variables for each provider you want. Use a supported bare model ID for the endpoint, without a provider prefix. Restart the server, use the chosen gateway token and change the request's model field to the alias.
- With no GATEWAY_KEYS_JSON the server only exposes the demo model, even if provider keys are present. Never paste provider credentials into the request.

```json
{
  "REPLACE_WITH_RANDOM_TOKEN": {
    "tenant": "school",
    "app": "tutor",
    "subject": "student-01",
    "authz_epoch": 1
  }
}
```

| Alias | Model environment variable | Key environment variable | Endpoint |
| --- | --- | --- | --- |
| openai | GATEWAY_OPENAI_MODEL | OPENAI_API_KEY | Chat Completions |
| anthropic | GATEWAY_ANTHROPIC_MODEL | ANTHROPIC_API_KEY | Messages |
| gemini | GATEWAY_GEMINI_MODEL | GEMINI_API_KEY | generateContent |

The service accepts an optional leading system message, then alternating user and assistant turns ending with a user. Text only. Use max_tokens up to 4096. Omit temperature for Gemini and Anthropic in this subset. Unsupported features are rejected. A 429 can carry an integer Retry-After hint. Timeouts return 504. The server does not retry or silently switch models. These adapters were checked against mocked HTTP responses. Check live compatibility for your deployment before relying on it.

## Code map

| Path | Responsibility |
| --- | --- |
| gateway/contracts.py | Validated request, server identity and normalized reply |
| gateway/api.py | Authenticated HTTP endpoint, request IDs, sanitized errors, usage and latency logs |
| gateway/providers.py | Explicit deployment mapping and HTTP adapters |
| cache_lab/scope.py | Identity and effective context fingerprints, including document revisions and order |
| cache_lab/store.py | Disposable Redis hashes, expiry, prefiltered KNN retrieval and checked read |
| cache_lab/examples.py | Synthetic questions and hand-reviewed answer-equivalence labels |
| cache_lab/policy.py | Your two entry points |
| tests/ | Gateway, identity, settings and Redis integration tests |
| exercises/policy_spec.py | Separate student acceptance tests |

The application is a local learning environment. Do not expose it publicly. Production requires a trusted identity and document-access service, per-tenant quotas, encrypted transport, bounded resource usage, durable accounting and reviewed cache admission. Scope tags alone do not enforce authorization.
