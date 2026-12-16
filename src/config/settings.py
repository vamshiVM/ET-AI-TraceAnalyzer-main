"""Loads and validates the triage TOML (deploy/production.toml by default).

The file lists the telemetry sources, scheduler limits, the Postgres database,
agent and observability settings, and the projects to triage. Unknown keys are
rejected. MultiProjectSettings.from_toml turns it into one TriageSettings per
project, which is what the rest of a run reads. Secrets never appear in the file,
only the names of the environment variables that hold them.
"""

from __future__ import annotations

from base64 import b64encode
from typing import Annotated, Literal
import logging
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SOURCE_ROOT = Path(__file__).resolve().parents[1]
# Where runs/ and src/.env live; a container sets TRIAGE_HOME to a writable dir.
PROJECT_ROOT = Path(os.environ.get("TRIAGE_HOME") or SOURCE_ROOT.parent)
# The one committed config, used locally and on AgentCore unless --config/TRIAGE_CONFIG overrides it.
DEFAULT_CONFIG = PROJECT_ROOT / "deploy" / "production.toml"

logger = logging.getLogger(__name__)

_INSTANCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_SPLUNK_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]*$")


def _resolve_path(value: str | os.PathLike | None, default: Path, base: Path) -> Path:
    resolved = Path(value if value is not None else default).expanduser()
    if not resolved.is_absolute():
        resolved = base / resolved
    return resolved.resolve()


def _required_environment(name: str, context: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ValueError(f"{context} references unset environment variable {name!r}")
    return value


def _validate_dotted_identifier(value: str, context: str) -> str:
    if not value or any(not _SQL_IDENTIFIER.fullmatch(part) for part in value.split(".")):
        raise ValueError(f"{context} must be an unquoted dotted SQL identifier")
    return value


def _validate_http_endpoint(value: str, context: str) -> str:
    endpoint = value.rstrip("/")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{context} must be an absolute HTTP(S) URL")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError(
            f"{context} cannot contain credentials, a query, or a fragment"
        )
    return endpoint


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TraceSourceConfig(StrictModel):
    instance_id: str = Field(min_length=1)
    trace_url_template: str | None = None
    environment: str | None = None
    # Traces that are not the agent's production work: Langfuse's own LLM-as-a-judge
    # evaluator runs and SDK experiment runs. Add the agent's own test/eval environments.
    exclude_environments: list[str] = Field(
        default_factory=lambda: ["langfuse-llm-as-a-judge", "sdk-experiment"]
    )
    settling_seconds: int = Field(default=60, ge=0)
    failure_hardcap: int = Field(default=20_000, ge=1)

    @field_validator("instance_id")
    @classmethod
    def _valid_instance_id(cls, value: str) -> str:
        if not _INSTANCE_ID.fullmatch(value):
            raise ValueError("instance_id contains unsupported characters")
        return value

    @field_validator("trace_url_template")
    @classmethod
    def _valid_trace_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.count("{trace_id}") != 1:
            raise ValueError("trace_url_template must contain {trace_id} exactly once")
        try:
            value.format(trace_id="trace")
        except (IndexError, KeyError, ValueError) as error:
            raise ValueError("trace_url_template has unsupported placeholders") from error
        return value


class LangfuseSourceConfig(TraceSourceConfig):
    type: Literal["langfuse"]
    host: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    public_key_env: str
    secret_key_env: str
    page_size: int = Field(default=1000, ge=1, le=1000)
    timeout_seconds: float = Field(default=60, gt=0)
    max_retries: int = Field(default=3, ge=0, le=20)
    trace_hardcap: int = Field(default=20_000, ge=1)
    evidence_batch_size: int = Field(default=100, ge=1, le=1000)

    @field_validator("host")
    @classmethod
    def _strip_host(cls, value: str) -> str:
        return value.rstrip("/")


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Databricks workspace before relying on it.
class DatabricksSourceConfig(TraceSourceConfig):
    type: Literal["databricks_otel_v2"]
    server_hostname: str = Field(min_length=1)
    http_path: str = Field(min_length=1)
    catalog: str
    schema_name: str
    spans_table: str
    auth_mode: Literal["oauth_m2m", "pat"] = "oauth_m2m"
    client_id_env: str | None = "DATABRICKS_CLIENT_ID"
    client_secret_env: str | None = "DATABRICKS_CLIENT_SECRET"
    access_token_env: str | None = None
    batch_size: int = Field(default=100, ge=1, le=1000)
    fetch_size: int = Field(default=1000, ge=1, le=10_000)
    max_workers: int = Field(default=4, ge=1, le=16)
    max_retries: int = Field(default=3, ge=0, le=10)

    @model_validator(mode="after")
    def _validate_auth(self):
        if self.auth_mode == "oauth_m2m" and not (
            self.client_id_env and self.client_secret_env
        ):
            raise ValueError("oauth_m2m requires client_id_env and client_secret_env")
        if self.auth_mode == "pat" and not self.access_token_env:
            raise ValueError("pat auth requires access_token_env")
        return self

    @field_validator("catalog", "schema_name", "spans_table")
    @classmethod
    def _valid_identifier(cls, value: str) -> str:
        return _validate_dotted_identifier(value, "Databricks table component")


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Snowflake account before relying on it.
class SnowflakeSourceConfig(TraceSourceConfig):
    type: Literal["snowflake_event_table"]
    connection_name: str = Field(min_length=1)
    event_table: str = "SNOWFLAKE.TELEMETRY.EVENTS_VIEW"
    batch_size: int = Field(default=100, ge=1, le=1000)
    fetch_size: int = Field(default=1000, ge=1, le=10_000)
    max_workers: int = Field(default=4, ge=1, le=16)
    max_retries: int = Field(default=3, ge=0, le=10)

    @field_validator("event_table")
    @classmethod
    def _valid_table(cls, value: str) -> str:
        return _validate_dotted_identifier(value, "Snowflake event_table")


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Tempo instance before relying on it.
class TempoSourceConfig(TraceSourceConfig):
    type: Literal["tempo"]
    endpoint: str = Field(min_length=1)
    tenant_id: str | None = None
    bearer_token_env: str | None = None
    basic_username: str | None = None
    basic_password_env: str | None = None
    error_query: str = Field(default="{ status = error }", min_length=1)
    search_limit: int = Field(default=1000, ge=1, le=5000)
    trace_hardcap: int = Field(default=20_000, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    max_retries: int = Field(default=3, ge=0, le=10)
    verify_tls: bool = True

    @field_validator("endpoint")
    @classmethod
    def _valid_endpoint(cls, value: str) -> str:
        return _validate_http_endpoint(value, "Tempo endpoint")

    @model_validator(mode="after")
    def _valid_auth(self):
        basic = bool(self.basic_username or self.basic_password_env)
        if basic and not (self.basic_username and self.basic_password_env):
            raise ValueError("Tempo basic auth requires username and password_env")
        if basic and self.bearer_token_env:
            raise ValueError("Tempo bearer and basic auth are mutually exclusive")
        return self


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live LangSmith project before relying on it.
class LangSmithSourceConfig(TraceSourceConfig):
    type: Literal["langsmith"]
    api_url: str = "https://api.smith.langchain.com"
    project_id: str = Field(min_length=1)
    api_key_env: str = "LANGSMITH_API_KEY"
    workspace_id: str | None = None
    page_size: int = Field(default=1000, ge=1, le=1000)
    batch_size: int = Field(default=100, ge=1, le=1000)
    trace_hardcap: int = Field(default=20_000, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    max_retries: int = Field(default=3, ge=0, le=10)

    @field_validator("api_url")
    @classmethod
    def _valid_api_url(cls, value: str) -> str:
        return _validate_http_endpoint(value, "LangSmith API URL")

    @field_validator("project_id", "workspace_id")
    @classmethod
    def _valid_uuid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            UUID(value)
        except ValueError as error:
            raise ValueError("LangSmith IDs must be UUIDs") from error
        return value


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Splunk instance before relying on it.
class SplunkSourceConfig(TraceSourceConfig):
    type: Literal["splunk_platform"]
    management_url: str = Field(min_length=1)
    token_env: str = "SPLUNK_TOKEN"
    index: str = Field(min_length=1)
    sourcetype: str | None = None
    page_size: int = Field(default=1000, ge=1, le=50_000)
    batch_size: int = Field(default=50, ge=1, le=500)
    trace_hardcap: int = Field(default=20_000, ge=1)
    trace_time_margin_seconds: int = Field(default=300, ge=0)
    timeout_seconds: float = Field(default=60, gt=0)
    max_retries: int = Field(default=3, ge=0, le=10)
    verify_tls: bool = True

    @field_validator("management_url")
    @classmethod
    def _valid_management_url(cls, value: str) -> str:
        endpoint = _validate_http_endpoint(value, "Splunk management_url")
        if urlsplit(endpoint).path not in {"", "/"}:
            raise ValueError("Splunk management_url must not contain a path")
        return endpoint

    @field_validator("index", "sourcetype")
    @classmethod
    def _valid_search_name(cls, value: str | None) -> str | None:
        if value is not None and not _SPLUNK_NAME.fullmatch(value):
            raise ValueError("Splunk index and sourcetype must be exact names")
        return value


TelemetrySource = Annotated[
    LangfuseSourceConfig
    | DatabricksSourceConfig
    | SnowflakeSourceConfig
    | TempoSourceConfig
    | LangSmithSourceConfig
    | SplunkSourceConfig,
    Field(discriminator="type"),
]


def _validate_source_secrets(source: TelemetrySource) -> None:
    context = f"source {source.instance_id!r}"
    if isinstance(source, LangfuseSourceConfig):
        _required_environment(source.public_key_env, context)
        _required_environment(source.secret_key_env, context)
    elif isinstance(source, DatabricksSourceConfig):
        if source.auth_mode == "pat":
            _required_environment(source.access_token_env or "", context)
        else:
            _required_environment(source.client_id_env or "", context)
            _required_environment(source.client_secret_env or "", context)
    elif isinstance(source, TempoSourceConfig):
        if source.bearer_token_env:
            _required_environment(source.bearer_token_env, context)
        if source.basic_password_env:
            _required_environment(source.basic_password_env, context)
    elif isinstance(source, LangSmithSourceConfig):
        _required_environment(source.api_key_env, context)
    elif isinstance(source, SplunkSourceConfig):
        _required_environment(source.token_env, context)


class SchedulerSettings(StrictModel):
    window_minutes: int = Field(default=30, ge=1)
    max_active_projects: int = Field(default=2, ge=1)
    max_workflows_per_project: int = Field(default=4, ge=1, le=4)


class DurabilitySettings(StrictModel):
    database_url_env: str = "TRIAGE_DATABASE_URL"


class AgentSettings(StrictModel):
    config_path: Path = SOURCE_ROOT / "config" / "config.yaml"


class AndromedaLangfuseSettings(StrictModel):
    enabled: bool = False
    host: str | None = None
    host_env: str = "LANGFUSE_BASE_URL"
    project_id: str | None = None
    public_key_env: str = "LANGFUSE_PUBLIC_KEY"
    secret_key_env: str = "LANGFUSE_SECRET_KEY"
    flush_at: int = Field(default=32, ge=1)


class ObservabilitySettings(StrictModel):
    otlp_enabled: bool = False
    service_name: str = "trace-triage"
    andromeda_langfuse: AndromedaLangfuseSettings = Field(
        default_factory=AndromedaLangfuseSettings
    )


class ProjectSettings(StrictModel):
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")
    enabled: bool = True
    github_organization: str = Field(min_length=1)
    github_repository: str = Field(min_length=1)
    issue_organization: str | None = Field(default=None, min_length=1)
    issue_repository: str | None = Field(default=None, min_length=1)
    # Keeps the run-log heartbeat issue out of the issue repository, e.g. when issues
    # are filed in the team's own repo. Same organization as the issues.
    run_log_repository: str | None = Field(default=None, min_length=1)
    github_token_env: str = "GITHUB_TOKEN"
    source_ref: str = Field(default="main", min_length=1)
    knowledge_base_root: Path | None = None  # unused (the KB is in Postgres); still accepted so old configs load, with a warning
    trace_source_id: str = Field(min_length=1)
    trace_environment: str | None = None

    @field_validator("trace_source_id")
    @classmethod
    def _valid_source_id(cls, value: str) -> str:
        if not _INSTANCE_ID.fullmatch(value):
            raise ValueError("trace_source_id contains unsupported characters")
        return value

    @model_validator(mode="after")
    def _warn_ignored_fields(self):
        if self.knowledge_base_root is not None:
            logger.warning(
                "knowledge_base_root is ignored for project %r (KB is in PostgreSQL VFS); "
                "remove it from triage.toml",
                self.key,
            )
        return self

    @model_validator(mode="after")
    def _complete_issue_target(self):
        if (self.issue_organization is None) != (self.issue_repository is None):
            raise ValueError(
                "issue_organization and issue_repository must be configured together"
            )
        return self


class RegistrySettings(StrictModel):
    schema_version: Literal[5]
    sources: list[TelemetrySource] = Field(min_length=1)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    durability: DurabilitySettings = Field(default_factory=DurabilitySettings)
    agents: AgentSettings = Field(default_factory=AgentSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)
    projects: list[ProjectSettings] = Field(min_length=1)

    @model_validator(mode="after")
    def _registered_source_references(self):
        ids = [source.instance_id for source in self.sources]
        if len(ids) != len(set(ids)):
            raise ValueError("telemetry source instance IDs must be unique")
        registered = set(ids)
        referenced = {project.trace_source_id for project in self.projects}
        if missing := referenced - registered:
            raise ValueError(
                "projects reference unregistered trace source(s): "
                + ", ".join(sorted(missing))
            )
        return self


class TriageSettings(StrictModel):
    """Resolved runtime configuration for one project."""

    project_key: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")
    window_minutes: int = Field(default=30, ge=1)
    max_workflows: int = Field(default=4, ge=1, le=4)
    is_dry_run: bool = False
    organization: str = Field(min_length=1)
    repository: str = Field(min_length=1)
    issue_organization: str | None = Field(default=None, min_length=1)
    issue_repository: str | None = Field(default=None, min_length=1)
    run_log_repository: str | None = Field(default=None, min_length=1)
    source_ref: str = Field(default="main", min_length=1)
    github_token: str | None = Field(default=None, repr=False)
    database_url: str = Field(repr=False)
    telemetry_source: TelemetrySource
    andromeda_config_path: Path = SOURCE_ROOT / "config" / "config.yaml"
    run_directory: Path = PROJECT_ROOT / "runs"

    @model_validator(mode="after")
    def _complete_issue_target(self):
        if (self.issue_organization is None) != (self.issue_repository is None):
            raise ValueError(
                "issue_organization and issue_repository must be configured together"
            )
        return self

    @property
    def source_instance_id(self) -> str:
        return self.telemetry_source.instance_id

    @property
    def source_provider(self) -> str:
        return self.telemetry_source.type

    @property
    def issue_target(self) -> tuple[str, str]:
        return (
            self.issue_organization or self.organization,
            self.issue_repository or self.repository,
        )

    @property
    def run_log_target(self) -> tuple[str, str]:
        organization, repository = self.issue_target
        return organization, self.run_log_repository or repository

    @property
    def files_in_source_repository(self) -> bool:
        return self.issue_target == (self.organization, self.repository)

    def clone_url(self) -> str:
        """Configure inherited Git auth and return a secret-free clone URL."""

        if self.github_token:
            index = int(os.getenv("GIT_CONFIG_COUNT", "0"))
            credentials = b64encode(
                f"x-access-token:{self.github_token}".encode()
            ).decode()
            key = "http.https://github.com/.extraHeader"
            value = f"Authorization: Basic {credentials}"
            for existing in range(index):
                if (
                    os.getenv(f"GIT_CONFIG_KEY_{existing}") == key
                    and os.getenv(f"GIT_CONFIG_VALUE_{existing}") == value
                ):
                    break
            else:
                os.environ[f"GIT_CONFIG_KEY_{index}"] = key
                os.environ[f"GIT_CONFIG_VALUE_{index}"] = value
                os.environ["GIT_CONFIG_COUNT"] = str(index + 1)
        return f"https://github.com/{self.organization}/{self.repository}.git"


class MultiProjectSettings(StrictModel):
    """Validated source registry plus resolved runtime projects."""

    schema_version: Literal[5] = 5
    projects: list[TriageSettings] = Field(min_length=1)
    scheduler: SchedulerSettings
    observability: ObservabilitySettings
    run_directory: Path = PROJECT_ROOT / "runs"

    @property
    def max_active_projects(self) -> int:
        return self.scheduler.max_active_projects

    @property
    def max_workflows_per_project(self) -> int:
        return self.scheduler.max_workflows_per_project

    @classmethod
    def from_toml(
        cls,
        path: Path,
        *,
        window_minutes: int | None = None,
        max_workflows_per_project: int | None = None,
        is_dry_run: bool = False,
        max_active_projects: int | None = None,
        selected_projects: set[str] | None = None,
    ) -> "MultiProjectSettings":
        with path.open("rb") as config_file:
            registry = RegistrySettings.model_validate(tomllib.load(config_file))

        root = path.resolve().parent
        scheduler = registry.scheduler.model_copy(
            update={
                key: value
                for key, value in {
                    "window_minutes": window_minutes,
                    "max_workflows_per_project": max_workflows_per_project,
                    "max_active_projects": max_active_projects,
                }.items()
                if value is not None
            }
        )
        database_url = _required_environment(
            registry.durability.database_url_env,
            "[durability]",
        )
        configured_keys = {project.key for project in registry.projects}
        if len(configured_keys) != len(registry.projects):
            raise ValueError("project keys must be unique")
        if selected_projects:
            unknown = selected_projects - configured_keys
            if unknown:
                raise ValueError(f"unknown project key(s): {', '.join(sorted(unknown))}")

        sources = {source.instance_id: source for source in registry.sources}
        projects: list[TriageSettings] = []
        source_ids: set[str] = set()
        for project in registry.projects:
            if not project.enabled or (selected_projects and project.key not in selected_projects):
                continue
            source = sources[project.trace_source_id].model_copy(deep=True)
            if project.trace_environment is not None:
                source.environment = project.trace_environment
            if source.instance_id in source_ids:
                raise ValueError(f"duplicate telemetry source instance_id: {source.instance_id}")
            source_ids.add(source.instance_id)
            _validate_source_secrets(source)
            projects.append(
                TriageSettings(
                    project_key=project.key,
                    window_minutes=scheduler.window_minutes,
                    max_workflows=scheduler.max_workflows_per_project,
                    is_dry_run=is_dry_run,
                    organization=project.github_organization,
                    repository=project.github_repository,
                    issue_organization=project.issue_organization,
                    issue_repository=project.issue_repository,
                    run_log_repository=project.run_log_repository,
                    source_ref=project.source_ref,
                    github_token=os.getenv(project.github_token_env),
                    database_url=database_url,
                    telemetry_source=source,
                    andromeda_config_path=_resolve_path(
                        registry.agents.config_path,
                        SOURCE_ROOT / "config" / "config.yaml",
                        root,
                    ),
                    run_directory=PROJECT_ROOT / "runs" / project.key,
                )
            )
        if not projects:
            raise ValueError("no enabled projects were selected")
        return cls(
            projects=projects,
            scheduler=scheduler,
            observability=registry.observability,
        )

def configure_andromeda_langfuse(settings: ObservabilitySettings) -> None:
    """Apply optional Andromeda tracing before importing Andromeda modules."""

    detail = settings.andromeda_langfuse
    if not detail.enabled:
        for name in (
            "LANGFUSE_BASE_URL",
            "LANGFUSE_HOST",
            "LANGFUSE_PUBLIC_KEY",
            "LANGFUSE_SECRET_KEY",
            "LANGFUSE_PROJECT_ID",
        ):
            os.environ.pop(name, None)
        return
    host = detail.host or _required_environment(detail.host_env, "[observability]")
    os.environ["LANGFUSE_BASE_URL"] = host.rstrip("/")
    os.environ["LANGFUSE_PUBLIC_KEY"] = _required_environment(
        detail.public_key_env, "[observability]"
    )
    os.environ["LANGFUSE_SECRET_KEY"] = _required_environment(
        detail.secret_key_env, "[observability]"
    )
    if detail.project_id:
        os.environ["LANGFUSE_PROJECT_ID"] = detail.project_id
    os.environ["LANGFUSE_FLUSH_AT"] = str(detail.flush_at)
