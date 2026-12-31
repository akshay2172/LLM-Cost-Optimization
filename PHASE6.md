# LLM cost gateway | Phase 6

**A client can see HTTP 200 and still receive an incomplete answer.** Use the final `finish_reason` and `[DONE]` together. The `after_text` example below shows why.

This phase covers problem 12. The same FastAPI endpoint now supports ordinary JSON replies and streamed text from OpenAI Chat Completions, Anthropic Messages and Gemini GenerateContent. Each alias still points to one configured model. The HTTP service bypasses Redis, automatic routing, compression and request sharing. Your [cache policy](cache_lab/policy.py) and [routing policy](routing_lab/policy.py) are unchanged.

The ZIP is cumulative. Extract into a fresh folder and bring over your own policy edits. The earlier guides record the behavior of earlier versions. Use this README for the current API, limits and commands.

## Run ten examples without keys

Use Python 3.11 or 3.12 in the directory containing this README.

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
python -m stream_lab
python -m pytest -q
```

With no service URLs set, 331 tests run and 49 integration tests skip. The full run with Redis Search and PostgreSQL enabled passed all 380 tests. The separate cache exercise has 56 checks.

The replay sends requests through FastAPI and SQLite with a scripted provider transport. It needs no credentials, external inference, Redis, PostgreSQL or model weights. The three success fixtures describe the same text, 12 input tokens and 6 output tokens. These synthetic counts let you check the arithmetic across adapters. Real tokenizers can disagree. `missing` counts attempts without usage. `in` and `out` refer to the last attempt.

| Replay case | What to look for |
| --- | --- |
| `openai`, `anthropic`, `gemini` | Same text and normalized counts, even when a Unicode character spans multiple reads. |
| `length` | The stream closes normally with `length`. The ledger records a truncated answer and no baseline credit. |
| `no_usage` | The text completed. The cost remains unknown. |
| `before_text` | A blocked prompt returns HTTP 422 with a short JSON error. |
| `after_text`, `cut_short` | HTTP 200 was already sent. The client gets a stream error and no `[DONE]`. |
| `retry` | A rate limit followed by success yields one request, two attempt records and one missing usage count. |
| `long_wait` | A 30-second hint exceeds the wait budget. Return HTTP 429 with the delay. |

[Saved replay output](measurements/streaming.json) is compared with a fresh run in the tests. To keep another run, use `python -m stream_lab --json runs/my-streams.json`. Choose a new path for each run.

## Try a stream over HTTP

Launch the server with `GATEWAY_KEYS_JSON` unset. It binds to loopback, enables only `demo` and prints a temporary bearer token.

```bash
python -m gateway
```

In a second terminal in the same directory, use the temporary **demo** token. The [request body](stream_lab/demo.json) asks for usage. Demo usage is null because it never calls a model.

**Windows PowerShell**

```powershell
$token = Read-Host 'Temporary demo token'
curl.exe -N -H "Authorization: Bearer $token" -H "Content-Type: application/json" --data-binary "@stream_lab/demo.json" http://127.0.0.1:8000/v1/chat/completions
```

**macOS or Linux**

```bash
read -r token
curl -N -H "Authorization: Bearer $token" -H "Content-Type: application/json" --data-binary @stream_lab/demo.json http://127.0.0.1:8000/v1/chat/completions
```

Expect three text chunks, a `stop` chunk, a usage-only chunk with `choices: []` and a final `data: [DONE]`. `curl -N` turns off client buffering. You can also try a plain JSON request at [the local API](http://127.0.0.1:8000/docs) by setting `stream` to `false` and removing `stream_options`. Ctrl+C stops the server.

**Opting in to external calls.** See **Optional external providers** in [PHASE1.md](PHASE1.md) for the bearer-token map and provider environment variables. Explicit server-side aliases are `openai`, `anthropic` and `gemini`. Configure a model revision and provider key only for each intended destination. A configured external alias may incur charges. The local server gives every configured principal access to every enabled alias. Use it locally. The current tests use synthetic traffic and do not verify account entitlements or deployed model behavior.

## Implementing problem 12

The gateway accepts a single text conversation, optional initial system message, alternating user and assistant turns, and one response choice. It rejects unsupported request fields, including tools and attachments. Temperature is accepted only by the OpenAI adapter and the demo. The common format is a subset of Chat Completions.

1. [gateway/api.py](gateway/api.py) authenticates the caller, resolves the model alias and chooses JSON or SSE delivery. The client cannot supply the upstream URL, tenant or retry policy.
2. [gateway/exchange.py](gateway/exchange.py) acquires a quota slot per attempt, reserves accounting if enabled and opens one HTTPX stream. JSON and SSE share the deadline, error mapping and retry budget.
3. [gateway/sse.py](gateway/sse.py) joins fragmented UTF-8 and multiline events. [gateway/streaming.py](gateway/streaming.py) validates the provider sequence and emits visible text. The limits are 256 KiB per event and 8 MiB per upstream body. Oversize or incomplete events fail the stream.
4. [gateway/delivery.py](gateway/delivery.py) waits for the first visible text delta before committing HTTP 200. It awaits each write, watches for disconnects and closes the upstream response. A slow consumer can occupy a slot until the deadline. The gateway keeps only terminal metadata and the current event.
5. [costs/capture.py](costs/capture.py) normalizes token counts and records each dispatched attempt. The optional local outbox feeds the existing PostgreSQL schema. No new migration is needed.

### Which signals count as completion?

| Adapter | Required end signal | Accounting rule |
| --- | --- | --- |
| OpenAI | A supported finish reason and `[DONE]` | Request the usage trailer even if the client hides it. A cached input token is already part of the prompt total. Reasoning already included in completion tokens is counted once. |
| Anthropic | Closed blocks, a recognized stop reason and `message_stop` | Keep the latest cumulative counts. Add input, cache reads and cache writes. An initial output estimate cannot replace a final count. |
| Gemini | A recognized finish reason and clean HTTP end of stream | Use prompt tokens once, including cached tokens. Add candidate and thought tokens for output. Skip thought text. |

Streaming with `stream_options.include_usage=true` adds a usage-only packet immediately before `[DONE]`. Without that option, internal accounting still runs when enabled. An omitted, inconsistent or unsupported usage field produces `null`. Do not count text fragments as tokens or guess a bill from partial text.

### Client behavior at the failure boundary

| Situation | Wire behavior | Safe client action |
| --- | --- | --- |
| Failure before text | HTTP error with `{"error":{"code":"…"}}` | Inspect the code and any sanitized `Retry-After`. |
| Success | Text, `stop`, optional usage, `[DONE]` | Treat the response as complete. Check answer quality separately. |
| Output limit | Text, `length`, optional usage, `[DONE]` | Mark as truncated. Never promote it to a reusable answer. |
| Failure after text | HTTP 200, then a `data:` event containing `error` when writable, then close | Discard partial output for automated work. Never silently append a new generation. |
| Disconnect or EOF without `[DONE]` | The socket can close without any error event | Mark incomplete even if some text looked final. Closing a socket cannot guarantee upstream billing stops. |

Early delivery reduces time to first text. It also means a later refusal cannot retract text a human has already seen. Applications requiring review before display should buffer the output. The gateway never restarts a stream or writes its text to Redis. The `X-Request-ID` identifies the request and `X-Cache` stays `bypass`. Logs include first text time, duration, attempt count and outcome. The first text time measures the first write to the ASGI server, excluding downstream proxy or browser delays.

## Backoff, concurrency and costs

| Environment variable | Default | Scope |
| --- | ---: | --- |
| `GATEWAY_RPM` | 120 | Attempts in a rolling 60-second window per tenant, provider and configured model. |
| `GATEWAY_CONCURRENT` | 32 | Simultaneous calls per provider and model across tenants. |
| `GATEWAY_ATTEMPTS` | 1 | Total attempts including the first. Set to 2 or 3 to opt in to limited retries. |
| `GATEWAY_DEADLINE_S` | 35 | Seconds for the exchange, including backoff. Connection and idle read timeouts are 5 and 30 seconds. |

These are **per-process** development defaults. They reset on restart. Multiple workers can exceed a shared provider budget. This limiter does not enforce token-per-minute or account-wide quotas. The gateway rejects excess traffic immediately with HTTP 429. A retry consumes a fresh slot. Backoff holds neither a connection nor an active slot.

An automatic retry requires an HTTP 429 before any stream opens, a recognized rate-limit label, a parseable `Retry-After` and no reported usage or recognized billing denial. Delays use the larger of the server hint and jittered exponential backoff. The wait must fit both a five-second cap and the remaining deadline. The gateway returns the error when it cannot honor the hint. It never retries a stream event, a 5xx, an ambiguous transport failure or a timeout. This can reduce availability but limits duplicate charges. Disable additional automatic retries in your client during these tests.

With [Phase 4 accounting](PHASE4.md) enabled, one request reserves one outbox row. Each provider dispatch adds an attempt. A local quota rejection before dispatch creates no paid line. Failed and truncated requests get zero baseline credit, even when they incur a charge. A retried success uses the last full-prompt attempt as an estimated baseline. Missing charges keep net savings unknown. A vendor-reported revision that disagrees with the configured model disables the corresponding rate match.

### Verify the implementation

```bash
python -m pytest -q tests/test_streaming.py tests/test_stream_lifecycle.py tests/test_limits.py
```

- **Streaming.** Feed each provider transcript one byte at a time. Check Unicode content, hidden thought blocks, finish reasons, missing usage, malformed SSE, refusals and midstream errors.
- **Disconnects.** A real loopback Uvicorn test pauses the upstream after its first delta. The client must receive that delta before releasing the provider. A second run closes the client early. Verify upstream closure, slot release and a failed ledger entry.
- **Rate limits.** Use a controlled clock to check the minute boundary. Exercise both JSON and SSE with two refusals followed by success. Check three attempts and one response.
- **Analytics.** With a disposable PostgreSQL 16+ test database configured as in [PHASE4.md](PHASE4.md), run `python -m pytest -q tests/test_postgres_costs.py -k stream_retry`. The synthetic success costs $0.000066 under the test rates. The first attempt has unknown cost. Flushing twice must still yield one request and two attempts.

**Exercise.** In [stream_lab/fixtures.py](stream_lab/fixtures.py), remove only the OpenAI usage trailer. Predict the HTTP status, ledger status and cost. Restore the trailer, then remove only `[DONE]`. Compare the two outcomes with `python -m stream_lab`. Restore the fixture before running the regression suite. A complete bill and a complete answer are independent facts.

## Earlier work and protocol references

[Design and all 13 decisions](DESIGN.md) · [Gateway and isolated cache](PHASE1.md) · [Calibration](PHASE2.md) · [Routing and compression](PHASE3.md) · [Accounting](PHASE4.md) · [Latency and concurrency](PHASE5.md)

[OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [Anthropic streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) · [Gemini GenerateContent](https://ai.google.dev/api/generate-content) · [Event stream format](https://html.spec.whatwg.org/multipage/server-sent-events.html) · [HTTP Retry-After](https://datatracker.ietf.org/doc/html/rfc9110#section-10.2.3)
