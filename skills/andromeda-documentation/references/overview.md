# Overview

Andromeda is a multi-agent orchestration framework built on top of
LangGraph and LangChain. It helps you orchestrate language models,
tools, and workflows to execute complex tasks and generate structured
outputs with minimal boilerplate.

## Two workflow systems

Andromeda has two workflow authoring systems:

`WorkflowBuilder`  
Python-first, LangGraph-backed graphs. Use it when node callables, state
schemas, routing, retries, checkpoints, or evaluation are application
code.

`RuntimeWorkflow`  
YAML/JSON dependency graphs discovered from `.andromeda/workflows`. Use
it when operations should validate, inspect, and run version-controlled
definitions without constructing a graph in application code.

They are not interchangeable serialization formats. Choose one owner for
a workflow and document that choice.

<div class="note">

<div class="title">

Note

</div>

Not sure which one a given piece of work belongs in? See
`When to use Python and when to use YAML/JSON <python-or-yaml>` for a
side-by-side table with concrete examples. Note that the YAML/JSON
runtime is a beta implementation with expected breaking changes.

</div>

<figure>
<img src="/_static/diagrams/concepts/workflow-choice.svg"
class="align-center" style="width:100.0%"
alt="/_static/diagrams/concepts/workflow-choice.svg" />
<figcaption>Both systems execute through LangGraph, but their authoring,
validation, and deployment contracts are deliberately
different.</figcaption>
</figure>

## Cross-cutting capabilities

Models  
`ModelConfig` selects a provider and passes provider-specific options.
Availability and option compatibility are normally checked only when the
provider is invoked.

Tools  
Built-in and custom LangChain tools can be registered by name. MCP
servers can add tools during configuration loading. A tool is executable
authority; registration and authorization are separate concerns.

Middleware  
Opt-in middleware can handle tool errors, summarize history, request
human approval, apply regex-based screening or data transformations, and
load custom middleware. These mechanisms are defense in depth, not proof
of safety or regulatory compliance.

Workspaces  
File and shell tools are bound to a workspace policy and provider. Local
backends provide path scoping but not process isolation. Namespace,
container, and microVM-oriented providers have different prerequisites
and threat models.

Retrieval  
Retrieval is a separate service layer. It is not automatically attached
to agents; wrap the desired retrieval call as a tool or invoke it in a
workflow.

Observability  
Langfuse tracing and scoring are optional. Trace metadata can carry
user, session, environment, version, and tags, but application identity
and access control remain external.

## Recommended learning paths

Application development  
`installation` → `quickstart` → `basic_concepts/agents` →
`basic_concepts/workflow-builder` → `examples`

Platform or security reviews  
`architecture` → `basic_concepts/tools` →
`governance_and_responsible_ai`

For better documentation understanding, the consolidated
[llms.txt](_static/llms.txt) summarizes the same public contracts in a
single document that is easily digestible by all AI assistants.
