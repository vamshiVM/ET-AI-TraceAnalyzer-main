# Managed Runtimes

`ManagedRuntime` runs the same programmatic Andromeda application locally or
behind a managed cloud invocation endpoint. It complements `Agent`,
`WorkspaceAgent`, `Team`, `Ensemble`, and `WorkflowBuilder`: the
Andromeda object still owns orchestration, tools, context, middleware,
checkpoints, and cleanup. The runtime provider owns transport, managed compute,
session routing, and deployment-version creation.

This is different from `AndromedaRunner`. The runner discovers YAML/JSON
definitions and executes them; `ManagedRuntime` is a Python API for packaging
and executing an importable application on local, AWS, or Azure infrastructure.

## Local and production execution

Define a top-level factory that returns a fresh runnable. A runnable can expose
`invoke`/`ainvoke` (agents, supervisors, teams, and ensembles) or
`execute`/`aexecute` (`WorkflowBuilder`). `ManagedRuntime` selects the
native async method where available and closes the created object after every
invocation.

```python
import os

from andromeda import HumanMessage
from andromeda.runtime import ManagedRuntime


def create_review_team():
    return build_review_team()


runtime = ManagedRuntime(os.environ.get("DEPLOYMENT", "local"))
review = runtime.bind(create_review_team, name="review-team")

result = review.invoke([
    HumanMessage(content="Review owner/repository pull request 192.")
])
```

Only runtime construction changes between local and deployed execution. Local
execution constructs a fresh application instance in the current process. It
is useful for functional parity, but it is not a sandbox and does not emulate
managed identity, autoscaling, persistence, or cloud availability.

For a small service, `ManagedRuntime(os.environ.get("DEPLOYMENT", "local"))`
is sufficient when provider coordinates are supplied through
`AWS_AGENTCORE_RUNTIME_ARN` or `FOUNDRY_PROJECT_ENDPOINT` plus
`FOUNDRY_AGENT_NAME`. Typed options are preferable when the service needs
explicit configuration or dependency-injected clients.

Cloud construction supplies provider-specific resource coordinates while the
bound application and invocation remain the same:

```python
import os

from andromeda import HumanMessage
from andromeda.runtime import AgentCoreRuntimeConfig, ManagedRuntime

runtime = ManagedRuntime(
    "aws",
    options=AgentCoreRuntimeConfig(
        region_name="us-east-1",
        runtime_arn=os.environ["AGENTCORE_RUNTIME_ARN"],
    ),
)
review = runtime.bind(create_review_team, name="review-team")
result = review.invoke([
    HumanMessage(content="Review owner/repository pull request 192.")
])
```

Keep a runtime at application/process scope and close it during service
shutdown. Do not create one for every web request.

## Job handlers and configuration factories

Use `job` for an application-level dispatcher such as a GitHub webhook
worker. The handler can accept a dictionary, a Pydantic model, or a dataclass.
An optional second `RuntimeInvocationContext` parameter receives the run,
provider, and session identifiers. Extra keyword options passed to the runtime
invocation are available through `context.metadata` for job handlers; keep
job configuration that affects the result in the input model when practical.

```python
from dataclasses import dataclass

from andromeda.runtime import ManagedRuntime, RuntimeInvocationContext


@dataclass
class ReviewJob:
    repository: str
    pull_request: int
    agent_profile: str


async def dispatch_review(
    job: ReviewJob,
    context: RuntimeInvocationContext,
):
    agent = create_agent(profile=job.agent_profile)
    try:
        return await agent.ainvoke(build_messages(job))
    finally:
        await agent.aclose()


runtime = ManagedRuntime("local")
reviews = runtime.job(dispatch_review, name="github-review-worker")
```

This is the appropriate boundary for a factory that selects prompts, tools,
names, or other trusted profiles per request. Those inputs use one image and
one logical deployment. Create a new deployment version when application code,
dependencies, tool implementations, source-controlled prompts, base image,
runtime identity, networking, or resource configuration changes.

## Session-scoped workspaces

Use `workspace="session"` when follow-up invocations must see files left by
an earlier invocation. A stable, application-authorized `session_id` selects
the workspace. The runtime still constructs and closes a fresh runnable for
each call; only workspace files are retained, not the Python object, message
history, model context, or background processes.

```python
import hashlib

from andromeda import HumanMessage
from andromeda.runtime import ManagedRuntime


def task_session_id(repository: str, task_number: int) -> str:
    task_key = f"{repository}:{task_number}"
    return "github-" + hashlib.sha256(task_key.encode()).hexdigest()


runtime = ManagedRuntime("local")
github_agent = runtime.bind(
    create_workspace_reviewer,
    name="github-agent",
    workspace="session",
)
session_id = task_session_id("owner/repository", 192)

first = github_agent.invoke(
    [HumanMessage(content="Implement the requested change.")],
    session_id=session_id,
)
follow_up = github_agent.invoke(
    [HumanMessage(content="The change was not pushed. Verify and push it.")],
    session_id=session_id,
)
```

The explicit ID is required; allowing the provider to generate a new ID would
leave the caller without a portable handle for the follow-up. Derive it from an
authorized application task rather than accepting an arbitrary end-user value.
The hash-shaped example also satisfies AgentCore's 33-character minimum.
Different session IDs receive different directories.

For an auto-created `WorkspaceAgent` session, the runtime supplies a stable
root only when the agent config does not already specify `workspace_root`.
An explicit root or caller-created `WorkspaceSession` always wins. This keeps
the runtime from overriding application workspace policy or backend choices.
Factories may optionally accept `RuntimeInvocationContext` as their only
argument when they need the retained path directly:

```python
from andromeda.runtime import RuntimeInvocationContext


def create_github_agent(context: RuntimeInvocationContext):
    assert context.workspace_path is not None
    checkout = context.workspace_path / "repository"
    return build_github_agent(workspace_root=checkout)
```

A `job` handler receives the same path through its existing context
argument. This is the appropriate integration for an application that owns
clone/fetch behavior:

```python
async def dispatch_github_task(job, context):
    assert context.workspace_path is not None
    checkout = context.workspace_path / "repository"
    if not (checkout / ".git").exists():
        await clone_initial_checkout(job.repository, checkout)
    return await run_github_task(job, workspace_root=checkout)


github_tasks = runtime.job(
    dispatch_github_task,
    name="github-task",
    workspace="session",
)
```

The application must not unconditionally reset, clean, re-clone, or delete
that checkout at the end of every invocation. `workspace="session"` retains
the directory; it cannot undo application cleanup. Calls that write to the same
session workspace should be serialized by the invoking service.

The default storage behavior is provider-specific:

- Local uses a session-partitioned directory below
  `~/.andromeda/runtime-workspaces`. The application or operator owns its
  eventual deletion.
- AgentCore deployment automatically adds managed `sessionStorage` mounted at
  `/mnt/andromeda-workspace`. It persists across stop/resume for the same
  `runtimeSessionId`. This AWS feature is currently Preview; its data expires
  after the provider retention period and is reset when the runtime version is
  updated. See [AgentCore filesystem configurations](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html).
- Foundry exposes the workspace directly as `$HOME/workspace` in the
  session's persistent home. Reuse the same `agent_session_id`; Foundry
  restores that filesystem after an idle session resumes and removes it
  according to its session-retention policy. See
  [Foundry hosted session management](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-sessions).

Use `SessionWorkspace(root=...)` instead of the string shorthand only when a
provider-specific base path is required. AgentCore accepts one directory
directly below `/mnt`; Foundry persistent roots must be below `~/` or
`/files`. For retention beyond managed-session lifetimes or across AgentCore
runtime updates, use customer-owned persistent storage rather than this
session-workspace option.

AWS and Azure already isolate storage by their provider session ID, so the
application and agent use those configured roots directly; no hidden
`.andromeda/runtime-workspaces` path or application/session/agent suffix is
added inside the managed container. AgentCore requires its native session
volume under `/mnt`, so `/mnt/andromeda-workspace` is its direct equivalent
of Foundry's `$HOME/workspace`. Local mode retains internal application and
session partitions because one host home may serve many concurrent sessions.

## Background runs

`invoke` and `ainvoke` remain connection-bound operations. Use `submit`
or `asubmit` when the provider should accept the work and let the caller
release its HTTP or webhook request immediately. They return a `RunHandle`
after provider acceptance rather than running a synchronous invocation in a
client-side thread:

```python
from andromeda.runtime import ManagedRuntime, RuntimeJobConfig


runtime = ManagedRuntime(
    "aws",
    jobs=RuntimeJobConfig(poll_interval=1.0),
)
reviews = runtime.job(
    "review_service.runtime:dispatch_review",
    name="github-review-worker",
    workspace="session",
)

handle = await reviews.asubmit(
    {"repository": "owner/repository", "pull_request": 192},
    session_id="github-task-192-000000000000000000000",
    idempotency_key="github-delivery-7f8432",
)
response_body = handle.ref.as_dict()  # Persist this and return HTTP 202.
```

`RunRef` is JSON-safe. A later request or restarted webhook service can bind
the same application and attach to it:

```python
handle = reviews.attach(saved_run_ref)
snapshot = await handle.arefresh()
if snapshot.status.terminal:
    result = await handle.aresult(wait=False)
```

`handle.status` and `handle.snapshot()` are cached observations;
`refresh`/`arefresh` query the provider. `result`/`aresult` poll by
default and accept `timeout=...`. Set `wait=False` for a single lookup;
unfinished work raises `RuntimeJobNotReadyError`. `cancel`/`acancel`
request provider-side cancellation. Cancellation is cooperative: native async
work can stop promptly, while a synchronous function already executing in a
worker must return before its runnable can be closed.
Blocking application work uses separate worker capacity from runtime I/O,
so busy handlers do not prevent status lookups or cancellation requests.

The default `RuntimeJobConfig(store="memory")` requires no database or
additional infrastructure. It is sufficient for a long AgentCore task while
its runtime session is alive, and for local development while the local
runtime remains open. Status, result, cancellation, and idempotency records
then have the provider's runtime-session or process durability only.

Opt into `RuntimeJobConfig(store="session")` when job-control records and
results must survive a runtime process restart within the same managed
session. AgentCore mounts a separate managed session volume at
`/mnt/andromeda-runtime-state`; Foundry uses
`$HOME/.andromeda/runtime-jobs`. These paths are outside the application
workspace and are never exposed as a `WorkspaceAgent` root. They still
follow the provider's session retention and version boundaries; an external
application database remains appropriate for retention beyond those
boundaries. Use the same job configuration when planning the deployment and
constructing its invocation client. Session records include the invocation
input needed for recovery and the returned result; apply provider encryption,
access, retention, and data-classification controls accordingly.

Session records are retained for the managed session by default. Production
deployments should set one or both package-level cleanup bounds when a session
can receive many jobs:

```python
jobs = RuntimeJobConfig(
    store="session",
    retention_seconds=7 * 24 * 60 * 60,
    max_records=1000,
)
```

The same bounds also apply to the `memory` store. Andromeda prunes only
terminal records, on a later submission; active work is never removed to
satisfy a capacity bound. A pruned `RunRef` returns
`RuntimeRunNotFoundError`. Provider session expiry remains the outer storage
lifetime, so use an application database when the result contract must outlive
that session.

AgentCore background submission uses its native async-task registration and
completion contract, so the runtime reports busy health while work is active
and can run beyond the synchronous invocation limit, up to AgentCore's
eight-hour task limit. Foundry background execution uses resilient tasks and
is currently opt-in Preview functionality. Enable it both when deploying and
when constructing an invoking client:

```python
from andromeda.runtime import AzureHostedAgentsConfig, ManagedRuntime


runtime = ManagedRuntime(
    "azure",
    options=AzureHostedAgentsConfig(
        project_endpoint=project_endpoint,
        agent_name="github-review-worker",
        enable_resilient_background=True,
    ),
)
```

Closing a cloud `ManagedRuntime` releases client resources but does not
cancel accepted jobs. Closing the local runtime cancels its process-owned jobs.
Idempotency is opt-in per request: retries with the same application, session,
key, input, and options return the existing run; reusing the key for different
work raises `RuntimeIdempotencyConflictError`. That guarantee lasts only
while the corresponding record is retained. Concurrent submissions sharing
the same job store claim an execution atomically. After a record is pruned,
reusing its idempotency key creates a new run ID; old references remain missing
and cannot inspect or cancel the new execution.

Foundry resilient recovery is at-least-once: a process failure after an external
side effect but before the terminal result commit can repeat the handler.
Recovery explicitly reclaims running records under the provider's recovered
task lease. GitHub and other side-effecting handlers should therefore use the
delivery/idempotency key in their own durable deduplication boundary as well.
Reconnectable event streams are not yet implemented and are not advertised as
a capability.

## Deployable Andromeda interfaces

`ManagedRuntime` does not require a cloud-specific Agent or Workflow class.
`bind` accepts an importable factory that returns a fresh object with one of
the standard Andromeda execution shapes:

### Runnable factory compatibility

| Returned object | Method selected by `ManagedRuntime` | Typical invocation input |
| --- | --- | --- |
| `Agent`, `Supervisor`, `WorkspaceAgent`, `Team`, or `Ensemble` | `ainvoke` then `invoke` | A list of LangChain messages |
| `WorkflowBuilder` | `aexecute` then `execute` | The workflow state mapping or model |
| Another framework or application object | `ainvoke`/`invoke`, `aexecute`/`execute`, or the object itself when callable | Its application-defined payload |
| Arbitrary dispatch logic registered with `job` | The handler itself | A dictionary, Pydantic model, dataclass, or other supported value |

This means the examples below are indicative, not provider restrictions. A
`WorkflowBuilder` can be deployed to Foundry and a `WorkspaceAgent` can be
deployed to AgentCore without changing their Andromeda behavior. The examples
use different interfaces only to make both contracts concrete.

There are four cloud-boundary requirements: the factory or job handler must be
a top-level callable importable from the installed container application; each
factory invocation must return a fresh runnable; request and result values must
be supported by the Andromeda wire format; and required model providers, tools,
system libraries, and application modules must be installed in the image.
Provider-native streaming is not yet part of the portable cloud contract.

For example, an installed application module can expose an ordinary
`WorkflowBuilder` factory for pull-request processing:

```python
from typing import TypedDict

from andromeda.core.workflow import WorkflowBuilder
from review_service.review import format_review, inspect_repository_change


class ReviewState(TypedDict, total=False):
    repository: str
    pull_request: int
    findings: list[str]
    summary: str


def inspect_pull_request(state: ReviewState) -> ReviewState:
    findings = inspect_repository_change(
        repository=state["repository"],
        pull_request=state["pull_request"],
    )
    return {"findings": findings}


def summarize_findings(state: ReviewState) -> ReviewState:
    return {"summary": format_review(state.get("findings", []))}


def create_pull_request_workflow() -> WorkflowBuilder:
    workflow = WorkflowBuilder(
        name="pull-request-workflow",
        state_schema=ReviewState,
    )
    (
        workflow
        .start("inspect").run(inspect_pull_request)
        .finish("summarize").run(summarize_findings)
    )
    return workflow
```

`inspect_repository_change` and `format_review` above represent normal
application functions imported by the module. They are not runtime hooks.
The runtime invokes the returned builder through `aexecute(state=...)` and
returns the workflow's normal result.

The same installed module can expose a normal `WorkspaceAgent` factory. A
managed cloud runtime supplies the outer sandbox, so this example explicitly
uses `ephemeral_fs` rather than assuming bubblewrap is available inside it:

```python
import os
from andromeda.config import ModelConfig, WorkspaceAgentConfig
from andromeda.core import WorkspaceAgent


def create_workspace_reviewer() -> WorkspaceAgent:
    config = WorkspaceAgentConfig(
        name="workspace-reviewer",
        model=ModelConfig(
            provider=os.environ.get("MODEL_PROVIDER", "openai"),
            name=os.environ.get("MODEL_NAME", "gpt-4.1-mini"),
        ),
        workspace_backend="ephemeral_fs",
        read_only=False,
        allow_async_tasks=True,
    )
    return WorkspaceAgent(config, min_agents=0)
```

Without the session-workspace option, the fresh workspace is inside the
provider's isolated session and is cleaned when `ManagedRuntime` closes the
factory-created agent. With `workspace="session"`, the runtime supplies an
explicit retained root and cleanup stops processes without deleting its files.
`ephemeral_fs` is not an additional sandbox inside that container. Configure
a read-only policy when writes or shell execution are unnecessary. For trusted
seeds or a custom persistent backend, construct a `WorkspaceSession` inside
the factory and own its lifecycle explicitly; a source path on the invoking
developer machine is not automatically available in the remote container.

Import and bind either factory locally before deployment. No wrapper specific
to the Andromeda interface is required:

```python
from andromeda import HumanMessage
from andromeda.runtime import ManagedRuntime
from review_service.runtime import (
    create_pull_request_workflow,
    create_workspace_reviewer,
)


with ManagedRuntime("local") as runtime:
    workflow_application = runtime.bind(
        create_pull_request_workflow,
        name="pull-request-workflow",
    )
    workflow_result = workflow_application.invoke(
        {"repository": "owner/repository", "pull_request": 192}
    )

    workspace_application = runtime.bind(
        create_workspace_reviewer,
        name="workspace-reviewer",
    )
    workspace_messages = workspace_application.invoke([
        HumanMessage(content="Inspect the workspace and summarize it.")
    ])
```

Local execution uses the same factory, input, result, and cleanup behavior, but
it does not provide the managed provider's infrastructure isolation or
identity. Production deployment changes the `ManagedRuntime` provider and
packages the importable factory; it does not rewrite the Workflow or Agent.

## Deployment

Cloud deployment is explicit and stays outside request handlers:

```python
from pathlib import Path

from andromeda.runtime import ContainerBuild

plan = runtime.plan(
    reviews,
    build=ContainerBuild(
        source_dir=Path("."),
        dockerfile=Path("Dockerfile"),
        image_uri="registry.example/reviews:git-4f21a9c",
    ),
)

# The plan is side-effect-free and can be reviewed before any mutation.
deployment = runtime.deploy(plan)
```

`plan` performs no external operation. `deploy` optionally runs Docker
Buildx, pushes the image using the caller's existing registry authentication,
calls the selected provider to create a version, and waits for provider
readiness by default. It does not provision an ECR/ACR registry, IAM role,
Foundry project, network, or RBAC assignment.
Provider configuration and the plan are validated before Buildx runs, and
provider SDK models and clients are loaded locally before Buildx runs. No
provider control-plane request is made by that preparation step. Cloud builds
must push because the managed provider cannot use a caller-local image.
Images must use a non-`latest` version tag or digest; untagged and `latest`
references are rejected. A version tag is not immutable by itself. Use a
unique release tag and configure the registry to prevent overwrites (for
example, ECR tag immutability), or deploy a digest when strict image identity
is required. AgentCore builds target `linux/arm64` and Foundry builds target
`linux/amd64`.

The AWS provider creates or updates an AgentCore Runtime using its HTTP
protocol. Set `runtime_id` to update the same logical runtime. The Azure
provider creates a new Foundry Hosted Agent version under `agent_name` using
the Invocations protocol. The container entry point uses each provider's
official server adapter while dispatching both through the same Andromeda wire
contract.

### Container and application packaging

Install the application as a Python package in the image and leave provider
transport to `andromeda-runtime-server`. The factory or job handler passed to
`bind`/`job` must be importable from that installed package. One Dockerfile
can select the provider integration at build time:

```dockerfile
FROM python:3.13-slim

ARG ANDROMEDA_RUNTIME_EXTRA
WORKDIR /app
COPY . /app
RUN python -m pip install --no-cache-dir . \
    && python -m pip install --no-cache-dir \
       "andromeda[${ANDROMEDA_RUNTIME_EXTRA}]"

CMD ["andromeda-runtime-server"]
```

Use a `.dockerignore` that excludes Git metadata, virtual environments,
credentials, token stores, local workspaces, test output, and other files not
needed by the application. Do not use Docker build arguments for secrets.
Provider credentials used by Docker or the deployment SDK stay on the
developer machine or CI runner; they are not copied into the image.

### AWS build, deploy, and invoke

Create the ECR repository and AgentCore execution role once per environment.
The complete role policy is in [AWS AgentCore IAM setup](#aws-agentcore-iam-setup).
Before deployment, authenticate Docker to the exact ECR
registry in the image URI:

```bash
export AWS_REGION=us-east-1
export AWS_ACCOUNT_ID="$(
  aws sts get-caller-identity --query Account --output text
)"
export AWS_ECR_REPOSITORY=andromeda-runtime
export AWS_RUNTIME_IMAGE_URI="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/${AWS_ECR_REPOSITORY}:git-4f21a9c"
export AWS_AGENTCORE_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/AgentCoreRuntimeRole"

aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin \
      "${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
```

Build, push, and create the runtime version programmatically:

```python
import os
from pathlib import Path

from andromeda.runtime import (
    AgentCoreRuntimeConfig,
    ContainerBuild,
    ManagedRuntime,
)


runtime = ManagedRuntime(
    "aws",
    options=AgentCoreRuntimeConfig(
        region_name=os.environ["AWS_REGION"],
        role_arn=os.environ["AWS_AGENTCORE_ROLE_ARN"],
        # Set this after the first deployment to update the same runtime.
        runtime_id=os.environ.get("AWS_AGENTCORE_RUNTIME_ID"),
    ),
)
workflow_application = runtime.bind(
    "review_service.runtime:create_pull_request_workflow",
    name="pull-request-workflow",
)
plan = runtime.plan(
    workflow_application,
    environment={"APP_ENV": "production"},
    build=ContainerBuild(
        source_dir=Path("."),
        dockerfile=Path("Dockerfile"),
        image_uri=os.environ["AWS_RUNTIME_IMAGE_URI"],
        build_args={"ANDROMEDA_RUNTIME_EXTRA": "runtime-aws"},
    ),
)
deployment = runtime.deploy(plan)
print(deployment.metadata["agent_runtime_arn"])
```

This default deployment needs no job database. To retain status, results, and
idempotency records in AgentCore session storage, construct this deployment
runtime with `jobs=RuntimeJobConfig(store="session")`. Andromeda then adds
the separate runtime-state mount automatically. Keep the default `memory`
store when only native long execution and runtime-session controls are needed.

Record the returned runtime ID and ARN in deployment configuration. An
invoking service uses the ARN; it does not need the execution role or ECR push
access:

```python
import os

from andromeda.runtime import AgentCoreRuntimeConfig, ManagedRuntime


runtime = ManagedRuntime(
    "aws",
    options=AgentCoreRuntimeConfig(
        region_name=os.environ["AWS_REGION"],
        runtime_arn=os.environ["AWS_AGENTCORE_RUNTIME_ARN"],
    ),
)
workflow_application = runtime.bind(
    "review_service.runtime:create_pull_request_workflow",
    name="pull-request-workflow",
)
result = workflow_application.invoke(
    {"repository": "owner/repository", "pull_request": 192}
)
```

Omit `session_id` to let Andromeda generate a valid unique AgentCore session
identifier. Supply a stable, authorized session identifier only when later
invocations should reuse that managed session.

### Azure build, deploy, and invoke

Create the ACR and Foundry project once, then configure the three identities
described in [Microsoft Foundry and ACR setup](#microsoft-foundry-and-acr-setup).
Sign in to the intended subscription and authenticate
Docker using the ACR *resource name*:

```bash
az login
az account set --subscription "<subscription-id>"

export ACR_NAME=exampleagentsregistry
export ACR_LOGIN_SERVER="$(
  az acr show --name "$ACR_NAME" --query loginServer --output tsv
)"
export AZURE_RUNTIME_IMAGE_URI="${ACR_LOGIN_SERVER}/andromeda-runtime:git-4f21a9c"
export FOUNDRY_PROJECT_ENDPOINT="https://example.services.ai.azure.com/api/projects/reviews"
export FOUNDRY_AGENT_NAME=workspace-reviewer

az acr login --name "$ACR_NAME"
```

`ACR_NAME` is the alphanumeric Azure resource name. `ACR_LOGIN_SERVER` is
the registry hostname used in image references and can contain an Azure-added
hyphenated DNS suffix. Always obtain the latter from `az acr show` instead of
deriving it from the resource name.

Build the AMD64 image and create a Hosted Agent version:

```python
import os
from pathlib import Path

from andromeda.runtime import (
    AzureHostedAgentsConfig,
    ContainerBuild,
    ManagedRuntime,
)


runtime = ManagedRuntime(
    "azure",
    options=AzureHostedAgentsConfig(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        agent_name=os.environ["FOUNDRY_AGENT_NAME"],
        cpu="1",
        memory="2Gi",
    ),
)
workspace_application = runtime.bind(
    "review_service.runtime:create_workspace_reviewer",
    name="workspace-reviewer",
    workspace="session",
)
plan = runtime.plan(
    workspace_application,
    environment={
        "MODEL_PROVIDER": os.environ.get("MODEL_PROVIDER", "openai"),
        "MODEL_NAME": os.environ.get("MODEL_NAME", "gpt-4.1-mini"),
    },
    build=ContainerBuild(
        source_dir=Path("."),
        dockerfile=Path("Dockerfile"),
        image_uri=os.environ["AZURE_RUNTIME_IMAGE_URI"],
        build_args={"ANDROMEDA_RUNTIME_EXTRA": "runtime-azure"},
    ),
)
deployment = runtime.deploy(plan)
print(deployment.deployment_id, deployment.version, deployment.endpoint)
```

For background `submit`/`asubmit`, set
`enable_resilient_background=True` on this deployment configuration and on
the later invocation client. Add
`jobs=RuntimeJobConfig(store="session")` when its Andromeda status/result
records must survive a container-process restart inside the same Foundry
session. Foreground `invoke`/`ainvoke` does not require either option.

Every successful deployment creates a new immutable version under the same
`agent_name`. Different request-time prompts, tools, names, or trusted agent
profiles do not require separate versions when the deployed handler selects
them from validated input.

Invoke the same bound application through that agent name:

```python
import os

from andromeda import HumanMessage
from andromeda.runtime import AzureHostedAgentsConfig, ManagedRuntime

runtime = ManagedRuntime(
    "azure",
    options=AzureHostedAgentsConfig(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        agent_name=os.environ["FOUNDRY_AGENT_NAME"],
    ),
)
workspace_application = runtime.bind(
    "review_service.runtime:create_workspace_reviewer",
    name="workspace-reviewer",
    workspace="session",
)
messages = workspace_application.invoke([
    HumanMessage(
        content="Inspect the workspace thoroughly and summarize what you find."
    )
], session_id=os.environ["WORKSPACE_SESSION_ID"])
result = messages[-1].content
```

If an image was pushed but provider deployment failed, do not rebuild or reuse
the tag for different content. Fix the provider-side issue and make a plan with
`image_uri=os.environ["AZURE_RUNTIME_IMAGE_URI"]` and no
`ContainerBuild`. The same recovery pattern applies to AWS.

## Capabilities and current boundary

Provider features are explicit; unsupported behavior raises
`RuntimeCapabilityError` rather than changing semantics.

### Current capabilities

| Capability | Local | AWS AgentCore | Foundry Hosted Agents |
| --- | --- | --- | --- |
| Invoke / async invoke | Yes | Yes | Yes |
| Build and create a deployment version | Logical local deployment | Yes | Yes |
| Managed session routing | No | Yes | Yes |
| Retained session workspace | Local filesystem | Managed session storage (Preview) | Persistent session filesystem |
| Portable streaming | Yes | Not yet | Not yet |
| Background submission | Emulated locally | Native, up to eight hours | Native resilient task (Preview, opt-in) |
| Status, result, cancellation, and idempotency | Process or session-filesystem records | Runtime-session or session-storage records | Runtime-session or session-storage records (Preview) |
| Process recovery of active execution | No | No; registered work keeps the current runtime busy | Resilient task (Preview, opt-in) |
| Reconnectable event stream | Not yet | Not yet | Not yet |

Inspect `runtime.capabilities` before using an optional operation and
`runtime.capability_info(capability)` for its native/provisioned/emulated
mode, durability boundary, maturity, and provider limits. In particular,
Foundry does not advertise background operations unless resilient tasks were
explicitly enabled. This prevents a local or cloud adapter from implying
stronger parity than it provides.

Deployment is not transactional across Docker, a registry, and the managed
provider. Cancellation or a later provider failure can leave a pushed image or
a newly created provider version even when `deploy` raises. Use unique release
tags, retain the emitted provider diagnostics, inspect both systems after an
interrupted deployment, and clean up only resources whose ownership is known.
When an image push completed but the provider call failed, create a new plan
with `image_uri` and no `ContainerBuild` to reuse that exact image rather
than overwriting its tag.

## AWS AgentCore IAM setup

AgentCore involves three distinct permission sets. The deployer and invoker may
be the same identity during manual development, but production services should
grant each identity only what it needs:

- The **deployer identity** runs Docker and `ManagedRuntime.deploy`. It needs
  ECR push access, AgentCore control-plane access, and `iam:PassRole` for the
  execution role.
- The **invoker identity** calls `ManagedRuntime.invoke`. It needs
  `bedrock-agentcore:InvokeAgentRuntime` on both the runtime and selected
  runtime endpoint. This is not implied by deployment access.
- The **runtime execution role** is assumed by AgentCore after deployment. It
  pulls the image, publishes runtime telemetry, and accesses only the AWS
  resources required by the application. It does not authorize Docker running
  on the developer machine or CI runner.

The role and policy are normally provisioned once per environment through
infrastructure as code. The following AWS CLI commands create a reusable role
for runtimes that share the same privilege boundary. Use separate roles when
applications require materially different access.

Set the target account, region, repository, and role name:

```bash
export AWS_PROFILE=default
export AWS_REGION=us-east-1
export AWS_ACCOUNT_ID="$(
  aws sts get-caller-identity \
    --profile "$AWS_PROFILE" \
    --query Account \
    --output text
)"
export AWS_ECR_REPOSITORY=andromeda-runtime
export AWS_AGENTCORE_ROLE_NAME=AgentCoreRuntimeRole
```

Create the role with an account- and region-bound AgentCore trust policy. The
wildcard is needed for the first deployment because the runtime ARN does not
exist yet:

```bash
aws iam create-role \
  --profile "$AWS_PROFILE" \
  --role-name "$AWS_AGENTCORE_ROLE_NAME" \
  --description "Execution role for Andromeda on AgentCore Runtime" \
  --tags Key=managed-by,Value=andromeda \
  --assume-role-policy-document "{
    \"Version\": \"2012-10-17\",
    \"Statement\": [{
      \"Sid\": \"AssumeRolePolicy\",
      \"Effect\": \"Allow\",
      \"Principal\": {
        \"Service\": \"bedrock-agentcore.amazonaws.com\"
      },
      \"Action\": \"sts:AssumeRole\",
      \"Condition\": {
        \"StringEquals\": {
          \"aws:SourceAccount\": \"${AWS_ACCOUNT_ID}\"
        },
        \"ArnLike\": {
          \"aws:SourceArn\": \"arn:aws:bedrock-agentcore:${AWS_REGION}:${AWS_ACCOUNT_ID}:*\"
        }
      }
    }]
  }"
```

Attach the base image-pull and telemetry permissions. This policy is scoped to
the selected ECR repository and does not grant application access to Bedrock,
Secrets Manager, S3, KMS, or third-party credentials:

```bash
aws iam put-role-policy \
  --profile "$AWS_PROFILE" \
  --role-name "$AWS_AGENTCORE_ROLE_NAME" \
  --policy-name AndromedaAgentCoreRuntimeBase \
  --policy-document "{
    \"Version\": \"2012-10-17\",
    \"Statement\": [
      {
        \"Sid\": \"ECRImageAccess\",
        \"Effect\": \"Allow\",
        \"Action\": [
          \"ecr:BatchGetImage\",
          \"ecr:GetDownloadUrlForLayer\"
        ],
        \"Resource\": \"arn:aws:ecr:${AWS_REGION}:${AWS_ACCOUNT_ID}:repository/${AWS_ECR_REPOSITORY}\"
      },
      {
        \"Sid\": \"ECRTokenAccess\",
        \"Effect\": \"Allow\",
        \"Action\": \"ecr:GetAuthorizationToken\",
        \"Resource\": \"*\"
      },
      {
        \"Sid\": \"RuntimeLogGroups\",
        \"Effect\": \"Allow\",
        \"Action\": [
          \"logs:DescribeLogStreams\",
          \"logs:CreateLogGroup\"
        ],
        \"Resource\": \"arn:aws:logs:${AWS_REGION}:${AWS_ACCOUNT_ID}:log-group:/aws/bedrock-agentcore/runtimes/*\"
      },
      {
        \"Sid\": \"RuntimeLogResourcePolicy\",
        \"Effect\": \"Allow\",
        \"Action\": \"logs:PutResourcePolicy\",
        \"Resource\": \"arn:aws:logs:${AWS_REGION}:${AWS_ACCOUNT_ID}:log-group:/aws/bedrock-agentcore/runtimes/*\"
      },
      {
        \"Sid\": \"DescribeRuntimeLogGroups\",
        \"Effect\": \"Allow\",
        \"Action\": \"logs:DescribeLogGroups\",
        \"Resource\": \"arn:aws:logs:${AWS_REGION}:${AWS_ACCOUNT_ID}:log-group:*\"
      },
      {
        \"Sid\": \"RuntimeLogEvents\",
        \"Effect\": \"Allow\",
        \"Action\": [
          \"logs:CreateLogStream\",
          \"logs:PutLogEvents\"
        ],
        \"Resource\": \"arn:aws:logs:${AWS_REGION}:${AWS_ACCOUNT_ID}:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*\"
      },
      {
        \"Sid\": \"RuntimeTracing\",
        \"Effect\": \"Allow\",
        \"Action\": [
          \"xray:PutTraceSegments\",
          \"xray:PutTelemetryRecords\",
          \"xray:GetSamplingRules\",
          \"xray:GetSamplingTargets\"
        ],
        \"Resource\": \"*\"
      },
      {
        \"Sid\": \"RuntimeMetrics\",
        \"Effect\": \"Allow\",
        \"Action\": \"cloudwatch:PutMetricData\",
        \"Resource\": \"*\",
        \"Condition\": {
          \"StringEquals\": {
            \"cloudwatch:namespace\": \"bedrock-agentcore\"
          }
        }
      }
    ]
  }"
```

Export the created ARN for Andromeda and verify the attached inline policy:

```bash
export AWS_AGENTCORE_ROLE_ARN="$(
  aws iam get-role \
    --profile "$AWS_PROFILE" \
    --role-name "$AWS_AGENTCORE_ROLE_NAME" \
    --query Role.Arn \
    --output text
)"
aws iam list-role-policies \
  --profile "$AWS_PROFILE" \
  --role-name "$AWS_AGENTCORE_ROLE_NAME"
```

The deployer must independently be allowed to pass only this role to
AgentCore. A deployer policy can restrict that permission with
`iam:PassedToService`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": "iam:PassRole",
    "Resource": "arn:aws:iam::123456789012:role/AgentCoreRuntimeRole",
    "Condition": {
      "StringEquals": {
        "iam:PassedToService": "bedrock-agentcore.amazonaws.com"
      }
    }
  }]
}
```

The invoker needs a separate policy after the runtime exists. For `DEFAULT`,
scope it to the runtime ARN returned by deployment and its endpoint ARN:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "InvokeAndromedaAgentCoreRuntime",
    "Effect": "Allow",
    "Action": "bedrock-agentcore:InvokeAgentRuntime",
    "Resource": [
      "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/runtime-id",
      "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/runtime-id/runtime-endpoint/DEFAULT"
    ]
  }]
}
```

Attach this statement to the web service or job-dispatch role that invokes the
runtime. Prefer an application role or a customer-managed policy over adding
inline permissions to a long-lived IAM user. IAM users have separate aggregate
inline-policy and managed-policy attachment quotas, so either user-policy
approach can fail even when the new statement is small.

Creating a runtime does not grant this permission automatically. Do not grant
`InvokeAgentRuntimeForUser` unless the caller is authorized to supply the
AgentCore runtime-user-id header.

Add application permissions separately and scope them to concrete resources.
For example, an application using Amazon Bedrock needs
`bedrock:InvokeModel` and, if used, `bedrock:InvokeModelWithResponseStream`
on its selected model or inference-profile resources.

For runtimes created on or after October 13, 2025, AgentCore automatically uses
the `AWSServiceRoleForBedrockAgentCoreRuntimeIdentity` service-linked role for
workload identity and OAuth token management. That service-linked role is not a
replacement for `AgentCoreRuntimeRole`. If it does not already exist, the
identity using AgentCore for the first time may need narrowly scoped
`iam:CreateServiceLinkedRole` permission so AWS can create it.

AgentCore requires MMDSv2 for invocations as of June 30, 2026.
`ManagedRuntime` refuses an AWS configuration that disables MMDSv2 and sends
`metadataConfiguration={"requireMMDSV2": true}` when updating an existing
runtime. If a legacy runtime reports that it is not MMDSv2-enabled, deploy an
update before invoking it. This is independent of the role trust and
permissions policies above.

After the first deployment, narrow `aws:SourceArn` in the role trust policy
from the region wildcard to the returned runtime ARN when the role is dedicated
to one runtime. See AWS's [AgentCore execution-role permissions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-permissions.html)
and [runtime security guidance](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-security-best-practices.html).

## Microsoft Foundry and ACR setup

Foundry Hosted Agents involve three identities with different responsibilities:

- The **deployer identity** authenticates Docker, pushes the image, and calls
  the Foundry project API. It needs a registry write role and sufficient
  Foundry project access, normally `Foundry Project Manager` for deployment.
- The **project managed identity** is the system-assigned identity on the
  Foundry project. The platform uses it for infrastructure operations,
  including pulling the Hosted Agent image. A successful developer push does
  not give this identity pull access.
- The **agent identity** is created for the Hosted Agent and is available to the
  running container for model, tool, and downstream-resource authorization. It
  is not the identity used to pull the image.

First identify the registry and Foundry project resources:

```bash
export ACR_NAME=exampleagentsregistry
export FOUNDRY_RESOURCE_GROUP=example-ai-rg
export FOUNDRY_ACCOUNT_NAME=example
export FOUNDRY_PROJECT_NAME=reviews

export ACR_ID="$(
  az acr show --name "$ACR_NAME" --query id --output tsv
)"
export ACR_ROLE_ASSIGNMENT_MODE="$(
  az acr show --name "$ACR_NAME" \
    --query roleAssignmentMode --output tsv
)"
export FOUNDRY_PROJECT_ID="$(
  az cognitiveservices account project show \
    --name "$FOUNDRY_ACCOUNT_NAME" \
    --resource-group "$FOUNDRY_RESOURCE_GROUP" \
    --project-name "$FOUNDRY_PROJECT_NAME" \
    --query id --output tsv
)"
export FOUNDRY_PROJECT_PRINCIPAL_ID="$(
  az cognitiveservices account project show \
    --name "$FOUNDRY_ACCOUNT_NAME" \
    --resource-group "$FOUNDRY_RESOURCE_GROUP" \
    --project-name "$FOUNDRY_PROJECT_NAME" \
    --query identity.principalId --output tsv
)"
```

The project principal ID must be non-empty. If it is empty, enable the
system-assigned identity on the Foundry project before deployment.

ACR has two role-assignment modes. Choose roles that match the registry rather
than assigning both legacy and ABAC roles:

### ACR data-plane roles

| Identity action | RBAC Registry Permissions | RBAC Registry + ABAC Repository Permissions |
| --- | --- | --- |
| Deployer pushes images | `AcrPush` | `Container Registry Repository Writer` |
| Foundry project pulls images | `AcrPull` | `Container Registry Repository Reader` |

For example, an RBAC-only registry uses these assignments:

```bash
export AZURE_DEPLOYER_OBJECT_ID="$(
  az ad signed-in-user show --query id --output tsv
)"

az role assignment create \
  --assignee-object-id "$AZURE_DEPLOYER_OBJECT_ID" \
  --assignee-principal-type User \
  --role AcrPush \
  --scope "$ACR_ID"

az role assignment create \
  --assignee-object-id "$FOUNDRY_PROJECT_PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role AcrPull \
  --scope "$ACR_ID"
```

For an ABAC-enabled registry, use the corresponding repository roles:

```bash
az role assignment create \
  --assignee-object-id "$AZURE_DEPLOYER_OBJECT_ID" \
  --assignee-principal-type User \
  --role "Container Registry Repository Writer" \
  --scope "$ACR_ID"

az role assignment create \
  --assignee-object-id "$FOUNDRY_PROJECT_PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role "Container Registry Repository Reader" \
  --scope "$ACR_ID"
```

`AcrPull` and `AcrPush` are not honored when repository ABAC is enabled.
The catalog-listing role is not required merely to pull a known image. Use an
ABAC condition when the identity should access only a named repository instead
of every repository in the registry.

Ensure the deployer also has the required Foundry role. The stable role ID for
`Foundry Project Manager` avoids ambiguity while Microsoft completes its
role-name transition:

```bash
az role assignment create \
  --assignee-object-id "$AZURE_DEPLOYER_OBJECT_ID" \
  --assignee-principal-type User \
  --role eadc314b-1a2d-4efa-be10-5d325db5065e \
  --scope "$FOUNDRY_PROJECT_ID"
```

Use `Foundry Agent Consumer` for a production service that only invokes
agent endpoints, or `Foundry User` when broader project development access is
intended. `DefaultAzureCredential` obtains the caller token used by both
deployment and invocation; verify the active tenant and subscription before
running either operation.

Role assignments can take time to propagate. If Foundry reports
`ImageError` or container-registry authentication failure after Docker has
successfully pushed the manifest, inspect the role assigned to
`FOUNDRY_PROJECT_PRINCIPAL_ID`. Repair that project-identity pull permission
and retry provider deployment with the already-pushed image. See Microsoft's
[Hosted Agent identity model](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents),
[Foundry RBAC guidance](https://learn.microsoft.com/azure/foundry/concepts/rbac-foundry), and
[ACR repository-permission modes](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-abac-repository-permissions).

## Installation and security

Install only the selected provider adapter:

```bash
python -m pip install "andromeda[runtime-aws]"
python -m pip install "andromeda[runtime-azure]"
```

Cloud entry points must be top-level importable callables. Closures, live agent
instances, locks, SDK clients, and workspace sessions are intentionally not
serialized into an image or request. The wire format supports JSON values,
dataclasses, Pydantic models, bytes, paths, enums, and LangChain messages.
Install production application modules into the container's Python environment;
merely copying a module beside the working directory does not guarantee that an
installed console entry point can import it. A development image may set an
explicit `PYTHONPATH` for copied source.

Do not place secrets in images, Docker build arguments, or ordinary deployment
environment values. Use the provider's workload identity and approved secret
or connection mechanism. Provider authorization may further restrict an
Andromeda workspace policy; it must never widen it.

When one service identity invokes for multiple users, derive and authorize
session identifiers at the service boundary. Do not accept an arbitrary
end-user session ID: managed runtimes route repeated IDs to the same sandbox,
but do not establish application-level ownership of that ID for Andromeda.

Treat an invocation endpoint as an untrusted input boundary. Prefer a typed job
handler that validates external payloads before it constructs messages or
chooses tools. Do not pass caller-supplied tool-call message blocks directly to
an agent loop.

## Production responsibility boundary

This guide covers the Andromeda package contract, container requirements,
provider deployment calls, and the minimum identity split. A production
operator remains responsible for infrastructure as code, separate environment
and privilege boundaries, secret delivery, ingress and egress controls, image
scanning, provider quotas and cost limits, and retention or deletion policies
for session data.

Production rollout should also define immutable version promotion and rollback,
invocation timeouts and retries, application idempotency, concurrency control
for writable sessions, and alerts for availability, latency, errors, resource
usage, and agent quality. Use provider-native logs, metrics, and tracing or the
organization's existing observability stack. These are deployment-policy
choices rather than behavior `ManagedRuntime` should silently prescribe.
