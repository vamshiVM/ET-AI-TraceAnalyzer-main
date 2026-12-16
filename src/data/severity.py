"""Severity scoring for episode groups: a `systemone` client for Microsoft-Decision-1.1
on the agents' LiteLLM gateway, plus a rule-based baseline and confidence guardrail.

The model answers one multiple-choice question and returns a probability per
level, so `confidence` is a measured probability rather than generated text. The
baseline recomputes severity from signals the pipeline already has (occurrence
counts, self-recovery, root-of-run position) and caps the model's confidence when
the two disagree, so a confident outlier is never reported as certain.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

SEVERITY_LEVELS = ("low", "medium", "high", "critical")

# The model caps each criterion at roughly 45 tokens; keep every entry under ~35 words.
SEVERITY_CRITERIA = {
    "low": (
        "Nobody affected: a test fixture raising on purpose, a non-error misread as an error, "
        "a slip the next turn corrects, a retry that succeeds, a worked-around argument mistake."
    ),
    "medium": (
        "One run or one user affected and a rerun fixes it: a workflow stopping on an error, "
        "a recursion limit, a routing error stalling one job."
    ),
    "high": (
        "Many users or most runs affected, a core feature unusable with no workaround, or wrong "
        "output delivered silently: the same failure recurring across many traces."
    ),
    "critical": (
        "Damage a rerun cannot undo: data loss or corruption, a secret in a trace or issue, "
        "an unbounded loop burning model calls or money, the whole service down."
    ),
}


def baseline_assessment(episodes: list[dict]) -> tuple[str, list[str]]:
    """Rule-of-thumb severity from the episode group's own signals, with the rules that moved it."""

    level, reasons = 1, []  # medium
    total = sum(int(episode.get("total_count") or 0) for episode in episodes)
    traces = max((int(episode.get("trace_count") or 0) for episode in episodes), default=0)
    if episodes and all(episode.get("recovery_observed") for episode in episodes):
        level -= 1
        reasons.append("the agent recovered right after (likely transient)")
    if total >= 20 or traces >= 5:
        level += 1
        reasons.append(f"{total} failures, up to {traces} traces (repeating or widespread)")
    if any(not episode.get("ancestor_chain") for episode in episodes):
        level += 1
        reasons.append("failed at the top of the run, nothing above it caught it")
    return SEVERITY_LEVELS[max(0, min(level, len(SEVERITY_LEVELS) - 1))], reasons


def baseline_severity(episodes: list[dict]) -> str:
    return baseline_assessment(episodes)[0]


def describe_severity(report: dict[str, Any]) -> str:
    """One line for issues and the run log: the level, the confidence, and why. The model
    returns only probabilities, so "why" is its top two choices plus the rules' reasons."""

    level, confidence = report["severity"], report.get("confidence")
    rules = f"rules say {report.get('baseline_severity') or level}"
    if report.get("baseline_reasons"):
        rules += ": " + "; ".join(report["baseline_reasons"])
    parts = [rules]
    if probabilities := report.get("probabilities"):
        top = sorted(probabilities.items(), key=lambda item: -item[1])[:2]
        parts.insert(0, "model " + ", ".join(f"{p:.0%} {name}" for name, p in top))
    if report.get("escalated_from"):
        parts.append(f"raised from {report['escalated_from']}: seen in {report.get('seen_in_runs')} triage runs")
    head = f"{level} (confidence {confidence:.2f})" if confidence is not None else f"{level} (rule baseline)"
    return f"{head}: " + "; ".join(parts)


def calibrated_confidence(model_confidence: float, model_severity: str, baseline: str) -> float:
    """Cap the model's probability by disagreement with the rule baseline."""

    distance = abs(SEVERITY_LEVELS.index(model_severity) - SEVERITY_LEVELS.index(baseline))
    cap = {0: 1.0, 1: 0.6}.get(distance, 0.4)
    return round(min(max(float(model_confidence), 0.0), cap), 3)


# A signature seen in this many live runs (this one included) is a recurring
# problem nobody has fixed, so its severity moves up one level. Tune here.
RECURRENCE_ESCALATION_RUNS = 3


def seen_in_runs(kb_results: list[dict]) -> int:
    """Live runs that saw this group, counting this one: the KB page's counter plus one."""

    return max((int(result.get("seen_in_runs") or 0) for result in kb_results), default=0) + 1


def escalate_for_recurrence(severity: str, runs: int) -> str:
    """Raise severity one level (capped at critical) once the group keeps coming back."""

    if runs < RECURRENCE_ESCALATION_RUNS:
        return severity
    return SEVERITY_LEVELS[min(SEVERITY_LEVELS.index(severity) + 1, len(SEVERITY_LEVELS) - 1)]


DECISION_MODEL = "Microsoft-Decision-1.1"


class SeverityScorer:
    """Ask Microsoft-Decision-1.1 questions through the `systemone` API of the LiteLLM
    gateway the agents already use: it answers with probabilities, never text."""

    def __init__(self, base_url: str, api_key: str, *, model: str = DECISION_MODEL, timeout_s: float = 60.0, client: httpx.Client | None = None) -> None:
        self.url = f"{base_url.rstrip('/')}/systemone"
        self.model = model
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._timeout_s = timeout_s
        self._client = client

    @classmethod
    def from_environment(cls) -> "SeverityScorer | None":
        """The agents' gateway (LAMBDA_API_BASE, LAMBDA_API_KEY), else None: the rule
        baseline sets severity and only LangChain-flagged soft errors are found."""

        base_url = os.environ.get("LAMBDA_API_BASE")
        return cls(base_url, os.environ.get("LAMBDA_API_KEY", "")) if base_url else None

    def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """One systemone request: the answers keyed by question name, plus "model"."""

        post = self._client.post if self._client is not None else httpx.post
        response = post(
            self.url,
            headers=self._headers,
            json={"model": self.model, "state": state, "questions": questions},
            timeout=self._timeout_s,
        )
        response.raise_for_status()
        body = response.json()
        return {**body["answers"], "model": body.get("model")}

    def score(self, state: dict[str, Any]) -> dict[str, Any]:
        """Return {"severity", "confidence", "probabilities", "model"} for one episode group."""

        answers = self.ask(state, {
            "severity": {
                "type": "choice",
                "instructions": "How severe is this failure pattern for the team that owns the repository?",
                "criteria": SEVERITY_CRITERIA,
            }
        })
        answer = answers["severity"]
        if answer.get("choice") not in SEVERITY_LEVELS:
            raise ValueError(f"severity model returned an invalid level: {answer.get('choice')!r}")
        # Rounded: raw 16-digit probabilities look like card numbers to the input guardrail.
        probabilities = {level: round(float(answer["probabilities"][level]), 4) for level in SEVERITY_LEVELS}
        return {
            "severity": answer["choice"],
            "confidence": round(float(answer.get("confidence", probabilities[answer["choice"]])), 4),
            "probabilities": probabilities,
            "model": answers.get("model"),
        }
