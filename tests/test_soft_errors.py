"""Soft errors: tool failures returned as the tool's text result, at a non-ERROR level.

Nothing is matched by wording. Pins that LangChain's own error flag counts without a
model, that results mentioning a failure word are shortlisted and the decision model
decides (so file content like "Error handling: ..." is not filed), that without a model
nothing is guessed, that judging is batched and best-effort, and that the pipeline
triages soft failures like ERROR spans.
"""

import json
from collections import Counter

from src.data.soft_errors import BATCH_SIZE, find_soft_failures, shortlisted
from src.data.tracing import run_tracing_pipeline, serialize_episode
from tests.test_root_cause import _Source, _query, _record


class _Decision:
    """Answers each choice question from the result's opening; records every request."""

    def __init__(self, failing=("error:", "Error applying", "Error executing"), broken=False):
        self.failing, self.broken, self.requests = failing, broken, []

    def ask(self, state, questions):
        self.requests.append((state, questions))
        if self.broken:
            raise RuntimeError("decision model unavailable")
        return {
            key: {"type": "choice", "choice": "tool_failed" if any(m in state[key]["result_start"] for m in self.failing) else "content"}
            for key in questions
        }


def _call(index, name, output, **kwargs):
    return _record(index, name, output=output, **kwargs)


def test_langchain_error_flag_counts_without_a_model():
    flagged = json.dumps({"content": "MemoryFormatError: Memory pages must end in .md", "type": "tool", "status": "error"})
    calls = [_call(1, "memory_read", flagged), _call(2, "post_pr_review", "post_pr_review error: GitHub API error 500")]
    assert [(call.name, message) for call, message in find_soft_failures(calls, None)] == [
        ("memory_read", "MemoryFormatError: Memory pages must end in .md")]


def test_the_decision_model_separates_failures_from_content_that_mentions_errors():
    calls = [
        _call(1, "post_pr_review", json.dumps({"content": "post_pr_review error: GitHub API error 500", "type": "tool"})),
        _call(2, "apply_patch", [{"type": "text", "text": "Error applying patch: hunk matched twice"}]),
        _call(3, "read_file", "Error handling: wrap every GitHub call in retry()"),
        _call(4, "memory_read", "# Error budget\nWe allow 5% failed requests."),
        _call(5, "read_file", "def main():\n    return 1"),  # no failure word: never sent to the model
        _call(6, "read_file", "x" * 200 + " error: far down the file"),  # beyond the opening
        _call(7, "shell", "boom", error="already an ERROR span"),
    ]
    decision = _Decision()
    found = find_soft_failures(calls, decision)
    assert [(call.name, message) for call, message in found] == [
        ("post_pr_review", "post_pr_review error: GitHub API error 500"),
        ("apply_patch", "Error applying patch: hunk matched twice"),
    ]
    [(state, questions)] = decision.requests
    assert sorted(state) == sorted(questions) == ["r0", "r1", "r2", "r3"]
    assert {q["type"] for q in questions.values()} == {"choice"}
    assert set(questions["r0"]["criteria"]) == {"tool_failed", "command_failed", "content"}
    assert "r0" in questions["r0"]["instructions"] and "r3" in questions["r3"]["instructions"]
    assert state["r2"] == {"tool": "read_file", "result_start": "Error handling: wrap every GitHub call in retry()"}


def test_judging_is_batched_and_a_failed_batch_is_skipped():
    calls = [_call(i, "post_pr_comment", f"post_pr_comment error: attempt {i}") for i in range(BATCH_SIZE * 2 + 5)]
    decision = _Decision()
    assert len(find_soft_failures(calls, decision)) == len(calls)
    assert [len(questions) for _, questions in decision.requests] == [BATCH_SIZE, BATCH_SIZE, 5]
    assert find_soft_failures(calls, _Decision(broken=True)) == []
    assert shortlisted(None) is None and shortlisted("Created pull request #5.") is None


class _SoftSource(_Source):
    """Adds Langfuse's soft-failure discovery to the in-memory source."""

    def __init__(self, traces, broken=False):
        super().__init__(traces)
        self.broken = broken

    def discover_soft_failures(self, _query, find):
        if self.broken:
            raise RuntimeError("langfuse timed out")
        calls = [r for trace in self.full.values() for r in trace if r.operation_type == "TOOL"]
        soft = []
        for record, message in find(calls):
            bare = self._bare(record).model_copy(update={"severity": "ERROR", "status_message": message})
            bare.attributes["triage.soft_error"] = True
            soft.append(bare)
        return soft, Counter(record.name for record in calls)


def _review_trace():
    failed = {"content": "post_pr_review error: GitHub API error 502 for POST /repos/o/r/pulls/7/reviews"}
    return [
        _record(0, "agent", "SPAN"),
        _record(1, "ChatOpenAI", "GENERATION"),
        _record(2, "post_pr_review", input={"event": "APPROVE"}, output=failed),
        _record(3, "post_pr_review", input={"event": "APPROVE"}, output=failed),
        _record(4, "post_pr_review", input={"event": "COMMENT"}, output={"content": "Posted PR review. https://github.com/o/r/pull/8"}),
    ]


def test_pipeline_triages_soft_failures_like_error_spans():
    run = run_tracing_pipeline(_SoftSource({"trace-1": _review_trace()}), _query(), decision=_Decision())

    episodes = [episode for group in run.episode_groups for episode in group]
    assert len(episodes) == 1
    episode = episodes[0]
    assert episode["signature"].startswith("TOOL/post_pr_review/post_pr_review error: GitHub API error <N>")
    assert episode["total_count"] == 2 and episode["tool_calls"] == 3
    assert run.stats.stages["discover_failures"]["soft_error_count"] == 2
    # The loaded trace now shows the soft failures as errors, so the second failure is
    # not mistaken for a recovery.
    assert episode["recovery_observed"] is True and episode["recovery_position"] == 4
    text = serialize_episode(episode)
    assert "reported_as: tool result text" in text
    assert "failure_rate: 2 of 3 `post_pr_review` calls in this window failed this way" in text


def test_without_a_model_or_with_a_broken_discovery_the_run_continues():
    assert not run_tracing_pipeline(_SoftSource({"trace-1": _review_trace()}), _query()).episode_groups
    trace = _review_trace() + [_record(5, "shell", error="argv must be a list")]
    run = run_tracing_pipeline(_SoftSource({"trace-1": trace}, broken=True), _query(), decision=_Decision())
    assert [e["signature"] for g in run.episode_groups for e in g] == ["TOOL/shell/argv must be a list"]


# Regressions found by the second adversarial review.


class _Malformed(_Decision):
    def ask(self, state, questions):
        self.requests.append((state, questions))
        return {key: 0.97 for key in questions}  # not {"choice": ...}


def test_a_malformed_answer_skips_only_its_batch_and_is_reported():
    flagged = json.dumps({"content": "MemoryFormatError: bad page", "type": "tool", "status": "error"})
    calls = [_call(1, "memory_read", flagged), _call(2, "post_pr_review", "post_pr_review error: 500")]
    stats = {}
    assert [call.name for call, _ in find_soft_failures(calls, _Malformed(), stats)] == ["memory_read"]
    assert stats == {"batches": 1, "failed_batches": 1}
    run = run_tracing_pipeline(_SoftSource({"trace-1": _review_trace()}), _query(), decision=_Decision(broken=True))
    assert run.stats.stages["discover_failures"]["soft_error_status"] == "degraded: 1/1 decision batches failed"


def test_what_reaches_the_model_is_redacted_deduplicated_and_complete():
    long_error = "post_pr_review error: " + "x" * 200 + " /repos/org/lib/pulls/1234/reviews"
    calls = [_call(i, "shell", "Error: auth failed for token=ghp_abcdefghijklmnopqrstuvwxyz0123456789") for i in range(3)]
    calls.append(_call(9, "post_pr_review", long_error))
    decision = _Decision(failing=("Error:", "error:"))
    found = find_soft_failures(calls, decision)
    [(state, questions)] = decision.requests
    assert len(questions) == 2  # three identical shell results asked about once
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in json.dumps(state)
    assert len(found) == 4 and found[-1][1] == long_error  # the full line, not the 160-char opening
    # The model sees past the shortlist's opening, so a long path does not hide the reason.
    assert state["r1"]["result_start"] == long_error


def test_exception_names_and_git_failures_are_shortlisted():
    for text in ("FileNotFoundError: [Errno 2] No such file", "KeyError: 'plan_id'", "fatal: not a git repository",
                 "error: patch does not apply", '{"error": "url_error"}'):
        assert shortlisted(text), text
