# LLM cost gateway | Phase 3

The complete earlier project is here, plus an offline lab for model selection and prompt compression. **Start by running the saved responses.** No model downloads, external calls, Redis or API keys are required for this experiment.

Unzip into a new directory. If you customized the earlier cache policy, copy your version of `cache_lab/policy.py` into it. The upstream gateway, cache lab and their tests are unchanged. Read [the system design](DESIGN.md), [Phase 1](PHASE1.md) or [Phase 2](PHASE2.md) to revisit those components. The test counts in the older guides refer to their original releases.

## 1. Start the lab

Use Python 3.11 or 3.12. The commands below start from the extracted directory with this README.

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
python -m routing_lab.evaluate
python -m routing_lab.inspect_case sprints
python -m routing_lab.inspect_case log
python -m pytest -q
```

The first inspection shows a prompt with an earlier revision and a duplicate of the newer one. The second shows why two identical log records must remain separate. Use `python -m routing_lab.inspect_case` for a list of development examples. Add `--details` to the evaluation command to see disagreements.

## 2. What was measured

Two local Qwen2.5 Instruct models received 48 synthetic English questions in four categories. Each model generated one answer for the full prompt and one for the compact prompt. The 192 generation records include the response, finish reason and actual local token counts. No provider prices are assumed. Dollar savings require rates and billing data.

The development set and the holdout have 24 distinct questions each, with six per category. A correct response must finish normally and match the expected answer exactly after trimming surrounding whitespace. The answers are codes, enum values or integers. Python questions ask the model to predict output. The scorer never executes generated code.

A **loss** means the baseline got a specific question right and the experiment got it wrong. A **gain** is the reverse. Matching overall accuracy can still conceal losses. The conservative practice goal is to try a smaller model on at least one development query while preserving previously correct answers. This is an exercise, not a production quality guarantee.

### Recorded baseline

| Split and model | Correct, full | Correct, compact | Correct answers lost after compression | New correct answers after compression |
| --- | ---: | ---: | ---: | ---: |
| Development, reference 1.5B | 14/24 | 14/24 | 2 | 2 |
| Development, small 0.5B | 7/24 | 8/24 | 0 | 1 |
| Holdout, reference 1.5B | 12/24 | 13/24 | 0 | 1 |
| Holdout, small 0.5B | 12/24 | 11/24 | 1 | 0 |

On the 24 held-out full prompts, each model answered 12 correctly. Only eight correct answers overlapped. Switching every request to the smaller model lost four correct answers and gained four others. All 24 small-model responses passed the format check, so a format-only retry recovered none of its 12 mistakes.

The compact prompts used 2,196 input tokens per model on the holdout, down from 2,630. That removes 434 tokens (16.5%). In the gallery example, removing the duplicate passage changed the small model's answer from OCHRE to OTCHRE. The reference model still produced OCHRE. All eight unchanged prompts in each split had consistent outputs within each model.

**Decision.** Keep live model selection pinned and automatic compression off. The synthetic suite is small, the models are weak on some tasks, and duplicate evidence was intentionally common. Neither accuracy nor savings should be generalized to a production workload. Try the replay with your own policy, then collect fresh representative cases before a deployment decision.

## 3. Your routing logic

Edit [routing_lab/policy.py](routing_lab/policy.py). It contains a single decision point.

```python
def choose_model(request, eligible):
    return None
```

- The input includes the trusted task category, current question, prior turns, number of evidence chunks, output format and token reservation. These synthetic categories are supplied by the application. A live system without that metadata needs an independently evaluated classifier.
- Return one eligible alias or None to abstain. The reference model handles abstentions only if permitted. The model cannot see benchmark labels, recorded responses, correctness, split or case ID through this interface.
- Reject a candidate for unsupported capabilities before estimating its quality. The harness enforces the allowlist, local-only constraint, output type and input-plus-output context limit. A pinned request bypasses your decision function. If its requested model is unavailable, the request fails.
- Start with one narrow category. Review its development errors. Identify which observable features justify using the smaller model. Avoid memorizing example text, source identifiers or answers. A short query can still require multiple reasoning steps.

Run the following after each edit.

```bash
python -m pytest exercises/routing_spec.py -q
python -m routing_lab.evaluate --details
```

One practice test intentionally fails on the supplied policy because it abstains on every request. Do not weaken safety checks just to increase smaller-model usage. The result may be that a given category needs a different model or more examples.

After freezing a candidate policy, evaluate it on the reserved split.

```bash
python -m routing_lab.evaluate --holdout --json runs/phase3.json
```

Use a fresh report filename for each run. If you inspect individual holdout errors to design a rule, collect new held-out examples before estimating its performance. The printed fixed-model baselines and your policy results are separate.

## 4. Interpret the comparisons

| Row | Initial decision | Prompt | Additional call |
| --- | --- | --- | --- |
| reference_full | Pinned 1.5B model | Full | None |
| small_full | Pinned 0.5B model | Full | None |
| reference_compact | Pinned 1.5B model | Compact if permitted | None |
| small_compact | Pinned 0.5B model | Compact if permitted | None |
| small_then_check | Fixed small-first experiment | Full | One eligible reference retry for format failure |
| policy_full | Your decision | Full | None |
| policy_retry | Your decision | Full | One eligible reference retry for format failure |
| policy_compact | Your decision | Compact if permitted | One eligible full-context reference retry for format failure |

The main table uses reference_full for all paired comparisons. The compression section instead compares full and compact versions of **the same model**. Use this section to isolate the effect of shortening the prompt. A combined policy can make different routing choices because its evidence count changes.

The retry experiment uses saved model responses. A retry requires a replay-safe request, explicit permission, no output already sent, an eligible reference model and a small-model result with invalid formatting or length truncation. Refusals, ambiguous timeouts and partial streams are never automatically retried here. Both attempts count toward modeled call volume and token totals. No ground truth is used to decide when to retry. A syntactically valid wrong number passes a format check.

## 5. Compression boundaries

[The compressor](routing_lab/prompts.py) operates only on the list of retrieved evidence before chat rendering. It removes an adjacent repeat only when the request opts in, the trusted retriever marks the evidence as deduplicable, and scope, source ID, revision, chunk ID and text all match. It preserves the exact system instruction, previous turns, latest user wording, order of retained evidence, whitespace, code, negations and numeric constraints.

A changed document revision, a different citation source or a protected repeated observation is retained. The scope tag is checked before rendering and kept out of the provider messages. The demo assumes the retriever has already authorized the documents. Deduplication cannot establish access rights.

Each split has 16 compressible prompts and eight controls. Some controls have no repeated evidence. Others intentionally keep repetitions or opt out. The split is deliberately duplicate-heavy. Reducing input tokens does not establish lower total spend or a guarantee of unchanged model behavior.

| Problem | Approach | Trade-off | Test |
| --- | --- | --- | --- |
| 7. Routing quality | Filter eligible models, reserve the reference model for uncertain cases, and compare on paired questions. | Overuse of the smaller model can damage individual responses. Retrying can consume two calls. | Check losses by task, ineligible pins, malformed outputs and the attempt totals. |
| 8. Prompt compression | Remove only exact redundant retrieval copies. Keep provenance and positional context. | Fewer removable tokens than summarization. Even apparently redundant wording can affect a model. | Compare outputs within each model. Test changed numbers, code indentation, negation, separate sources, revisions and repeated log events. |

## 6. Reproduce local model calls (optional)

The ZIP includes recorded outputs, not model weights. To regenerate the results, install the optional dependency and supply the following two official Q4_K_M GGUF files in a separate `models` directory. The local runner checks the exact weights before inference. It never automatically downloads them. The two files use approximately 1.61 GB combined.

| Slot | Pinned model and file |
| --- | --- |
| small | [qwen2.5-0.5b-instruct-q4_k_m.gguf](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/blob/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf) |
| reference | [qwen2.5-1.5b-instruct-q4_k_m.gguf](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/blob/91cad51170dc346986eccefdc2dd33a9da36ead9/qwen2.5-1.5b-instruct-q4_k_m.gguf) |

```bash
python -m pip install -r requirements-inference.txt
python -m routing_lab.record --model small --weights models --out runs/local
python -m routing_lab.record --model reference --weights models --out runs/local
python -m routing_lab.evaluate --from-dir runs/local
```

The reference run used Python 3.12, CPU inference, llama-cpp-python 0.3.36, four threads, a 1,024-token context, a 16-token generation limit, ChatML formatting, temperature 0, seed 37 and a repetition penalty of 1.0. Local token counts include message formatting. Hardware and runtime differences can change generated responses. Use a new output directory when repeating the experiment.

## 7. Test and release boundaries

The full infrastructure suite passed 157 tests, including 26 Redis integration tests. With REDIS_URL unset, 131 pass and 26 skip. To run every test, start the local Redis with `docker compose up -d --wait` and set REDIS_URL as described in [Phase 2](PHASE2.md). Run `python -m pytest -q` from this directory. The three earlier cache exercises and the new smaller-model routing exercise are intentionally left for you, outside the infrastructure suite.

[The original API](gateway/api.py) remains on explicit model aliases and returns X-Cache bypass. There is no live automatic switching or compression on user traffic. This phase deliberately provides a safe place to write and assess routing decisions before enabling them. Your policy is also separate from the cache admission and selection exercises. The next phase covers pricing, cost attribution and PostgreSQL analytics.
