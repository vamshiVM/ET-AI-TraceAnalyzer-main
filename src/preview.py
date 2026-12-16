"""Read-only preview of what the next triage run would see: failures, their cost, their root cause.

Runs only the trace pipeline (run_tracing_pipeline) for one project and window: no
agents, no knowledge base, no GitHub. Prints every episode most costly first, with
its error cost (error_cost.py), failure rate, whether it was only reported as tool text
(soft_errors.py), and the root-cause chain (attribution.py) and Andromeda upstream draft
(ownership.py) exactly as they would be appended to the issue. Safe to run against
production at any time; it only reads traces.

    python -m src.preview --project github-agent --days 7
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    from src.config.settings import DEFAULT_CONFIG, PROJECT_ROOT, MultiProjectSettings
    from src.data.attribution import root_cause_sections
    from src.data.error_cost import cost_summary
    from src.data.ownership import assign_owners, failure_rate, upstream_sections
    from src.data.severity import SeverityScorer
    from src.data.trace_sources import TraceQuery, create_trace_source
    from src.data.tracing import run_tracing_pipeline

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--days", type=float, default=7)
    parser.add_argument("--only-root-causes", action="store_true", help="show only episodes with a chain")
    args = parser.parse_args(argv)
    load_dotenv(Path(PROJECT_ROOT) / "src" / ".env")
    project = MultiProjectSettings.from_toml(args.config, selected_projects={args.project}).projects[0]
    source = create_trace_source(project.telemetry_source)
    to_time = datetime.now(timezone.utc)
    decision = SeverityScorer.from_environment()
    try:
        run = run_tracing_pipeline(
            source,
            TraceQuery(from_time=to_time - timedelta(days=args.days), to_time=to_time,
                       environment=getattr(project.telemetry_source, "environment", None)),
            decision=decision,
        )
        trace_url = source.trace_reference("{trace_id}").url
    finally:
        source.close()
    episodes = [episode for group in run.episode_groups for episode in group]
    assign_owners(episodes, project.clone_url(), project.source_ref)
    chains = root_cause_sections(episodes, trace_url, project.source_provider)
    upstream = upstream_sections(episodes, f"last {args.days:g} day(s)", trace_url)
    soft = sum(1 for e in episodes if e["members"][0].attributes.get("triage.soft_error"))
    stats = run.stats
    out = [
        f"# {args.project}: last {args.days:g} day(s)",
        "",
        f"{stats.raw_error_count} error records in {stats.affected_trace_count} traces → "
        f"{len(episodes)} failure patterns in {len(run.episode_groups)} issue group(s); "
        f"{len(chains)} traced to an earlier decisive step; {soft} reported only as tool text; "
        f"{len(upstream)} belong in Andromeda.",
        "",
    ]
    ranked = sorted(episodes, key=lambda e: -((e.get("error_cost") or {}).get("tokens") or 0))
    for episode in ranked:
        if args.only_root_causes and episode["signature"] not in chains:
            continue
        out += [
            f"## {episode['signature'][:140]}",
            "",
            f"{episode['total_count']} occurrence(s) in {episode['trace_count']} trace(s) · "
            f"error cost: {cost_summary(episode.get('error_cost')) or 'n/a'}"
            + (f" · {rate} failed" if (rate := failure_rate(episode)) else "")
            + (" · reported as tool text, not an ERROR span" if episode["members"][0].attributes.get("triage.soft_error") else ""),
            "",
        ]
        for sections in (chains, upstream):
            if episode["signature"] in sections:
                out += [sections[episode["signature"]], ""]
    sys.stdout.write("\n".join(out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
