"""Exercise the existing server wrapper without importing MLX or using a network."""

import ast
import json
import logging
import select
import socket
import time
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def lifecycle(upstream: Any) -> dict[str, Any]:
    source = Path("scripts/mlx_server_agentic.py").read_text()
    tree = ast.parse(source)
    names = {"_client_disconnected", "_request_generate"}
    module = ast.Module(
        body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names],
        type_ignores=[],
    )
    scope: dict[str, Any] = {
        "select": select,
        "socket": socket,
        "time": time,
        "logging": logging,
        "json": json,
        "_request_handler": ContextVar("test_handler", default=None),
        "_upstream_generate": upstream,
    }
    exec(compile(module, "mlx_server_lifecycle", "exec"), scope)
    return scope


@pytest.mark.parametrize("phase", ["prefill", "decode"])
def test_disconnected_request_stops_its_context(phase: str) -> None:
    connection, client = socket.socketpair()
    state = SimpleNamespace(stopped=False, prompt=[1, 2], prompt_cache_count=0)
    state.stop = lambda: setattr(state, "stopped", True)

    def upstream(self: object, request: object, args: object, progress_callback: Any) -> Any:
        def responses() -> Any:
            if phase == "prefill":
                progress_callback(1, 2)
            yield "token"

        return state, responses()

    scope = lifecycle(upstream)
    scope["_request_handler"].set(SimpleNamespace(connection=connection, request_id="test"))
    _, responses = scope["_request_generate"](None, None, None)
    client.close()
    try:
        with pytest.raises(ConnectionAbortedError):
            next(responses)
        assert state.stopped
    finally:
        connection.close()


def test_live_request_preserves_output_and_records_timings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection, client = socket.socketpair()
    state = SimpleNamespace(stopped=False, prompt=[1, 2], prompt_cache_count=1)
    state.stop = lambda: setattr(state, "stopped", True)

    def upstream(self: object, request: object, args: object, progress_callback: Any) -> Any:
        def responses() -> Any:
            progress_callback(2, 2)
            yield "first"
            yield "second"

        return state, responses()

    scope = lifecycle(upstream)
    scope["_request_handler"].set(SimpleNamespace(connection=connection, request_id="live"))
    try:
        with caplog.at_level(logging.INFO):
            _, responses = scope["_request_generate"](None, None, None)
            assert list(responses) == ["first", "second"]
        assert state.stopped
        assert '"request_id": "live"' in caplog.text
        assert '"generated_tokens": 2' in caplog.text
        assert '"client_disconnected": false' in caplog.text
    finally:
        connection.close()
        client.close()
