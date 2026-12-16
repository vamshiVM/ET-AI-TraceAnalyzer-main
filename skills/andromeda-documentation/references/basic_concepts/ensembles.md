# Ensembles

`Ensemble` is a focused multi-agent pattern for answering one request through
several independent agents.

Use an ensemble when independent approaches are valuable: research questions,
technical design comparisons, analysis with competing hypotheses, etc.

Here's how they work:

## Pipeline

An ensemble run has four stages:

1. The planner creates between `min_agents` and `max_agents` self-contained
   briefs with deliberately different angles.
2. A worker runs for each brief, at most `max_concurrent_agents` at a time. A
   worker failure is recorded as a failed candidate and does not stop the other
   workers.
3. When `verification=True` (the default), the verifier reviews successful
   candidates together. A candidate's response marked `unreliable` gets feedback for up to three rounds of argument.
   Candidates still marked unreliable after this are excluded from synthesis.
4. The synthesizer receives the remaining candidates and the verification
   report, and returns the final text answer.

The run fails when the planner cannot produce a plan within the configured
worker bounds, every worker fails, the verifier excludes every candidate, or
the synthesizer returns no answer.

![A planner writes one brief per worker, the workers run concurrently in isolation, a verifier cross-examines their candidates and sends unreliable ones back for revision, and a synthesizer merges the survivors into one answer.](/_static/diagrams/concepts/ensemble-pipeline.svg)

## Minimal Ensemble

Create `Ensemble` directly from an `EnsembleConfig`. The planner and
verifier use structured output, so choose models that support the agent's
tool-based structured-output flow. Search is opt-in.

```python
from andromeda import HumanMessage
from andromeda.config import EnsembleConfig, ModelConfig
from andromeda.core import Ensemble

planner_model = ModelConfig(name="qwen3.8:27b", provider="litellm")
worker_model = ModelConfig(name="gpt-5.6-luna", provider="litellm")

ensemble = Ensemble(
   EnsembleConfig(
      planner_model=planner_model,
      worker_model=worker_model,
   )
)

messages = ensemble.invoke(
    [
        HumanMessage(
            content="Our commercial auto book has run above a 105% combined "
            "ratio for three years while premium grew 20% a year. Identify "
            "the most likely drivers and the order in which to address them."
        )
    ]
)
print(messages[-1].content)
```

## Models and Worker Tools

`planner_model` and `worker_model` are required. `verifier_model` and
`synthesizer_model` default to `planner_model`; set them when you believe those stages
need a different capability, cost profile, or provider. Our recommended setup is to have a smarter model set for planner/verifier/synthesizer, while setting the worker as a less-capable model. This allows the ensemble to efficiently leverage the strengths/performance of the different models at different stages by having a less-capable model do most of the grunt work.
Workers receive the tools supplied in `worker_tools`. With `web_search=True`
they also receive the built-in `web_search`, `news_search`, and
`search_historical` tools. Install the Tavily extra and set `TAVILY_API_KEY`
before starting the process:

```bash
python -m pip install "andromeda[tavily]"
export TAVILY_API_KEY="your_tavily_key"
```

The default is `web_search=False`, so workers otherwise use only supplied
tools or model knowledge.

```python
ensemble = Ensemble(
    EnsembleConfig(
        name="product_research",
        planner_model=ModelConfig(
            provider="litellm", name="openai/qwen3.6:27b"
        ),
        worker_model=ModelConfig(
            provider="litellm", name="openai/qwen3.6:27b"
        ),
        web_search=False,
        max_agents=4,
    )
)
```

## Verification and Revision

The verifier reviews every worker response and returns a report with a verdict per worker.
Each worker it marks `unreliable` is then handed the objection.

Because it is a conversation, the worker may object to the verifier's judgment. The worker will fix what the verifier gets right and/or argue where it believes the verifier is wrong.

When responding to a worker objection, the verifier may change its verdict when a worker argues it, or the verifier may object to the worker response again. This loop runs at most three times. When this limit is reached, the workers with remaining `unreliable` verdicts
are excluded from synthesis.

Set `verification=False` to skip the verifier entirely.

## Configuration Reference

`EnsembleConfig` accepts the following operational settings:

- **`name`**: Name used for the underlying workflow and traces. Defaults to `"ensemble"`.
- **`planner_model` / `worker_model`**: Required `ModelConfig` instances for decomposition and worker execution.
- **`verifier_model` / `synthesizer_model`**: Optional `ModelConfig` overrides. Each defaults to `planner_model`.
- **`worker_tools`**: Extra LangChain tools supplied to every worker.
- **`web_search`**: Add Andromeda's built-in web-search tools to workers. Install
  `andromeda[tavily]` and set `TAVILY_API_KEY` before enabling it.
  Defaults to `False`.
- **`min_agents` / `max_agents`**: Inclusive worker-count bounds. `min_agents` must be at least one and no
  greater than `max_agents`. Defaults: 2 and 20.
- **`max_concurrent_agents`**: Ceiling on how many worker agents run at once, in both the initial fan-out
  and the revision rounds. The briefs are dealt into this many parallel lanes,
  each working through its own briefs in turn, so raising `max_agents` adds
  depth rather than peak provider load. Defaults to 8.
- **`planner_retries`**: How many times the planner is re-prompted when its plan falls outside
  `[min_agents, max_agents]` before the run fails. Defaults to 3.
- **`verification`**: Run the verifier before synthesis. Defaults to `True`. When disabled, all
  successful worker answers are given directly to the synthesizer.
- **`recursion_limit`**: Step budget for every underlying agent, matching `AgentConfig.recursion_limit`.
  Tool-using workers are the stage that needs headroom; the planner, verifier,
  and synthesizer have no tools, but they do retry when a model returns no
  parseable structured output, and each retry spends from the same budget.
  Defaults to 250.
- **`checkpointer`**: LangGraph persistence for the ensemble workflow. Pass a `thread_id` to an entry point to resume a checkpointed run.
- **`debug`**: Debug level forwarded to the planner, workers, verifier, and synthesizer.
  One of 0, 1, 2, or 3, matching `AgentConfig.debug`. At level 2 the
  ensemble's own entry points are traced as well.

Unknown keys are rejected, so a misspelled setting fails validation instead of
being silently ignored.

## Loading From a File

Like the other configuration models, `EnsembleConfig` loads from JSON or YAML.
Environment references are interpolated and `worker_tools` entries are
resolved by name through the toolkit:

```yaml
name: research
planner_model:
  name: ${PLANNER_MODEL}
  provider: openai
worker_model:
  name: gpt-4o
  provider: openai
worker_tools:
  - web_search
max_agents: 4
```

```python
from andromeda.config import EnsembleConfig
from andromeda.core import Ensemble

ensemble = Ensemble(EnsembleConfig.load_from_file("ensemble.yaml"))
```

## Async and Streaming Execution

Use `ainvoke` in async applications.

```python
import asyncio

async def main() -> None:
    messages = await ensemble.ainvoke(
        [
            HumanMessage(
                content="Recommend a laptop under $4,000 USD with at least "
                "64-128GB of VRAM, or at least 96GB of unified/shared "
                "memory, suitable for running large models locally. Name "
                "specific models with current configurations and prices."
            )
        ]
    )
    print(messages[-1].content)

asyncio.run(main())
```

Use `stream` or `astream` when you need workflow-state updates rather than
only the final answer. The final chunk contains `final_answer`.

```python
for state in ensemble.stream(
    [HumanMessage(content="Quota share or excess-of-loss for this cat-exposed property book?")]
):
    if "final_answer" in state:
        print(state["final_answer"])
```

`stream` accepts `"values"` (the default), `"updates"`, and `"messages"`.
`astream` additionally accepts `"events"`, `"tasks"`, and `"checkpoints"`;
`"events"` is async-only because the synchronous graph has no event stream to
draw from.

`astream_with_structured_events` yields the same normalized `reasoning_chunk`,
`response_chunk`, `tool_call`, `tool_result`, and `response_end` events as
`Agent`. Every stage runs inside the ensemble workflow, so the events span all
of them and each chunk's `agent` field names the stage it came from.

## Streamed State

Each chunk is the accumulated `EnsembleState` after a completed stage, not a
per-stage delta, so later chunks still carry the keys earlier stages filled in.
A key is absent or empty until its stage runs, which is what makes the stream
usable for progress reporting:

### `EnsembleState` keys

| Key | Meaning |
| --- | --- |
| `ensemble_input` | The request, read from the last of the input messages. Present in every chunk. |
| `agent_briefs` | The planner's briefs, each with `angle` and `prompt`. Populated once planning succeeds; its length is the worker count for this run. |
| `agent_results` | One entry per worker, each with `angle`, `prompt`, `status`, `response`, and `history`. Filled in when the parallel fan-out step completes, in lane completion order. `status` is `"ok"`, `"failed"` when the worker raised or returned nothing, or `"unreliable"` for a candidate the verifier excluded, in which case `response` holds the error or the verifier's justification instead of an answer. `history` is that worker's full conversation as `BaseMessage` objects, tool calls and results included. |
| `revised_results` | Post-revision copies of `agent_results`. Present **only** when a revision actually replaced a candidate's answer; synthesis prefers these over `agent_results`. |
| `verification` | The verifier's report: `reviews`, `agreements`, and `conflicts`. Empty when `verification=False` or fewer than two candidates succeeded, since there is then nothing to cross-examine. |
| `final_answer` | The synthesized answer. Present only in the last chunk. |
| `runnable_config` | The per-run runnable config, present only when `config=` was passed to the entry point. Forwarded to every stage's agent. |

A default run with verification enabled therefore yields five chunks: the
initial state, then one each after planning, the worker fan-out, verification,
and synthesis. Disabling `verification` removes the verification chunk.

```python
for state in ensemble.stream(
    [HumanMessage(content="Quota share or excess-of-loss for this cat-exposed property book?")]
):
    if briefs := state.get("agent_briefs"):
        print(f"planned {len(briefs)} workers")
    if results := state.get("agent_results"):
        done = sum(r["status"] == "ok" for r in results)
        print(f"{done}/{len(results)} workers succeeded")
    if answer := state.get("final_answer"):
        print(answer)
```

## Reliability and Cost Boundaries

`max_agents` limits total cost - every planned worker is one model call -
while `max_concurrent_agents` limits peak load, since the briefs are dealt
into that many parallel lanes. Revision rounds add worker calls only for
candidates the verifier rejects, under the same concurrency ceiling. Keep the
worker count and revision count small for low-latency or cost-sensitive
requests.

Candidate order reflects parallel completion order, not the planner's brief
order. Treat worker answers as independent evidence rather than a stable
ordered list. The synthesizer is responsible for producing the user-facing
answer; use `stream` if an application needs the intermediate state.
