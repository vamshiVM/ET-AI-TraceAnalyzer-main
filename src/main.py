"""Command-line entry point and the batch runner behind it.

main() parses the CLI and runs the triage job through Andromeda's managed runtime (in
this process, or submitted to AgentCore). run_dispatch_job is that job: the importable
handler AgentCore calls (src.main:run_dispatch_job), wired here the same way
ET-AI-GithubAgent wires its own run_dispatch_job. run_configured_batch loads src/.env and
the triage TOML, then run_batch triages each project: pull the last window of
failures from its source, build episodes, triage them in parallel, write the JSON
artifact under runs/<project>/, and post the human-readable run report as a
comment on every GitHub issue the run opened.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
from pathlib import Path
from threading import BoundedSemaphore, Semaphore
import time
import traceback
from typing import Any
from uuid import uuid4

# andromeda.runtime loads nothing from andromeda.core or langfuse, so importing it here is
# safe before configure_andromeda_langfuse() and the runtime secret bundle run.
from andromeda.runtime import (
    AgentCoreRuntimeConfig,
    ManagedApplication,
    ManagedRuntime,
    RuntimeInvocationContext,
    RuntimeJobConfig,
)
from dotenv import load_dotenv
from pydantic import Field

from src.runtime_secrets import ensure_runtime_secrets
from src.config.settings import (
    DEFAULT_CONFIG,
    PROJECT_ROOT,
    MultiProjectSettings,
    ObservabilitySettings,
    StrictModel,
    TriageSettings,
    configure_andromeda_langfuse,
)
from src.data.data_models import TraceReference
from src.data.error_cost import cost_summary
from src.data.ownership import assign_owners, owner, upstream_sections
from src.data.severity import SeverityScorer, describe_severity
from src.data.metrics import ModelCallMetrics, StageRecorder, latency_summary

logger = logging.getLogger(__name__)
_LOG_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "asctime",
    "message",
}


class _ContextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        if not (record.name == "__main__" or record.name.startswith("src.")):
            return rendered
        context = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _LOG_RECORD_FIELDS and not key.startswith("_")
        }
        if context:
            rendered += " " + json.dumps(context, default=str, sort_keys=True)
        return rendered


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch recent trace failures from configured telemetry sources and "
            "triage them with bounded Andromeda workflows."
        )
    )
    parser.add_argument(
        "--config",
        dest="config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="triage TOML file (default: deploy/production.toml)",
    )
    parser.add_argument(
        "--project",
        action="append",
        dest="projects",
        help="Process only this configured project key; repeatable",
    )
    parser.add_argument(
        "--window-minutes",
        type=int,
        help="Override the configured trace lookback window",
    )
    parser.add_argument(
        "--max-workflows",
        type=int,
        help="Override concurrent episode workflows per project (1-4)",
    )
    parser.add_argument(
        "--max-active-projects",
        type=int,
        help="Override concurrent source projects",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Exercise decisions without creating GitHub issues or KB pages",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate config and referenced secrets, then exit",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logs")
    parser.add_argument(
        "--submit",
        metavar="IDEMPOTENCY_KEY",
        help="Submit as a background job with this idempotency key and print its run reference",
    )
    return parser


def configure_logging(is_verbose: bool) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        _ContextFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logging.basicConfig(
        level=logging.DEBUG if is_verbose else logging.INFO,
        handlers=[handler],
        force=True,
    )


def _build_run_id() -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{timestamp}-{uuid4().hex[:8]}"


def _print_metrics(result_path: str | Path, metrics: dict) -> None:
    print(json.dumps({"result_path": str(result_path), "metrics": metrics}, indent=2, default=str))


def attach_analysis_trace_metadata(
    results,
    observability: ObservabilitySettings,
):
    """Attach optional detailed Andromeda/Langfuse references to results."""

    detail = observability.andromeda_langfuse
    if not detail.enabled:
        return results
    from langfuse import Langfuse

    host = (detail.host or os.getenv(detail.host_env) or "").rstrip("/")
    instance_id = detail.project_id or "andromeda"
    for result in results:
        if result.status == "skipped":
            continue
        trace_id = Langfuse.create_trace_id(seed=result.thread_id)
        url = (
            f"{host}/project/{detail.project_id}/traces/{trace_id}"
            if host and detail.project_id
            else None
        )
        reference = TraceReference(
            provider="langfuse",
            source_instance_id=instance_id,
            trace_id=trace_id,
            url=url,
        )
        result.analysis_trace_references.append(reference)
    return results


def _duration(seconds) -> str:
    seconds = float(seconds or 0)
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}m {rest:02d}s"


_PROVENANCE = {
    "exact": "commit recorded on the trace",
    "release_revision": "release version recorded on the trace",
    "partial": "configured branch (trace had partial VCS metadata)",
    "missing": "configured branch (traces carried no commit metadata)",
}


def _render_project_report(artifact: dict) -> str:
    """Render the project artifact as a run debrief a person can skim."""

    def text(value, limit=300):
        value = " ".join(str(value or "").split())
        return value if len(value) <= limit else value[: limit - 1] + "…"

    def counts(values):
        values = Counter(value for value in values if value)
        return ", ".join(f"{key}: {value}" for key, value in sorted(values.items())) or "none"

    def stage_table(stages: dict, title: str) -> list[str]:
        rows = [(name, m) for name, m in stages.items() if name != "total"]
        if not rows:
            return []
        out = [f"### {title}", "", "| Stage | In | Out | Time | Throughput |", "|---|---:|---:|---:|---:|"]
        for name, m in rows:
            per_min = m.get("throughput_per_min")
            # Throughput is only meaningful for stages that took a measurable time.
            rate = f"{per_min:,.0f}/min" if per_min and float(m.get("elapsed_s") or 0) >= 1 else ""
            out.append(
                f"| {name.replace('_', ' ')} | {m.get('input_count', '')} | {m.get('output_count', '')} "
                f"| {_duration(m.get('elapsed_s'))} | {rate} |"
            )
        return out + [""]

    def latency_line(summary: dict) -> str:
        return (
            f"avg {_duration(summary.get('average_s'))} · p50 {_duration(summary.get('p50_s'))}"
            f" · p95 {_duration(summary.get('p95_s'))} · max {_duration(summary.get('max_s'))}"
        )

    tracing, metrics, episodes = artifact["tracing"], artifact["metrics"], artifact["episodes"]
    stages, runner, models = metrics.get("stages", {}), metrics.get("runner", {}), metrics.get("models", {})
    total_s = stages.get("total", {}).get("elapsed_s") or tracing.get("elapsed_s", 0) + runner.get("elapsed_s", 0)
    mode = "dry run" if artifact.get("dry_run") else "live"
    lines = [
        f"# Triage run report — {artifact['project_key']}",
        "",
        f"**Run** `{artifact['run_id']}` · **Status** {artifact['status']} ({mode}) · "
        f"**Repository** `{artifact['repository']}` · **Total time** {_duration(total_s)}",
        f"**Window** {artifact['window']['from']} → {artifact['window']['to']}",
        "",
        "## Summary",
        "",
    ]

    # Classify each episode once; the sections below are views over these lists.
    new, known, deferred, failed, skipped, kb_updates = [], [], [], [], [], []
    for episode in episodes:
        reports = episode.get("specialist_reports") or {}
        decision = episode.get("supervisor_decision") or {}
        actions = decision.get("actions", [])
        kb_hits = [r for r in reports.get("knowledge_base", {}).get("results", []) if r.get("match_kind") in ("exact", "semantic")]
        gh_hits = [r for r in reports.get("github", {}).get("results", []) if r.get("match_kind") in ("signature_marker", "semantic")]
        outcomes = {d.get("outcome") for d in decision.get("decisions", [])}
        entry = {
            "signature": text((episode.get("signatures") or ["unknown failure"])[0], 160),
            "related": len(episode.get("signatures", [])) - 1,
            "occurrences": episode.get("occurrence_count", 0),
            # Only writes that made (or in a dry run would make) something new; "existing"/"linked" matched what was there.
            "issue": next((a.get("reference") for a in actions if a.get("action") == "create_issue" and a.get("status") in ("created", "dry_run") and a.get("reference")), None),
            "page": next((a.get("reference") for a in actions if a.get("action") == "add_kb_page" and a.get("status") in ("created", "dry_run") and a.get("reference")), None),
            "kb_hits": kb_hits,
            "gh_hits": gh_hits,
            "rationale": text(next((d.get("rationale") for d in decision.get("decisions", [])), "")),
            "root_cause": next((text(c.get("root_cause")) for c in reports.get("code_investigations", []) if c.get("root_cause")), None),
            "evidence": [f"{e.get('path')}{':' + e['symbol'] if e.get('symbol') else ''}" for c in reports.get("code_investigations", []) for e in c.get("evidence", [])][:3],
            "error": episode.get("error"),
            "skip_reason": episode.get("skip_reason"),
            "severity": (reports.get("severity") or {}).get("severity"),
            "severity_report": reports.get("severity"),
            "outcomes": outcomes,
        }
        kb_updates.extend(a for a in actions if a.get("action") == "update_kb_page")
        if episode.get("status") == "failed":
            failed.append(entry)
        elif episode.get("status") == "skipped":
            skipped.append(entry)
        elif entry["issue"] or entry["page"]:
            new.append(entry)
        elif "defer" in outcomes or any(d.get("status") == "ambiguous" for d in decision.get("decisions", [])):
            deferred.append(entry)
        elif kb_hits or gh_hits:
            known.append(entry)
        else:
            deferred.append(entry)

    created_issues = sum(1 for e in new if e["issue"])
    created_pages = sum(1 for e in new if e["page"])
    recurrences = sum(e["occurrences"] for e in known)
    source = artifact["source"]
    lines.append((
        f"Read {tracing['raw_error_count']} error records from {tracing['affected_trace_count']} traces "
        f"in {source['type']} source `{source['instance_id']}` and grouped them into "
        f"{tracing['similarity_group_count']} episode(s). "
        + (f"{len(new)} new failure(s): {created_issues} GitHub issue(s) filed and {created_pages} knowledge base page(s) written. " if new else "No new failures. ")
        + (f"{len(known)} already documented failure(s) recurred {recurrences} time(s); no write was needed. " if known else "")
        + (f"{len(deferred)} deferred for lack of evidence. " if deferred else "")
        + (f"{len(failed)} failed. " if failed else "")
        + (f"{len(skipped)} skipped as already processed." if skipped else "")
    ).strip())
    lines.append("")

    def label(e):
        tag = f" [{describe_severity(e['severity_report'])}]" if e["severity"] else ""
        return f"**{e['signature']}**{tag}" + (f" (+{e['related']} related)" if e["related"] > 0 else "")

    rank = {level: index for index, level in enumerate(("critical", "high", "medium", "low"))}
    for group in (new, known, deferred):
        group.sort(key=lambda e: rank.get(e["severity"], len(rank)))
    scored = Counter(e["severity"] for e in new + known + deferred if e["severity"])
    if scored:
        lines.insert(len(lines) - 1, "Severity: " + ", ".join(f"{level} {scored[level]}" for level in rank if scored.get(level)) + ".")

    lines += ["## Findings", ""]
    if not episodes:
        lines += ["No episodes required analysis.", ""]
    if new:
        lines += [f"### New failures ({len(new)})", ""]
        for e in new:
            parts = [label(e)]
            if e["issue"]:
                parts.append(f"issue {e['issue']}")
                if not e["outcomes"] & {"create_issue", "create_issue_and_add_kb"}:
                    # The issue tool runs before the final decision, which cannot take it back.
                    parts.append(f"⚠️ filed, but the supervisor then decided {', '.join(sorted(map(str, e['outcomes']))) or 'nothing'}: review it")
            if e["page"]:
                parts.append(f"KB page `{e['page']}`")
            if e["occurrences"]:
                parts.append(f"{e['occurrences']} occurrence(s)")
            lines.append("- " + " · ".join(parts))
            if e["root_cause"]:
                lines.append(f"  - Root cause: {e['root_cause']}")
            if e["evidence"]:
                lines.append(f"  - Evidence: {', '.join(e['evidence'])}")
        lines.append("")
    if known:
        lines += [f"### Known failures that recurred ({len(known)})", ""]
        for e in known:
            refs = [f"`{h.get('page')}` → {h.get('issue_url') or 'no linked issue'} ({h.get('status') or 'status unknown'})" for h in e["kb_hits"]]
            refs += [f"{h.get('url') or '#' + str(h.get('issue_number'))} ({h.get('state')})" for h in e["gh_hits"]]
            refs = list(dict.fromkeys(refs))  # one line per page even when several signatures share it
            lines.append(f"- {label(e)} · {'; '.join(refs)} · {e['occurrences']} occurrence(s) in window")
        lines.append("")
    if kb_updates:
        lines += [f"### Knowledge base status updates ({len(kb_updates)})", ""]
        lines += [f"- `{a.get('reference')}` ({a.get('status')})" for a in kb_updates] + [""]
    if deferred:
        lines += [f"### Deferred, no write ({len(deferred)})", ""]
        lines += [
            f"- {label(e)}" + (f" · {e['occurrences']} occurrence(s)" if e["occurrences"] else "")
            + f" · {e['rationale'] or 'no rationale recorded'}"
            for e in deferred
        ] + [""]
    if failed:
        lines += [f"### Failed ({len(failed)})", ""]
        lines += [f"- {label(e)} · {text(e['error'])}" for e in failed] + [""]
    if skipped:
        lines += [f"### Skipped ({len(skipped)})", ""]
        lines += [f"- {label(e)} · {e['skip_reason']}" for e in skipped] + [""]

    lines += ["## Pipeline metrics", ""]
    lines.append(
        f"**Round trip** {_duration(total_s)} · trace collection {_duration(tracing.get('elapsed_s'))} · "
        f"analysis {_duration(runner.get('elapsed_s'))} · persistence {_duration(stages.get('persist_result', {}).get('elapsed_s'))}"
    )
    lines.append("")
    lines += stage_table(tracing.get("stages", {}), "Trace collection")
    lines += stage_table(stages, "Run stages")
    if runner.get("task_count"):
        lines.append(
            f"**Episodes** {runner['task_count']} across {runner.get('active_lane_count', '?')} lane(s) · "
            f"latency {latency_line(runner.get('episode_latency', {}))} · "
            f"queue wait avg {_duration(runner.get('episode_queue_latency', {}).get('average_s'))}"
        )
        lines.append("")
    if models.get("completed_call_count"):
        lines += [
            f"**Model calls** {models['completed_call_count']} completed, {models.get('failed_call_count', 0)} failed · "
            f"{latency_line(models.get('latency', {}))}",
            "",
        ]
        by_role = models.get("latency_by_role", {})
        if by_role:
            lines += ["| Role | Calls | Avg | p95 | Max |", "|---|---:|---:|---:|---:|"]
            for role, s in sorted(by_role.items()):
                lines.append(f"| {role} | {s.get('count', 0)} | {_duration(s.get('average_s'))} | {_duration(s.get('p95_s'))} | {_duration(s.get('max_s'))} |")
            lines.append("")
    src = tracing.get("source", {})
    if src.get("request_attempt_count"):
        lines.append(
            f"**Telemetry source** {src['request_attempt_count']} request(s), {src.get('retry_count', 0)} retried, "
            f"{src.get('response_item_count', 0):,} records returned · request latency {latency_line(src.get('request_latency', {}))}"
        )
        lines.append("")

    lines += ["## Provenance and caveats", ""]
    prov = Counter(e.get("trace_source_provenance") for e in episodes if e.get("trace_source_provenance"))
    for code, n in sorted(prov.items()):
        revisions = sorted({(e.get("analysis_revision") or "")[:12] for e in episodes if e.get("trace_source_provenance") == code} - {""})
        lines.append(f"- Source code analyzed at {_PROVENANCE.get(code, code)} for {n} episode(s)" + (f" (`{'`, `'.join(revisions)}`)" if revisions else "") + ".")
    if artifact.get("failed_traces"):
        lines.append(f"- Trace fetch failures: {len(artifact['failed_traces'])} ({counts(f.get('error_type') for f in artifact['failed_traces'])}).")
    else:
        lines.append("- Trace fetch failures: none.")
    investigations = sum(len((e.get("specialist_reports") or {}).get("code_investigations", [])) for e in episodes)
    lines.append(f"- Code investigations run: {investigations}.")
    analysis_links = [r.get("url") for e in episodes for r in e.get("analysis_trace_references", []) if r.get("url")]
    if analysis_links:
        lines.append(f"- Agent traces: " + ", ".join(analysis_links[:5]) + (f" (+{len(analysis_links) - 5} more in the JSON artifact)" if len(analysis_links) > 5 else ""))
    lines.append(f"- Full details: `triage_{artifact['run_id']}.json` beside this report.")
    return "\n".join(lines).rstrip() + "\n"


def _issue_refs(episode: dict, issue_repository: str) -> list[str]:
    """Issues an episode created or matched, as `#N` in the issue repository and `org/repo#N`
    elsewhere, so GitHub renders them as links."""

    urls = [a.get("reference") for a in (episode.get("supervisor_decision") or {}).get("actions", [])
            if a.get("action") == "create_issue"]
    reports = episode.get("specialist_reports") or {}
    urls += [r.get("issue_url") for r in reports.get("knowledge_base", {}).get("results", [])
             if r.get("match_kind") in ("exact", "semantic")]
    urls += [r.get("url") for r in reports.get("github", {}).get("results", [])
             if r.get("match_kind") in ("signature_marker", "semantic")]
    refs = []
    for url in urls:
        match = re.search(r"github\.com/([^/]+/[^/]+)/issues/(\d+)", url or "")
        if match:
            refs.append(f"#{match[2]}" if match[1] == issue_repository else f"{match[1]}#{match[2]}")
    return list(dict.fromkeys(refs))


def _run_log_update(artifact: dict, created_issues: list[int], issue_repository: str) -> tuple[str, str | None]:
    """The run log's new body (latest run status) and, only when a human should look, a comment."""

    def text(value, limit=300):
        value = " ".join(str(value or "").split())
        return value if len(value) <= limit else value[: limit - 1] + "…"

    episodes, tracing, window = artifact["episodes"], artifact["tracing"], artifact["window"]
    follow_ups = artifact.get("follow_ups", [])
    decisions = {id(e): (e.get("supervisor_decision") or {}).get("decisions", []) for e in episodes}
    deferred = [e for e in episodes if e["status"] == "completed" and any(d.get("outcome") == "defer" for d in decisions[id(e)])]
    failed = [e for e in episodes if e["status"] == "failed"]
    regressions = [f for f in follow_ups if f["action"].startswith("regression")]
    recurring = [f for f in follow_ups if f["action"] == "recurrence_commented"]
    start, end = (window[key][:16].replace("T", " ") for key in ("from", "to"))
    body = "\n".join([
        f"Heartbeat for scheduled trace triage of **{artifact['project_key']}** (`{artifact['repository']}`). "
        "This description is replaced after every live run; a comment is added only when a run needs a human.",
        "",
        "| | |",
        "|---|---|",
        f"| Last run | `{artifact['run_id']}` |",
        f"| Status | {artifact['status']} |",
        f"| Window | {start} → {end} UTC |",
        f"| Error records / traces | {tracing['raw_error_count']} / {tracing['affected_trace_count']} |",
        f"| Episodes | {len(episodes)}: {len(created_issues)} new issue(s), {len(deferred)} deferred, {len(failed)} failed |",
        f"| Known issues updated | {len(recurring)} still occurring, {len(regressions)} regression(s) |",
        f"| Trace load failures | {len(artifact.get('failed_traces', []))} |",
    ])
    if episodes:
        rows = [
            "", "### Episodes this run, most costly first", "",
            "| Failure | Occurrences | Error cost | Outcome | Issue |", "|---|---:|---|---|---|",
        ]

        def cost_rank(e):
            cost = e.get("error_cost") or {}
            return (-(cost.get("tokens") or 0), -(cost.get("recovery_calls") or 0), -e.get("occurrence_count", 0))

        for e in sorted(episodes, key=cost_rank):
            outcome = "failed" if e["status"] == "failed" else "deferred" if e in deferred else (
                "new issue" if any(a.get("action") == "create_issue" and a.get("status") == "created"
                                   for a in (e.get("supervisor_decision") or {}).get("actions", [])) else "known")
            refs = " ".join(_issue_refs(e, issue_repository)) or "none"
            if e.get("owner") == "andromeda":
                outcome += " · Andromeda"
            cost = cost_summary(e.get("error_cost")) or "n/a"
            rows.append(f"| `{text(e['signatures'][0], 90)}` | {e.get('occurrence_count', 0)} | {cost} | {outcome} | {refs} |")
        body += "\n" + "\n".join(rows)
    if andromeda := [e for e in episodes if e.get("owner") == "andromeda"]:
        body += "\n\n### Belongs in Andromeda\n\nThese fail in Andromeda framework tools; each issue carries a draft for ET-Andromeda.\n\n"
        body += "\n".join(
            f"- `{text(e['signatures'][0], 120)}`: {' '.join(_issue_refs(e, issue_repository)) or 'no issue yet'}"
            for e in andromeda
        )
    # The full run report, one heading level down so it nests under the heartbeat.
    report = "\n".join("#" + line if line.startswith("#") else line for line in _render_project_report(artifact).splitlines())
    body += "\n\n---\n\n" + report
    if len(body) > 60_000:  # GitHub rejects issue bodies over 65,536 characters
        body = body[:60_000] + "\n\n_Truncated; the full run is in the JSON artifact._"
    lines = [f"- New issue: https://github.com/{issue_repository}/issues/{number}" for number in created_issues]
    lines += [f"- Regression: {f['issue']}" for f in regressions]
    for e in deferred:
        rationale = next((d.get("rationale") for d in decisions[id(e)] if d.get("outcome") == "defer"), "")
        lines.append(f"- Deferred, needs review: `{text(e['signatures'][0], 160)}` ({e.get('occurrence_count', 0)} occurrence(s)): {text(rationale)}")
    lines += [f"- Failed: `{text(e['signatures'][0], 160)}`: {text(e.get('error'))}" for e in failed]
    if artifact.get("failed_traces"):
        lines.append(f"- {len(artifact['failed_traces'])} trace(s) could not be loaded; their failures were not triaged.")
    lines += [f"- Follow-up failed for {f['issue']}: {text(f.get('error'))}" for f in follow_ups if f["action"] == "failed"]
    attention = f"**Run `{artifact['run_id']}`** ({start} → {end} UTC) needs attention:\n\n" + "\n".join(lines) if lines else None
    return body, attention


def _window_label(window_minutes: int) -> str:
    days, minutes = divmod(window_minutes, 1440)
    return f"last {days} day(s)" if not minutes else f"last {window_minutes} min"


def _validate_project(settings: TriageSettings) -> None:
    if not settings.database_url:
        raise RuntimeError("A durability database URL is required")
    if not settings.is_dry_run and not settings.github_token:
        raise RuntimeError(
            f"GitHub token is required for live project {settings.project_key!r}"
        )


def _query_window(
    settings: TriageSettings,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """The last `window_minutes`, ending at `now` floored to the hour (or to the window, if
    shorter). Runs scheduled on the window grid then tile exactly, despite start jitter."""

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("current time must include a timezone")
    step = 60 * min(settings.window_minutes, 60)
    end = datetime.fromtimestamp(int(now.timestamp()) // step * step, timezone.utc)
    return end - timedelta(minutes=settings.window_minutes), end


def _created_issue_numbers(results) -> list[int]:
    """Issue numbers this run opened, from the supervisor's create_issue actions."""

    numbers = []
    for result in results:
        decision = result.supervisor_decision
        for action in (decision.actions if decision else []):
            match = re.search(r"/issues/(\d+)$", action.reference or "") if action.action == "create_issue" and action.status == "created" else None
            if match:
                numbers.append(int(match.group(1)))
    return sorted(set(numbers))


def _build_kb_driver(settings: TriageSettings):
    """Build the per-project PostgreSQL VFS driver backing the knowledge base.

    Kept as a module-level seam so tests can substitute an in-memory driver.
    """

    import psycopg
    from andromeda.tools.vfs_filesystem import PostgresFilesystemDriver

    dsn = settings.database_url

    def connect():
        return psycopg.connect(dsn, connect_timeout=5, options="-c statement_timeout=5000")

    # Parallel project startups race on the DDL; serialize them on one advisory lock.
    with connect() as connection:
        connection.execute("SET LOCAL statement_timeout = '30s'")
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('triage_schema'))")
        return PostgresFilesystemDriver(
            connection_factory=connect,
            namespace_key=f"kb:{settings.project_key}",
            ensure_schema=True,
        )


def run_project(
    settings: TriageSettings,
    *,
    observability: ObservabilitySettings | None = None,
    request_gate: Semaphore | None = None,
    clone_url: str | None = None,
    batch_id: str | None = None,
    code_workspace_backend: str = "bubblewrap_process",
) -> dict:
    """Process one project without sharing source adapters or artifacts."""

    from src.agents.factory import AgentFactory
    from src.agents.orchestration import ParallelEpisodeRunner
    from src.data.trace_sources import TraceQuery, create_trace_source
    from src.data.tracing import run_tracing_pipeline
    from src.tools.tool import GitHubApiGateway, KnowledgeBaseStore, TriageToolRuntime, update_run_log

    observability = observability or ObservabilitySettings()
    started = time.perf_counter()
    run_id = _build_run_id()
    log_context = {
        "batch_id": batch_id,
        "project_key": settings.project_key,
        "run_id": run_id,
        "provider": settings.source_provider,
        "source_instance_id": settings.source_instance_id,
    }
    metrics = StageRecorder("project", logger, log_context, root_span=True)
    with metrics.observe("validate_configuration"):
        _validate_project(settings)
    source = None
    if request_gate is None:
        request_gate = BoundedSemaphore(settings.max_workflows)
    try:
        with metrics.observe("initialize_source") as metric:
            source = create_trace_source(
                settings.telemetry_source,
                request_gate=request_gate,
            )
            metric["output_count"] = 1
        with metrics.observe("resolve_query_window") as metric:
            from_time, to_time = _query_window(
                settings,
                now=getattr(source, "safe_through", None),
            )
            metric["window_seconds"] = (to_time - from_time).total_seconds()
        logger.info(
            "triage_project_started",
            extra={
                **log_context,
                "from_time": from_time.isoformat(),
                "to_time": to_time.isoformat(),
            },
        )
        # Judges which tool results report a failure (soft errors); None without a decision model.
        decision = SeverityScorer.from_environment()
        with metrics.observe("trace_pipeline") as metric:
            tracing_run = run_tracing_pipeline(
                source,
                TraceQuery(
                    from_time=from_time,
                    to_time=to_time,
                    environment=getattr(settings.telemetry_source, "environment", None),
                ),
                max_workers=settings.max_workflows,
                decision=decision,
            )
            trace_url_template = source.trace_reference("{trace_id}").url
            metric.update(
                output_count=tracing_run.stats.similarity_group_count,
                error_count=tracing_run.stats.raw_error_count,
                trace_count=tracing_run.stats.affected_trace_count,
            )
        with metrics.observe("assign_owners") as metric:
            episodes = [episode for group in tracing_run.episode_groups for episode in group]
            assign_owners(episodes, clone_url or settings.clone_url(), settings.source_ref)
            metric["output_count"] = sum(owner(episode) == "andromeda" for episode in episodes)
    finally:
        if source is not None:
            source.close()

    with metrics.observe(
        "build_episode_tasks",
        input_count=tracing_run.stats.similarity_group_count,
    ) as metric:
        tasks = tracing_run.episode_tasks(
            organization=settings.organization,
            repository=settings.repository,
            project_key=settings.project_key,
        )
        metric["output_count"] = len(tasks)

    runner = None
    tool_runtime = None
    issue_organization, issue_repository = settings.issue_target
    issue_gateway = GitHubApiGateway(
        organization=issue_organization,
        repository=issue_repository,
        token=settings.github_token,
    )
    with metrics.observe("initialize_analyzer") as metric:
        if tasks:
            kb_driver = _build_kb_driver(settings)
            knowledge_base = KnowledgeBaseStore(kb_driver)
            tool_runtime = TriageToolRuntime(
                GitHubApiGateway(
                    organization=settings.organization,
                    repository=settings.repository,
                    token=settings.github_token,
                ),
                knowledge_base,
                issue_github=issue_gateway,
                is_dry_run=settings.is_dry_run,
                source_provider=settings.source_provider,
                source_instance_id=settings.source_instance_id,
                trace_url_template=trace_url_template,
                model_concurrency=settings.max_workflows,
                project_key=settings.project_key,
            )
            from src.data.attribution import root_cause_sections

            all_episodes = [episode for task in tasks for episode in task.episodes]
            tool_runtime.root_causes = root_cause_sections(
                all_episodes, trace_url_template, settings.source_provider
            )
            tool_runtime.error_costs = {
                episode["signature"]: episode["error_cost"]
                for episode in all_episodes
                if episode.get("error_cost")
            }
            tool_runtime.cost_window = _window_label(settings.window_minutes)
            tool_runtime.upstream = upstream_sections(all_episodes, tool_runtime.cost_window, trace_url_template)
            agent_factory = AgentFactory.from_file(
                settings.andromeda_config_path,
                tool_runtime,
            )
            runner = ParallelEpisodeRunner(
                agent_factory,
                kb_driver,
                clone_url or settings.clone_url(),
                settings.source_ref,
                settings.max_workflows,
                record_sightings=not settings.is_dry_run,
                code_workspace_backend=code_workspace_backend,
            )
            metric.update(
                output_count=1,
                status="ready",
                knowledge_base_namespace=f"kb:{settings.project_key}",
                knowledge_base_page_count=len(knowledge_base.page_paths()),
                model_concurrency=settings.max_workflows,
            )
        else:
            metric.update(output_count=0, status="not_required")
            logger.info("triage_run_no_episodes", extra=log_context)
    with metrics.observe("analyze_episodes", input_count=len(tasks)) as metric:
        results = runner.run(tasks, run_id) if runner else []
        metric.update(
            output_count=len(results),
            completed_count=sum(result.status == "completed" for result in results),
            failed_count=sum(result.status == "failed" for result in results),
            skipped_count=sum(result.status == "skipped" for result in results),
        )
    with metrics.observe("attach_analysis_trace_metadata", input_count=len(results)) as metric:
        attach_analysis_trace_metadata(results, observability)
        metric["output_count"] = len(results)

    failed_count = sum(result.status == "failed" for result in results)
    skipped_count = sum(result.status == "skipped" for result in results)
    runner_metrics = runner.metrics if runner else {
        "configured_lane_count": settings.max_workflows,
        "active_lane_count": 0,
        "task_count": 0,
        "status_counts": {},
        "stages": {},
        "episode_latency": latency_summary([]),
        "episode_queue_latency": latency_summary([]),
        "episode_latency_by_lane": {},
        "lanes": {},
    }
    project_metrics = {
        "stages": metrics.stages,
        "runner": runner_metrics,
        "models": tool_runtime.model_metrics.stats() if tool_runtime else ModelCallMetrics().stats(),
        "episode_latency": latency_summary(
            [result.elapsed_s for result in results],
            wall_elapsed_s=metrics.stages["analyze_episodes"]["elapsed_s"],
        ),
    }
    follow_ups: list[dict] = []
    with metrics.observe("follow_up_known_issues", input_count=len(results)) as metric:
        if tool_runtime is not None and not settings.is_dry_run:
            follow_ups = tool_runtime.follow_up(results, (from_time, to_time), run_id)
        metric["output_count"] = len(follow_ups)
    result_path = settings.run_directory / f"triage_{run_id}.json"
    artifact = {
        "schema_version": 4,
        "batch_id": batch_id,
        "project_key": settings.project_key,
        "status": (
            "failed" if failed_count or tracing_run.failed_traces else "completed"
        ),
        "dry_run": settings.is_dry_run,
        "repository": f"{settings.organization}/{settings.repository}",
        "source": {
            "type": settings.source_provider,
            "instance_id": settings.source_instance_id,
        },
        "run_id": run_id,
        "window": {"from": from_time.isoformat(), "to": to_time.isoformat()},
        "tracing": tracing_run.stats.model_dump(mode="json"),
        "failed_traces": [
            failure.model_dump(mode="json") for failure in tracing_run.failed_traces
        ],
        "source_trace_references": [
            reference.model_dump(mode="json")
            for reference in tracing_run.source_trace_references
        ],
        "analysis_trace_references": [
            reference.model_dump(mode="json")
            for result in results
            for reference in result.analysis_trace_references
        ],
        "metrics": project_metrics,
        "episodes": [result.model_dump(mode="json") for result in results],
        "follow_ups": follow_ups,
    }
    with metrics.observe("persist_result", input_count=len(results)) as metric:
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(artifact, indent=2),
            encoding="utf-8",
        )
        metric.update(output_count=1, bytes_written=result_path.stat().st_size)
    # The human report lives on the issues this run opened; a run that opened none has no
    # report. Issues filed in the team's own repo skip it: the run log carries the report.
    created_issues = _created_issue_numbers(results)
    report_issues: list[str] = []
    with metrics.observe("publish_report", input_count=len(created_issues)) as metric:
        if created_issues and not settings.is_dry_run and not settings.files_in_source_repository:
            report = _render_project_report(artifact)
            for number in created_issues:
                try:
                    report_issues.append(tool_runtime.comment_on_issue(number, report))
                except Exception:
                    logger.exception(
                        "triage_report_comment_failed", extra={**log_context, "issue_number": number}
                    )
        metric.update(output_count=len(report_issues), status="posted" if report_issues else "no_issue")
    run_log = None
    with metrics.observe("update_run_log") as metric:
        if not settings.is_dry_run:
            try:
                run_log = update_run_log(
                    GitHubApiGateway(*settings.run_log_target, token=settings.github_token),
                    settings.project_key,
                    *_run_log_update(artifact, created_issues, f"{issue_organization}/{issue_repository}"),
                )
            except Exception:
                logger.exception("triage_run_log_failed", extra=log_context)
        metric["output_count"] = int(run_log is not None)

    exit_code = int(bool(failed_count or tracing_run.failed_traces))
    total = metrics.finish(
        "total",
        started,
        output_count=len(results),
        status="failed" if exit_code else "completed",
    )
    summary = {
        "project_key": settings.project_key,
        "source": {"type": settings.source_provider, "instance_id": settings.source_instance_id},
        "run_id": run_id,
        "status": "failed" if exit_code else "completed",
        "exit_code": exit_code,
        "episode_count": len(results),
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "failed_trace_count": tracing_run.stats.failed_trace_count,
        "result_path": str(result_path),
        "report_issues": report_issues,
        "follow_ups": follow_ups,
        "run_log": run_log,
        "elapsed_s": total["elapsed_s"],
        "metrics": project_metrics,
    }
    logger.info("triage_project_completed", extra={"batch_id": batch_id, **summary})
    return summary


def _log_crashed_run(project: TriageSettings, batch_id: str, error: Exception) -> None:
    """A crashed project run posts nothing else, so mark it failed on its run-log issue."""

    if project.is_dry_run:
        return
    from src.tools.tool import GitHubApiGateway, update_run_log

    message = f"{type(error).__name__}: {error}"
    body = (
        f"Heartbeat for scheduled trace triage of **{project.project_key}**. "
        "This description is replaced after every live run.\n\n"
        f"**Last run `{batch_id}` crashed** before triage finished: `{message[:500]}`\n\n"
        "Its window was not triaged. Check the runtime logs, then re-run with a wider "
        "`--window-minutes` to cover it."
    )
    try:
        update_run_log(
            GitHubApiGateway(*project.run_log_target, token=project.github_token),
            project.project_key,
            body,
            f"**Run `{batch_id}` crashed** and triaged nothing: `{message[:500]}`",
        )
    except Exception:
        logger.exception("triage_run_log_failed", extra={"batch_id": batch_id, "project_key": project.project_key})


def run_batch(
    settings: MultiProjectSettings,
    *,
    code_workspace_backend: str = "bubblewrap_process",
    emit_metrics=_print_metrics,
) -> int:
    """Run configured projects with bounded cross-project concurrency."""

    started = time.perf_counter()
    batch_id = _build_run_id()
    metrics = StageRecorder("batch", logger, {"batch_id": batch_id}, root_span=True)
    with metrics.observe("schedule_projects", input_count=len(settings.projects)) as metric:
        projects = [
            project.model_copy(
                update={"max_workflows": settings.max_workflows_per_project}
            )
            for project in settings.projects
        ]
        active_count = min(settings.max_active_projects, len(projects))
        clone_urls = {project.project_key: project.clone_url() for project in projects}
        metric.update(
            output_count=active_count,
            project_count=len(projects),
            configured_active_project_limit=settings.max_active_projects,
        )
    summaries = []
    with metrics.observe("execute_projects", input_count=len(projects)) as metric:
        with ThreadPoolExecutor(max_workers=active_count) as pool:
            futures = {}
            for project in projects:
                submitted = time.perf_counter()
                future = pool.submit(
                    run_project,
                    project,
                    observability=settings.observability,
                    clone_url=clone_urls[project.project_key],
                    batch_id=batch_id,
                    code_workspace_backend=code_workspace_backend,
                )
                futures[future] = (project, submitted)
            for future in as_completed(futures):
                project, submitted = futures[future]
                try:
                    summaries.append(future.result())
                except Exception as error:
                    logger.exception(
                        "triage_project_failed",
                        extra={"batch_id": batch_id, "project_key": project.project_key},
                    )
                    summaries.append(
                        {
                            "project_key": project.project_key,
                            "source": {
                                "type": project.source_provider,
                                "instance_id": project.source_instance_id,
                            },
                            "status": "failed",
                            "exit_code": 1,
                            "error": f"{type(error).__name__}: {error}",
                            "elapsed_s": time.perf_counter() - submitted,
                        }
                    )
                    _log_crashed_run(project, batch_id, error)
        metric.update(
            output_count=len(summaries),
            failed_count=sum(summary["exit_code"] != 0 for summary in summaries),
        )

    summaries.sort(key=lambda item: item["project_key"])
    failed_count = sum(summary["exit_code"] != 0 for summary in summaries)
    batch_metrics = {
        "stages": metrics.stages,
        "status_counts": {"completed": len(summaries) - failed_count, "failed": failed_count},
    }
    batch_path = settings.run_directory / f"triage_batch_{batch_id}.json"
    with metrics.observe("persist_batch_result", input_count=len(summaries)) as metric:
        batch_path.parent.mkdir(parents=True, exist_ok=True)
        batch_path.write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "batch_id": batch_id,
                    "project_count": len(projects),
                    "max_active_projects": active_count,
                    "max_workflows_per_project": settings.max_workflows_per_project,
                    "metrics": batch_metrics,
                    "projects": summaries,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        metric.update(output_count=1, bytes_written=batch_path.stat().st_size)
    total = metrics.finish(
        "total",
        started,
        input_count=len(projects),
        output_count=len(summaries),
        status="failed" if failed_count else "completed",
    )
    batch_metrics["elapsed_s"] = total["elapsed_s"]
    emit_metrics(
        batch_path,
        {
            "batch": batch_metrics,
            "projects": {
                summary["project_key"]: summary.get("metrics", {}) for summary in summaries
            },
            "report_issues": {
                summary["project_key"]: summary.get("report_issues", []) for summary in summaries
            },
        },
    )
    return int(bool(failed_count))


def run_configured_batch(arguments, *, code_workspace_backend: str) -> dict:
    """The body of the run_dispatch_job job: load src/.env and the triage TOML, then triage every selected project."""

    configure_logging(arguments.verbose)
    # Explicit startup loading keeps imports side-effect free for tests and tools.
    load_dotenv(Path(PROJECT_ROOT) / "src" / ".env")
    settings = MultiProjectSettings.from_toml(
        arguments.config,
        window_minutes=arguments.window_minutes,
        max_workflows_per_project=arguments.max_workflows,
        is_dry_run=arguments.dry_run,
        max_active_projects=arguments.max_active_projects,
        selected_projects=set(arguments.projects or []),
    )
    if arguments.check_config:
        return {
            "exit_code": 0,
            "configuration": {
                "schema_version": settings.schema_version,
                "projects": [
                    {
                        "key": project.project_key,
                        "source_type": project.source_provider,
                        "source_instance_id": project.source_instance_id,
                        "issue_search_repository": (
                            f"{project.organization}/{project.repository}"
                        ),
                        "issue_write_repository": "/".join(
                            project.issue_target
                        ),
                    }
                    for project in settings.projects
                ],
            },
        }
    configure_andromeda_langfuse(settings.observability)
    from src.data.observability import initialize_observability, shutdown_observability

    initialize_observability(settings.observability)
    try:
        output = {}

        def capture_metrics(result_path, metrics):
            output.update(result_path=str(result_path), metrics=metrics)

        exit_code = run_batch(
            settings,
            code_workspace_backend=code_workspace_backend,
            emit_metrics=capture_metrics,
        )
        return {"exit_code": exit_code, **output}
    finally:
        shutdown_observability()


def _observe_runtime_run(handle) -> int:
    """Wait for a submitted run so failures are visible and never orphaned (as ET-AI-GithubAgent does)."""

    # Log the full reference first: a run_id alone cannot reattach to the provider session.
    print("[dispatch] accepted " + json.dumps({"run_ref": handle.ref.as_dict()}, sort_keys=True), flush=True)
    try:
        result = handle.result()
    except Exception as exc:
        print(f"[dispatch] FAILED provider={handle.provider} run_id={handle.run_id}: {exc}", flush=True)
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        return 1
    exit_code = int(result.get("exit_code", 1))
    print(f"[dispatch] completed provider={handle.provider} run_id={handle.run_id} exit_code={exit_code}", flush=True)
    return exit_code


# ---- Managed runtime dispatch (same shape as ET-AI-GithubAgent's src/main.py) ----

# The AgentCore runtime's name; deploy_runtime.py finds or creates the runtime by it.
APPLICATION_NAME = "trace_triage"

# Submission and result lookups are short control requests, independent of job duration.
# Do not automatically retry a request whose acceptance may already have committed.
AGENTCORE_READ_TIMEOUT_SECONDS = 60


class DispatchConfigError(RuntimeError):
    pass


class TriageRequest(StrictModel):
    """The CLI options a run accepts. Credentials are never part of the request."""

    config: Path | None = None
    projects: list[str] | None = None
    window_minutes: int | None = Field(default=None, ge=1)
    max_workflows: int | None = Field(default=None, ge=1, le=4)
    max_active_projects: int | None = Field(default=None, ge=1)
    dry_run: bool = False
    check_config: bool = False
    verbose: bool = False


def _runtime_provider_name() -> str:
    """Resolve the portable runtime provider, defaulting to this process."""

    provider = (os.getenv("ET_TRIAGE_RUNTIME_PROVIDER") or "local").strip().lower()
    if provider not in {"local", "aws"}:
        raise DispatchConfigError(
            f"Unsupported ET_TRIAGE_RUNTIME_PROVIDER {provider!r}; expected 'local' or 'aws'"
        )
    return provider


def _agentcore_runtime_client(region_name: str | None) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(
        "bedrock-agentcore",
        region_name=region_name,
        config=Config(
            connect_timeout=10,
            read_timeout=AGENTCORE_READ_TIMEOUT_SECONDS,
            tcp_keepalive=True,
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


def _build_dispatch_runtime() -> tuple[ManagedRuntime, ManagedApplication, Any | None]:
    """Construct one process-scoped runtime and its job application."""

    provider = _runtime_provider_name()
    options: AgentCoreRuntimeConfig | None = None
    owned_client: Any | None = None
    if provider == "aws":
        options = AgentCoreRuntimeConfig()
        if not options.runtime_arn:
            raise DispatchConfigError(
                "AWS runtime dispatch requires AWS_AGENTCORE_RUNTIME_ARN or "
                "ANDROMEDA_AWS_RUNTIME_ARN"
            )
        owned_client = _agentcore_runtime_client(options.region_name)
        options.runtime_client = owned_client

    try:
        runtime = ManagedRuntime(
            provider,
            options=options,
            jobs=RuntimeJobConfig(poll_interval=5.0),
        )
        application = runtime.job(run_dispatch_job, name=APPLICATION_NAME)
    except BaseException:
        if owned_client is not None:
            owned_client.close()
        raise
    return runtime, application, owned_client


def run_dispatch_job(request: TriageRequest, context: RuntimeInvocationContext) -> dict:
    """Importable Andromeda job handler shared by local and cloud runtimes.

    Synchronous on purpose: the triage itself is synchronous (threads for lanes and
    projects), and ManagedRuntime runs a sync handler off its event loop.
    """

    ensure_runtime_secrets(context.provider)
    if context.provider == "aws":
        if request.config is not None:
            raise ValueError("AWS configuration is selected by the deployment's TRIAGE_CONFIG")
        config = Path(os.environ.get("TRIAGE_CONFIG") or DEFAULT_CONFIG)
        backend = "local_fs"
    elif context.provider == "local":
        config = request.config or DEFAULT_CONFIG
        backend = "bubblewrap_process"
    else:
        raise ValueError("Triage supports only local and AWS runtimes")
    return run_configured_batch(
        request.model_copy(update={"config": config}),
        code_workspace_backend=backend,
    )


def main() -> int:
    arguments = build_parser().parse_args()
    # Keep .env startup behavior before constructing the runtime client.
    load_dotenv(Path(PROJECT_ROOT) / "src" / ".env")
    runtime, application, runtime_client = _build_dispatch_runtime()
    try:
        request = TriageRequest(**{k: v for k, v in vars(arguments).items() if k != "submit"})
        if runtime.provider.name == "aws":
            request.config = None
        if arguments.submit:
            handle = application.submit(request, idempotency_key=arguments.submit)
            return _observe_runtime_run(handle)
        result = application.invoke(request)
    finally:
        runtime.close()
        if runtime_client is not None:
            runtime_client.close()
    if "configuration" in result:
        print(json.dumps(result["configuration"], indent=2))
    else:
        _print_metrics(result["result_path"], result["metrics"])
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
