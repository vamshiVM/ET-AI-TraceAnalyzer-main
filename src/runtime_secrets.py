"""Loads the job's credentials from AWS Secrets Manager when it runs on AgentCore.

The container only knows the secret's name (ET_TRIAGE_AWS_SECRET_ID). Before the
batch starts, `ensure_runtime_secrets` fetches that JSON bundle with the runtime's
own AWS identity and exports the allowed keys as environment variables, which is
where the triage TOML and config.yaml look up credentials. Variables already set are
left alone. Local runs skip this and read src/.env instead.
"""

from __future__ import annotations

import base64
import json
import os
import threading
from collections.abc import Mapping
from typing import Any


class RuntimeSecretError(RuntimeError):
    pass


# A managed-runtime secret is a JSON object. Keep the accepted surface explicit so an
# accidentally broad secret cannot mutate process behavior or runtime routing.
RUNTIME_SECRET_ENV_NAMES = frozenset(
    {
        "GITHUB_AGENT_LANGFUSE_PUBLIC_KEY",
        "GITHUB_AGENT_LANGFUSE_SECRET_KEY",
        "GITHUB_TOKEN",
        "STLC_LANGFUSE_PUBLIC_KEY",
        "STLC_LANGFUSE_SECRET_KEY",
        "LAMBDA_API_BASE",
        "LAMBDA_API_KEY",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "TRIAGE_DATABASE_URL",
        "TRIAGE_LANGFUSE_PUBLIC_KEY",
        "TRIAGE_LANGFUSE_SECRET_KEY",
    }
)

_load_lock = threading.Lock()
_loaded_references: set[tuple[str, ...]] = set()


def _parse_secret_bundle(payload: str | bytes) -> dict[str, str]:
    try:
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        values: Any = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeSecretError("managed runtime secret must be a JSON object") from exc
    if not isinstance(values, Mapping):
        raise RuntimeSecretError("managed runtime secret must be a JSON object")

    invalid = sorted(set(values).difference(RUNTIME_SECRET_ENV_NAMES))
    if invalid:
        raise RuntimeSecretError(
            "managed runtime secret contains unsupported keys: " + ", ".join(invalid)
        )
    if any(not isinstance(value, str) for value in values.values()):
        raise RuntimeSecretError("managed runtime secret values must be strings")
    return {name: value for name, value in values.items() if value}


def _install_secret_bundle(payload: str | bytes) -> None:
    for name, value in _parse_secret_bundle(payload).items():
        if not os.environ.get(name):
            os.environ[name] = value


def _load_aws_secret(secret_id: str) -> None:
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeSecretError(
            "AWS managed runtime secrets require andromeda[runtime-aws]"
        ) from exc

    client = boto3.client("secretsmanager")
    try:
        response = client.get_secret_value(SecretId=secret_id)
    except Exception as exc:
        raise RuntimeSecretError("could not load the AWS managed runtime secret") from exc
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    payload = response.get("SecretString")
    if payload is None:
        binary = response.get("SecretBinary")
        if isinstance(binary, str):
            try:
                payload = base64.b64decode(binary, validate=True)
            except ValueError as exc:
                raise RuntimeSecretError("AWS managed runtime secret binary is invalid") from exc
        else:
            payload = binary
    if not isinstance(payload, (str, bytes)):
        raise RuntimeSecretError("AWS managed runtime secret has no usable value")
    _install_secret_bundle(payload)


def ensure_runtime_secrets(provider: str) -> None:
    """Install the secret bundle once per process on AWS; a no-op locally or when no secret is configured."""

    if provider != "aws":
        return
    secret_id = (os.getenv("ET_TRIAGE_AWS_SECRET_ID") or "").strip()
    if not secret_id:
        return
    reference = (provider, secret_id)
    with _load_lock:
        if reference in _loaded_references:
            return
        _load_aws_secret(secret_id)
        _loaded_references.add(reference)


__all__ = [
    "RUNTIME_SECRET_ENV_NAMES",
    "RuntimeSecretError",
    "ensure_runtime_secrets",
]
