"""Root-cause attribution: the step that caused a failure, not the step that crashed.

The main fixture mirrors a real GithubAgent trace: new_todos rejected dict items,
the retry with strings "succeeded" but recorded nothing (OrderedDict()), and every
later mark_todo_complete failed with "Todo ... not found". The tests pin that the
chain points at the silent failure, that healthy producers and coincidental values
are not blamed, that a cause and its fallout land in one group, that the chain is
appended to the filed issue, and that attribution failures never fail the run.
"""

import json
from datetime import datetime, timedelta, timezone

from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver

from src.data.attribution import attribute_episode, attribute_failure, render_root_cause, root_cause_sections
from src.data.data_models import TraceEvidence, TraceRecord, TraceReference
from src.data.trace_sources import TraceQuery
from src.data.tracing import merge_groups_sharing_a_cause, run_tracing_pipeline, serialize_episode
from src.tools.tool import KnowledgeBaseStore, TriageToolRuntime

T0 = datetime(2026, 11, 25, tzinfo=timezone.utc)
TITLES = ["Review merge conflict resolution", "Delegate: storage and persistence changes"]


def _record(index, name, kind="TOOL", *, error=None, input=None, output=None, trace="trace-1"):
    return TraceRecord(
        record_id=f"{trace}-{index}",
        trace_id=trace,
        operation_type=kind,
        name=name,
        start_time=T0 + timedelta(seconds=index),
        status_message=error,
        status_code="ERROR" if error else "UNSET",
        severity="ERROR" if error else "DEFAULT",
        environment="prod",
        evidence=TraceEvidence(input=input, output=output),
    )


def _todo_trace(retry_output="New todos recorded: OrderedDict()", trace="trace-1"):
    records = [
        _record(0, "agent", "SPAN", trace=trace),
        _record(1, "ChatOpenAI", "GENERATION", trace=trace),
        _record(2, "new_todos", error="2 validation errors for new_todos\ntodos.0\n  Input should be a valid string",
                input={"todos": [{"item": f"{TITLES[0]} (runtime core)", "status": "in_progress"}]},
                output={"error": "2 validation errors"}, trace=trace),
        _record(3, "new_todos", input={"todos": TITLES},
                output={"content": retry_output, "type": "tool", "status": "success"}, trace=trace),
        _record(4, "read_file", input={"path": "/workspace/repo/src/app.py"},
                output={"content": "def main(): ...", "status": "success"}, trace=trace),
    ]
    for offset, title in enumerate(TITLES):
        records.append(_record(5 + offset, "mark_todo_complete", error=f"Todo {title} not found.",
                               input={"plan_id": title}, output={"error": f"Todo {title} not found."}, trace=trace))
    return records


def test_fallout_points_at_the_step_that_silently_recorded_nothing():
    trace = _todo_trace()
    root_cause = attribute_episode(trace[5:], trace)
    assert root_cause["kind"] == "silent_failure"
    assert root_cause["decisive"]["position"] == 3 and root_cause["decisive"]["name"] == "new_todos"
    assert [attempt["position"] for attempt in root_cause["attempts"]] == [2]
    assert root_cause["fallout"] == {"name": "mark_todo_complete", "positions": [5, 6], "explained": 2, "examined": 2}
    section = render_root_cause(root_cause, "https://langfuse.example/trace/trace-1")
    assert "step 4 `new_todos` reported success but returned an empty result: `New todos recorded: OrderedDict()`" in section
    assert "step 3 `new_todos` failed: `2 validation errors for new_todos todos.0 Input should be a valid string`" in section
    assert "steps 6–7 `mark_todo_complete`" in section and "2 of 2 sampled failures" in section
    assert "[`new_todos` at step 4 of 7](https://langfuse.example/trace/trace-1)" in section


def test_a_healthy_producer_or_a_coincidental_value_is_not_blamed():
    healthy = _todo_trace(retry_output="New todos recorded: OrderedDict([(1, 'Review merge conflict resolution')])")
    assert attribute_episode(healthy[5:], healthy) is None
    # Short values ("main", "true") match by chance and are never followed.
    trace = [
        _record(0, "git_branch", input={"name": "main"}, output={"content": ""}),
        _record(1, "git_checkout", error="pathspec did not match", input={"ref": "main"}),
    ]
    assert attribute_failure(trace[1], trace) is None


def test_an_upstream_error_is_decisive_and_unhydrated_steps_are_not_called_silent():
    trace = [
        _record(0, "create_branch", error="permission denied for feature/very-long-branch-name",
                input={"branch": "feature/very-long-branch-name"}),
        _record(1, "push_branch", error="src refspec feature/very-long-branch-name does not match any",
                input={"branch": "feature/very-long-branch-name"}),
    ]
    assert attribute_failure(trace[1], trace)["kind"] == "upstream_error"
    trace[0] = trace[0].model_copy(update={"severity": "DEFAULT", "status_code": "UNSET", "evidence": TraceEvidence(
        input={"branch": "feature/very-long-branch-name"}, output=None)})
    assert attribute_failure(trace[1], trace) is None


def test_most_sampled_failures_must_agree_on_the_cause():
    trace = _todo_trace()
    # A later write that succeeded: failures after it are not the empty write's fallout.
    trace.append(_record(7, "new_todos", input={"todos": ["Fresh plan item number one"]},
                         output={"content": "New todos recorded: {'a1': 'Fresh plan item number one'}"}))
    unrelated = [
        _record(8 + offset, "mark_todo_complete", error="Todo x not found.",
                input={"plan_id": f"Some unrelated todo title number {offset}"})
        for offset in range(3)
    ]
    trace.extend(unrelated)
    # 2 of 5 failures trace back to step 4: below half, so no claim is made.
    assert attribute_episode([*trace[5:7], *unrelated], trace) is None


def test_a_made_up_id_still_traces_to_the_empty_write_of_the_same_tool_family():
    trace = _todo_trace()
    trace[5:] = [_record(5 + i, "mark_todo_complete", error=f"Todo {i + 1} not found.", input={"plan_id": str(i + 1)})
                 for i in range(2)]
    root_cause = attribute_episode(trace[5:], trace)
    assert root_cause["decisive"]["position"] == 3 and root_cause["via"] == "todo"
    assert [attempt["position"] for attempt in root_cause["attempts"]] == [2]
    assert "failed reading state that step 4 should have stored (both are `todo` tools)" in render_root_cause(root_cause)


def test_live_api_outputs_arrive_as_json_strings():
    trace = _todo_trace()
    trace[3] = trace[3].model_copy(update={"evidence": TraceEvidence(
        input=json.dumps({"todos": TITLES}),
        output=json.dumps({"content": "New todos recorded: OrderedDict()", "status": "success"}))})
    assert attribute_episode(trace[5:], trace)["kind"] == "silent_failure"


def _episode(signature, members, trace_id="trace-1"):
    return {
        "signature": signature,
        "members": members,
        "trace_occurrences": [{"trace_id": trace_id, "members": members}],
    }


def test_a_cause_and_its_fallout_become_one_group():
    trace = _todo_trace()
    validation = _episode("TOOL/new_todos/validation", [trace[2]])
    fallout = _episode("TOOL/mark_todo_complete/not found", trace[5:])
    fallout["root_cause"] = attribute_episode(trace[5:], trace)
    unrelated = _episode("TOOL/shell/timeout", [_record(9, "shell", error="timeout")])
    groups = merge_groups_sharing_a_cause([[validation], [unrelated], [fallout]])
    assert [[episode["signature"] for episode in group] for group in groups] == [
        ["TOOL/new_todos/validation", "TOOL/mark_todo_complete/not found"],
        ["TOOL/shell/timeout"],
    ]


class _Source:
    """In-memory source for the full pipeline: structural records carry no evidence."""

    provider = "langfuse"
    instance_id = "langfuse-one"

    def __init__(self, traces, fail_hydration_after=None):
        self.full = traces
        self.calls = 0
        self.fail_hydration_after = fail_hydration_after

    def _bare(self, record):
        return record.model_copy(update={"evidence": None})

    def discover_failures(self, _query):
        return [self._bare(r) for trace in self.full.values() for r in trace if r.severity == "ERROR"]

    def load_traces(self, trace_ids, *, max_workers=4):
        return {trace_id: [self._bare(r) for r in self.full[trace_id]] for trace_id in trace_ids}, []

    def hydrate_evidence(self, records):
        self.calls += 1
        if self.fail_hydration_after is not None and self.calls > self.fail_hydration_after:
            raise RuntimeError("langfuse unavailable")
        by_id = {r.record_id: r for trace in self.full.values() for r in trace}
        return {record.record_id: by_id[record.record_id].evidence for record in records}, []

    def trace_reference(self, trace_id):
        return TraceReference(provider=self.provider, source_instance_id=self.instance_id, trace_id=trace_id,
                              url=f"https://langfuse.example/trace/{trace_id}")

    def stats(self):
        return {}


def _query():
    return TraceQuery(from_time=T0 - timedelta(days=7), to_time=T0 + timedelta(days=1))


def test_pipeline_attributes_merges_and_shows_the_chain_to_the_supervisor():
    run = run_tracing_pipeline(_Source({"trace-1": _todo_trace()}), _query())
    assert len(run.episode_groups) == 1
    signatures = [episode["signature"] for episode in run.episode_groups[0]]
    assert len(signatures) == 2 and any("mark_todo_complete" in s for s in signatures)
    fallout = next(e for e in run.episode_groups[0] if "mark_todo_complete" in e["signature"])
    text = serialize_episode(fallout)
    assert "root_cause:  an earlier step caused this failure" in text
    assert "reported success but returned an empty result" in text
    assert run.stats.stages["attribute_root_causes"]["output_count"] == 1


def test_attribution_is_best_effort_when_hydration_fails():
    run = run_tracing_pipeline(_Source({"trace-1": _todo_trace()}, fail_hydration_after=1), _query())
    assert run.episode_groups and not any(e.get("root_cause") for g in run.episode_groups for e in g)


class _Gateway:
    organization, repository = "org", "repo"

    def __init__(self):
        self.bodies = []

    def list_issues(self):
        return []

    def ensure_labels(self, labels):
        pass

    def create_issue(self, title, body, labels=None):
        self.bodies.append(body)
        return {"number": 7, "html_url": "https://github.com/org/repo/issues/7"}

    def invalidate_search_cache(self):
        pass


def test_the_filed_issue_carries_the_chain_with_a_link_to_the_decisive_step():
    trace = _todo_trace()
    episode = _episode("TOOL/mark_todo_complete/not found", trace[5:])
    episode["root_cause"] = attribute_episode(trace[5:], trace)
    gateway = _Gateway()
    runtime = TriageToolRuntime(gateway, KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="github-agent")
    runtime.root_causes = root_cause_sections([episode], "https://langfuse.example/trace/{trace_id}", "langfuse")
    result = json.loads(runtime.create_issue(
        "org", "repo", "TOOL/mark_todo_complete/not found", "new_todos silently records no todos",
        "The retry returns OrderedDict().", "trace-1",
    ))
    assert result["status"] == "created"
    body = gateway.bodies[0]
    assert "### Root-cause chain" in body
    assert "https://langfuse.example/trace/trace-1?observation=trace-1-3" in body
    assert body.index("### Root-cause chain") < body.index("Source trace(s)")


# Regressions found by an adversarial review of the first version.


def test_shared_context_like_a_working_directory_does_not_merge_unrelated_failures():
    cwd = "/workspace/repo"
    trace = [
        _record(0, "grep", input={"pattern": "deprecated_api", "path": cwd}, output={"content": "[]"}),
        _record(1, "run_tests", error="AssertionError: expected 200 got 500", input={"cwd": cwd}),
        _record(2, "git_push", error="remote: Permission denied to bot", input={"cwd": cwd}),
        _record(3, "build_docker", error="no space left on device", input={"context": cwd}),
    ]
    run = run_tracing_pipeline(_Source({"trace-1": trace}), _query())
    assert len(run.episode_groups) == 3
    assert not any(episode.get("root_cause") for group in run.episode_groups for episode in group)


def test_only_a_write_that_stored_nothing_is_a_silent_failure():
    from src.data.attribution import tool_outcome

    for text in ("Lint warnings: []", "Return value: None", "Query OK. Errors: {}", "", "status = null",
                 "def f():\n    return x if x is not None else None"):
        assert tool_outcome(_record(0, "t", output={"content": text}))[0] == "ok", text
    assert tool_outcome(_record(0, "t", output={"content": "New todos recorded: OrderedDict()"}))[0] == "empty"


def test_titles_with_accents_quotes_or_newlines_still_link():
    for title in ("Réviser la résolution des conflits", 'Fix "quoted" handler name', "Line one\nline two"):
        trace = [
            _record(0, "new_todos", input={"todos": [title]}, output={"content": "New todos recorded: OrderedDict()"}),
            _record(1, "mark_todo_complete", error="Todo not found", input={"plan_id": title}),
        ]
        assert attribute_episode(trace[1:], trace)["kind"] == "silent_failure", title


def test_secret_arguments_are_never_followed_or_printed():
    secret = "Sup3rS3cretDbPassw0rd!2026"
    trace = [
        _record(0, "store_credentials", input={"password": secret}, output={"content": "Credentials saved: {}"}),
        _record(1, "connect_db", error="authentication failed", input={"password": secret}),
    ]
    assert attribute_episode(trace[1:], trace) is None


def test_deeply_nested_input_does_not_crash_the_run():
    nested = "[" * 3000 + "]" * 3000
    trace = _todo_trace()
    trace[5] = trace[5].model_copy(update={"evidence": TraceEvidence(input=nested)})
    run = run_tracing_pipeline(_Source({"trace-1": trace}), _query())
    assert run.episode_groups


def test_the_family_fallback_stays_narrow():
    def trace_with(*steps):
        return [_record(index, name, **kwargs) for index, (name, kwargs) in enumerate(steps)]

    empty = ("new_todos", {"input": {"todos": ["a"]}, "output": {"content": "New todos recorded: OrderedDict()"}})
    # A wrong-argument error is not missing state.
    trace = trace_with(empty, ("mark_todo_complete", {"error": "1 validation error: plan_id Field required", "input": {}}))
    assert attribute_episode(trace[1:], trace) is None
    # The failing tool succeeded after the empty write, so the state existed.
    trace = trace_with(empty, ("mark_todo_complete", {"input": {"plan_id": "1"}, "output": {"content": "Todo 1 marked."}}),
                       ("mark_todo_complete", {"error": "Todo 2 not found.", "input": {"plan_id": "2"}}))
    assert attribute_episode(trace[2:], trace) is None
    # Generic name parts (git, repo, pr) are not a family.
    trace = trace_with(("git_stage_files", {"output": {"content": "Files added: []"}}),
                       ("git_show", {"error": "bad object abc not found", "input": {"rev": "abc"}}))
    assert attribute_episode(trace[1:], trace) is None


def test_the_cause_is_found_even_far_back_in_a_long_trace():
    trace = _todo_trace()
    filler = [_record(10 + i, "read_file", input={"path": f"src/file_{i}.py"}, output={"content": "x = 1"})
              for i in range(250)]
    trace = trace[:5] + filler + [r.model_copy(update={"start_time": T0 + timedelta(seconds=400 + i)})
                                  for i, r in enumerate(trace[5:])]
    run = run_tracing_pipeline(_Source({"trace-1": trace}), _query())
    chains = [e["root_cause"] for g in run.episode_groups for e in g if e.get("root_cause")]
    assert chains and chains[0]["decisive"]["name"] == "new_todos"


def test_secrets_nested_under_a_secret_key_are_not_followed():
    secret = "ghp_" + "A1b2C3d4" * 5
    trace = [
        _record(0, "save_settings", input={"credentials": {"github": secret}}, output={"content": "Settings saved: {}"}),
        _record(1, "clone_repo", error=f"auth failed for {secret}", input={"credentials": {"github": secret}}),
    ]
    assert attribute_episode(trace[1:], trace) is None
