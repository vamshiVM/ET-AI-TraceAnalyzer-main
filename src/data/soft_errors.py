"""Finds tool failures that never reach an ERROR span ("soft errors").

The monitored agent's tools often catch their own exceptions and return the error as
the tool's normal text result: "post_pr_review error: 502 Server Error", "Error
applying patch: ...". The model reads that string, but Langfuse records a successful
step, so failure discovery (which asks Langfuse for level = ERROR) never sees it, and a
GitHub outage that silently drops every review is invisible to triage.

Nothing here knows any tool's wording. A result is a failure when:
- LangChain flagged it (a ToolMessage with status "error"), or
- its opening mentions a failure word (a cheap shortlist), and the decision model
  (Microsoft-Decision-1.1, the same client as severity scoring) judges that the call
  itself failed rather than returned content that merely mentions errors. Many results
  go in one request, so a week of tool calls costs cents.
Without a decision model only LangChain's flag is used, so nothing is guessed.

LangfuseTraceSource.discover_soft_failures applies find_soft_failures to every tool
call in the window; run_tracing_pipeline merges the result with the ERROR records and
marks them as errors in the loaded traces, so episodes, error cost, root-cause
attribution and the agents treat them like any other failure.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Protocol

from src.data.attribution import _as_text, _parse, _result_content, redact_sensitive_text
from src.data.data_models import TraceRecord

logger = logging.getLogger(__name__)

# Tools report their own failure in their first words; content that mentions errors
# further down (a log, a source file) is not shortlisted.
HEAD_CHARS = 160
_FAILURE_WORDS = re.compile(
    # "error" also as the end of an exception name or identifier: KeyError, url_error.
    r"(?:\b|(?<=[a-z_]))(?:error|errors|exception)\b"
    r"|\b(?:traceback|failed|failure|fatal|not found|no such file|does not apply|denied|forbidden"
    r"|invalid|cannot|can't|unable|not allowed|refused|timed out|timeout)\b",
    re.IGNORECASE,
)
# The model sees more than the shortlist checks: a long path can push the reason
# ("... is not within allowed directories") past the opening.
MODEL_CHARS = 400
BATCH_SIZE = 20  # results per decision request; well inside the model's 32K context
# A choice, not a yes/no score: naming the look-alikes keeps them apart.
_QUESTION = {
    "type": "choice",
    "instructions": "What does the result of tool call {key} say?",
    "criteria": {
        "tool_failed": (
            "The tool itself could not do what was asked: it reports its own error, an error from the "
            "service it calls (an API error, a git error), or rejects the request (a path outside the "
            "allowed directories or missing, an invalid argument, range, pattern or command)."
        ),
        "command_failed": (
            "The tool is a general shell that ran the agent's command, and that command exited with an "
            "error (exit_code is not 0)."
        ),
        "content": (
            "The tool did its job and returned content that mentions errors: file contents, search "
            "results, logs, test output, or a report of a failed check or task."
        ),
    },
}


class DecisionClient(Protocol):
    def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]: ...


def result_text(output: Any) -> str:
    """The text a tool returned: unwrapped from a ToolMessage, content blocks joined."""

    content = _result_content(_parse(output))
    if isinstance(content, list):  # [{"type": "text", "text": ...}]
        content = " ".join(str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content)
    return _as_text(content).strip()


def _first_line(text: str) -> str:
    return text.split("\n", 1)[0].strip()[:500] or "error"


def flagged_failure(output: Any) -> str | None:
    """The error line when LangChain marked the result as an error, else None."""

    parsed = _parse(output)
    if isinstance(parsed, dict) and parsed.get("type") == "tool" and parsed.get("status") == "error":
        return _first_line(result_text(parsed))
    return None


def shortlisted(output: Any) -> str | None:
    """The result's start, for the decision model, when its opening mentions a failure word."""

    text = result_text(output)
    return text[:MODEL_CHARS] if _FAILURE_WORDS.search(text[:HEAD_CHARS]) else None


def find_soft_failures(
    calls: list[TraceRecord], decision: DecisionClient | None, stats: dict[str, int] | None = None
) -> list[tuple[TraceRecord, str]]:
    """(call, error line) for every non-ERROR tool call whose result reports a failure.
    `stats`, when given, receives the number of decision batches sent and failed."""

    found = []
    # Identical results (the same tool, the same opening) are asked about once.
    candidates: dict[tuple[str, str], list[TraceRecord]] = {}
    for call in calls:
        if call.severity == "ERROR" or call.evidence is None:
            continue
        output = call.evidence.output
        if message := flagged_failure(output):
            found.append((call, message))
        elif decision is not None and (head := shortlisted(output)):
            candidates.setdefault((call.name or "", head), []).append(call)
    questions = list(candidates.items())
    batches = range(0, len(questions), BATCH_SIZE)
    failed_batches = 0
    for start in batches:
        batch = questions[start : start + BATCH_SIZE]
        try:
            answers = decision.ask(
                {
                    f"r{i}": {"tool": tool, "result_start": redact_sensitive_text(head)}
                    for i, ((tool, head), _) in enumerate(batch)
                },
                {
                    f"r{i}": {**_QUESTION, "instructions": _QUESTION["instructions"].format(key=f"r{i}")}
                    for i in range(len(batch))
                },
            )
            failing = [i for i in range(len(batch)) if answers[f"r{i}"]["choice"] == "tool_failed"]
        except Exception:
            # A failed request or a malformed answer skips only this batch.
            failed_batches += 1
            logger.warning("soft_error_judging_failed", exc_info=True, extra={"batch_size": len(batch)})
            continue
        for i in failing:
            for call in batch[i][1]:
                found.append((call, _first_line(result_text(call.evidence.output))))
    if stats is not None:
        stats.update(batches=len(batches), failed_batches=failed_batches)
    return found
