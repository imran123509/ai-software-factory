# Phase 3: LLM provider integration

Status: **approved**. Date: 2026-12-12.

## Architecture

```mermaid
flowchart LR
  handler["Task handler (Phase 4 onward)"] --> rt["AgentRuntime: the loop"]
  rt --> prov["LLMProvider"]
  prov --> claude["AnthropicProvider"]
  prov --> fake["FakeProvider"]
  rt --> tools["Tools: validated input, timeout"]
  rt --> store["TranscriptStore"]
  store --> pg[("llm_call and run.spent_usd")]
```

One turn of the loop: check budget, call the model, **save the reply and charge the run in one
transaction**, then act on the reply (run tools, validate output, or finish). Because every reply
is saved before anything acts on it, an attempt that dies can be resumed by the next one from the
last saved call.

## Components

| Path | Contents |
|------|----------|
| `domain/llm.py` | Provider-independent messages, blocks, requests, responses, usage |
| `domain/pricing.py` | Cost from token usage |
| `domain/errors.py`, `results.py` | Error taxonomy and its mapping to failure classes |
| `llm/provider.py` | `LLMProvider` protocol, in-process concurrency cap |
| `llm/anthropic_provider.py` | Claude through the official SDK |
| `llm/fake.py` | Scripted provider for tests and dry runs |
| `agents/runtime.py` | The loop, structured output, budgets, resume |
| `agents/tools.py`, `schema.py` | Tool execution and strict JSON Schema generation |
| `agents/transcript.py` | Saving and rebuilding conversations |
| `persistence/migrations/0002` | `llm_call` table, `configuration` failure class |
| `cli.py` | `factory llm-check` |

## Engineering decisions

1. **Messages carry the provider's raw reply.** Claude's reasoning blocks are cryptographically
   bound to the exact conversation that produced them, and must be sent back byte for byte.
   `Message.raw` is replayed to the same provider; `Message.blocks` is the portable view.
   Another provider's reasoning is dropped, never sent.
2. **Transcripts are append-only and immutable** (database trigger), so replay is always valid.
3. **A retry after a transient, infrastructure or budget failure continues the same transcript.**
   A gate failure starts fresh, with the failure as feedback. The scheduler decides this.
4. **Cost is charged when each call is saved**, not when the stage ends, so budgets are exact
   across parallel tasks and a crash cannot lose accounting. Consequence: a handler built on the
   runtime must report `cost_usd=0` in its `StageResult`, or the run is charged twice.
5. **Budget checks happen before each call**: the run budget and a per-attempt cap. Overshoot is
   bounded by one call. Breaching either pauses the run for a human (an agent stage before the plan escalates instead; see Phase 4).
6. **Strict schemas fail early.** `strict_json_schema` rejects models the API's strict mode would
   reject (defaults, open objects, recursion) when the agent is defined.
7. **No forced `tool_choice`, no sampling parameters, always streamed.** This model family
   rejects the first two; large `max_tokens` requires the third.
8. **Effort is set explicitly** (`medium`), because the API default for this model changed.
9. **Unknown models are priced at the dearest known rate** and flagged `cost_estimated`, so
   budgets err toward stopping.
10. **Missing credentials are a non-retryable configuration error** with instructions, not a
    crash that burns retries.

## Verification

Windows 10, Python 3.13.1, temporary PostgreSQL 18 cluster.

| Check | Result |
|-------|--------|
| pytest | 106 passed (45 new) |
| ruff, ruff format, mypy --strict, import-linter | clean |
| Migration 0002 upgrade, downgrade to 0001, to base, back to head | succeeded |
| Six safeguards removed one at a time | a test failed each time |

The six safeguards: resuming after a retry, charging the run, replaying reasoning, the run
budget, not re-asking a finished conversation, and keeping sampling parameters out of requests.

**Phase exit test:** a conversation is interrupted by a provider error after one completed turn;
the retry rebuilds it from the database, sends only the one call that had not happened, and the
run is charged for two calls in total, not three.

**How the Claude adapter was tested:** the real SDK (2.20.0) talks to a fake HTTP server that
speaks the streaming wire format. This checks what is sent (headers, betas, no sampling
parameters, sorted strict tools, API version) and that real-shaped responses parse: text, tool
calls, reasoning with signatures, refusals, usage with cache breakdown, dropped-reasoning
reports, and each error class.

## Not verified: nothing has called the real API

There is no Claude credential on this machine, so **no live request was made**. The SDK accepts
and serializes every parameter, but the server has not seen them. The riskiest are the beta
features: reasoning-binding control, server-side fallbacks, strict tools built from Pydantic
schemas, and structured output.

Once you are authenticated, run:

```powershell
uv run factory llm-check
```

It makes three tiny calls (plain, structured output, tool use) and costs a few cents. If a
beta feature is rejected, turn it off and rerun; the loop works without all three:

| Setting | Effect |
|---------|--------|
| `FACTORY_LLM_THINKING_BINDING=off` | Do not send the reasoning-binding control |
| `FACTORY_LLM_SERVER_SIDE_FALLBACKS=false` | Do not request automatic fallback on refusal |
| `FACTORY_LLM_STRICT_TOOLS=false` | Do not mark tools strict (inputs are still validated) |

To authenticate, run `ant auth login` (a Claude Console account) or set `ANTHROPIC_API_KEY`.

## Known limitations

- **A call that completes but dies before it is saved is paid for and lost.** The window is the
  time between the response and one database insert.
- **Tools may run twice across a crash**, so they must be idempotent. The interrupted tool round
  is re-executed on resume.
- If a refusal fallback runs, the response is priced as one model. Fallback billing is reported
  per iteration and is not summed yet.
- Sonnet cache-write prices are derived from the documented multipliers, and Haiku is absent
  (its price depends on prompt size). Check `domain/pricing.py` before using either.
- Rate limiting is per process. A shared limit arrives with Redis in Phase 9.
- No token pre-counting; the budget cannot refuse a call it expects to be too expensive.
- Streaming is consumed whole; nothing is surfaced to a UI while a long turn runs.
- Thinking summaries are not requested, so reasoning is invisible in logs.
- The `agent_definition` table (which prompt and model performed an attempt) is deferred to
  Phase 4, when prompts exist. `llm_call` records the model and request hash meanwhile.
- Default `thinking_binding` is `drop_block`, which degrades silently; `llm_call` keeps what
  was dropped. Use `error` in CI and in `llm-check` while you shake the system out.

## Before Phase 4

Phase 4 builds the Requirement and Architect agents on this runtime and adds the first
evaluation cases (decision P7). Running them for real needs the credential above, and each
evaluation run costs money. I will propose a spending cap before running any.
