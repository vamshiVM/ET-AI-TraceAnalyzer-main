"""Finds the step that actually caused a failure, which is often not the step that crashed.

A tool call usually fails because of a value it was handed: `mark_todo_complete`
reports "Todo X not found" because the todo list it reads was never written.
attribute_failure follows the failing call's argument values back through the
same trace to the last earlier tool step that carried them (the step that
"produced" them). When that producer itself failed, or reported success with an
empty result (a silent failure such as `New todos recorded: OrderedDict()`), it is
the decisive step and the crash is fallout. Failed attempts of the producer just
before it (the retry that led to it) join the chain. A healthy producer means the
failing step is its own root cause, and nothing is reported. When the failing call
has no traceable value (the model invented `plan_id: "1"`), the latest silent write
by a tool of the same family (`new_todos` for `mark_todo_complete`) is the cause,
unless that tool later wrote successfully.

No model is involved: the chain comes from matching recorded values, so every
link can be checked in the trace. run_tracing_pipeline calls attribute_episode
for each episode's representative trace, stores the result as
episode["root_cause"], and merges similarity groups that share a decisive step so
one issue covers the cause and its fallout. serialize_episode shows the chain to
the supervisor, and create_issue appends render_root_cause() to the issue body.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from src.data.data_models import TraceRecord
from src.data.error_cost import agent_scopes

# Spans whose recorded input/output are application data a later call can depend on.
PRODUCER_TYPES = frozenset({"TOOL", "RETRIEVER"})
# A value shorter than this ("true", "main", "0") links unrelated steps by chance.
_MIN_VALUE_CHARS = 12
_MAX_VALUES = 20
_MAX_DEPTH = 64
# ponytail: a value more than this many earlier steps carry is shared context (a working
# directory, a repository name), not data one step handed the next. A real hand-off
# carried more widely (a todo title quoted in many delegations) is missed.
_MAX_CARRIERS = 3
# Argument names whose values must never be followed or printed.
SECRET_KEY = re.compile(
    r"pass(?:word|wd)?|pwd|secret|credential|api[_-]?key|access[_-]?key|private[_-]?key|\bkey\b"
    r"|(?<![a-z])auth(?!or)|(?<!max_)(?<!num_)tokens?(?!_?(?:count|limit|used|usage))",
    re.IGNORECASE,
)
# Tool output that is an empty container: a write that stored nothing, or a read showing
# that nothing was stored ("OrderedDict()", "{}", "[]").
_EMPTY_TAIL = re.compile(r"(?:OrderedDict\(\)|dict\(\)|list\(\)|set\(\)|\{\s*\}|\[\s*\])\s*\.?\s*$")
# Errors that mean "the state I looked up is not there": the only failures the same-family
# fallback may explain.
_MISSING_STATE = re.compile(r"not found|does not exist|doesn't exist|no such|missing|unknown (?:id|key)", re.IGNORECASE)
# A write that reports success but stored nothing: a write verb, then an empty container
# ("New todos recorded: OrderedDict()"). A read returning nothing ("Errors: {}") is fine.
_WRITE_THEN_EMPTY = re.compile(
    r"\b(?:recorded|saved|stored|created|added|updated|written|registered|inserted)\b[^:=\n]{0,40}[:=]\s*"
    r"(?:OrderedDict\(\)|dict\(\)|list\(\)|set\(\)|\{\s*\}|\[\s*\])\s*\.?\s*$",
    re.IGNORECASE,
)


def mask_secrets(payload: Any) -> Any:
    """A copy of a tool's arguments with secret-named values replaced, for reports."""

    if isinstance(payload, dict):
        return {key: "<REDACTED>" if SECRET_KEY.search(str(key)) else mask_secrets(value)
                for key, value in payload.items()}
    if isinstance(payload, list):
        return [mask_secrets(item) for item in payload]
    return payload


def _parse(payload: Any) -> Any:
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except (ValueError, RecursionError):
            return payload
    return payload


def _leaves(payload: Any) -> list[tuple[bool, str]]:
    """(is it under a secret-named key, text) for every string in a payload, iteratively."""

    found: list[tuple[bool, str]] = []
    stack: list[tuple[bool, Any, int]] = [(False, _parse(payload), 0)]
    while stack:
        secret, node, depth = stack.pop()
        if depth > _MAX_DEPTH:
            continue
        if isinstance(node, str):
            found.append((secret, node))
        elif isinstance(node, dict):
            stack.extend(
                (secret or bool(SECRET_KEY.search(str(key))), child, depth + 1) for key, child in node.items()
            )
        elif isinstance(node, (list, tuple)):
            stack.extend((secret, child, depth + 1) for child in node)
    found.reverse()
    return found


def _distinctive_values(payload: Any) -> list[str]:
    """String arguments long enough to identify where they came from, secrets excluded."""

    values = list(dict.fromkeys(
        text.strip()
        for secret, text in _leaves(payload)
        if len(text.strip()) >= _MIN_VALUE_CHARS and not secret
    ))
    # Longest first: a longer value is less likely to match by coincidence.
    return sorted(values, key=len, reverse=True)[:_MAX_VALUES]


def _result_content(output: Any) -> Any:
    """The message a tool returned, unwrapped from a LangChain ToolMessage dict (which the
    Langfuse observations API returns as a JSON string)."""

    output = _parse(output)
    if isinstance(output, dict) and "content" in output:
        return output["content"]
    return output


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return " ".join(text for _, text in _leaves(value)) or str(value)


def tool_outcome(record: TraceRecord) -> tuple[str, str]:
    """("error" | "empty" | "ok", evidence text) for one hydrated tool step."""

    if record.severity == "ERROR" or record.status_code == "ERROR":
        return "error", (record.status_message or "").strip()
    evidence = record.evidence
    output = _parse(evidence.output) if evidence else None
    if isinstance(output, dict) and (output.get("error") or output.get("status") == "error"):
        return "error", _as_text(output.get("error") or _result_content(output))
    content = _result_content(output)
    # A list of content blocks ([{"type": "text", "text": ...}]) reads as its joined text.
    if isinstance(content, list):
        content = " ".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content
        )
    text = (content if isinstance(content, str) else "").strip()
    if text and "\n" not in text and len(text) < 200 and _WRITE_THEN_EMPTY.search(text):
        return "empty", text
    return "ok", text


def _shows_empty_state(record: TraceRecord) -> bool:
    """A successful step whose short result is an empty container (get_todos -> {})."""

    outcome, text = tool_outcome(record)
    return outcome == "ok" and bool(text) and "\n" not in text and len(text) < 200 and bool(_EMPTY_TAIL.search(text))


class _TraceIndex:
    """One trace's positions and each step's string leaves, computed once per trace."""

    def __init__(self, trace: list[TraceRecord]) -> None:
        self.trace = trace
        self.positions: dict[str, int] = {}
        for index, record in enumerate(trace):
            self.positions.setdefault(record.record_id, index)
        self._inputs: dict[str, list[str]] = {}
        self._outputs: dict[str, list[str]] = {}
        self._scopes: dict[str, str | None] | None = None

    def scope(self, record: TraceRecord) -> str | None:
        if self._scopes is None:
            self._scopes = agent_scopes(self.trace)
        return self._scopes.get(record.record_id)

    def inputs(self, record: TraceRecord) -> list[str]:
        if record.record_id not in self._inputs:
            payload = record.evidence.input if record.evidence else None
            self._inputs[record.record_id] = [text for _, text in _leaves(payload)]
        return self._inputs[record.record_id]

    def carries(self, record: TraceRecord, value: str) -> bool:
        if record.record_id not in self._outputs:
            output = _result_content(record.evidence.output) if record.evidence else None
            self._outputs[record.record_id] = [text for _, text in _leaves(output)]
        return any(value in text for text in self.inputs(record)) or any(
            value in text for text in self._outputs[record.record_id]
        )


def attribute_failure(
    failure: TraceRecord,
    trace: list[TraceRecord] | _TraceIndex,
) -> dict[str, Any] | None:
    """The decisive earlier step behind one failing call, or None when it is its own cause."""

    index = trace if isinstance(trace, _TraceIndex) else _TraceIndex(trace)
    position = index.positions.get(failure.record_id)
    if position is None or failure.evidence is None:
        return None
    earlier = [
        record
        for record in index.trace[:position]
        if record.operation_type in PRODUCER_TYPES and record.evidence is not None
    ]
    traced = False
    for value in _distinctive_values(failure.evidence.input):
        carriers = [record for record in earlier if index.carries(record, value)]
        traced = traced or bool(carriers)
        if len(carriers) > _MAX_CARRIERS:
            continue
        carriers = [record for record in carriers if record.name != failure.name]
        if not carriers:
            continue
        # The last step to carry the value is the one whose result the failing call used.
        producer = carriers[-1]
        outcome, evidence = tool_outcome(producer)
        # A silent failure was asked to store this value and stored nothing. Two errors are
        # linked only when one of them is about the value ("branch X not found"), not when
        # they merely share an argument such as the working directory.
        if outcome == "ok" or (
            outcome == "empty" and not any(value in text for text in index.inputs(producer))
        ) or (
            outcome == "error" and value not in evidence and value not in (failure.status_message or "")
        ):
            continue
        attempts = [
            record
            for record in carriers[:-1]
            if record.name == producer.name and tool_outcome(record)[0] == "error"
        ]
        return {
            "value": value,
            "decisive": producer,
            "kind": "silent_failure" if outcome == "empty" else "upstream_error",
            "evidence": evidence,
            "attempts": attempts,
        }
    if traced:
        # A value was traced to a step that explains nothing; guessing by tool name now
        # would override that evidence.
        return None
    return _same_family_silent_write(failure, earlier, index)


# Name parts that say what a tool does or where, not which state it owns.
_GENERIC_NAME_PARTS = frozenset({
    "get", "set", "new", "add", "list", "read", "write", "create", "update", "upsert", "delete", "remove",
    "edit", "post", "send", "mark", "complete", "find", "search", "show", "fetch", "load", "save", "cache",
    "tool", "run", "by", "id", "all", "info", "detail", "status", "data", "file", "dir", "directory", "path",
    "git", "repo", "repository", "workspace", "pr", "issue", "branch", "commit", "message", "task", "user",
    "item", "page", "config", "setting", "label", "comment", "review", "change", "diff", "log", "note",
})


def _family(name: str | None) -> set[str]:
    """What state a tool owns: `new_todos` and `mark_todo_complete` are both "todo" tools."""

    parts = re.split(r"[^a-z0-9]+", (name or "").lower())
    singular = {
        part[:-1] if part.endswith("s") and not part.endswith(("ss", "us", "is")) and len(part) > 3 else part
        for part in parts if part
    }
    return singular - _GENERIC_NAME_PARTS


def _same_family_silent_write(
    failure: TraceRecord, earlier: list[TraceRecord], index: _TraceIndex
) -> dict[str, Any] | None:
    """Fallback when the failing call has no traceable value (`plan_id: "1"`) and failed
    because state was missing: the same agent's latest write of that state, when it stored
    nothing and no tool of the family succeeded afterwards (a read showing the same empty
    state, like get_todos -> {}, is consistent with it)."""

    family = _family(failure.name)
    if not family or not _MISSING_STATE.search(failure.status_message or ""):
        return None
    scope = index.scope(failure)
    for position in range(len(earlier) - 1, -1, -1):
        record = earlier[position]
        if index.scope(record) != scope or not (_family(record.name) & family):
            continue
        outcome, evidence = tool_outcome(record)
        if outcome == "error" or _shows_empty_state(record):
            continue
        if outcome != "empty" or record.name == failure.name:
            # The family's latest outcome is a success: the state existed after all.
            return None
        attempts = []
        for previous in reversed(earlier[:position]):
            if previous.name != record.name:
                continue
            if tool_outcome(previous)[0] != "error":
                break
            attempts.insert(0, previous)
        return {
            "value": None,
            "via": "/".join(sorted(_family(record.name) & family)),
            "decisive": record,
            "kind": "silent_failure",
            "evidence": evidence,
            "attempts": attempts,
        }
    return None


def attribute_episode(
    members: list[TraceRecord],
    trace: list[TraceRecord],
) -> dict[str, Any] | None:
    """Attribute every sampled failure of one episode; report the step most of them share."""

    index = _TraceIndex(trace)
    positions = index.positions
    findings = [
        (member, attribute_failure(member, index))
        for member in members
        if member.evidence is not None
    ]
    examined = len(findings)
    attributed = [(member, finding) for member, finding in findings if finding]
    if not attributed:
        return None
    counts = Counter(finding["decisive"].record_id for _, finding in attributed)
    decisive_id, explained = counts.most_common(1)[0]
    # Fewer than half of the examined failures agreeing is a coincidence, not a cause.
    if explained * 2 < examined:
        return None
    first = next(finding for _, finding in attributed if finding["decisive"].record_id == decisive_id)
    decisive: TraceRecord = first["decisive"]
    fallout = sorted({
        positions[member.record_id]
        for member, finding in attributed
        if finding["decisive"].record_id == decisive_id
    })
    return {
        "trace_id": decisive.trace_id,
        "kind": first["kind"],
        "decisive": {
            "record_id": decisive.record_id,
            "position": positions[decisive.record_id],
            "operation_type": decisive.operation_type,
            "name": decisive.name,
            "evidence": first["evidence"][:300],
        },
        "attempts": [
            {
                "record_id": attempt.record_id,
                "position": positions[attempt.record_id],
                "name": attempt.name,
                "message": (attempt.status_message or tool_outcome(attempt)[1])[:200],
            }
            for attempt in first["attempts"]
        ],
        "fallout": {
            "name": members[0].name,
            "positions": fallout,
            "explained": explained,
            "examined": examined,
        },
        "linked_value": first["value"][:120] if first["value"] else None,
        "via": first.get("via"),
        "trace_length": len(trace),
    }


def _one_line(text: str, limit: int) -> str:
    """Single line, cut at `limit`, safe inside a markdown code span."""

    text = re.sub(r"\s+", " ", text or "").strip().replace("`", "'")
    return text[:limit] + "…" if len(text) > limit else text


def _name(name: str | None) -> str:
    return _one_line(name or "", 80) or "<unnamed>"


def _steps(positions: list[int]) -> str:
    # Steps are 1-based for people reading the trace.
    if len(positions) == 1:
        return f"step {positions[0] + 1}"
    if positions == list(range(positions[0], positions[-1] + 1)):
        return f"steps {positions[0] + 1}–{positions[-1] + 1}"
    return "steps " + ", ".join(str(position + 1) for position in positions)


def root_cause_lines(root_cause: dict[str, Any]) -> list[str]:
    """The chain as plain lines, shared by the supervisor's episode text and the issue."""

    decisive = root_cause["decisive"]
    fallout = root_cause["fallout"]
    lines = [
        f"{_steps([attempt['position']])} `{_name(attempt['name'])}` failed: `{_one_line(attempt['message'], 140)}`"
        for attempt in root_cause["attempts"]
    ]
    if root_cause["kind"] == "silent_failure":
        lines.append(
            f"{_steps([decisive['position']])} `{_name(decisive['name'])}` reported success but returned "
            f"an empty result: `{_one_line(decisive['evidence'], 140) or '(empty)'}` ← decisive step"
        )
    else:
        lines.append(
            f"{_steps([decisive['position']])} `{_name(decisive['name'])}` failed: "
            f"`{_one_line(decisive['evidence'], 140)}` ← decisive step"
        )
    if not root_cause.get("linked_value"):
        lines.append(
            f"{_steps(fallout['positions'])} `{_name(fallout['name'])}` failed reading state that "
            f"{_steps([decisive['position']])} should have stored (both are `{_one_line(root_cause.get('via') or '', 40)}` tools) "
            f"({fallout['explained']} of {fallout['examined']} sampled failures trace back to it)"
        )
        return lines
    lines.append(
        f"{_steps(fallout['positions'])} `{_name(fallout['name'])}` failed using values that came "
        f"from {_steps([decisive['position']])}, e.g. `{_one_line(root_cause['linked_value'], 120)}` "
        f"({fallout['explained']} of {fallout['examined']} sampled failures trace back to it)"
    )
    return lines


def redact_sensitive_text(text: str) -> str:
    from src.data.tracing import redact_sensitive_text as redact  # tracing imports this module

    return redact(text)


def root_cause_sections(
    episodes: list[dict[str, Any]],
    trace_url_template: str | None = None,
    provider: str = "unknown",
) -> dict[str, str]:
    """Signature -> issue section for every attributed episode, linked to the decisive step."""

    sections = {}
    for episode in episodes:
        root_cause = episode.get("root_cause")
        if not root_cause:
            continue
        url = trace_url_template.format(trace_id=root_cause["trace_id"]) if trace_url_template else None
        if url and provider == "langfuse":
            # Langfuse opens the trace with this observation selected.
            url = f"{url}?observation={root_cause['decisive']['record_id']}"
        sections[episode["signature"]] = redact_sensitive_text(render_root_cause(root_cause, url))
    return sections


def render_root_cause(root_cause: dict[str, Any], trace_url: str | None = None) -> str:
    """Markdown section for the issue body: the chain, then what to fix."""

    decisive = root_cause["decisive"]
    lines = ["### Root-cause chain", ""]
    lines.extend(f"{index}. {line}" for index, line in enumerate(root_cause_lines(root_cause), 1))
    where = f"`{_name(decisive['name'])}` at {_steps([decisive['position']])} of {root_cause['trace_length']}"
    if trace_url:
        where = f"[{where}]({trace_url})"
    lines.extend(
        (
            "",
            f"The `{_name(root_cause['fallout']['name'])}` errors are fallout. Fix {where}; "
            "the later failures should stop with it.",
        )
    )
    return "\n".join(lines)
