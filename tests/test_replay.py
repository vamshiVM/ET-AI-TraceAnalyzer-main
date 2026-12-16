"""Production replay: recorded tool calls re-run against the tools in a checkout.

Pins the outcome classes a PR comment reports (fixed, still failing, newly
rejected, unchanged, not replayable), that stateful in-memory tools replay in
trace order on a fresh toolset per trace, that the installed Andromeda really
reproduces the empty-todo-list bug seen in production, and that the Langfuse
loader asks only for TOOL observations with their inputs.
"""

import json

import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict

from src.data.data_models import TraceEvidence, TraceRecord
from src.replay import andromeda_tools, render_report, replay

T0 = datetime(2026, 11, 25, tzinfo=timezone.utc)


def _call(index, name, arguments, error=None, trace="trace-1"):
    return TraceRecord(
        record_id=f"{trace}-{index}", trace_id=trace, operation_type="TOOL", name=name,
        start_time=T0 + timedelta(seconds=index), status_message=error,
        severity="ERROR" if error else "DEFAULT", evidence=TraceEvidence(input=arguments),
    )


class _StrictRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    end_line: int = 100


class _IgnoringRead(BaseModel):
    path: str
    end_line: int = 100


class _LenientRead(BaseModel):
    path: str
    end_line: int = 100
    end: int | None = None


def _read_tool(schema):
    return {"read_file": StructuredTool.from_function(
        func=lambda path, end_line=100, end=None: "ok", name="read_file", description="read", args_schema=schema)}


def test_schema_replay_reports_fixed_regressed_and_unjudgeable_calls():
    calls = [
        _call(0, "read_file", {"path": "a.py", "end": 250},
              error="1 validation error for read_file\nend\n  Extra inputs are not permitted"),
        _call(1, "read_file", {"path": "b.py"}),
        _call(2, "read_file", {"path": "missing.py"}, error="FileNotFoundError: missing.py"),
        _call(3, "git_show", {"rev": "HEAD"}),
    ]
    lenient = replay(calls, lambda: _read_tool(_LenientRead))
    assert lenient["totals"] == {"fixed": 1, "still_failing": 0, "newly_rejected": 0, "unchanged": 1, "not_replayable": 1}
    # A schema that only ignores the unknown name is not a fix: the model still sent `end`.
    ignoring = replay(calls[:1], lambda: _read_tool(_IgnoringRead))
    assert ignoring["totals"]["still_failing"] == 1 and "unknown argument(s) end" in ignoring["examples"]["still_failing"][0]["now"]
    assert lenient["not_in_toolset"] == ["git_show"]
    # A stricter schema rejects nothing production accepted here, but keeps the bad call failing.
    strict = replay(calls, lambda: _read_tool(_StrictRead))
    assert strict["totals"]["still_failing"] == 1 and strict["totals"]["newly_rejected"] == 0
    regressed = replay([_call(0, "read_file", {"path": "b.py", "end": 5})], lambda: _read_tool(_StrictRead))
    assert regressed["totals"]["newly_rejected"] == 1
    report = render_report(regressed, "last 7 day(s)", "https://langfuse.example/trace/{trace_id}")
    assert "❌ **1** call(s) that succeeded in production would now fail" in report
    assert "### Newly failing (regressions)" in report and "https://langfuse.example/trace/trace-1" in report


def _todo_trace(trace):
    return [
        _call(0, "new_todos", {"todos": ["Review merge conflict resolution", "Security assessment"]}, trace=trace),
        _call(1, "mark_todo_complete", {"plan_id": "Review merge conflict resolution"},
              error="Todo Review merge conflict resolution not found.", trace=trace),
    ]


def test_installed_andromeda_reproduces_the_empty_todo_list_bug():
    if "OrderedDict()" not in andromeda_tools()["new_todos"].invoke({"todos": ["probe todo"]}):
        pytest.skip("this Andromeda release stores todos; the production bug is fixed upstream")
    report = replay(_todo_trace("trace-1"), andromeda_tools)
    assert report["tools"]["mark_todo_complete"] == {"still_failing": 1, "calls": 1}
    assert "not found" in report["examples"]["still_failing"][0]["now"]


def test_stateful_tools_replay_in_order_on_a_fresh_toolset_per_trace():
    def fixed_todo_tools():
        plan = {}

        def new_todos(todos: list[str]) -> str:
            """Record todos."""
            plan.clear()
            plan.update({title: "pending" for title in todos})
            return f"New todos recorded: {plan}"

        def mark_todo_complete(plan_id: str) -> str:
            """Complete a todo."""
            if plan_id not in plan:
                raise ValueError(f"Todo {plan_id} not found.")
            return "done"

        return {tool.__name__: StructuredTool.from_function(tool) for tool in (new_todos, mark_todo_complete)}

    calls = [*_todo_trace("trace-1"), *_todo_trace("trace-2")[1:]]  # trace-2 never created its todos
    report = replay(calls, fixed_todo_tools)
    assert report["totals"]["fixed"] == 1 and report["totals"]["still_failing"] == 1
    assert report["examples"]["still_failing"][0]["trace_id"] == "trace-2"


def test_langfuse_loader_asks_only_for_tool_calls_with_inputs():
    from src.config.settings import LangfuseSourceConfig
    from src.data.trace_sources import LangfuseTraceSource

    seen = []

    def get_many(**kwargs):
        seen.append(kwargs)
        observation = SimpleNamespace(
            id="o1", trace_id="t1", parent_observation_id=None, type="TOOL", name="read_file",
            start_time=T0, end_time=None, status_message=None, level="DEFAULT", project_id="project",
            metadata={}, input={"path": "a.py"}, output=None, environment="prod",
        )
        return SimpleNamespace(data=[observation], meta=SimpleNamespace(cursor=None))

    source = LangfuseTraceSource.__new__(LangfuseTraceSource)
    source.config = LangfuseSourceConfig(
        type="langfuse", instance_id="lf", host="https://langfuse.example", project_id="project",
        public_key_env="PK", secret_key_env="SK", environment="prod", max_retries=0,
    )
    source.instance_id = "lf"
    source._api = SimpleNamespace(observations=SimpleNamespace(get_many=get_many))
    source._gate = None
    source._api_error = source._transport_error = type("Never", (Exception,), {})
    from src.data.trace_sources import _FetchMetrics

    source._metrics = _FetchMetrics()
    records = source.tool_calls(T0 - timedelta(days=7), T0)
    assert [record.evidence.input for record in records] == [{"path": "a.py"}]
    filters = json.loads(seen[0]["filter"])
    assert seen[0]["fields"] == "core,basic,io"
    assert {"type": "stringOptions", "column": "type", "operator": "any of", "value": ["TOOL"]} in filters
    assert {"type": "string", "column": "environment", "operator": "=", "value": "prod"} in filters


def test_the_demo_fix_turns_the_reproduced_todo_failures_into_fixes():
    from demo.fixed_todo_tools import tools as fixed_tools

    calls = [*_todo_trace("trace-1"), _call(2, "mark_todo_complete", {"plan_id": "2"}, error="Todo 2 not found.")]
    assert replay(calls, andromeda_tools)["totals"]["still_failing"] == 2
    assert replay(calls, fixed_tools)["totals"] == {
        "fixed": 2, "still_failing": 0, "newly_rejected": 0, "unchanged": 1, "not_replayable": 0}


def test_secret_arguments_are_masked_in_reports():
    calls = [_call(0, "read_file", {"path": "b.py", "end": 5, "api_key": "sk-live-very-secret-value"})]
    report = replay(calls, lambda: _read_tool(_StrictRead))
    assert "very-secret" not in json.dumps(report) and "<REDACTED>" in report["examples"]["newly_rejected"][0]["arguments"]
