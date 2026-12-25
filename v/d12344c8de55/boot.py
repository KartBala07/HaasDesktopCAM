"""Python start-up for the web version. Runs inside Pyodide in the browser.

The desktop app's modules are imported unchanged. This file installs the few patches the
browser needs (no threads, no child processes, a stub Claude client) and exposes `start()`
and `handle()` to the page.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

WEB_AI_DETAIL = (
    "The web version uses fixed rules only. To use Claude, run the app on your own computer."
)

# Every name haascam/agents/client.py reads from the anthropic package, at import time or in
# an isinstance check. The web version never calls a model, so the stub only needs these names.
ANTHROPIC_NAMES = (
    "APIStatusError",
    "APIConnectionError",
    "APITimeoutError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "RateLimitError",
    "CredentialsError",
    "WorkloadIdentityError",
    "AsyncAnthropic",
    "transform_schema",
)

_SKIP_REQUEST_HEADERS = {
    "host",
    "origin",
    "referer",
    "content-length",
    "connection",
    "accept-encoding",
    "keep-alive",
    "transfer-encoding",
    "te",
    "upgrade",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "sec-fetch-user",
    "cookie",
    "authorization",
}

_state: dict[str, Any] = {}


def build_anthropic_stub() -> types.ModuleType:
    """A small stand-in for the anthropic package used by the browser build."""
    module = types.ModuleType("anthropic")

    class APIStatusError(Exception):
        status_code = 0

        def __init__(self, message: str = "", *args: Any, status_code: int = 0, **kwargs: Any) -> None:
            super().__init__(message)
            self.status_code = status_code

    class APIConnectionError(Exception):
        pass

    class APITimeoutError(APIConnectionError):
        pass

    class AuthenticationError(APIStatusError):
        pass

    class PermissionDeniedError(APIStatusError):
        pass

    class NotFoundError(APIStatusError):
        pass

    class RateLimitError(APIStatusError):
        pass

    class CredentialsError(AuthenticationError):
        pass

    class WorkloadIdentityError(AuthenticationError):
        pass

    def AsyncAnthropic(*args: Any, **kwargs: Any) -> Any:
        raise APIConnectionError("Claude is not used in the web version.")

    def transform_schema(schema: Any) -> dict[str, Any]:
        if hasattr(schema, "model_json_schema"):
            return schema.model_json_schema()
        return {}

    values = {
        "APIStatusError": APIStatusError,
        "APIConnectionError": APIConnectionError,
        "APITimeoutError": APITimeoutError,
        "AuthenticationError": AuthenticationError,
        "PermissionDeniedError": PermissionDeniedError,
        "NotFoundError": NotFoundError,
        "RateLimitError": RateLimitError,
        "CredentialsError": CredentialsError,
        "WorkloadIdentityError": WorkloadIdentityError,
        "AsyncAnthropic": AsyncAnthropic,
        "transform_schema": transform_schema,
    }
    for name, value in values.items():
        if isinstance(value, type):
            value.__module__ = "anthropic"
        setattr(module, name, value)
    return module


def _install_anthropic_stub() -> None:
    if "anthropic" not in sys.modules:
        sys.modules["anthropic"] = build_anthropic_stub()


async def _to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Browser stand-in for asyncio.to_thread that saves before heavy work."""
    save = globals().get("save_now")
    if save is not None:
        await save()
    return func(*args, **kwargs)


def _install_runtime_patches() -> None:
    import asyncio

    asyncio.to_thread = _to_thread  # type: ignore[assignment]

    # The browser build of OCP exposes the plain names without the `_s` suffix.
    from OCP.TopoDS import TopoDS

    for name in dir(TopoDS):
        if name.startswith("_") or name.endswith("_s"):
            continue
        alias = f"{name}_s"
        if not hasattr(TopoDS, alias):
            try:
                setattr(TopoDS, alias, getattr(TopoDS, name))
            except (AttributeError, TypeError):
                pass

    import haascam.geometry as geometry
    import haascam.geometry.isolate as isolate

    def _run_isolated(func: Any, args: tuple, timeout: float = 0.0) -> Any:
        return func(*args)

    isolate.run_isolated = _run_isolated  # type: ignore[assignment]
    geometry.run_isolated = _run_isolated  # type: ignore[assignment]


def _make_ai() -> Any:
    from haascam.agents.client import AIClient

    class WebAI(AIClient):
        def __init__(self) -> None:
            super().__init__(client_factory=self._refuse)

        @staticmethod
        def _refuse() -> Any:
            raise RuntimeError("Claude is not used in the web version.")

        async def availability(self, force: bool = False) -> tuple[bool, str]:
            return False, WEB_AI_DETAIL

    return WebAI()


async def start(data_dir: str = "/data") -> None:
    """Install the browser patches, create the app with its saved data and open the lifespan."""
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")
    _install_anthropic_stub()
    _install_runtime_patches()

    import httpx
    from haascam.api import create_app

    app = create_app(Path(data_dir), ai=_make_ai())
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
    _state["app"] = app
    _state["lifespan"] = lifespan
    _state["client"] = client


def _request_headers(raw_headers: Any) -> dict[str, str]:
    if isinstance(raw_headers, str):
        pairs = json.loads(raw_headers) if raw_headers else []
    else:
        if hasattr(raw_headers, "to_py"):
            raw_headers = raw_headers.to_py()
        pairs = raw_headers or []
    out: dict[str, str] = {}
    for item in pairs:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        name, value = str(item[0]), str(item[1])
        if name.lower() in _SKIP_REQUEST_HEADERS:
            continue
        out[name] = value
    out["host"] = "localhost"
    return out


def _body_bytes(body: Any) -> bytes:
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, (bytearray, memoryview)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    if hasattr(body, "to_py"):
        converted = body.to_py()
        if converted is not body:
            return _body_bytes(converted)
    if isinstance(body, list):
        return bytes(body)
    return bytes(body)


async def handle(
    method: str, path: str, headers: Any, body_bytes: Any
) -> tuple[int, list[list[str]], bytes]:
    """Run one request through the in-process FastAPI app.

    Returns (status, [[header name, value], ...], body bytes).
    """
    client = _state["client"]
    headers_out = _request_headers(headers)
    data = _body_bytes(body_bytes)
    response = await client.request(
        str(method), str(path), headers=headers_out, content=data if data else None
    )
    pairs = [[str(k), str(v)] for k, v in response.headers.items()]
    return int(response.status_code), pairs, response.content
