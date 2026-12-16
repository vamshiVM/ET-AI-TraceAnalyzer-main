# syntax=docker/dockerfile:1.7

############################
# Builder
############################
FROM python:3.11-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      git build-essential python3-dev ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY src/requirements.txt /app/requirements.txt

ARG CODEARTIFACT_INDEX=https://vm-emerging-tech-061051228043.d.codeartifact.us-east-1.amazonaws.com/pypi/AI-Emerging-Tech/simple/

# The credential is a short-lived CodeArtifact auth token (CI mints one via AWS OIDC).
RUN --mount=type=secret,id=codeartifact_token \
    export PIP_INDEX_URL="https://aws:$(cat /run/secrets/codeartifact_token)@${CODEARTIFACT_INDEX#https://}" && \
    python -m pip install --upgrade pip && \
    python -m pip install -r /app/requirements.txt uv pytest ruff awscli

############################
# Runtime
############################
FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONPATH=/app \
    TRIAGE_HOME=/app \
    TMPDIR=/app/tmp

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash build-essential ca-certificates curl git jq libgomp1 pkg-config \
      python3-dev python3-venv ripgrep \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -r -u 10001 -s /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

COPY --chown=appuser:appuser . /app

RUN mkdir -p /app/tmp /app/runs /app/logs /app/temp \
    && chown -R appuser:appuser /app/tmp /app/runs /app/logs /app/temp \
    && chmod -R 755 /app/tmp /app/runs /app/logs /app/temp

USER appuser

# Dispatcher (ECS scheduled task): submit one run to AgentCore and wait for its result.
# The task must set AWS_AGENTCORE_RUNTIME_ARN and AWS_REGION; the hour-bucket key makes a
# retried task attach to the same run instead of starting another.
CMD ["sh", "-c", "ET_TRIAGE_RUNTIME_PROVIDER=aws exec python -m src.main --submit \"$(date -u +%Y%m%dT%H)\""]

# The image AgentCore runs (CI builds with --target managed_runtime).
# andromeda-runtime-server serves the run_dispatch_job job over HTTP on port 8080,
# which the SDK fixes and AgentCore expects.
FROM runtime AS managed_runtime

CMD ["andromeda-runtime-server"]
