"""Replays last week's recorded production tool calls against the tools in this checkout.

Run in a pull request's CI (after installing the PR's code), it answers "what would
this change have done to production?" without calling a model:

- Every recorded tool call's arguments are validated against the tool's argument
  schema as the PR defines it. A call production rejected with a validation error
  that now passes is fixed; a call production accepted that is now rejected is a
  regression.
- Tools that are safe to run in memory (the todo tools by default) are executed for
  real, in each trace's recorded order, on a fresh toolset per trace, so stateful
  bugs replay too: production's "Todo X not found" either reproduces or disappears.
- Other execution failures (a missing file, a network error) cannot be judged without
  the original environment and are counted as not replayable, never as fixed.

Recorded calls come from the project's Langfuse source (load_recorded_calls). Tools
come from a provider, `module:function` returning {name: LangChain tool};
andromeda_tools builds the Andromeda framework's tools in a sandbox. render_report
writes the markdown a CI job posts on the PR.

    python -m src.replay --project github-agent --days 7 --out replay.md
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import sys
import tempfile
import types
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from src.data.attribution import mask_secrets
from src.data.data_models import TraceRecord
from src.data.tracing import normalize_status_message, redact_sensitive_text

logger = logging.getLogger(__name__)

# In-memory tools with no side effects outside the toolset; everything else is only validated.
DEFAULT_EXECUTABLE = frozenset({"new_todos", "get_todos", "mark_todo_complete"})
_VALIDATION = ("validation error", "Extra inputs are not permitted", "Field required")


@lru_cache(maxsize=1)
def _andromeda_filesystem_tools() -> dict[str, Any]:
    # Only validated, never executed, so one sandbox directory serves every trace.
    from andromeda.tools.filesystem import make_filesystem_tools

    return dict(make_filesystem_tools([tempfile.mkdtemp(prefix="replay-")]))


def andromeda_tools() -> dict[str, Any]:
    """A fresh set of the Andromeda framework's tools: todo tools with their own empty
    plan, plus the filesystem tools. Built from whatever Andromeda is installed, so a PR
    job that installs the PR's Andromeda replays against the PR."""

    from andromeda.core.supervisor import Supervisor

    supervisor = types.SimpleNamespace(plan=OrderedDict(), debug=0, allow_async_tasks=False)
    supervisor.extract_plan = types.MethodType(Supervisor.extract_plan, supervisor)
    tools = {tool.name: tool for tool in Supervisor.make_supervisor_tools(supervisor, [], required_plan=True)}
    tools.update(_andromeda_filesystem_tools())
    return tools


def load_provider(spec: str) -> Callable[[], dict[str, Any]]:
    module, _, function = spec.partition(":")
    if not module or not function:
        raise ValueError(f"tool provider must be module:function, got {spec!r}")
    return getattr(importlib.import_module(module), function)


def _arguments(record: TraceRecord) -> Any:
    payload = record.evidence.input if record.evidence else None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    return payload if isinstance(payload, dict) else None


def _validation_failure(message: str) -> bool:
    return any(marker in message for marker in _VALIDATION)


def bad_arguments(tool: Any, arguments: dict[str, Any]) -> str | None:
    """Why these arguments are wrong for the tool, or None. Unknown names count even when
    the installed schema silently ignores them: production may run a stricter version,
    and an ignored argument (`end` for `end_line`) is still the model asking for the
    wrong thing."""

    schema = getattr(tool, "args_schema", None)
    fields = set(getattr(schema, "model_fields", {}) or {})
    unknown = sorted(set(arguments) - fields) if fields else []
    if unknown:
        return f"unknown argument(s) {', '.join(unknown)}"
    try:
        if schema is not None and hasattr(schema, "model_validate"):
            schema.model_validate(arguments)
    except Exception as error:  # pydantic.ValidationError, or a schema that raises its own
        return str(error)
    return None


def _execute(tool: Any, arguments: dict[str, Any]) -> str | None:
    try:
        result = tool.invoke(arguments)
    except Exception as error:
        return str(error) or type(error).__name__
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return None


def replay(
    calls: Iterable[TraceRecord],
    toolset: Callable[[], dict[str, Any]],
    executable: frozenset[str] = DEFAULT_EXECUTABLE,
) -> dict[str, Any]:
    """Classify every recorded call as fixed, still failing, newly rejected, unchanged or not replayable."""

    by_trace: dict[str, list[TraceRecord]] = defaultdict(list)
    for call in calls:
        by_trace[call.trace_id].append(call)
    tools_table: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unknown: set[str] = set()
    total = 0
    for trace_id, trace_calls in sorted(by_trace.items()):
        tools = toolset()
        for call in sorted(trace_calls, key=lambda record: (record.start_time, record.record_id)):
            tool = tools.get(call.name or "")
            arguments = _arguments(call)
            if tool is None or arguments is None:
                unknown.add(call.name or "<none>")
                continue
            total += 1
            recorded = (call.status_message or "error") if call.severity == "ERROR" else None
            executed = call.name in executable
            now = _execute(tool, arguments) if executed else bad_arguments(tool, arguments)
            if recorded and now:
                outcome = "still_failing"
            elif recorded and (executed or _validation_failure(recorded)):
                outcome = "fixed"
            elif recorded:
                outcome = "not_replayable"
            elif now:
                outcome = "newly_rejected"
            else:
                outcome = "unchanged"
            tools_table[call.name][outcome] += 1
            tools_table[call.name]["calls"] += 1
            if outcome in ("fixed", "newly_rejected", "still_failing") and len(examples[outcome]) < 5:
                examples[outcome].append({
                    "tool": call.name,
                    "trace_id": trace_id,
                    "record_id": call.record_id,
                    "arguments": redact_sensitive_text(json.dumps(mask_secrets(arguments), default=str))[:200],
                    "recorded": normalize_status_message(recorded or "") or None,
                    "now": normalize_status_message(now or "") or None,
                })
    totals = {key: sum(row.get(key, 0) for row in tools_table.values())
              for key in ("fixed", "still_failing", "newly_rejected", "unchanged", "not_replayable")}
    return {
        "calls": total,
        "traces": len(by_trace),
        "totals": totals,
        "tools": {name: dict(row) for name, row in sorted(tools_table.items())},
        "examples": dict(examples),
        "not_in_toolset": sorted(unknown),
    }


def render_report(report: dict[str, Any], window: str, trace_url: str | None = None) -> str:
    """Markdown for a PR comment."""

    totals = report["totals"]
    lines = [
        "## Production replay",
        "",
        f"Replayed **{report['calls']:,}** recorded tool calls from **{report['traces']}** production "
        f"traces ({window}) against this change.",
        "",
        f"- ✅ **{totals['fixed']}** call(s) that failed in production would succeed",
        f"- ❌ **{totals['newly_rejected']}** call(s) that succeeded in production would now fail",
        f"- ⏸️ **{totals['still_failing']}** still fail · {totals['unchanged']} unchanged · "
        f"{totals['not_replayable']} failed for reasons replay cannot judge",
        "",
        "| Tool | Calls | Fixed | Still failing | Newly failing |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, row in report["tools"].items():
        if row.get("fixed") or row.get("still_failing") or row.get("newly_rejected"):
            lines.append(
                f"| `{name}` | {row.get('calls', 0)} | {row.get('fixed', 0)} | "
                f"{row.get('still_failing', 0)} | {row.get('newly_rejected', 0)} |"
            )
    for outcome, heading in (("newly_rejected", "Newly failing (regressions)"), ("fixed", "Fixed"),
                             ("still_failing", "Still failing")):
        items = report["examples"].get(outcome) or []
        if not items:
            continue
        lines += ["", f"### {heading}", ""]
        for item in items:
            where = item["trace_id"][:12]
            if trace_url:
                where = f"[{where}]({trace_url.format(trace_id=item['trace_id'])})"
            detail = item["now"] if outcome != "fixed" else item["recorded"]
            lines.append(f"- `{item['tool']}` {where}: `{item['arguments'][:120]}` → {detail or 'ok'}")
    if report["not_in_toolset"]:
        lines += ["", "Not replayed (no tool definition in this checkout): "
                  + ", ".join(f"`{name}`" for name in report["not_in_toolset"][:15])]
    return "\n".join(lines) + "\n"


def load_recorded_calls(source: Any, from_time: datetime, to_time: datetime) -> list[TraceRecord]:
    """Every TOOL call with its arguments in the window, from the project's trace source."""

    loader = getattr(source, "tool_calls", None)
    if loader is None:
        raise ValueError(f"{type(source).__name__} cannot list recorded tool calls; only Langfuse is supported")
    return loader(from_time, to_time)


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    from src.config.settings import DEFAULT_CONFIG, PROJECT_ROOT, MultiProjectSettings
    from src.data.trace_sources import create_trace_source

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", required=True, help="project key in the triage config")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--days", type=float, default=7)
    parser.add_argument("--tools", default="src.replay:andromeda_tools", help="tool provider, module:function")
    parser.add_argument("--execute", default=",".join(sorted(DEFAULT_EXECUTABLE)),
                        help="comma-separated tools safe to run in memory")
    parser.add_argument("--out", type=Path, help="write the markdown report here")
    parser.add_argument("--json", type=Path, help="write the raw report here")
    parser.add_argument("--fail-on-regression", action="store_true",
                        help="exit 1 when a call production accepted would now fail")
    args = parser.parse_args(argv)
    load_dotenv(Path(PROJECT_ROOT) / "src" / ".env")
    settings = MultiProjectSettings.from_toml(args.config, selected_projects={args.project})
    project = settings.projects[0]
    source = create_trace_source(project.telemetry_source)
    to_time = datetime.now(timezone.utc)
    from_time = to_time - timedelta(days=args.days)
    try:
        calls = load_recorded_calls(source, from_time, to_time)
        trace_url = source.trace_reference("{trace_id}").url
    finally:
        source.close()
    report = replay(calls, load_provider(args.tools), frozenset(filter(None, args.execute.split(","))))
    markdown = render_report(report, f"last {args.days:g} day(s)", trace_url)
    if args.out:
        args.out.write_text(markdown)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))
    sys.stdout.write(markdown)
    return 1 if args.fail_on_regression and report["totals"]["newly_rejected"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
