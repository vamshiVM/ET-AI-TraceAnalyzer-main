"""Deploys the triage job to AWS Bedrock AgentCore.

CI builds and pushes the `managed_runtime` Docker image, then runs
`python -m src.deploy_runtime --provider aws`. This finds the existing
AgentCore runtime by name (`trace_triage`), creating it on the first deploy, and
points it at the new image with the non-secret environment variables listed in
RUNTIME_DEPLOYMENT_ENV_NAMES. Secrets are never passed here: the running job loads
them itself from Secrets Manager (see runtime_secrets.py).
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from andromeda.runtime import AgentCoreRuntimeConfig, ManagedRuntime

# Kept in sync with src.main (tested), not imported from it: the CI deploy step installs
# only andromeda[runtime-aws], so this module must not load the app.
APPLICATION_IMPORT_PATH = "src.main:run_dispatch_job"
APPLICATION_NAME = "trace_triage"

# Copied from the deployer's environment into the runtime. Only settings and the
# secret's name go here; credential values stay in Secrets Manager.
RUNTIME_DEPLOYMENT_ENV_NAMES = (
    "AWS_REGION",
    "ET_TRIAGE_AWS_SECRET_ID",
    "LAMBDA_API_BASE",
    "LANGFUSE_BASE_URL",
    "TRIAGE_CONFIG",
)


def deployment_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    return {
        name: value.strip()
        for name in RUNTIME_DEPLOYMENT_ENV_NAMES
        if (value := source.get(name, "")).strip()
    }


def require_runtime_credentials(provider: str, environment: Mapping[str, str]) -> None:
    """Reject cloud deployments that cannot load application credentials."""

    if provider == "aws" and not environment.get("ET_TRIAGE_AWS_SECRET_ID"):
        raise ValueError("AWS deployment requires ET_TRIAGE_AWS_SECRET_ID")


def _find_agentcore_runtime_id(control_client: Any) -> str | None:
    """Find the stable runtime created for this application, if it exists."""

    matches: list[str] = []
    request: dict[str, Any] = {}
    while True:
        response = control_client.list_agent_runtimes(**request)
        matches.extend(
            str(summary["agentRuntimeId"])
            for summary in response.get("agentRuntimes", [])
            if summary.get("agentRuntimeName") == APPLICATION_NAME
            and str(summary.get("status", "")).upper() != "DELETING"
            and summary.get("agentRuntimeId")
        )
        next_token = response.get("nextToken")
        if not next_token:
            break
        request["nextToken"] = next_token

    unique_matches = sorted(set(matches))
    if len(unique_matches) > 1:
        raise RuntimeError(
            f"multiple AgentCore runtimes are named {APPLICATION_NAME!r}; "
            "set AWS_AGENTCORE_RUNTIME_ID explicitly"
        )
    return unique_matches[0] if unique_matches else None


def _discover_agentcore_runtime_id(config: AgentCoreRuntimeConfig) -> str | None:
    if config.runtime_id:
        return config.runtime_id

    import boto3

    control_client = boto3.client("bedrock-agentcore-control", region_name=config.region_name)
    try:
        return _find_agentcore_runtime_id(control_client)
    finally:
        close = getattr(control_client, "close", None)
        if callable(close):
            close()


def _csv_env(name: str, environ: Mapping[str, str] | None = None) -> list[str]:
    source = os.environ if environ is None else environ
    return [item.strip() for item in (source.get(name) or "").split(",") if item.strip()]


def network_configuration(environ: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """VPC mode when subnets and security groups are configured, so the job can reach the
    private triage database; otherwise None keeps the SDK default (PUBLIC)."""

    subnets = _csv_env("AGENTCORE_SUBNETS", environ)
    security_groups = _csv_env("AGENTCORE_SECURITY_GROUPS", environ)
    if not subnets and not security_groups:
        return None
    if not subnets or not security_groups:
        raise ValueError("VPC mode requires both AGENTCORE_SUBNETS and AGENTCORE_SECURITY_GROUPS")
    return {
        "networkMode": "VPC",
        "networkModeConfig": {"subnets": subnets, "securityGroups": security_groups},
    }


def build_runtime(provider: str) -> ManagedRuntime:
    if provider == "aws":
        config = AgentCoreRuntimeConfig()
        network = network_configuration()
        if network is not None:
            config.network_configuration = network
        config.runtime_id = _discover_agentcore_runtime_id(config)
        return ManagedRuntime("aws", options=config)
    raise ValueError("cloud deployment provider must be 'aws'")


def deploy(provider: str, image_uri: str) -> dict[str, Any]:
    environment = deployment_environment()
    require_runtime_credentials(provider, environment)
    runtime = build_runtime(provider)
    try:
        application = runtime.job(APPLICATION_IMPORT_PATH, name=APPLICATION_NAME)
        plan = runtime.plan(application, image_uri=image_uri, environment=environment)
        result = runtime.deploy(plan)
        return {
            "provider": result.provider,
            "name": result.name,
            "deployment_id": result.deployment_id,
            "version": result.version,
            "status": result.status,
            "endpoint": result.endpoint,
            "metadata": dict(result.metadata),
        }
    finally:
        runtime.close()


def _write_github_outputs(result: Mapping[str, Any]) -> None:
    output_path = (os.getenv("GITHUB_OUTPUT") or "").strip()
    if not output_path:
        return
    metadata = result.get("metadata") or {}
    values = {
        "deployment_id": result.get("deployment_id"),
        "runtime_arn": metadata.get("agent_runtime_arn"),
        "runtime_id": metadata.get("agent_runtime_id"),
        "runtime_version": result.get("version"),
    }
    with Path(output_path).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            if value is not None:
                output.write(f"{name}={value}\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=("aws",),
        default=(os.getenv("ET_TRIAGE_RUNTIME_PROVIDER") or "aws").strip().lower(),
    )
    parser.add_argument(
        "--image-uri",
        default=(os.getenv("ET_TRIAGE_RUNTIME_IMAGE_URI") or "").strip(),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    if not args.image_uri:
        raise SystemExit("--image-uri or ET_TRIAGE_RUNTIME_IMAGE_URI is required")
    result = deploy(args.provider, args.image_uri)
    _write_github_outputs(result)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
