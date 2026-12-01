"""Recovery is inference-only: runtime journals debits and authorizes one final action."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from loopforge.adapters.context import BudgetedContextBuilder, CharsPerTokenCounter
from loopforge.adapters.memory import InMemoryEventStore
from loopforge.adapters.ollama_model import OllamaModel
from loopforge.adapters.scripted import (
    FixedClock,
    ObservationContainsVerifier,
    RecordingSleeper,
    ScriptedTools,
)
from loopforge.application.runtime import Runtime
from loopforge.domain.context_lifecycle import ContextTokenBudget
from loopforge.domain.events import BudgetDebited, ModelAttemptFailed, ToolExecutionStarted
from loopforge.domain.policy import ControlPolicy, PermissionPolicy
from loopforge.domain.reliability import ReliabilityPolicy
from loopforge.domain.types import BudgetLimit, Permission, RunStatus
from loopforge.ports.tools import ToolResult
from tests.integration.test_model_failure_runtime import (
    _metadata,  # pyright: ignore[reportPrivateUsage] - shared fixture
)
from tests.unit.test_ollama_model import (
    TEMPLATE,
    TOOLS,
    _chat_payload,  # pyright: ignore[reportPrivateUsage] - shared fixture
)


@pytest.mark.parametrize(
    ("token_limit", "expected", "requests_expected"),
    [
        (200000, RunStatus.SUCCEEDED, 3),
        (100000, RunStatus.BUDGET_EXHAUSTED, 2),
    ],
)
def test_failures_are_debited_before_retry_and_never_execute_tools(
    monkeypatch: pytest.MonkeyPatch, token_limit: int, expected: RunStatus, requests_expected: int
) -> None:
    now = [0.0]
    monkeypatch.setattr("loopforge.adapters.ollama_model.time.monotonic", lambda: now[0])
    requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) <= 2:
            now[0] += request.extensions["timeout"]["read"]
            message = "scripted canceled generation"
            raise httpx.ReadTimeout(message)
        return httpx.Response(200, json=_chat_payload())

    model = OllamaModel(
        model="m",
        tools=TOOLS,
        template=TEMPLATE,
        timeout_seconds=20,
        context_window_tokens=65536,
        max_output_tokens=4096,
        byte_ratio_admission=True,
        local_recovery_seconds=5,
        transport=httpx.MockTransport(respond),
    )
    clock = FixedClock(datetime(2026, 12, 1, tzinfo=UTC))
    store = InMemoryEventStore()
    runtime = Runtime(
        model=model,
        tools=ScriptedTools(
            [ToolResult(ok=True, observation="all tests pass")], metadata=[_metadata("read_file")]
        ),
        verifier=ObservationContainsVerifier("all tests pass"),
        store=store,
        control=ControlPolicy(
            BudgetLimit(max_cost_usd=1, max_iterations=5, max_total_tokens=token_limit)
        ),
        permissions=PermissionPolicy(frozenset({Permission.READ})),
        reliability=ReliabilityPolicy(),
        context=BudgetedContextBuilder(
            clock,
            CharsPerTokenCounter(),
            template=TEMPLATE,
            token_budget=ContextTokenBudget(max_tokens=8192),
        ),
        clock=clock,
        sleeper=RecordingSleeper(),
        verify_read_only_turns=True,
    )
    run_id = runtime.start("Repair the arithmetic regression")
    model.restore_local_recovery(run_id, completed_steps=0, remaining_seconds=40)
    result = runtime.resume(run_id)
    events = store.events_for(run_id)
    assert result.status is expected
    assert len(requests) == requests_expected
    assert [e.reason_code for e in events if isinstance(e, ModelAttemptFailed)] == [
        "MODEL_LOCAL_RECOVERY_NUDGE",
        "MODEL_LOCAL_RECOVERY_RESTART",
    ]
    debits = [e for e in events if isinstance(e, BudgetDebited)]
    assert len(debits) == (3 if expected is RunStatus.SUCCEEDED else 2)
    assert sum(e.usage.input_tokens + e.usage.output_tokens for e in debits) >= 139264
    assert len([e for e in events if isinstance(e, ToolExecutionStarted)]) == (
        1 if expected is RunStatus.SUCCEEDED else 0
    )
    assert {e.run_id for e in events} == {run_id}
    assert result.iteration == (1 if expected is RunStatus.SUCCEEDED else 0)
