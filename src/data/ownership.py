"""Decides whether a failure belongs to the monitored app or to its framework (Andromeda),
and writes the upstream draft for the framework's ones.

The monitored agent (ET-AI-GithubAgent) is built on Andromeda, and many of its tools
(files, shell, todos, task delegation, memory, skills) come from the framework. When
one of those tools fails, the fix belongs in ET-Andromeda (usually a clearer tool
description or a framework bug fix), not in a workaround in the app; the tech lead
rejected exactly such a workaround on #179.

Nothing here lists the framework's tools. app_defined_tools() shallow-clones the app
repository and asks which of the failing tool names its own (non-test) source defines;
a failing tool the app does not define comes from the framework. assign_owners() sets
episode["owner"] from the decisive step: the root-cause step when attribution found
one, else the failing step. When the clone fails nothing is assigned and every episode
stays the app's, so no draft is guessed. upstream_sections() turns each framework-owned
episode into an issue section with a ready-to-paste ET-Andromeda issue: failure rate
over every call of the tool in the window, root cause, error cost and an example trace.

main.py and src.preview call assign_owners after the trace pipeline; create_issue
appends the sections and adds the `owner:andromeda` label, and the run log lists these
failures under "Belongs in Andromeda".
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from typing import Any, Iterable

from src.data.attribution import _one_line, redact_sensitive_text, root_cause_lines
from src.data.error_cost import cost_summary
from src.data.similarity import signature_parts

logger = logging.getLogger(__name__)

_COMMIT = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_TOOL_NAME = re.compile(r"^[A-Za-z_][\w-]*$")
_SOURCE_FILES = ["*.py", ":!tests/**", ":!**/tests/**", ":!**/test_*.py", ":!**/*_test.py"]


def app_defined_tools(clone_url: str, ref: str, names: Iterable[str], timeout_s: float = 120) -> set[str] | None:
    """Which of `names` the app's own source defines as a tool (a function of that name,
    `name="..."`, or `@tool("...")`); None when the repository cannot be read."""

    names = sorted({name for name in names if name and _TOOL_NAME.match(name)})
    if not names:
        return set()
    ref = ref.removeprefix("refs/heads/")
    # Never prompt for credentials on a terminal; fail instead.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    with tempfile.TemporaryDirectory(prefix="triage-owner-") as checkout:
        try:
            if _COMMIT.fullmatch(ref):  # `clone --branch` takes no SHA: fetch the one commit
                for command in (["init", "--quiet"], ["fetch", "--quiet", "--depth", "1", "--", clone_url, ref],
                                ["checkout", "--quiet", "FETCH_HEAD"]):
                    subprocess.run(["git", *command], cwd=checkout, env=env, check=True,
                                   capture_output=True, timeout=timeout_s)
            else:
                subprocess.run(
                    ["git", "clone", "--quiet", "--depth", "1", "--branch", ref, "--", clone_url, checkout],
                    env=env, check=True, capture_output=True, timeout=timeout_s,
                )
            defined = set()
            for name in names:
                pattern = rf"def {name}\(|name\s*=\s*[\"']{name}[\"']|@tool\(\s*[\"']{name}[\"']"
                found = subprocess.run(
                    ["git", "grep", "-qE", pattern, "--", *_SOURCE_FILES],
                    cwd=checkout, env=env, capture_output=True, timeout=timeout_s,
                )
                if found.returncode == 0:
                    defined.add(name)
                elif found.returncode != 1:  # 1 = no match; anything else is a git failure
                    raise subprocess.CalledProcessError(found.returncode, "git grep", stderr=found.stderr)
            return defined
        except (OSError, subprocess.SubprocessError):
            logger.warning("ownership_checkout_failed", exc_info=True)
            return None


def decisive_tool(episode: dict[str, Any]) -> tuple[str | None, str | None]:
    """(operation type, name) of the step to fix: the root cause's decisive step if found."""

    decisive = (episode.get("root_cause") or {}).get("decisive")
    if decisive:
        return decisive.get("operation_type"), decisive.get("name")
    members = episode.get("members") or []
    return (members[0].operation_type, members[0].name) if members else (None, None)


def owner(episode: dict[str, Any]) -> str:
    """"andromeda" when assign_owners found the step to fix outside the app, else "app"."""

    return episode.get("owner") or "app"


def assign_owners(episodes: list[dict[str, Any]], clone_url: str, ref: str) -> None:
    """Set episode["owner"]: "andromeda" when the decisive step is a tool the app does not
    define, else "app". Leaves episodes unassigned (the app's) when the clone fails."""

    tools = {name for operation, name in map(decisive_tool, episodes) if operation == "TOOL"}
    defined = app_defined_tools(clone_url, ref, tools) if tools else set()
    if defined is None:
        return
    for episode in episodes:
        operation, name = decisive_tool(episode)
        episode["owner"] = "andromeda" if operation == "TOOL" and name and name not in defined else "app"


def failure_rate(episode: dict[str, Any]) -> str | None:
    """"24 of 59 `mark_todo_complete` calls", when the window's call count is known."""

    calls = episode.get("tool_calls")
    if not calls:
        return None
    name = episode["members"][0].name  # tool_calls is only set on episodes with members
    return f"{min(episode['total_count'], calls)} of {calls} `{_one_line(name, 80)}` calls"


def render_upstream(episode: dict[str, Any], window: str, trace_url: str | None) -> str:
    """Issue section: why the fix belongs in Andromeda, then the draft upstream issue."""

    _, tool = decisive_tool(episode)
    tool = _one_line(tool, 80)
    signature = episode["signature"]
    first = (episode.get("members") or [None])[0]
    prefix = f"{first.operation_type}/{first.name}/" if first else None
    # Strip the known "TYPE/name/" prefix: a tool name may itself contain "/".
    message = signature[len(prefix):] if prefix and signature.startswith(prefix) else signature_parts(signature)[2]
    message = _one_line(message, 160)
    facts = [f"- **What fails:** `{message}`"]
    if rate := failure_rate(episode):
        facts.append(f"- **How often:** {rate} failed this way ({window}), across {episode['trace_count']} trace(s).")
    else:
        facts.append(f"- **How often:** {episode['total_count']} time(s) ({window}), across {episode['trace_count']} trace(s).")
    if episode.get("root_cause"):
        facts.append("- **Root cause:**")
        facts.extend(f"  {index}. {line}" for index, line in enumerate(root_cause_lines(episode["root_cause"]), 1))
    if cost := cost_summary(episode.get("error_cost")):
        facts.append(f"- **Cost to the agent:** {cost}.")
    if trace_url:
        facts.append(f"- **Example:** [trace]({trace_url})")
    return "\n".join([
        "### Fix belongs in Andromeda",
        "",
        f"`{tool}` is an Andromeda framework tool. Fix it in ET-Andromeda (the tool or its "
        "description) rather than working around it in this repository.",
        "",
        "<details><summary>Draft issue for ET-Andromeda</summary>",
        "",
        f"**Title:** `{tool}`: `{message[:100]}`",
        "",
        *facts,
        "",
        "</details>",
    ])


def upstream_sections(
    episodes: list[dict[str, Any]], window: str, trace_url_template: str | None = None
) -> dict[str, str]:
    """Signature -> upstream section for every Andromeda-owned episode (redacted)."""

    sections = {}
    for episode in episodes:
        if owner(episode) != "andromeda":
            continue
        url = trace_url_template.format(trace_id=episode["representative_trace_id"]) if trace_url_template else None
        sections[episode["signature"]] = redact_sensitive_text(render_upstream(episode, window, url))
    return sections
