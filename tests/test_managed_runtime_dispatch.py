"""Runtime provider selection, --submit, Secrets Manager bundle loading, and the AgentCore deployer."""

import json
import os
from types import SimpleNamespace

import pytest

from src import main as runtime
from src import deploy_runtime, runtime_secrets


def test_local_runtime_binds_the_importable_job_handler(monkeypatch):
    monkeypatch.delenv("ET_TRIAGE_RUNTIME_PROVIDER", raising=False)
    managed, application, runtime_client = runtime._build_dispatch_runtime()
    try:
        assert managed.provider.name == "local"
        assert application.application.import_path == "src.main:run_dispatch_job"
        assert application.application.name == "trace_triage"
        assert runtime_client is None
    finally:
        managed.close()


def test_cloud_dispatch_requires_provider_coordinates(monkeypatch):
    monkeypatch.setenv("ET_TRIAGE_RUNTIME_PROVIDER", "aws")
    monkeypatch.delenv("AWS_AGENTCORE_RUNTIME_ARN", raising=False)
    monkeypatch.delenv("ANDROMEDA_AWS_RUNTIME_ARN", raising=False)
    with pytest.raises(runtime.DispatchConfigError, match="runtime dispatch requires"):
        runtime._build_dispatch_runtime()
    monkeypatch.setenv("ET_TRIAGE_RUNTIME_PROVIDER", "azure")
    with pytest.raises(runtime.DispatchConfigError, match="Unsupported"):
        runtime._build_dispatch_runtime()


def test_agentcore_control_requests_have_a_finite_timeout_without_retries(monkeypatch):
    captured = {}
    client = object()

    def fake_client(service_name, *, region_name, config):
        captured.update(service_name=service_name, region_name=region_name, config=config)
        return client

    monkeypatch.setattr("boto3.client", fake_client)

    assert runtime._agentcore_runtime_client("us-east-1") is client
    assert captured["service_name"] == "bedrock-agentcore"
    assert captured["region_name"] == "us-east-1"
    assert captured["config"].read_timeout == 60
    assert captured["config"].retries == {"total_max_attempts": 1, "mode": "standard"}


def test_deploy_script_targets_the_job_the_runtime_serves():
    managed, application, _ = runtime._build_dispatch_runtime()
    try:
        assert (deploy_runtime.APPLICATION_IMPORT_PATH, deploy_runtime.APPLICATION_NAME) == (
            application.application.import_path, runtime.APPLICATION_NAME
        )
    finally:
        managed.close()


def test_deployment_environment_forwards_configuration_not_credentials():
    environment = deploy_runtime.deployment_environment(
        {
            "AWS_REGION": " us-east-1 ",
            "ET_TRIAGE_AWS_SECRET_ID": " trace-triage/prod ",
            "TRIAGE_CONFIG": "/app/config/triage.toml",
            "GITHUB_TOKEN": "must-not-be-forwarded",
            "TRIAGE_DATABASE_URL": "must-not-be-forwarded",
        }
    )

    assert environment == {
        "AWS_REGION": "us-east-1",
        "ET_TRIAGE_AWS_SECRET_ID": "trace-triage/prod",
        "TRIAGE_CONFIG": "/app/config/triage.toml",
    }


def test_cloud_deployment_requires_a_provider_secret_reference():
    with pytest.raises(ValueError, match="ET_TRIAGE_AWS_SECRET_ID"):
        deploy_runtime.require_runtime_credentials("aws", {})
    deploy_runtime.require_runtime_credentials("aws", {"ET_TRIAGE_AWS_SECRET_ID": "trace-triage/prod"})


def test_agentcore_runtime_discovery_uses_the_stable_name_across_pages():
    class FakeControlClient:
        def list_agent_runtimes(self, **request):
            if not request:
                return {
                    "agentRuntimes": [{"agentRuntimeName": "another_runtime", "agentRuntimeId": "other-id"}],
                    "nextToken": "page-2",
                }
            assert request == {"nextToken": "page-2"}
            return {
                "agentRuntimes": [
                    {"agentRuntimeName": "trace_triage", "agentRuntimeId": "runtime-id", "status": "READY"}
                ]
            }

    assert deploy_runtime._find_agentcore_runtime_id(FakeControlClient()) == "runtime-id"


def test_agentcore_runtime_discovery_rejects_ambiguous_names():
    class FakeControlClient:
        def list_agent_runtimes(self, **_request):
            return {
                "agentRuntimes": [
                    {"agentRuntimeName": "trace_triage", "agentRuntimeId": "runtime-1"},
                    {"agentRuntimeName": "trace_triage", "agentRuntimeId": "runtime-2"},
                ]
            }

    with pytest.raises(RuntimeError, match="multiple AgentCore runtimes"):
        deploy_runtime._find_agentcore_runtime_id(FakeControlClient())


def test_runtime_secret_bundle_is_strict_and_does_not_override(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "direct-value")
    monkeypatch.delenv("TRIAGE_DATABASE_URL", raising=False)
    runtime_secrets._install_secret_bundle(
        json.dumps({"GITHUB_TOKEN": "secret-value", "TRIAGE_DATABASE_URL": "postgresql://db"})
    )

    assert os.environ["GITHUB_TOKEN"] == "direct-value"
    assert os.environ["TRIAGE_DATABASE_URL"] == "postgresql://db"

    with pytest.raises(runtime_secrets.RuntimeSecretError, match="unsupported keys"):
        runtime_secrets._parse_secret_bundle('{"PATH": "/untrusted"}')


def test_runtime_secrets_are_skipped_without_a_reference_or_off_aws(monkeypatch):
    monkeypatch.delenv("ET_TRIAGE_AWS_SECRET_ID", raising=False)
    monkeypatch.setattr(runtime_secrets, "_load_aws_secret", lambda _id: pytest.fail("must not load"))
    runtime_secrets.ensure_runtime_secrets("aws")
    monkeypatch.setenv("ET_TRIAGE_AWS_SECRET_ID", "trace-triage/prod")
    runtime_secrets.ensure_runtime_secrets("local")


def test_deploy_uses_the_same_importable_job_and_versioned_image(monkeypatch):
    captured = {}

    class FakeRuntime:
        def job(self, handler, *, name):
            captured["handler"] = handler
            captured["name"] = name
            return "application"

        def plan(self, application, **kwargs):
            captured["application"] = application
            captured["plan"] = kwargs
            return "plan"

        def deploy(self, plan):
            captured["deployed"] = plan
            return SimpleNamespace(
                provider="aws", name="trace_triage", deployment_id="arn:runtime", version="2",
                status="ready", endpoint=None,
                metadata={"agent_runtime_arn": "arn:runtime", "agent_runtime_id": "runtime-id"},
            )

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr(deploy_runtime, "build_runtime", lambda _provider: FakeRuntime())
    monkeypatch.setattr(
        deploy_runtime, "deployment_environment", lambda: {"ET_TRIAGE_AWS_SECRET_ID": "trace-triage/prod"}
    )

    result = deploy_runtime.deploy("aws", "123456789.dkr.ecr.us-east-1.amazonaws.com/andromeda-runtime:trace-triage-sha")

    assert captured["handler"] == "src.main:run_dispatch_job"
    assert captured["name"] == "trace_triage"
    assert captured["plan"]["environment"] == {"ET_TRIAGE_AWS_SECRET_ID": "trace-triage/prod"}
    assert captured["deployed"] == "plan"
    assert captured["closed"] is True
    assert result["metadata"]["agent_runtime_id"] == "runtime-id"


class _Handle:
    provider = "aws"
    run_id = "run-1"

    def __init__(self, outcome):
        self.ref = SimpleNamespace(as_dict=lambda: {"provider": "aws", "run_id": "run-1", "session_id": "s" * 40})
        self._outcome = outcome

    def result(self):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


@pytest.mark.parametrize(
    ("outcome", "exit_code", "line"),
    [
        ({"exit_code": 0, "result_path": "x"}, 0, "[dispatch] completed provider=aws run_id=run-1 exit_code=0"),
        ({"exit_code": 1, "result_path": "x"}, 1, "[dispatch] completed provider=aws run_id=run-1 exit_code=1"),
        (RuntimeError("secret bundle missing"), 1, "[dispatch] FAILED provider=aws run_id=run-1: secret bundle missing"),
    ],
)
def test_submit_logs_the_run_ref_then_observes_the_result(monkeypatch, capsys, outcome, exit_code, line):
    from src import main as entrypoint

    submitted = {}
    application = SimpleNamespace(
        submit=lambda request, *, idempotency_key: submitted.update(key=idempotency_key) or _Handle(outcome)
    )
    closed = []
    runtime_ = SimpleNamespace(provider=SimpleNamespace(name="aws"), close=lambda: closed.append(True))
    monkeypatch.setattr(runtime, "_build_dispatch_runtime", lambda: (runtime_, application, None))
    monkeypatch.setattr("sys.argv", ["triage", "--submit", "2026-09-28T00:00:00Z"])

    assert entrypoint.main() == exit_code
    out = capsys.readouterr().out
    assert out.startswith('[dispatch] accepted {"run_ref": {"provider": "aws", "run_id": "run-1"')
    assert line in out
    assert submitted["key"] == "2026-09-28T00:00:00Z" and closed == [True]


def test_network_configuration_is_vpc_when_subnets_are_set():
    assert deploy_runtime.network_configuration({}) is None
    assert deploy_runtime.network_configuration(
        {"AGENTCORE_SUBNETS": "subnet-a, subnet-b", "AGENTCORE_SECURITY_GROUPS": "sg-1"}
    ) == {"networkMode": "VPC", "networkModeConfig": {"subnets": ["subnet-a", "subnet-b"], "securityGroups": ["sg-1"]}}
    with pytest.raises(ValueError, match="both"):
        deploy_runtime.network_configuration({"AGENTCORE_SUBNETS": "subnet-a"})
