"""Proves a tool-description fix on the exact production moments the model got the tool wrong.

When the agent's model calls a framework tool with wrong arguments (`end` instead of
`end_line` for read_file), the fix belongs in the tool's description, not in a
workaround. This module turns that into a measured change:

1. load_failure_contexts finds recent validation errors for one tool in Langfuse and,
   for each, the model call that produced the bad arguments, with the full message
   history it saw.
2. propose_description asks a model for a clearer description from the current one,
   the schema and the bad calls, unless a human-written candidate is given.
3. evaluate replays every recorded context against the model several times with the
   current description and with the candidate, and counts how often the model calls
   the tool with arguments the schema does not accept (unknown names count even when
   a lenient schema ignores them).
4. render_report writes the evidence as a PR description for the framework repository,
   with the source location of the description to edit.

Replays reuse the production message history; tools other than the target keep the
definitions the provider supplies (src.replay.andromeda_tools by default), and tools
the history mentions but the provider lacks get a permissive stub so the conversation
stays valid. The model endpoint is OpenAI-compatible, read from OPENAI_BASE_URL and
OPENAI_API_KEY like the GithubAgent's litellm client.

    python -m src.tool_descriptions --project github-agent --tool read_file --out pr.md
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from src.data.attribution import mask_secrets
from src.data.data_models import TraceRecord
from src.data.error_cost import agent_scopes
from src.data.tracing import redact_sensitive_text
from src.replay import bad_arguments

logger = logging.getLogger(__name__)

# (messages, tools) -> the assistant message the model returned, in OpenAI chat format.
Complete = Callable[[list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]]

_ROLES = {"system": "system", "human": "user", "ai": "assistant", "tool": "tool"}


def _literal(value: Any) -> Any:
    """Langfuse stores some LangChain fields as Python reprs ("[{'name': ...}]")."""

    if isinstance(value, str) and value[:1] in "[{":
        try:
            return ast.literal_eval(value)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            try:
                return json.loads(value)
            except ValueError:
                return value
    return value


def to_openai_messages(messages: Any) -> list[dict[str, Any]]:
    """Recorded LangChain message dicts -> OpenAI chat messages."""

    converted = []
    for message in _literal(messages) or []:
        if not isinstance(message, dict):
            continue
        role = _ROLES.get(message.get("type") or message.get("role") or "")
        if role is None:
            continue
        content = message.get("content")
        out: dict[str, Any] = {"role": role, "content": content if isinstance(content, str) else json.dumps(content)}
        if role == "assistant":
            calls = _literal(message.get("tool_calls")) or []
            if isinstance(calls, list) and calls:
                out["tool_calls"] = [
                    {
                        "id": call.get("id") or f"call_{index}",
                        "type": "function",
                        "function": {"name": call.get("name"), "arguments": json.dumps(call.get("args") or {})},
                    }
                    for index, call in enumerate(calls)
                    if isinstance(call, dict)
                ]
        if role == "tool":
            out["tool_call_id"] = message.get("tool_call_id") or ""
        converted.append(out)
    return converted


def tool_schema(tool: Any, description: str | None = None) -> dict[str, Any]:
    """OpenAI function definition for a LangChain tool, optionally with a new description."""

    from langchain_core.utils.function_calling import convert_to_openai_tool

    definition = convert_to_openai_tool(tool)
    if description is not None:
        definition["function"]["description"] = description
    return definition


def _stub(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": f"{name} tool.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": True},
    }}


def toolset_for(messages: list[dict[str, Any]], tools: dict[str, Any], target: str, description: str | None):
    """Definitions the replay offers: the target (with the description under test), every
    provider tool, and stubs for tools the history used that the provider lacks."""

    definitions = {name: tool_schema(tool, description if name == target else None) for name, tool in tools.items()}
    for message in messages:
        for call in message.get("tool_calls", []):
            name = call["function"]["name"]
            if name and name not in definitions:
                definitions[name] = _stub(name)
    return list(definitions.values())


def _target_calls(message: dict[str, Any], target: str) -> list[dict[str, Any]]:
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        if function.get("name") != target:
            continue
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except ValueError:
            arguments = None
        calls.append(arguments if isinstance(arguments, dict) else {"__unparsable__": function.get("arguments")})
    return calls


def evaluate(
    contexts: list[list[dict[str, Any]]],
    tools: dict[str, Any],
    target: str,
    description: str | None,
    complete: Complete,
    samples: int,
) -> dict[str, Any]:
    """Replay every context `samples` times; count target calls and how many were wrong."""

    tool = tools[target]
    calls = wrong = failed = 0
    examples: list[str] = []
    for messages in contexts:
        definitions = toolset_for(messages, tools, target, description)
        for _ in range(samples):
            try:
                reply = complete(messages, definitions)
            except Exception as error:
                failed += 1
                logger.warning("tool_description_replay_failed", extra={"error": str(error)[:200]})
                continue
            for arguments in _target_calls(reply, target):
                calls += 1
                reason = bad_arguments(tool, arguments)
                if reason:
                    wrong += 1
                    if len(examples) < 3:
                        examples.append(f"{redact_sensitive_text(json.dumps(mask_secrets(arguments)))[:160]} → {reason}")
    return {"calls": calls, "wrong": wrong, "failed_requests": failed, "examples": examples}


_REWRITE_PROMPT = """You maintain the description of a tool that an LLM agent calls.
The agent keeps calling it with wrong arguments. Rewrite the description so a model
reading only the description and the JSON schema calls it correctly. Keep it short,
name every argument exactly as the schema does, and say explicitly which names are
NOT accepted when the bad calls below used them. Return only the new description.

Tool: {name}
Current description:
{description}

JSON schema of the arguments:
{schema}

Recent bad calls from production and the error each one got:
{bad_calls}
"""


def propose_description(tool: Any, bad_calls: list[str], complete: Complete) -> str:
    definition = tool_schema(tool)["function"]
    prompt = _REWRITE_PROMPT.format(
        name=definition["name"],
        description=definition.get("description", ""),
        schema=json.dumps(definition.get("parameters", {}), indent=2),
        bad_calls="\n".join(f"- {call}" for call in bad_calls[:10]) or "- (none recorded)",
    )
    reply = complete([{"role": "user", "content": prompt}], [])
    text = (reply.get("content") or "").strip()
    if not text:
        raise ValueError("the rewrite model returned an empty description")
    return text


def description_location(tool: Any) -> str | None:
    """file:line of the function that defines the tool, where its description lives."""

    function = getattr(tool, "func", None) or getattr(tool, "coroutine", None)
    try:
        path = inspect.getsourcefile(function)
        line = inspect.getsourcelines(function)[1]
    except (TypeError, OSError):
        return None
    marker = "site-packages/"
    return f"{path.split(marker, 1)[-1]}:{line}" if path else None


def _rate(result: dict[str, Any]) -> str:
    if not result["calls"]:
        return "no calls"
    return f"{result['wrong']}/{result['calls']} wrong ({100 * result['wrong'] / result['calls']:.0f}%)"


def render_report(
    target: str,
    tool: Any,
    current: str,
    candidate: str,
    before: dict[str, Any],
    after: dict[str, Any],
    contexts: int,
    samples: int,
    model: str,
    production_errors: list[str],
) -> str:
    location = description_location(tool)
    lines = [
        f"## Clarify the `{target}` tool description",
        "",
        f"The agent's model called `{target}` with wrong arguments in production. This change rewrites the "
        "description and proves the effect on the exact production contexts where it happened: each recorded "
        f"message history was replayed {samples} time(s) against `{model}` with each description.",
        "",
        "| Description | Calls to the tool | Wrong arguments |",
        "|---|---:|---:|",
        f"| Current | {before['calls']} | {_rate(before)} |",
        f"| Proposed | {after['calls']} | {_rate(after)} |",
        "",
        f"{contexts} production context(s) · {contexts * samples} replay(s) per description"
        + (f" · {before['failed_requests'] + after['failed_requests']} request(s) failed" if
           before["failed_requests"] or after["failed_requests"] else ""),
    ]
    if location:
        lines += ["", f"Edit the description at `{location}`."]
    lines += ["", "### Proposed description", "", "```text", candidate.strip(), "```",
              "", "<details><summary>Current description</summary>", "", "```text", current.strip(), "```", "", "</details>"]
    if production_errors:
        lines += ["", "### Production errors this addresses", ""]
        lines += [f"- `{redact_sensitive_text(error)[:200]}`" for error in production_errors[:5]]
    if before["examples"]:
        lines += ["", "### Wrong calls in replay with the current description", ""]
        lines += [f"- `{example}`" for example in before["examples"]]
    if after["examples"]:
        lines += ["", "### Wrong calls that remain with the proposed description", ""]
        lines += [f"- `{example}`" for example in after["examples"]]
    return "\n".join(lines) + "\n"


def load_failure_contexts(source: Any, target: str, from_time: datetime, to_time: datetime, limit: int):
    """(message history, production error) for up to `limit` recent wrong-argument calls."""

    errors = [
        record for record in source.tool_errors(target, from_time, to_time)
        if any(marker in (record.status_message or "") for marker in ("validation error", "Extra inputs"))
    ][-limit:]
    generations: list[TraceRecord] = []
    messages_for: list[str] = []
    for error in errors:
        trace = source._load_trace(error.trace_id)
        scopes = agent_scopes(trace)
        scope = scopes.get(error.record_id)
        # The model call that produced the bad arguments: the same agent's last call before it.
        earlier = [
            record for record in trace
            if record.start_time <= error.start_time and record.operation_type == "GENERATION"
            and scopes.get(record.record_id) == scope
        ]
        # Parallel bad calls from one model call share its context; replay it once.
        if earlier and earlier[-1].record_id not in {generation.record_id for generation in generations}:
            generations.append(earlier[-1])
            messages_for.append(error.status_message or "")
    evidence, _ = source.hydrate_evidence(generations) if generations else ({}, [])
    contexts = []
    for generation, error_text in zip(generations, messages_for):
        payload = evidence.get(generation.record_id)
        # Replay only a context whose recorded reply really called the target tool.
        if payload is None or f"'{target}'" not in str(payload.output) and f'"{target}"' not in str(payload.output):
            continue
        messages = to_openai_messages(payload.input)
        if messages:
            contexts.append((messages, error_text))
    return contexts


def openai_complete(base_url: str, api_key: str, model: str, temperature: float, timeout: float = 600) -> Complete:
    import httpx

    def complete(messages, tools):
        body = {"model": model, "messages": messages, "temperature": temperature}
        if tools:
            body["tools"] = tools
        response = httpx.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]

    return complete


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    from src.config.settings import DEFAULT_CONFIG, PROJECT_ROOT, MultiProjectSettings
    from src.data.trace_sources import create_trace_source
    from src.replay import load_provider

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--tool", required=True, help="tool whose description to fix, e.g. read_file")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--days", type=float, default=7)
    parser.add_argument("--contexts", type=int, default=5, help="production contexts to replay")
    parser.add_argument("--samples", type=int, default=4, help="replays per context and description")
    parser.add_argument("--tools", default="src.replay:andromeda_tools", help="tool provider, module:function")
    parser.add_argument("--candidate", type=Path, help="use this description instead of generating one")
    parser.add_argument("--model", default=os.environ.get("REPLAY_MODEL", "qwen3.6:27b"))
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL"))
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    load_dotenv(Path(PROJECT_ROOT) / "src" / ".env")
    if not args.base_url:
        parser.error("set --base-url or OPENAI_BASE_URL to the agent model's OpenAI-compatible endpoint")
    tools = load_provider(args.tools)()
    if args.tool not in tools:
        parser.error(f"the tool provider has no tool named {args.tool!r}")
    settings = MultiProjectSettings.from_toml(args.config, selected_projects={args.project})
    source = create_trace_source(settings.projects[0].telemetry_source)
    to_time = datetime.now(timezone.utc)
    try:
        recorded = load_failure_contexts(source, args.tool, to_time - timedelta(days=args.days), to_time, args.contexts)
    finally:
        source.close()
    if not recorded:
        sys.stdout.write(f"No wrong-argument calls to {args.tool} in the last {args.days:g} day(s); nothing to prove.\n")
        return 0
    complete = openai_complete(args.base_url, os.environ.get(args.api_key_env, ""), args.model, args.temperature)
    target = tools[args.tool]
    current = tool_schema(target)["function"].get("description", "")
    contexts = [messages for messages, _ in recorded]
    errors = [error for _, error in recorded]
    candidate = args.candidate.read_text() if args.candidate else propose_description(target, errors, complete)
    before = evaluate(contexts, tools, args.tool, None, complete, args.samples)
    after = evaluate(contexts, tools, args.tool, candidate, complete, args.samples)
    report = render_report(args.tool, target, current, candidate, before, after,
                           len(contexts), args.samples, args.model, errors)
    if args.out:
        args.out.write_text(report)
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
