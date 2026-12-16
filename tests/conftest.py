"""Shared test setup: no test may reach the real GitHub API.

Live-mode runs (dry_run=False) now also update the GitHub run-log issue, so any test that
exercises a full project run would otherwise send requests with a dummy token to
api.github.com. This autouse fixture makes those calls fail fast with a connection error,
which the run treats like any GitHub outage. Tests that exercise the GitHub gateway patch
httpx themselves, and their patches take precedence over this one.
"""

import httpx
import pytest


@pytest.fixture(autouse=True)
def no_real_github(monkeypatch):
    for name in ("get", "post", "request"):
        real = getattr(httpx, name)

        def guarded(*args, _real=real, _name=name, **kwargs):
            url = str(args[1] if _name == "request" else args[0]) if args else str(kwargs.get("url", ""))
            if "api.github.com" in url:
                raise httpx.ConnectError("tests must not call the real GitHub API")
            return _real(*args, **kwargs)

        monkeypatch.setattr(httpx, name, guarded)
