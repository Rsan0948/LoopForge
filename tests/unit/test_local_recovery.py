"""Local canceled inference is accounted, bounded, and never an executed action."""

import json
from typing import Literal

import httpx
import pytest

from loopforge.adapters.ollama_model import OllamaModel
from loopforge.domain.routing import ModelCapabilities
from loopforge.domain.security import TrustClass
from loopforge.ports.model import ModelTurnError
from tests.unit.test_ollama_model import (
    TEMPLATE,
    TOOLS,
    _chat_payload,  # pyright: ignore[reportPrivateUsage] - shared fixtures
    _context,  # pyright: ignore[reportPrivateUsage] - shared fixtures
    _context_with,  # pyright: ignore[reportPrivateUsage] - shared fixtures
    _item,  # pyright: ignore[reportPrivateUsage] - shared fixtures
)


def model_with_failures(
    monkeypatch: pytest.MonkeyPatch,
    failures: set[int],
    *,
    steps: tuple[Literal["nudge", "restart"], ...] = ("nudge", "restart"),
    enabled: bool = True,
    response_elapsed: float = 0,
) -> tuple[OllamaModel, list[dict[str, object]], list[float], list[float]]:
    now = [0.0]
    monkeypatch.setattr("loopforge.adapters.ollama_model.time.monotonic", lambda: now[0])
    requests: list[dict[str, object]] = []
    limits: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        seconds = request.extensions["timeout"]["read"]
        limits.append(seconds)
        if len(requests) in failures:
            now[0] += seconds
            message = "scripted canceled inference"
            raise httpx.ReadTimeout(message)
        now[0] += response_elapsed
        return httpx.Response(200, json=_chat_payload())

    model = OllamaModel(
        model="m",
        tools=TOOLS,
        template=TEMPLATE,
        timeout_seconds=20,
        context_window_tokens=65536,
        max_output_tokens=4096,
        thinking=True,
        preserve_thinking=True,
        history_replay="exact",
        observation_format="delimited",
        byte_ratio_admission=True,
        working_budget_tokens=8192,
        transport=httpx.MockTransport(respond),
        local_recovery_seconds=5 if enabled else None,
        local_recovery_steps=steps,
    )
    model.restore_local_recovery(_context().run_id, completed_steps=0, remaining_seconds=40)
    return model, requests, limits, now


def test_sequential_phases_have_own_budgets_inside_original_run_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, requests, limits, _now = model_with_failures(monkeypatch, {1, 2})
    for reason in ["MODEL_LOCAL_RECOVERY_NUDGE", "MODEL_LOCAL_RECOVERY_RESTART"]:
        with pytest.raises(ModelTurnError) as raised:
            model.propose_action(_context())
        assert raised.value.reason_code == reason
        assert raised.value.usage is not None
        assert raised.value.usage.input_tokens == 65536
        assert raised.value.usage.output_tokens == 4096
        assert raised.value.usage.cached_input_tokens == 0
        assert model.request_timeout_seconds == 20
    turn = model.propose_action(_context())
    assert turn.action.tool_name == "read_file"
    assert limits == [5, 5, 20]
    assert "previous generation was canceled" in json.dumps(requests[1])
    assert "Fresh conversation" in json.dumps(requests[2])
    assert '"role": "assistant"' not in json.dumps(requests[2]["messages"])


@pytest.mark.parametrize("steps", [("nudge",), ("restart",)])
def test_single_intervention_reserves_the_remainder(
    monkeypatch: pytest.MonkeyPatch, steps: tuple[Literal["nudge", "restart"], ...]
) -> None:
    model, _requests, limits, _now = model_with_failures(monkeypatch, {1}, steps=steps)
    with pytest.raises(ModelTurnError):
        model.propose_action(_context())
    model.propose_action(_context())
    assert limits == [5, 20]


def test_restart_keeps_authority_and_latest_failure_but_drops_old_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, requests, _limits, _now = model_with_failures(monkeypatch, {2, 3})
    model.propose_action(_context())
    before = _context_with(
        *_context().items,
        _item("old-source", "OBSOLETE_SOURCE", TrustClass.UNTRUSTED_CONTENT),
        _item(
            "verifier-failure",
            "Grouped expression crashes at query.py:404",
            TrustClass.DETERMINISTIC_OBSERVATION,
        ),
    )
    for _ in range(2):
        with pytest.raises(ModelTurnError):
            model.propose_action(before if len(requests) == 1 else _context())
    model.propose_action(_context())
    text = json.dumps(requests[-1])
    assert "Repair the adder regression" in text
    assert "Grouped expression crashes at query.py:404" in text
    assert "OBSOLETE_SOURCE" not in text
    assert "read_file" in text


def test_expired_sequence_never_sends_another_request(monkeypatch: pytest.MonkeyPatch) -> None:
    model, requests, _limits, now = model_with_failures(monkeypatch, {1})
    with pytest.raises(ModelTurnError):
        model.propose_action(_context())
    now[0] = 41
    with pytest.raises(ModelTurnError, match="original run allowance"):
        model.propose_action(_context())
    assert len(requests) == 1


def test_short_outer_deadline_does_not_start_unfunded_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, requests, limits, _now = model_with_failures(monkeypatch, {1})
    model.restore_local_recovery(_context().run_id, completed_steps=0, remaining_seconds=9)
    with pytest.raises(ModelTurnError) as raised:
        model.propose_action(_context())
    assert raised.value.reason_code == "MODEL_TIMEOUT"
    assert limits == [9]
    assert len(requests) == 1


def test_default_behavior_remains_an_ordinary_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    model, _requests, limits, _now = model_with_failures(monkeypatch, {1}, enabled=False)
    with pytest.raises(ModelTurnError) as raised:
        model.propose_action(_context())
    assert raised.value.reason_code == "MODEL_TIMEOUT"
    assert raised.value.usage is None
    assert limits == [20]


def test_enabled_recovery_requires_an_authoritative_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, requests, _limits, _now = model_with_failures(monkeypatch, set())
    model.restore_local_recovery(_context().run_id, completed_steps=0, remaining_seconds=None)
    with pytest.raises(ModelTurnError, match="unchanged run deadline"):
        model.propose_action(_context())
    assert not requests


def test_late_valid_response_is_debited_but_never_returns_an_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, requests, _limits, _now = model_with_failures(monkeypatch, set(), response_elapsed=21)
    with pytest.raises(ModelTurnError) as raised:
        model.propose_action(_context())
    assert raised.value.reason_code == "MODEL_LOCAL_RECOVERY_EXHAUSTED"
    assert raised.value.usage is not None
    assert raised.value.usage.input_tokens == _chat_payload()["prompt_eval_count"]
    assert len(requests) == 1


def test_final_timeout_still_charges_canceled_usage_without_another_intervention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, _requests, limits, _now = model_with_failures(monkeypatch, {1})
    model.restore_local_recovery(_context().run_id, completed_steps=2, remaining_seconds=40)
    with pytest.raises(ModelTurnError) as raised:
        model.propose_action(_context())
    assert raised.value.reason_code == "MODEL_TIMEOUT"
    assert raised.value.usage is not None
    assert raised.value.usage.output_tokens == 4096
    assert limits == [20]


def test_restored_phase_and_deadline_do_not_reset_after_process_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, _requests, limits, now = model_with_failures(monkeypatch, {1})
    now[0] = 100
    model.restore_local_recovery(_context().run_id, completed_steps=1, remaining_seconds=15)
    with pytest.raises(ModelTurnError) as raised:
        model.propose_action(_context())
    assert raised.value.reason_code == "MODEL_LOCAL_RECOVERY_RESTART"
    model.propose_action(_context())
    assert limits == [5, 10]


@pytest.mark.parametrize("seconds", [0, -1, True, float("inf"), 20])
def test_invalid_or_unreserved_local_policy_is_refused(seconds: float) -> None:
    with pytest.raises(ValueError, match="Local recovery"):
        OllamaModel(
            model="m",
            tools=TOOLS,
            template=TEMPLATE,
            timeout_seconds=20,
            context_window_tokens=65536,
            max_output_tokens=4096,
            byte_ratio_admission=True,
            local_recovery_seconds=seconds,
        )


def test_paid_provider_cannot_use_local_recovery() -> None:
    capabilities = ModelCapabilities(
        provider="ollama",
        model="m",
        supports_tool_calls=True,
        context_window_tokens=65536,
        input_cost_usd_per_million=1,
    )
    with pytest.raises(ValueError, match="free local"):
        OllamaModel(
            model="m",
            tools=TOOLS,
            template=TEMPLATE,
            timeout_seconds=20,
            capabilities=capabilities,
            context_window_tokens=65536,
            max_output_tokens=4096,
            byte_ratio_admission=True,
            local_recovery_seconds=5,
        )
