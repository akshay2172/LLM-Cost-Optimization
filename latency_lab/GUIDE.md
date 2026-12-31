# Phase 5 lab notes

## 10. How much work belongs on a miss?

Start with a measurable budget for the **whole lookup**. A timeout per step could make three slow operations consume three allowances. Here one cooperative deadline covers the exact marker read, CPU submission and filtered Redis search. Keep it separate from the caller deadline, the shared work limit and the Redis ownership lease.

The experiment uses a synthetic shipping question. Only the number changes between requests. Exact identity preserves the number. The seeded questions have disjoint numbers, so all benchmark requests are forced misses. The service discards every semantic candidate without reading its answer. It never supplies an admission or model selection rule for you.

| Mode | Work on the request path | What to compare |
| --- | --- | --- |
| `direct` | Local authentication, case construction, timed provider stub and response | Reference under the same in-process FastAPI transport |
| `local` | Direct path plus scoped identity and local sharing | Extra work even when every key is unique |
| `probe` | Local path plus an exact marker check, MiniLM and Redis Search | Latency **and** the number of completed searches |
| `distributed` | One elected worker probes and generates. Other workers wait for a receipt. | Cost of distributed coordination on a miss |
| `slow` | Insert a 60 ms delay before the marker read with an 8 ms budget | The optional wait should end early and the request should still generate |
| `deferred` | Start a bounded background probe and dispatch the stub without awaiting search | Usefulness for calibration. This path cannot serve a hit for the current request. |

[The pool](probe.py) uses a dedicated executor and refuses excess submissions immediately. The thread keeps its place until it actually finishes, even after its caller times out. A free semaphore in a cancelled coroutine would incorrectly claim the CPU was available. A capacity skip may reduce the median while reducing how many questions get searched. A timeout cancels a wait, with no guarantee that running CPU work stops. The deadline is cooperative and event loop scheduling can delay cancellation.

A bounded background task set drops excess probes and drains between benchmark blocks and on shutdown. Draining is outside the client timing. A background probe may still contend for CPU. Do not count a shadow candidate as a served hit or a saving. Account for its real compute costs before deployment.

The optional search pool and lease pool use separate Redis clients, created once per run and reused. An unavailable optional lookup bypasses search. An ambiguous ownership failure returns an error. Launching an independent generation from every waiting process would defeat the concurrency bound. Only an authenticated, pre-approved fixture can join a flight. The framework never substitutes a cache failure for an authorization decision.

**Test yourself.** Keep the workload fixed and change one option at a time. Try `--budget-ms 10` and `--budget-ms 75`. Then keep the budget fixed and vary `--workers`. Record p95 and p99 alongside completed searches, timeouts, saturation, errors and total dispatches. A candidate operating point should satisfy both your latency objective and your minimum useful lookup coverage. Neither has a universal default.

## 11. What happens when the same miss arrives 100 times?

The sharing unit is an in-progress operation. After completion the next identical request starts new work. This is separate from answer reuse.

1. Authenticate the fixture caller. The harness supplies the trusted user and a read-only replay flag. Missing permission or a nonzero or absent temperature dispatches independently. Streaming is outside this experiment.
2. Derive the [existing owner and context](../cache_lab/scope.py) from tenant, app, subject, authorization epoch, prior messages, resolved deployment, generation settings, versioned documents and policy. Bind those tags to the encoder space and original question with a per-run keyed digest. All participating workers receive the same private run key. Similarity never participates in ownership.
3. [Local singleflight](flight.py) registers one task per exact identity before its first suspension. A caller awaits it through `asyncio.shield`. Client cancellation or a shorter individual deadline leaves that task available to the other callers. Work may continue after the last caller leaves. The task deadline and explicit worker shutdown bound its lifetime for cooperative operations.
4. [The Redis coordinator](lease.py) atomically joins an existing owner or acquires a short lease with a fresh random token. Only a worker's local representative contacts the lease store. The winner checks the marker, attempts the optional search and calls the timed stub. A real future implementation should recheck authorized cache state after election.
5. A success returns a random receipt ID. The Lua script verifies the owner, writes the flight-specific receipt with an expiry and removes the lease in the same operation. The token also identifies the receipt key. Waiters poll with jitter for their specific flight. A later arrival checks only the active lease. Completed receipts cannot become general cache hits.
6. A failed generation publishes a failure marker without sensitive details. No automatic retry follows that failure. A crashed owner's expiring lease permits one further acquisition attempt per waiting representative. A late owner cannot overwrite or release its successor's state.

The default bounds permit 128 local keys and 256 attached callers per key. The local work timeout is 3 s, caller wait is 3.5 s, Redis lease is 2 s, inter-worker wait is 2.6 s, and receipt lifetime is 3.1 s. The crash experiment deliberately shortens the lease to 800 ms. These values suit a short local stub. They are unsuitable defaults for a slow external model. The lab uses fixed leases without renewal. A pause beyond the lease or Redis state loss can allow another dispatch.

The owner check protects this Redis publication only. It cannot cancel a provider call that already started or fence an external system. The lab uses a single Redis primary. It makes no exactly-once billing guarantee across failover, eviction, network partitions, paused workers or retries. Do not apply this to mutations, side effects or non-replayable operations. Before a live rollout, decide how to handle uncertain charges and whether to reject, renew ownership or use provider-supported idempotency.

**Test yourself.** Read [the two-worker driver](workers.py) and [the lease tests](../tests/test_lease.py). Change a single scope dimension and check for separate dispatches. Cancel the first waiter while another waits. Force expiry and try publishing with the previous token. The former owner must neither publish a receipt nor release the new lease. The dedicated crash drill terminates only a synthetic child that it created.

## Boundaries and accounting

This lab does not start a public HTTP listener. Each process uses its own authenticated FastAPI ASGI app with a single generated fixture endpoint. The provider stub returns a fresh UUID so one upstream result can be distinguished from 100 independent results. It never returns an LLM response. Handoffs contain only that UUID or a failure marker. The disposable vector index contains public synthetic text and is removed in the context manager. Lease and receipt keys self-expire. No global Redis flush is used.

The Phase 4 ledger remains separate. If you later integrate sharing, keep distinct client request IDs and charge the leader's upstream attempt once. Record the leader relationship and waiting time for followers. A follower is neither a semantic hit nor another billable generation. Record both starts after a crash until provider reconciliation can establish actual charges.

## Technical references

- [Python task cancellation and shielding](https://docs.python.org/3/library/asyncio-task.html#shielding-from-cancellation)
- [Redis owner tokens and lease limits](https://redis.io/docs/latest/develop/clients/patterns/distributed-locks/)
- [Redis scripting and atomic operations](https://redis.io/docs/latest/develop/programmability/eval-intro/)
- [The MiniLM checkpoint used by the cache lab](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41)
