"""Exercise the existing server wrapper without importing MLX or using a network."""

import ast
import importlib.util
import json
import logging
import math
import select
import socket
import time
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def lifecycle(upstream: Any, stats_path: Path | None = None) -> dict[str, Any]:
    source = Path("scripts/mlx_server_agentic.py").read_text()
    tree = ast.parse(source)
    names = {"_client_disconnected", "_request_generate", "_request_stats", "_write_stats"}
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
        "_STATS_PATH": stats_path or Path("/nonexistent-dir/mlx-stats.jsonl"),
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


def test_live_request_appends_a_stats_record(tmp_path: Path) -> None:
    connection, client = socket.socketpair()
    state = SimpleNamespace(stopped=False, prompt=[1, 2, 3], prompt_cache_count=1)
    state.stop = lambda: setattr(state, "stopped", True)

    def upstream(self: object, request: object, args: object, progress_callback: Any) -> Any:
        def responses() -> Any:
            progress_callback(3, 3)
            yield "a"
            yield "b"
            yield "c"

        return state, responses()

    stats = tmp_path / "mlx-stats.jsonl"
    scope = lifecycle(upstream, stats)
    scope["_request_handler"].set(SimpleNamespace(connection=connection, request_id="rec"))
    try:
        _, responses = scope["_request_generate"](None, None, None)
        assert list(responses) == ["a", "b", "c"]
    finally:
        connection.close()
        client.close()
    (record,) = [json.loads(line) for line in stats.read_text().splitlines()]
    assert record["request_id"] == "rec"
    assert record["prompt_tokens"] == 3
    assert record["cached_prompt_tokens"] == 1
    assert record["prefill_tokens"] == 2
    assert record["generated_tokens"] == 3
    assert record["client_disconnected"] is False
    # One prefill reading: the prompt fit in one chunk, so no speed is guessed.
    assert record["prefill_tokens_per_second"] is None
    assert record["queue_seconds"] is None


def _no_upstream(*_args: object, **_kwargs: object) -> None:
    return None


def _stats() -> Any:
    return lifecycle(_no_upstream)["_request_stats"]


class _near(float):
    """Equal to any float within 1e-9 relative tolerance."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, (int, float)) and math.isclose(self, other, rel_tol=1e-9)

    __hash__ = float.__hash__


def test_stats_split_queue_from_prefill_and_measure_decode() -> None:
    # Arrives at t=0, waits 10s in line, then prefills 6,000 new tokens (2,000
    # cached) at 1,000 t/s: chunk readings every 2,048 tokens, last one at the
    # end of the prompt. First token at t=16, 101 tokens by t=18.
    progress = [
        (10 + (2048 - 2000) / 1000 + 0, 2048, 8000),
        (10 + (4096 - 2000) / 1000, 4096, 8000),
        (10 + (6144 - 2000) / 1000, 6144, 8000),
        (10 + (8000 - 2000) / 1000, 8000, 8000),
        (16.0, 8000, 8000),  # repeated final reading when generation starts
    ]
    out = _stats()(0.0, progress, 16.0, 18.0, 18.1, 101, 8000, 2000)
    assert out["prefill_tokens"] == 6000
    assert out["prefill_tokens_per_second"] == _near(1000.0)
    assert out["prefill_seconds"] == _near(6.0)
    assert out["queue_seconds"] == _near(10.0)
    assert out["time_to_first_token_seconds"] == _near(16.0)
    assert out["decode_seconds"] == _near(2.0)
    assert out["decode_tokens_per_second"] == _near(50.0)
    assert out["request_seconds"] == _near(18.1)


def test_stats_leave_unmeasurable_values_empty() -> None:
    out = _stats()(0.0, [], None, None, 5.0, 0, 10, 0)
    assert out["decode_tokens_per_second"] is None
    assert out["prefill_tokens_per_second"] is None
    assert out["time_to_first_token_seconds"] is None
    one_token = _stats()(0.0, [(0.5, 10, 10)], 1.0, 1.0, 1.0, 1, 10, 0)
    assert one_token["decode_tokens_per_second"] is None


def test_stats_cli_summarizes_records(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec = importlib.util.spec_from_file_location("mlx_stats", "scripts/mlx_stats.py")
    assert spec is not None
    assert spec.loader is not None
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    now = time.time()
    rows = [
        {
            "time_unix": now,
            "prompt_tokens": 100,
            "cached_prompt_tokens": 0,
            "generated_tokens": 10,
            "decode_tokens_per_second": 30.0,
            "prefill_tokens_per_second": 600.0,
            "time_to_first_token_seconds": 1.0,
            "queue_seconds": 0.0,
            "request_seconds": 2.0,
            "client_disconnected": False,
        },
        {
            "time_unix": now,
            "prompt_tokens": 100,
            "cached_prompt_tokens": 50,
            "generated_tokens": 10,
            "decode_tokens_per_second": 40.0,
            "prefill_tokens_per_second": None,
            "time_to_first_token_seconds": 3.0,
            "queue_seconds": None,
            "request_seconds": 4.0,
            "client_disconnected": False,
        },
        {
            "time_unix": now,
            "prompt_tokens": 5,
            "cached_prompt_tokens": 0,
            "generated_tokens": 1,
            "decode_tokens_per_second": 999.0,
            "client_disconnected": True,
        },
        {"time_unix": now - 7200, "decode_tokens_per_second": 1.0, "client_disconnected": False},
    ]
    path = tmp_path / "stats.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    summary = cli.summarize(cli.load(path, now - 3600))
    assert summary["requests"] == 3
    assert summary["disconnected"] == 1
    assert summary["decode_tokens_per_second"]["median"] == _near(35.0)
    assert summary["prefill_tokens_per_second"]["n"] == 1
    assert summary["cached_prompt_tokens"] == 50
    assert cli.main(["--file", str(path), "--since", "1h"]) == 0
    assert "decode   median 35.0 t/s" in capsys.readouterr().out
