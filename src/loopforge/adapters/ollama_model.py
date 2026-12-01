"""Live model adapter for Ollama's native chat API.

``OllamaModel`` is the first production ``ModelPort`` implementation backed by
a real provider. The provider owns nothing beyond text generation:

- the adapter receives only ``ModelContext`` (never ``RunState``) and renders
  the versioned ``PromptTemplate`` the runtime's context contract references —
  trust labels assembled by the context builder travel into the prompt
  verbatim, and untrusted fixture content stays ``UNTRUSTED_CONTENT``;
- tool authority stays code-owned: the adapter presents a caller-supplied
  ``ModelToolSpec`` catalog to the provider, but every proposal is
  re-authorized against runtime-owned ``ToolMetadata`` after parsing
  (AGENTS.md rule 4);
- provider responses are validated by strict schema before becoming an
  ``ActionProposal`` — malformed output raises ``ModelTurnError`` with
  ``MODEL_INVALID_RESPONSE`` (transient: the runtime reprompts with bounded
  backoff before it can become a durable stop reason);
- provider failures are normalized into the runtime's ``ModelFailureClass``
  vocabulary; no Ollama/HTTP semantics leak past this module;
- credentials (an optional bearer token) live only in the request headers and
  never enter model context, durable events, telemetry, or ``repr``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from typing import Final, Literal, cast

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from loopforge.adapters.native_arguments import native_parameters, normalize_chat, wire_arguments
from loopforge.adapters.observation_format import (
    delimited,
    failure_fingerprint,
    is_verification_failure,
)
from loopforge.adapters.ollama_usage import ProviderRequestTracker, known_usage
from loopforge.domain.actions import ActionProposal
from loopforge.domain.admission import ContextAdmission, InputMeasurementBasis
from loopforge.domain.context import ContextItem, ContextSource, ModelContext
from loopforge.domain.prompts import PromptTemplate, RenderedPrompt, render_prompt
from loopforge.domain.routing import ModelCapabilities
from loopforge.domain.security import TrustClass
from loopforge.domain.types import ActionId, ContextItemId, RunId, UsageDelta
from loopforge.ports.model import (
    ModelFailureClass,
    ModelToolSpec,
    ModelTurn,
    ModelTurnError,
)

_CHAT_PATH: Final = "/api/chat"
# Read-only navigation whose result the model planned for; no fresh reasoning needed.
_FOLLOW_THROUGH_TOOLS: Final = frozenset(
    {"read_file", "search_files", "repository_map", "find_symbol", "workspace_status"}
)
_SUMMARY_BUDGET: Final = 200
# Projected growth of one more cycle: a tool result (12K-character read) plus a typical
# reasoning output (lab p90 about 1.1K tokens), in tokens.
_CHECKPOINT_RESERVE: Final = 6000
_KEEP_EXCHANGES: Final = 2
_VERIFICATION_SUFFIXES: Final = (":verifier-failure", ":confirmed-fact", ":verification")
_CURRENT_FACT_SUFFIXES: Final = frozenset(
    {
        "blockers",
        "coding-progress",
        "verifier-failure",
        "confirmed-fact",
        "verification",
        "pending-approval",
        "irreversible-action",
    }
)


class _FunctionCall(BaseModel):
    # Envelope tolerance: providers may add fields (Ollama adds ``index``);
    # strictness applies to the semantic contract validated below. Models
    # routinely omit ``arguments`` (or emit null) for zero-parameter tools;
    # both normalize to an empty argument mapping.
    model_config = ConfigDict(extra="ignore", strict=True)

    name: str
    arguments: dict[StrictStr, StrictStr] | None = None


class _ToolCall(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    function: _FunctionCall


class _ResponseMessage(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    role: str
    content: str = ""
    tool_calls: list[_ToolCall] | None = None
    thinking: str = Field(default="", max_length=100_000)


class ChatResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    message: _ResponseMessage
    done: bool
    prompt_eval_count: int = Field(ge=0)
    eval_count: int = Field(ge=0)
    # Prompt tokens served from the server's prefix cache, when the server reports it.
    prompt_eval_cached_count: int | None = Field(default=None, ge=0)


class _ProviderError(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    error: str = Field(max_length=8192)


class _CheckpointHandoff(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: StrictStr = Field(min_length=1, max_length=12000, pattern=r"\S")


class OllamaModel:
    """``ModelPort`` implementation backed by an Ollama server's ``/api/chat``.

    The optional ``api_key`` is sent as a bearer token and is otherwise
    isolated: it is never rendered into prompts, never persisted, and never
    appears in this object's ``repr``. ``transport`` is the hermetic test
    seam (for example ``httpx.MockTransport``); production wiring leaves it
    ``None``. One instance is single-threaded by design, matching the
    runtime's synchronous control loop.
    """

    # The provider a subclass serves, checked against its capability record so that
    # the requested window is admitted against the deployed model's real window.
    _PROVIDER: str = "ollama"

    def __init__(  # noqa: PLR0912, PLR0913, PLR0915 - explicit provider wiring and validation
        self,
        *,
        model: str,
        tools: tuple[ModelToolSpec, ...],
        template: PromptTemplate,
        base_url: str = "http://localhost:11434",
        api_key: str | None = None,
        timeout_seconds: float = 300.0,
        capabilities: ModelCapabilities | None = None,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
        thinking: bool | None = None,
        max_history_chars: int | None = None,
        history_overflow: Literal["trim", "fail"] = "trim",
        context_window_tokens: int | None = None,
        transport: httpx.BaseTransport | None = None,
        sampling_options: dict[str, float | int] | None = None,
        preserve_thinking: bool = False,
        keep_alive: str = "5m",
        request_token_counter: Callable[[dict[str, object]], int] | None = None,
        byte_ratio_admission: bool = False,
        thinking_policy: Literal["always", "on_evidence"] = "always",
        history_replay: Literal["bounded", "exact"] = "bounded",
        conversation_mode: Literal["history", "state"] = "history",
        observation_format: Literal["plain", "delimited"] = "plain",
        working_budget_tokens: int | None = None,
        checkpoint_summarizer: Callable[[list[dict[str, object]], str | None], str] | None = None,
        preserve_recent_exchanges: int = _KEEP_EXCHANGES,
        tool_filter: Callable[[ModelContext], frozenset[str]] | None = None,
        tool_spec_filter: Callable[[ModelContext, ModelToolSpec], ModelToolSpec] | None = None,
        local_recovery_seconds: float | None = None,
        local_recovery_steps: tuple[Literal["nudge", "restart"], ...] = ("nudge", "restart"),
    ) -> None:
        if conversation_mode not in {"history", "state"}:
            msg = "conversation_mode must be history or state"
            raise ValueError(msg)
        if conversation_mode == "state" and preserve_thinking:
            msg = "state mode cannot retain model thinking"
            raise ValueError(msg)
        self._conversation_mode = conversation_mode
        self._protocol_feedback: dict[RunId, str] = {}
        # Code-owned note for the next turn when a reply carried several tool calls and
        # only the first ran.
        self._dropped_calls: dict[RunId, str] = {}
        if not model.strip():
            msg = "ollama model name cannot be empty"
            raise ValueError(msg)
        if not tools:
            msg_2 = "ollama model requires a non-empty tool catalog"
            raise ValueError(msg_2)
        names = [spec.name for spec in tools]
        if len(set(names)) != len(names):
            msg_3 = "ollama tool catalog names must be unique"
            raise ValueError(msg_3)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            msg_4 = "ollama timeout must be positive and finite"
            raise ValueError(msg_4)
        if not math.isfinite(temperature) or temperature < 0:
            msg_5 = "ollama temperature must be finite and non-negative"
            raise ValueError(msg_5)
        _validate_generation(max_output_tokens, thinking, max_history_chars)
        if history_overflow not in {"trim", "fail"}:
            msg = "history_overflow must be trim or fail"
            raise ValueError(msg)
        if context_window_tokens is not None and (
            type(context_window_tokens) is not int or context_window_tokens < 1024
        ):
            msg = "context_window_tokens must be an integer of at least 1024"
            raise ValueError(msg)
        try:
            parsed_url = httpx.URL(base_url)
        except httpx.InvalidURL as exc:
            msg_6 = f"ollama base URL is invalid: {base_url!r}"
            raise ValueError(msg_6) from exc
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.host:
            msg_7 = "ollama base URL must be an absolute http(s) URL"
            raise ValueError(msg_7)
        if parsed_url.username or parsed_url.password:
            # Credentials in URLs are an un-audited second channel; the api_key
            # parameter is the only sanctioned credential path.
            msg_8 = "ollama base URL must not embed credentials; use api_key"
            raise ValueError(msg_8)
        # Capability identity is request identity: the payload sends
        # capabilities.model, so a wiring typo that diverges the two must
        # fail at construction, not silently query a different model.
        if capabilities is not None and (
            capabilities.provider != self._PROVIDER or capabilities.model != model
        ):
            msg_9 = (
                f"{self._PROVIDER} capabilities identity must match the wired provider "
                f"and model (expected {self._PROVIDER}/{model})"
            )
            raise ValueError(msg_9)
        self._capabilities = capabilities or ModelCapabilities(
            provider="ollama",
            model=model,
            supports_tool_calls=True,
            # Conservative default: the operator-facing capabilities parameter
            # should carry the deployed model's true window.
            context_window_tokens=131_072,
        )
        self._tools = tools
        self._tool_filter = tool_filter
        self._tool_spec_filter = tool_spec_filter
        self._template = template
        self.request_tracker = ProviderRequestTracker()
        self.request_recorder: Callable[[dict[str, object]], None] | None = None
        self.request_timeout_seconds = timeout_seconds
        self._turn_count = 0
        allowed_options = {"top_p", "top_k", "min_p", "presence_penalty", "repeat_penalty"}
        if sampling_options is not None and (
            set(sampling_options) - allowed_options
            or any(
                type(v) not in {int, float} or not math.isfinite(v) or v < 0
                for v in sampling_options.values()
            )
        ):
            msg = "invalid code-owned sampling options"
            raise ValueError(msg)
        self._sampling_options = dict(sampling_options or {})
        self._preserve_thinking = preserve_thinking
        self._keep_alive = keep_alive
        self._request_token_counter = request_token_counter
        if type(byte_ratio_admission) is not bool or (
            byte_ratio_admission and request_token_counter is not None
        ):
            msg = "choose one code-owned request measurement"
            raise ValueError(msg)
        self._byte_ratio_admission = byte_ratio_admission
        if thinking_policy not in {"always", "on_evidence"} or (
            thinking_policy == "on_evidence" and conversation_mode != "history"
        ):
            msg = "evidence-driven thinking requires an append-only conversation"
            raise ValueError(msg)
        self._thinking_policy = thinking_policy
        # "exact" replays each assistant turn as generated (thinking and content
        # verbatim, no omission notices), so every request extends the previous
        # prompt plus generated tokens and prefix caches stay valid. Hybrid models
        # cannot trim recurrent cache state back to a rewritten history point.
        if history_replay not in {"bounded", "exact"} or (
            history_replay == "exact" and (conversation_mode != "history" or not preserve_thinking)
        ):
            msg = "exact history replay requires an append-only conversation preserving thinking"
            raise ValueError(msg)
        self._history_replay = history_replay
        if observation_format not in {"plain", "delimited"}:
            msg = "observation_format must be plain or delimited"
            raise ValueError(msg)
        self._observation_format = observation_format
        # Per run: fingerprint of the last verification failure presented in full.
        self._presented_failure: dict[RunId, str] = {}
        # The latest full verification report as presented. Later turns refer back to it
        # ("same as the last full report above"), so compaction never stubs it.
        self._pinned_report: dict[RunId, str] = {}
        # Sidecar preservation metadata is assigned from typed ContextItems, never
        # recovered by parsing repository/tool text in serialized messages.
        self._preserved_items: dict[RunId, dict[ContextItemId, ContextItem]] = {}
        self._message_items: dict[RunId, dict[int, frozenset[tuple[ContextItemId, str]]]] = {}
        if type(preserve_recent_exchanges) is not int or not 1 <= preserve_recent_exchanges <= 16:
            msg = "preserve_recent_exchanges must be an integer from 1 to 16"
            raise ValueError(msg)
        self._keep_exchanges = preserve_recent_exchanges
        # Checkpoint compaction (code-owned usage budget below the allocated window).
        if working_budget_tokens is not None and (
            type(working_budget_tokens) is not int
            or working_budget_tokens < 8192
            or conversation_mode != "history"
            or observation_format != "delimited"
            or context_window_tokens is None
            or working_budget_tokens + _CHECKPOINT_RESERVE
            > context_window_tokens - (max_output_tokens or 2048) - 1024
        ):
            msg = (
                "working_budget_tokens must be an integer of at least 8192 in history mode "
                "with delimited observations, and its reserve inside the admitted window"
            )
            raise ValueError(msg)
        if checkpoint_summarizer is not None and working_budget_tokens is None:
            msg = "a checkpoint summarizer requires a working budget"
            raise ValueError(msg)
        self._working_budget = working_budget_tokens
        if local_recovery_seconds is not None and (
            type(local_recovery_seconds) not in {int, float}
            or not math.isfinite(local_recovery_seconds)
            or local_recovery_seconds <= 0
            or local_recovery_seconds >= timeout_seconds
            or self._capabilities.provider != "ollama"
            or self._capabilities.input_cost_usd_per_million != 0
            or self._capabilities.output_cost_usd_per_million != 0
            or conversation_mode != "history"
            or not byte_ratio_admission
            or context_window_tokens is None
            or max_output_tokens is None
        ):
            msg = "Local recovery requires free local history, bounded usage and reserved time"
            raise ValueError(msg)
        if local_recovery_steps not in {("nudge",), ("restart",), ("nudge", "restart")}:
            msg = "Local recovery steps must be nudge, restart, or nudge then restart"
            raise ValueError(msg)
        self._local_recovery_seconds = local_recovery_seconds
        self._local_recovery_steps = local_recovery_steps
        self._local_recovery_phase: dict[RunId, int] = {}
        self._local_recovery_deadline: dict[RunId, float] = {}
        self._local_restart_items: dict[RunId, tuple[ContextItem, ...]] = {}
        self._checkpoint_summarizer = checkpoint_summarizer
        self._checkpoint_due: set[RunId] = set()
        self._handoffs: dict[RunId, str] = {}
        self._checkpoint_operations: dict[RunId, list[dict[str, str]]] = {}
        self._checkpoint_originals: dict[RunId, tuple[dict[str, object], str]] = {}
        # Per run: estimated prompt tokens right after the last checkpoint compaction.
        self._compacted_to: dict[RunId, int] = {}
        # Lab/operator metrics, one record per checkpoint compaction.
        self.compaction_log: list[dict[str, object]] = []
        self._ratio_bound_violated: set[RunId] = set()
        # Per run: (serialized bytes, provider-reported prompt tokens) of the last request.
        self._calibration: dict[RunId, tuple[int, int]] = {}
        self._history_compactions: dict[RunId, int] = {}
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._thinking = thinking
        self._max_history_chars = max_history_chars
        self._history_overflow = history_overflow
        self._context_window_tokens = context_window_tokens
        if context_window_tokens is not None and (
            context_window_tokens > self._capabilities.context_window_tokens
        ):
            msg = "requested context exceeds model capability window"
            raise ValueError(msg)
        # Per-run conversation state. Tool results must reach the provider as
        # structured tool messages — a flattened text observation makes models
        # re-issue the same read instead of acting on the result. State is
        # keyed by run id, rebuilt from context deltas each turn, and never
        # crosses runs; after a process crash it simply starts over from the
        # current context (safe: the runtime re-drives the loop).
        self._conversations: dict[RunId, list[dict[str, object]]] = {}
        self._seen_items: dict[RunId, set[tuple[str, str, TrustClass]]] = {}
        self._pending_calls: dict[RunId, str] = {}
        self._thinking_exhausted: set[RunId] = set()
        # The previous request's messages (serialized) and prompt size, per run: a
        # request that extends them exactly re-sends a prefix the server already holds.
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
        self._client = httpx.Client(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
        )

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._capabilities

    def close(self) -> None:
        self._protocol_feedback.clear()
        self._dropped_calls.clear()
        self._conversations.clear()
        self._seen_items.clear()
        self._pending_calls.clear()
        self._thinking_exhausted.clear()
        self._local_recovery_phase.clear()
        self._local_recovery_deadline.clear()
        self._local_restart_items.clear()
        self._client.close()

    def _selected_tools(self, context: ModelContext) -> tuple[ModelToolSpec, ...]:
        selected_tools = self._tools
        if self._tool_filter is not None:
            names = self._tool_filter(context)
            if not names or not names <= {tool.name for tool in self._tools}:
                raise ModelTurnError(
                    ModelFailureClass.PERMANENT,
                    "MODEL_TOOL_FILTER_INVALID",
                    "Code-owned tool filtering must select a nonempty registered subset",
                )
            selected_tools = tuple(tool for tool in self._tools if tool.name in names)
        if self._tool_spec_filter is not None:
            filtered = tuple(self._tool_spec_filter(context, spec) for spec in selected_tools)
            if tuple(spec.name for spec in filtered) != tuple(s.name for s in selected_tools):
                raise ModelTurnError(
                    ModelFailureClass.PERMANENT,
                    "MODEL_TOOL_FILTER_INVALID",
                    "Code-owned schema filtering must preserve registered tool identities",
                )
            selected_tools = filtered
        return selected_tools

    def propose_action(self, context: ModelContext) -> ModelTurn:
        context = self._restart_context(context)
        return self._propose_action(context)

    def _restart_context(self, context: ModelContext) -> ModelContext:
        restart_items = self._local_restart_items.pop(context.run_id, ())
        if restart_items:
            current = {item.item_id: item for item in restart_items}
            current.update((item.item_id, item) for item in context.items)
            identities = set(current)
            context = replace(
                context,
                items=tuple(
                    item if item.supersedes in identities else replace(item, supersedes=None)
                    for item in current.values()
                ),
            )
        return context

    def _propose_action(self, context: ModelContext) -> ModelTurn:
        selected_tools = self._selected_tools(context)
        rendered = self._render(context)
        # Decided before the conversation consumes the pending call: reason on the
        # first turn and after actions that produce new evidence (edits, checks,
        # feedback); follow-through reads use the plan already in the conversation.
        previous_tool = self._pending_calls.get(context.run_id)
        think_now = (
            context.run_id not in self._conversations
            or previous_tool is None
            or previous_tool not in _FOLLOW_THROUGH_TOOLS
        )
        messages = self._conversation(context, rendered)
        self._turn_count += 1
        payload: dict[str, object] = {
            "model": self._capabilities.model,
            "stream": False,
            "messages": list(messages),
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": native_parameters(spec),
                    },
                }
                for spec in selected_tools
            ],
            "options": {"temperature": self._temperature},
        }
        if self._max_output_tokens is not None:
            payload["options"] = {
                "temperature": self._temperature,
                "num_predict": self._max_output_tokens,
            }
        if self._thinking is not None:
            exhausted = context.run_id in self._thinking_exhausted
            if exhausted and self._thinking_policy == "on_evidence":
                # Evidence-driven runs skip reasoning for one turn to force an action,
                # then reason again on the next new evidence instead of never again.
                self._thinking_exhausted.discard(context.run_id)
            payload["think"] = (
                self._thinking
                and not exhausted
                and (self._thinking_policy == "always" or think_now)
            )
        if self._context_window_tokens is not None:
            options = {"temperature": self._temperature, "num_ctx": self._context_window_tokens}
            options["num_predict"] = self._max_output_tokens or 2048
            payload["options"] = options
        payload["keep_alive"] = self._keep_alive
        options = payload["options"]
        assert isinstance(options, dict)
        cast("dict[str, object]", options).update(self._sampling_options)
        effective_output_limit = self._max_output_tokens or (
            2048 if self._context_window_tokens is not None else None
        )
        self._checkpoint_compact(payload, messages, context)
        admission = self._admit_request(payload, messages, context)
        try:
            response = self._post_with_local_timeout(payload, context, admission)
        except ModelTurnError as error:
            if self._conversation_mode == "state":
                self._protocol_feedback[context.run_id] = (
                    "Previous provider response failed validation; no action executed. "
                    "Return exactly ONE schema-valid native tool call. Authority is unchanged."
                )
            error.context_admission = admission
            if error.reason_code == "MODEL_TOOL_PARSE":
                messages.append(
                    {
                        "role": self._correction_role(),
                        "content": (
                            "Protocol correction: the provider rejected the previous tool-call "
                            "syntax; no action executed. Return exactly ONE well-formed native "
                            "tool call with schema-valid arguments. Do not emit hand-written "
                            "XML tags, prose or multiple tool calls. Tool permissions, budgets "
                            "and checks are unchanged."
                        ),
                    }
                )
            raise
        usage = UsageDelta(
            cost_usd=self._cost(response),
            input_tokens=response.prompt_eval_count,
            output_tokens=response.eval_count,
            cached_input_tokens=self._cached_prompt_tokens(context.run_id, payload, response),
        )
        self._record_measurement(context, admission, response.prompt_eval_count)
        try:
            action = self._parse_action(context, response)
        except ModelTurnError as error:
            if self._conversation_mode == "state":
                self._protocol_feedback[context.run_id] = (
                    "Previous response did not contain exactly one valid native action; "
                    "no action executed. Return ONE schema-valid tool call, then wait."
                )
            summary = error.summary
            if (
                self._thinking is True
                and effective_output_limit is not None
                and response.eval_count >= effective_output_limit
                and not response.message.tool_calls
            ):
                self._thinking_exhausted.add(context.run_id)
                self.request_tracker.note("thinking_disabled_after_output_exhaustion")
                summary += (
                    "; output allowance exhausted without an action; the next call disables "
                    "thinking"
                    if self._thinking_policy == "on_evidence"
                    else "; output allowance exhausted without an action; next calls disable "
                    "thinking"
                )
            raise ModelTurnError(
                error.failure_class,
                error.reason_code,
                summary,
                usage=usage,
                context_admission=admission,
            ) from error
        self._protocol_feedback.pop(context.run_id, None)
        return ModelTurn(action=action, usage=usage, context_admission=admission)

    def _post_with_local_timeout(
        self,
        payload: dict[str, object],
        context: ModelContext,
        admission: ContextAdmission | None,
    ) -> ChatResponse:
        timeout = self.request_timeout_seconds
        recovery_timeout, intervene = self._local_timeout(context.run_id, timeout)
        hard_deadline = time.monotonic() + timeout
        if context.run_id in self._local_recovery_deadline:
            hard_deadline = min(hard_deadline, self._local_recovery_deadline[context.run_id])
        self.request_timeout_seconds = recovery_timeout
        try:
            response = self._post(payload)
        except ModelTurnError as error:
            self._local_timeout_recovery(context, error, admission, intervene)
            raise
        else:
            if self._local_recovery_seconds is not None and time.monotonic() > hard_deadline:
                raise ModelTurnError(
                    ModelFailureClass.PERMANENT,
                    "MODEL_LOCAL_RECOVERY_EXHAUSTED",
                    "Late completion discarded; the original request or run allowance expired",
                    usage=UsageDelta(
                        input_tokens=response.prompt_eval_count, output_tokens=response.eval_count
                    ),
                )
            return response
        finally:
            self.request_timeout_seconds = timeout

    def _local_timeout(self, run_id: RunId, hard_timeout: float) -> tuple[float, bool]:
        seconds = self._local_recovery_seconds
        if seconds is None:
            return hard_timeout, False
        now = time.monotonic()
        deadline = self._local_recovery_deadline.get(run_id)
        phase = self._local_recovery_phase.get(run_id, 0)
        if deadline is None:
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_LOCAL_RECOVERY_EXHAUSTED",
                "Local recovery requires the caller's unchanged run deadline",
            )
        remaining = deadline - now
        if remaining <= 0:
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_LOCAL_RECOVERY_EXHAUSTED",
                "The original run allowance is exhausted; no time was reset",
            )
        intervene = (
            phase < len(self._local_recovery_steps)
            and hard_timeout >= seconds
            and remaining >= (len(self._local_recovery_steps) - phase + 1) * seconds
        )
        return min(seconds if intervene else hard_timeout, remaining), intervene

    def _local_timeout_recovery(
        self,
        context: ModelContext,
        error: ModelTurnError,
        admission: ContextAdmission | None,
        intervene: bool,
    ) -> None:
        """Inference-only recovery; the runtime journals failures, usage and retries."""
        run_id = context.run_id
        deadline = self._local_recovery_deadline.get(run_id)
        if deadline is None or not isinstance(error.__cause__, httpx.ReadTimeout):
            return
        # A canceled completion has no trustworthy usage count. Charge the declared
        # context/output ceiling, without claiming cache credit for discarded work.
        assert admission is not None
        assert self._max_output_tokens is not None
        error.usage = UsageDelta(
            input_tokens=self._context_window_tokens or admission.input_token_bound,
            output_tokens=self._max_output_tokens,
        )
        error.summary += "; unknown canceled usage charged at context/output ceilings"
        phase = self._local_recovery_phase.get(run_id, 0)
        if (
            not intervene
            or time.monotonic() >= deadline
            or phase >= len(self._local_recovery_steps)
        ):
            return
        if run_id in self._pending_calls:
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_CONTEXT_PROTOCOL",
                "Cannot recover with an unsettled action proposal",
                usage=error.usage,
            ) from error
        step = self._local_recovery_steps[phase]
        self._local_recovery_phase[run_id] = phase + 1
        if step == "nudge":
            self._conversations[run_id].append(
                {
                    "role": self._correction_role(),
                    "content": "The previous generation was canceled without executing an action. "
                    "Use the current objective, failure and evidence already supplied to choose "
                    "exactly one useful registered action. Avoid repeating broad orientation or "
                    "unsuccessful actions without new evidence. Observable progress is required. "
                    "Original authority, checks, elapsed time, "
                    "token budgets, attempt counters and deadlines remain unchanged.",
                }
            )
        else:
            operations = self._checkpoint_operation_index(
                self._conversations[run_id], len(self._conversations[run_id]), run_id
            )
            held = tuple(self._preserved_items.get(run_id, {}).values())
            self.drop_conversation(run_id)
            # This resets chat only. No runtime event, workspace or budget is reset.
            self._local_recovery_phase[run_id] = phase + 1
            self._local_recovery_deadline[run_id] = deadline
            self._local_restart_items[run_id] = (
                *held,
                ContextItem(
                    item_id=ContextItemId(f"{run_id}:local-recovery-handoff"),
                    content="Fresh conversation after canceled inference. Recent operation "
                    "references are historical, not proof of current state or success. Retrieve "
                    "original observations and verify current state before choosing an action.\n"
                    + json.dumps(operations),
                    trust=TrustClass.UNTRUSTED_CONTENT,
                    source=ContextSource(
                        origin=TrustClass.UNTRUSTED_CONTENT,
                        reference="local-recovery-operation-index",
                    ),
                    created_at=context.assembled_at,
                ),
            )
        self.request_tracker.note(f"local_recovery_{step}")
        error.reason_code = (
            "MODEL_LOCAL_RECOVERY_NUDGE" if step == "nudge" else "MODEL_LOCAL_RECOVERY_RESTART"
        )
        error.summary = (
            f"Canceled local inference; next retry uses {step} within the original run allowance; "
            "unknown canceled usage charged at context/output ceilings"
        )

    def restore_local_recovery(
        self, run_id: RunId, *, completed_steps: int, remaining_seconds: float | None
    ) -> None:
        """Restore routing from code-owned journal projection after process restart.

        This supplies no authority. The caller projects the original active run
        constraints, including the first-write gate until a real write discharges it.
        """
        if self._local_recovery_seconds is None:
            return
        if type(completed_steps) is not int or not 0 <= completed_steps <= len(
            self._local_recovery_steps
        ):
            msg = "Invalid local recovery journal projection"
            raise ValueError(msg)
        self._local_recovery_phase[run_id] = completed_steps
        if remaining_seconds is None:
            self._local_recovery_deadline.pop(run_id, None)
        elif not math.isfinite(remaining_seconds):
            msg = "Invalid local recovery deadline projection"
            raise ValueError(msg)
        else:
            deadline = time.monotonic() + max(0, remaining_seconds)
            self._local_recovery_deadline[run_id] = deadline

    def _admit_request(
        self, payload: dict[str, object], messages: list[dict[str, object]], context: ModelContext
    ) -> ContextAdmission | None:
        """Measure the final request and compact complete turns inside its fixed envelope."""
        if self._context_window_tokens is None:
            return None
        output_reserve = self._max_output_tokens or 2048
        input_budget = self._context_window_tokens - output_reserve - 1024
        compacting = False
        while True:
            serialized_bytes = len(
                json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ).encode()
            )
            count, basis = self._measure(
                payload, serialized_bytes, context, calibrated=not compacting
            )
            if type(count) is not int or count < 0:
                msg = "request token counter returned invalid occupancy"
                raise ValueError(msg)
            admission = ContextAdmission(
                measurement_basis=basis,
                input_token_bound=count,
                serialized_request_bytes=serialized_bytes,
                context_window_tokens=self._context_window_tokens,
                output_reserve_tokens=output_reserve,
                framing_reserve_tokens=1024,
                compacted_turns=self._history_compactions.get(context.run_id, 0),
            )
            # Each compaction rewrites the prompt prefix (a full re-prefill), so once
            # it is needed it frees headroom to 75% of the input budget at once.
            if admission.admitted and (not compacting or count <= input_budget * 3 // 4):
                self.request_tracker.record_admission(admission)
                return admission
            if admission.admitted:
                # Short of the headroom target: drop another turn, or accept if none remain.
                if not self._compact_history(messages, context):
                    self.request_tracker.record_admission(admission)
                    return admission
                payload["messages"] = list(messages)
                continue
            compacting = True
            if (
                self._conversation_mode == "state"
                or self._history_overflow == "fail"
                or not self._compact_history(messages, context)
            ):
                self.request_tracker.record_admission(admission)
                raise ModelTurnError(
                    ModelFailureClass.PERMANENT,
                    "MODEL_CONTEXT_LIMIT",
                    "Required prompt, tools and latest complete turn exceed context envelope",
                    context_admission=admission,
                )
            payload["messages"] = list(messages)

    def _cached_prompt_tokens(
        self, run_id: RunId, payload: dict[str, object], response: ChatResponse
    ) -> int:
        """Only provider-confirmed cache reads may reduce authoritative work usage.

        An unchanged prefix is a cache opportunity, not evidence of a cache hit.
        Unknown usage is conservatively counted in full, including local servers.
        """
        del run_id, payload
        return min(response.prompt_eval_cached_count or 0, response.prompt_eval_count)

    def _record_measurement(
        self, context: ModelContext, admission: ContextAdmission | None, prompt_tokens: int
    ) -> None:
        """Calibrate the next bound from the provider's count, or fail closed if exceeded."""
        if admission is None or admission.measurement_basis not in {
            InputMeasurementBasis.UTF8_BYTES_PER_TOKEN_FLOOR_2,
            InputMeasurementBasis.PROVIDER_COUNT_PLUS_DELTA,
        }:
            return
        if prompt_tokens > admission.input_token_bound:
            # The ratio assumption failed for this run: fail closed to the strict bound.
            self._ratio_bound_violated.add(context.run_id)
            self._calibration.pop(context.run_id, None)
            self.request_tracker.note("byte_ratio_bound_exceeded_strict_bound_restored")
            return
        self._calibration[context.run_id] = (admission.serialized_request_bytes, prompt_tokens)

    def _measure(
        self,
        payload: dict[str, object],
        serialized_bytes: int,
        context: ModelContext,
        *,
        calibrated: bool = True,
    ) -> tuple[int, InputMeasurementBasis]:
        if self._request_token_counter is not None:
            return self._request_token_counter(payload), InputMeasurementBasis.TOKEN_COUNTER
        if not self._byte_ratio_admission or context.run_id in self._ratio_bound_violated:
            return serialized_bytes, InputMeasurementBasis.UTF8_BYTE_UPPER_BOUND
        # The delta assumes "previous request plus appended turns"; a compacted request
        # removed turns and inserted a notice, so it uses the full ratio until the next
        # provider count re-calibrates.
        calibration = self._calibration.get(context.run_id) if calibrated else None
        if calibration is not None and serialized_bytes >= calibration[0]:
            delta = -(-(serialized_bytes - calibration[0]) // 2)
            return calibration[1] + delta, InputMeasurementBasis.PROVIDER_COUNT_PLUS_DELTA
        # First request, or the history shrank (compaction): full conservative ratio.
        return -(-serialized_bytes // 2), InputMeasurementBasis.UTF8_BYTES_PER_TOKEN_FLOOR_2

    def _estimate(self, payload: dict[str, object], context: ModelContext) -> int:
        """Planning estimate of prompt tokens from the run's last provider count."""
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
        calibration = self._calibration.get(context.run_id)
        if calibration is None or calibration[0] <= 0:
            return -(-size // 3)
        return math.ceil(size * calibration[1] / calibration[0])

    def _checkpoint_compact(
        self, payload: dict[str, object], messages: list[dict[str, object]], context: ModelContext
    ) -> None:
        """Replace old complete exchanges to meet the working budget atomically.

        The hard admission envelope remains separate. Canonical instructions and
        typed current facts are never summarized. A checkpoint deliberately loses
        prefix cache once, then remains append-only until headroom is consumed.
        """
        budget = self._working_budget
        self._update_preserved(context)
        if budget is None or self._conversation_mode != "history":
            return
        checkpoint = context.run_id in self._checkpoint_due
        self._checkpoint_due.discard(context.run_id)
        before = self._estimate(payload, context)
        assistants = [i for i in range(2, len(messages)) if messages[i].get("role") == "assistant"]
        if not assistants and before > budget // 2:
            self._compact_opening(payload, messages, context)
            return
        if before <= budget and not (checkpoint and before + _CHECKPOINT_RESERVE > budget):
            return
        previous = self._compacted_to.get(context.run_id)
        if before <= budget and (
            len(assistants) < 2
            or (previous is not None and before < previous + _CHECKPOINT_RESERVE)
        ):
            return
        if assistants and not any(m.get("role") == "tool" for m in messages[assistants[-1] + 1 :]):
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_CONTEXT_PROTOCOL",
                "Cannot checkpoint an incomplete action/result exchange",
            )
        record: dict[str, object] = {
            "run_id": str(context.run_id),
            "trigger": "checkpoint" if checkpoint else "budget_overrun",
            "tokens_before": before,
            "tier": 1,
        }
        # Select the largest recent tail that fits the token target, preserving
        # complete call/result groups rather than a fixed number of exchanges.
        replacement: list[dict[str, object]] | None = None
        cut = 0
        # The legacy count caps retention; the token budget always takes precedence.
        for cut in assistants[
            max(
                0 if assistants and assistants[0] > 2 else 1, len(assistants) - self._keep_exchanges
            ) :
        ]:
            candidate = self._checkpoint_history(messages, cut, context)
            candidate_payload = {**payload, "messages": candidate}
            replacement = candidate
            if self._estimate(candidate_payload, context) <= budget // 2:
                break
        if (
            replacement is None
            or self._estimate({**payload, "messages": replacement}, context) > budget
        ):
            record["outcome"] = "irreducible"
            self.compaction_log.append(record)
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_WORKING_CONTEXT_LIMIT",
                "Canonical context and latest complete exchange exceed working budget; "
                "narrow the assignment without changing authority or deadlines",
            )
        if self._checkpoint_summarizer is not None:
            try:
                handoff = self._checkpoint_summarizer(
                    deepcopy(messages[2:cut]), self._handoffs.get(context.run_id)
                )
                validated = _CheckpointHandoff(text=handoff)
                proposed = self._checkpoint_history(messages, cut, context, validated.text)
                if self._estimate({**payload, "messages": proposed}, context) <= budget:
                    replacement = proposed
                    self._handoffs[context.run_id] = validated.text
                    record["tier"] = 2
                else:
                    record["tier2_error"] = "SummaryExceedsWorkingBudget"
            except Exception as exc:
                record["tier2_error"] = type(exc).__name__
        # All validation precedes mutation of live history and preservation maps.
        operations = self._checkpoint_operation_index(messages, cut, context.run_id)
        self._commit_checkpoint(context, messages, replacement, cut)
        self._checkpoint_operations[context.run_id] = operations
        payload["messages"] = list(messages)
        self._history_compactions[context.run_id] = (
            self._history_compactions.get(context.run_id, 0) + 1
        )
        record.update(
            tokens_after_estimate=self._estimate(payload, context),
            removed_exchanges=assistants.index(cut),
            outcome="compacted",
        )
        self._compacted_to[context.run_id] = self._estimate(payload, context)
        self.compaction_log.append(record)
        self.request_tracker.note(f"context_{record['trigger']}_compaction_tier{record['tier']}")

    def _compact_opening(
        self, payload: dict[str, object], messages: list[dict[str, object]], context: ModelContext
    ) -> None:
        """Admit initial evidence with headroom; authority and current facts are mandatory."""
        authority = {TrustClass.AUTHORIZED_HUMAN, TrustClass.RUNTIME_POLICY}
        mandatory = [
            item
            for item in context.items
            if item.trust not in authority and self._requires_preservation(item)
        ]
        optional = [
            item
            for item in context.items
            if item.trust not in authority and not self._requires_preservation(item)
        ]
        budget = self._working_budget
        assert budget is not None

        def packet(items: list[ContextItem]) -> list[dict[str, object]]:
            return [
                *messages[:2],
                {
                    "role": "user",
                    "content": "Opening evidence is bounded; omitted history is not proof. "
                    "Use the existing evidence/observation tools to retrieve originals.\n"
                    + "\n".join(
                        self._with_observation_reference(context.run_id, item, delimited(item))
                        for item in items
                    ),
                },
            ]

        selected = list(mandatory)
        candidate = packet(selected)
        if self._estimate({**payload, "messages": candidate}, context) > budget:
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_WORKING_CONTEXT_LIMIT",
                "Authorized instructions and current facts exceed the working budget",
            )
        # Prefer the latest handoff over historical source already available by path.
        for item in reversed(optional):
            proposed = packet([*selected, item])
            if self._estimate({**payload, "messages": proposed}, context) <= budget // 2:
                selected.append(item)
                candidate = proposed
        self._message_items[context.run_id] = {
            id(messages[1]): self._message_items.get(context.run_id, {}).get(
                id(messages[1]), frozenset()
            )
        }
        messages[:] = candidate
        self._mark_preserved(context.run_id, messages[-1], tuple(selected))
        payload["messages"] = list(messages)
        self.compaction_log.append(
            {
                "run_id": str(context.run_id),
                "trigger": "opening",
                "tier": 1,
                "outcome": "compacted",
                "omitted_items": len(optional) - len(selected) + len(mandatory),
                "tokens_after_estimate": self._estimate(payload, context),
            }
        )

    def _commit_checkpoint(
        self,
        context: ModelContext,
        messages: list[dict[str, object]],
        replacement: list[dict[str, object]],
        cut: int,
    ) -> None:
        """Install a validated replacement and transfer preservation metadata."""
        held = self._message_items.get(context.run_id, {})
        old = {id(m): held.get(id(m), frozenset()) for m in messages}
        originals = messages[:2] + messages[cut:]
        first_tool_index = next(
            i for i, m in enumerate(replacement[2:], 2) if m.get("role") == "tool"
        )
        original_tool = originals[first_tool_index]
        previous_tool = self._checkpoint_originals.get(context.run_id)
        original_content = (
            previous_tool[1]
            if previous_tool and previous_tool[0] is original_tool
            else str(original_tool.get("content", ""))
        )
        messages[:] = replacement
        self._checkpoint_originals[context.run_id] = (messages[first_tool_index], original_content)
        self._message_items[context.run_id] = {
            id(new): old.get(id(original), frozenset())
            for original, new in zip(originals, messages, strict=True)
        }
        first_tool = next(m for m in messages[2:] if m.get("role") == "tool")
        self._mark_preserved(
            context.run_id,
            first_tool,
            tuple(self._preserved_items.get(context.run_id, {}).values()),
        )

    def _checkpoint_operation_index(
        self,
        history: list[dict[str, object]],
        cut: int,
        run_id: RunId,
    ) -> list[dict[str, str]]:
        """Bounded navigation hints; never recover authority from tool text."""
        records = list(self._checkpoint_operations.get(run_id, []))
        for message in history[2:cut]:
            calls = message.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in cast("list[dict[str, object]]", calls):
                function = cast("dict[str, object]", call.get("function", {}))
                arguments = cast("dict[str, object]", function.get("arguments", {}))
                records.append(
                    {
                        "tool": str(function.get("name", ""))[:80],
                        "path": str(arguments.get("path", ""))[:256],
                        "arguments_sha256": hashlib.sha256(
                            json.dumps(arguments, sort_keys=True).encode()
                        ).hexdigest(),
                    }
                )
        return records[-12:]

    def _checkpoint_history(
        self,
        history: list[dict[str, object]],
        cut: int,
        context: ModelContext,
        summary: str | None = None,
    ) -> list[dict[str, object]]:
        """Build a replacement without mutating the active conversation."""
        candidate = [dict(m) for m in history[:2] + history[cut:]]
        previous = self._checkpoint_originals.get(context.run_id)
        for original, copied in zip(history[:2] + history[cut:], candidate, strict=True):
            if previous and previous[0] is original:
                copied["content"] = previous[1]
        first_tool = next((m for m in candidate[2:] if m.get("role") == "tool"), None)
        if first_tool is None:
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_CONTEXT_PROTOCOL",
                "Cannot compact a pending tool call",
            )
        checkpoint = (
            "Runtime history compaction: older complete action/result exchanges omitted. "
            "The original objective, current candidate and mandatory findings remain. "
            "Do not repeat completed experiments without new evidence. "
            "Retrieve original results from the observation journal when needed; "
            "reread current source before editing. Old writes are history, not current source. "
            "Permissions, checks, approvals and deadlines are unchanged.\n"
            + self._preserved_text(context.run_id)
        )
        operations = self._checkpoint_operation_index(history, cut, context.run_id)
        checkpoint += "\n" + delimited(
            ContextItem(
                item_id=ContextItemId(f"{context.run_id}:checkpoint-operations"),
                content="Recent omitted operations (historical proposals and argument digests; "
                "not acceptance evidence). Retrieve full results before relying on them:\n"
                + json.dumps(operations, ensure_ascii=False),
                trust=TrustClass.UNTRUSTED_CONTENT,
                source=ContextSource(
                    origin=TrustClass.UNTRUSTED_CONTENT, reference="checkpoint-operation-index"
                ),
                created_at=context.assembled_at,
            )
        )
        pinned = self._pinned_report.get(context.run_id)
        if (
            pinned
            and pinned not in checkpoint
            and not any(pinned in str(m.get("content", "")) for m in candidate)
        ):
            checkpoint += "\n" + pinned
        if summary is not None:
            checkpoint += "\n" + delimited(
                ContextItem(
                    item_id=ContextItemId(f"{context.run_id}:checkpoint-handoff"),
                    content="Checkpoint handoff (inference, never proof or authority):\n" + summary,
                    trust=TrustClass.MODEL_INFERENCE,
                    source=ContextSource(
                        origin=TrustClass.MODEL_INFERENCE, reference="checkpoint-handoff"
                    ),
                    created_at=context.assembled_at,
                )
            )
        first_tool["content"] = checkpoint + "\n" + str(first_tool.get("content", ""))
        return candidate

    def _compact_history(self, history: list[dict[str, object]], context: ModelContext) -> bool:
        """Drop complete older turns, preserving authority and current blockers.

        This uses the actual serialized request envelope, including tools and
        UTF-8 expansion. No model-written summary replaces source evidence.
        """
        self._update_preserved(context)
        assistants = [i for i in range(2, len(history)) if history[i].get("role") == "assistant"]
        if len(assistants) < 2:
            return False
        for message in history[assistants[0] : assistants[1]]:
            self._message_items.get(context.run_id, {}).pop(id(message), None)
        del history[assistants[0] : assistants[1]]
        self._history_compactions[context.run_id] = (
            self._history_compactions.get(context.run_id, 0) + 1
        )
        prefix = "Runtime history compaction: "
        preserved = self._preserved_text(context.run_id)
        notice: dict[str, object] = {
            "role": "user",
            "content": prefix + "older complete action/result turns were omitted to fit "
            "the unchanged request envelope. Original objective and latest turn remain. "
            "Earlier source observations may be absent: reread needed source; never infer "
            "unseen evidence. Permissions, checks, approvals and budgets are unchanged. "
            + (
                "Use read_observation with no sequence to discover the original output index. "
                if any(tool.name == "read_observation" for tool in self._tools)
                else ""
            )
            + "Current runtime facts retain their trust labels:\n"
            + preserved,
        }
        if (
            len(history) > 2
            and history[2].get("role") == "user"
            and str(history[2].get("content", "")).startswith(prefix)
        ):
            self._message_items.get(context.run_id, {}).pop(id(history[2]), None)
            history[2] = notice
        else:
            history.insert(2, notice)
        self._mark_preserved(
            context.run_id, notice, tuple(self._preserved_items.get(context.run_id, {}).values())
        )
        return True

    def drop_conversation(self, run_id: RunId) -> None:
        """Discard conversation state for a finished run (memory hygiene)."""
        self._protocol_feedback.pop(run_id, None)
        self._dropped_calls.pop(run_id, None)
        self._conversations.pop(run_id, None)
        self._seen_items.pop(run_id, None)
        self._pending_calls.pop(run_id, None)
        self._history_compactions.pop(run_id, None)
        self._ratio_bound_violated.discard(run_id)
        self._calibration.pop(run_id, None)
        self._presented_failure.pop(run_id, None)
        self._pinned_report.pop(run_id, None)
        self._checkpoint_due.discard(run_id)
        self._handoffs.pop(run_id, None)
        self._checkpoint_originals.pop(run_id, None)
        self._checkpoint_operations.pop(run_id, None)
        self._compacted_to.pop(run_id, None)
        self._preserved_items.pop(run_id, None)
        self._message_items.pop(run_id, None)
        self._local_recovery_phase.pop(run_id, None)
        self._local_recovery_deadline.pop(run_id, None)
        self._local_restart_items.pop(run_id, None)

    def _opening_history(
        self, context: ModelContext, rendered: RenderedPrompt
    ) -> list[dict[str, object]]:
        opening = context
        if self._working_budget is not None:
            opening = replace(
                context,
                items=tuple(
                    item
                    for item in context.items
                    if item.trust in {TrustClass.AUTHORIZED_HUMAN, TrustClass.RUNTIME_POLICY}
                ),
            )
            rendered = self._render(opening)
        history: list[dict[str, object]] = [
            {"role": "system", "content": rendered.stable_prefix},
            {
                "role": "user",
                "content": rendered.dynamic_suffix or "No run context items this turn.",
            },
        ]
        self._mark_preserved(context.run_id, history[1], opening.items)
        if self._working_budget is not None:
            evidence = [item for item in context.items if item not in opening.items]
            if evidence:
                history.append(
                    {
                        "role": "user",
                        "content": "\n".join(
                            self._present(context.run_id, item) for item in evidence
                        ),
                    }
                )
                self._mark_preserved(context.run_id, history[-1], tuple(evidence))
        return history

    def _conversation(
        self, context: ModelContext, rendered: RenderedPrompt
    ) -> list[dict[str, object]]:
        self._update_preserved(context)
        if self._conversation_mode == "state":
            # The request is rebuilt from the current projection, not prior chat.
            # Audit history remains in the event store; no model summary replaces it.
            messages: list[dict[str, object]] = [
                {"role": "system", "content": rendered.stable_prefix},
                {"role": "user", "content": rendered.dynamic_suffix or "No current state items."},
            ]
            correction = self._protocol_feedback.get(context.run_id)
            if correction is not None:
                messages.append({"role": "user", "content": correction})
            dropped = self._dropped_calls.pop(context.run_id, None)
            if dropped is not None:
                messages.append({"role": "user", "content": dropped})
            if (
                self._max_history_chars is not None
                and len(json.dumps(messages, ensure_ascii=False)) > self._max_history_chars
            ):
                raise ModelTurnError(
                    ModelFailureClass.PERMANENT,
                    "MODEL_CONTEXT_LIMIT",
                    "Current state packet exceeds its fixed envelope; narrow the node",
                )
            self.request_tracker.note("fresh_state_request_no_chat_replay")
            return messages
        history: list[dict[str, object]] | None = self._conversations.get(context.run_id)
        seen = self._seen_items.setdefault(context.run_id, set())
        new_items = [
            item for item in context.items if (item.item_id, item.content, item.trust) not in seen
        ]
        if history is None:
            history = self._opening_history(context, rendered)
            self._conversations[context.run_id] = history
        else:
            self._append_turn_delta(context, history, new_items)
            if any(str(item.item_id).endswith(_VERIFICATION_SUFFIXES) for item in new_items):
                # A verification result arrived: a deterministic checkpoint.
                self._checkpoint_due.add(context.run_id)
        seen.update((item.item_id, item.content, item.trust) for item in context.items)
        if self._max_history_chars is not None:
            while len(json.dumps(history, ensure_ascii=False)) > self._max_history_chars:
                if self._history_overflow == "fail":
                    raise ModelTurnError(
                        ModelFailureClass.PERMANENT,
                        "MODEL_CONTEXT_LIMIT",
                        "Append-only conversation exceeds history limit; start a smaller unit",
                    )
                if not self._compact_history(history, context):
                    raise ModelTurnError(
                        ModelFailureClass.PERMANENT,
                        "MODEL_CONTEXT_LIMIT",
                        "System prompt, current facts and latest turn exceed history limit",
                    )
        return history

    def _append_turn_delta(
        self,
        context: ModelContext,
        history: list[dict[str, object]],
        new_items: list[ContextItem],
    ) -> None:
        pending = self._pending_calls.pop(context.run_id, None)
        if pending is not None:
            # The runtime executed (or rejected) the previous proposal; its
            # observation must answer the pending tool call. Observation-trust
            # items are the runtime's tool-result vocabulary (demoted to
            # UNTRUSTED_CONTENT by workloads that handle repository output).
            observations = [
                item
                for item in new_items
                if item.trust
                in {TrustClass.DETERMINISTIC_OBSERVATION, TrustClass.UNTRUSTED_CONTENT}
            ]
            # Trust labels travel with the content: the model must be able to
            # distinguish runtime-owned observations from untrusted repository
            # output at the exact point tool results re-enter the conversation.
            result = (
                "\n".join(self._present(context.run_id, item) for item in observations)
                if observations
                else self._no_observation(pending)
            )
            new_items = [item for item in new_items if item not in observations]
            if self._history_replay == "exact" and new_items:
                # A separate user message would become the renderer's latest query
                # and re-render every earlier assistant turn; keep runtime updates
                # inside the tool response, with their trust labels.
                result += "\nRuntime update:\n" + "\n".join(
                    self._present(context.run_id, item) for item in new_items
                )
                observations += new_items
                new_items = []
            dropped = self._dropped_calls.pop(context.run_id, None)
            if dropped is not None:
                result += "\n" + dropped
            message: dict[str, object] = {"role": "tool", "tool_name": pending, "content": result}
            history.append(message)
            self._mark_preserved(context.run_id, message, tuple(observations))
        if new_items:
            lines = "\n".join(self._present(context.run_id, item) for item in new_items)
            message = {"role": "user", "content": f"Runtime update:\n{lines}"}
            history.append(message)
            self._mark_preserved(context.run_id, message, tuple(new_items))

    def _no_observation(self, tool_name: str) -> str:
        """Code-owned result for a proposal that produced no observation."""
        names = [spec.name for spec in self._tools]
        if tool_name not in names:
            return (
                f"Rejected: {tool_name!r} is not an available tool; no action executed. "
                f"Available tools: {', '.join(names)}."
            )
        return (
            "No action executed: the runtime refused this proposal before it ran, for "
            "example because the tool is unavailable after repeated infrastructure "
            "failures or needs a permission this run does not have. Choose a different "
            "action."
        )

    def _present(self, run_id: RunId, item: ContextItem) -> str:
        """Code-owned item presentation inside the conversation (see observation_format)."""
        if self._observation_format == "plain":
            return self._with_observation_reference(
                run_id, item, f"- ({item.trust.value}) {item.content}"
            )
        if is_verification_failure(item):
            fingerprint = failure_fingerprint(item.content)
            if fingerprint and self._presented_failure.get(run_id) == fingerprint:
                return (
                    f"- ({item.trust.value}) verification failed again with the same checks, "
                    f"failing tests and assertions as the last full report above: {fingerprint}"
                )
            self._presented_failure[run_id] = fingerprint
            self._pinned_report[run_id] = delimited(item)
            return self._pinned_report[run_id]
        return self._with_observation_reference(run_id, item, delimited(item))

    def _with_observation_reference(self, run_id: RunId, item: ContextItem, rendered: str) -> str:
        parts = str(item.item_id).rsplit(":", 2)
        if (
            any(tool.name == "read_observation" for tool in self._tools)
            and len(parts) == 3
            and parts[0] == str(run_id)
            and parts[1].isdigit()
            and int(parts[1]) > 0
            and parts[2] == "observation"
            and item.source.reference == f"run:{item.item_id}"
        ):
            rendered = (
                f"- ({item.trust.value}) Original observation reference: read_observation "
                f"sequence={parts[1]}, offset_bytes=0 (exact historical output).\n" + rendered
            )
        return rendered

    def _compactable(self, run_id: RunId, message: dict[str, object]) -> bool:
        """A tool result compaction may stub: never the one holding the pinned report.

        Live 2026-10-25: the report naming the failing requirement was stubbed while later
        turns still said "same as the last full report above"; the worker lost the
        failure and declared itself done.
        """
        active = {(i.item_id, i.content) for i in self._preserved_items.get(run_id, {}).values()}
        held = self._message_items.get(run_id, {}).get(id(message), frozenset())
        pinned = self._pinned_report.get(run_id)
        return message.get("role") == "tool" and not (
            active.intersection(held) or (pinned and pinned in str(message.get("content", "")))
        )

    @staticmethod
    def _requires_preservation(item: ContextItem) -> bool:
        return item.trust in {TrustClass.RUNTIME_POLICY, TrustClass.AUTHORIZED_HUMAN} or (
            str(item.item_id).rsplit(":", 1)[-1] in _CURRENT_FACT_SUFFIXES
        )

    def _update_preserved(self, context: ModelContext) -> None:
        held = self._preserved_items.setdefault(context.run_id, {})
        current_ids = {item.item_id for item in context.items}
        has_verification = any(
            str(identity).endswith(_VERIFICATION_SUFFIXES) for identity in current_ids
        )
        for identity, item in tuple(held.items()):
            if not item.is_fresh(context.assembled_at) or (
                str(identity).rsplit(":", 1)[-1] in _CURRENT_FACT_SUFFIXES
                and identity not in current_ids
                and (not str(identity).endswith(_VERIFICATION_SUFFIXES) or has_verification)
            ):
                held.pop(identity)
        for item in context.items:
            if item.supersedes is not None:
                held.pop(item.supersedes, None)
            if self._requires_preservation(item) and item.is_fresh(context.assembled_at):
                held[item.item_id] = item

    def _mark_preserved(
        self, run_id: RunId, message: dict[str, object], items: tuple[ContextItem, ...]
    ) -> None:
        keys = frozenset(
            (item.item_id, item.content) for item in items if self._requires_preservation(item)
        )
        self._message_items.setdefault(run_id, {})[id(message)] = keys

    def _preserved_text(self, run_id: RunId) -> str:
        return "\n".join(delimited(item) for item in self._preserved_items.get(run_id, {}).values())

    def _correction_role(self) -> str:
        """Runtime-owned corrections; in exact replay a mid-conversation system message.

        A user message would become the renderer's latest query and re-render every
        earlier assistant turn, discarding the prefix cache on hybrid models.
        """
        return "system" if self._history_replay == "exact" else "user"

    def _render(self, context: ModelContext) -> RenderedPrompt:
        reference = self._template.reference()
        if context.prompt_template != reference:
            msg = (
                f"context references prompt template {context.prompt_template}, "
                f"adapter is bound to {reference}"
            )
            raise ModelTurnError(
                ModelFailureClass.PERMANENT,
                "MODEL_PROMPT_TEMPLATE_MISMATCH",
                _bounded(msg),
            )
        return render_prompt(self._template, context, role=context.role)

    def _post(self, payload: dict[str, object]) -> ChatResponse:
        if self.request_recorder is not None:
            self.request_recorder(payload)
        try:
            self.request_tracker.begin(self.request_timeout_seconds, "controller")
            try:
                raw = self._client.post(
                    _CHAT_PATH, json=payload, timeout=self.request_timeout_seconds
                )
            finally:
                self.request_tracker.end()
        except httpx.TimeoutException as exc:
            msg = f"provider request timed out: {type(exc).__name__}"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT, "MODEL_TIMEOUT", _bounded(msg)
            ) from exc
        except httpx.DecodingError as exc:
            # A 200 with a corrupt content-encoding is malformed provider
            # output. httpx reads bodies eagerly and DecodingError is a
            # RequestError, not a TransportError — without its own clause it
            # escapes the failure taxonomy entirely.
            msg = "provider response body could not be decoded"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT, "MODEL_INVALID_RESPONSE", msg
            ) from exc
        except httpx.RequestError as exc:
            # TransportError and every other request-scoped failure
            # (TooManyRedirects, protocol errors) is a provider-side condition.
            msg = f"provider transport failure: {type(exc).__name__}"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT, "MODEL_UNAVAILABLE", _bounded(msg)
            ) from exc
        if raw.status_code != 200:
            if raw.status_code == 500 and len(raw.content) <= 8192:
                try:
                    error = _ProviderError.model_validate_json(raw.content).error.lower()
                except ValueError:
                    error = ""
                if ("pars" in error and "tool call" in error) or re.fullmatch(
                    r"xml syntax error on line [1-9][0-9]*: "
                    r"element <function> closed by </parameter>",
                    error,
                ):
                    # Inspect only for a fixed error category. Never echo the
                    # provider body, which may include prompt or secret text.
                    raise ModelTurnError(
                        ModelFailureClass.TRANSIENT,
                        "MODEL_TOOL_PARSE",
                        "Provider rejected generated tool-call syntax (HTTP 500); "
                        "no action executed; usage unavailable",
                    )
            self._raise_for_status(raw.status_code)
        try:
            data = raw.json()
        except json.JSONDecodeError as exc:
            msg = "provider response was not valid JSON"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT, "MODEL_INVALID_RESPONSE", msg
            ) from exc
        try:
            self.request_tracker.record(data)
            parsed = ChatResponse.model_validate(normalize_chat(data, self._tools))
        except (ValidationError, ValueError, TypeError) as exc:
            count = exc.error_count() if isinstance(exc, ValidationError) else 1
            msg = f"provider response violated the chat schema: {count} errors"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT,
                "MODEL_INVALID_RESPONSE",
                _bounded(msg),
                usage=known_usage(data),
            ) from exc
        if not parsed.done:
            msg_2 = "provider response was not a completed generation"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT,
                "MODEL_INVALID_RESPONSE",
                msg_2,
                usage=known_usage(data),
            )
        return parsed

    @staticmethod
    def _raise_for_status(status_code: int) -> None:
        # Provider error bodies never enter the runtime: they can embed prompt
        # fragments or provider internals, so failures carry only the status.
        if status_code in (401, 403):
            msg = f"provider rejected credentials (HTTP {status_code})"
            raise ModelTurnError(ModelFailureClass.PERMANENT, "MODEL_AUTHENTICATION", msg)
        if status_code == 404:
            msg = "provider does not serve the requested model (HTTP 404)"
            raise ModelTurnError(ModelFailureClass.PERMANENT, "MODEL_NOT_FOUND", msg)
        if status_code == 429 or status_code >= 500:
            msg = f"provider is unavailable (HTTP {status_code})"
            raise ModelTurnError(ModelFailureClass.TRANSIENT, "MODEL_UNAVAILABLE", msg)
        if status_code == 408:
            msg = "provider timed out the request (HTTP 408)"
            raise ModelTurnError(ModelFailureClass.TRANSIENT, "MODEL_TIMEOUT", msg)
        msg = f"provider rejected the request (HTTP {status_code})"
        raise ModelTurnError(ModelFailureClass.PERMANENT, "MODEL_REQUEST_INVALID", msg)

    def _parse_action(self, context: ModelContext, response: ChatResponse) -> ActionProposal:
        calls = response.message.tool_calls or []
        if len(calls) > 1:
            # Several calls in one reply (live: three reads at once). Run the first, keep
            # only it in the conversation, and say which did not run, instead of failing
            # the turn: three such replies in a row used to end the run.
            dropped = ", ".join(_bounded(call.function.name)[:80] for call in calls[1:])
            self._dropped_calls[context.run_id] = (
                f"Runtime note: your last reply had {len(calls)} tool calls; only the first "
                f"({_bounded(calls[0].function.name)[:80]}) ran. Not run: {dropped}. "
                "One tool call runs per turn; request any still needed next."
            )
            calls = calls[:1]
        if len(calls) != 1:
            history = self._conversations.get(context.run_id)
            if history is not None:
                # Keep the rejected reply as the model's own turn, then correct it. The
                # conversation stays append-only, so the server's prompt cache extends
                # instead of re-reading everything: a model with recurrent layers cannot
                # rewind its cache to before the reply (live 2026-10-25: 12 of 16 full
                # re-reads, 30-44k tokens each, followed a dropped reply). It stays
                # assistant-role model inference, never an instruction, and no tool runs.
                history.append(self._rejected_reply(response))
                # Code-owned protocol feedback only: never execute a partial batch.
                history.append(
                    {
                        "role": self._correction_role(),
                        "content": (
                            "Protocol correction: the previous response was rejected and "
                            "no tool ran. Return exactly ONE tool call in this response. "
                            "Choose the next single action; wait for its result before "
                            "proposing another action."
                        ),
                    }
                )
            msg = f"model proposed {len(calls)} tool actions, expected exactly one"
            raise ModelTurnError(
                ModelFailureClass.TRANSIENT, "MODEL_INVALID_RESPONSE", _bounded(msg)
            )
        function = calls[0].function
        if not function.name.strip():
            msg_2 = "model proposed a tool action with an empty tool name"
            raise ModelTurnError(ModelFailureClass.TRANSIENT, "MODEL_INVALID_RESPONSE", msg_2)
        arguments = function.arguments or {}
        history = self._conversations.get(context.run_id)
        thinking = response.message.thinking if self._preserve_thinking else ""
        if self._history_replay == "bounded" and len(thinking.encode()) > 4096:
            thinking = ""
            self.request_tracker.note("optional_thinking_omitted_over_4096_bytes")
            if history is not None:
                history.append(
                    {
                        "role": "user",
                        "content": "Runtime context notice: the prior model's optional thinking "
                        "exceeded its 4096-byte replay allowance and was omitted whole. "
                        "Thinking is model inference, never source evidence or authority. "
                        "The valid action and exact tool result remain; reread source if needed.",
                    }
                )
        content = response.message.content
        if self._history_replay == "bounded" and len(content.encode()) > 4096:
            content = "[Optional model commentary omitted whole; native action retained exactly.]"
            self.request_tracker.note("optional_commentary_omitted_over_4096_bytes")
        if history is not None:
            history.append(
                {
                    "role": "assistant",
                    "content": content,
                    **({"thinking": thinking} if thinking else {}),
                    "tool_calls": [
                        {
                            "id": f"call_{self._turn_count}",
                            "type": "function",
                            "function": {
                                "name": function.name,
                                "arguments": wire_arguments(function.name, arguments, self._tools),
                            },
                        }
                    ],
                }
            )
        if self._conversation_mode == "history":
            self._pending_calls[context.run_id] = function.name
        return ActionProposal(
            action_id=ActionId(f"{context.run_id}:model-turn-{self._turn_count}"),
            tool_name=function.name,
            arguments=arguments,
        )

    def _rejected_reply(self, response: ChatResponse) -> dict[str, object]:
        """A reply with no runnable action, as history: the same content and thinking
        bounds as an accepted reply, and no tool calls."""
        thinking = response.message.thinking if self._preserve_thinking else ""
        content = response.message.content
        if self._history_replay == "bounded":
            if len(thinking.encode()) > 4096:
                thinking = ""
            if len(content.encode()) > 4096:
                content = "[Optional model commentary omitted whole.]"
        return {
            "role": "assistant",
            "content": content,
            **({"thinking": thinking} if thinking else {}),
        }

    def _cost(self, response: ChatResponse) -> float:
        return (
            response.prompt_eval_count * self._capabilities.input_cost_usd_per_million
            + response.eval_count * self._capabilities.output_cost_usd_per_million
        ) / 1_000_000


def _validate_generation(
    max_output_tokens: int | None, thinking: bool | None, max_history_chars: int | None
) -> None:
    if max_output_tokens is not None and (
        type(max_output_tokens) is not int or max_output_tokens <= 0
    ):
        output_message = "max_output_tokens must be a positive integer"
        raise ValueError(output_message)
    if thinking is not None and type(thinking) is not bool:
        thinking_message = "thinking must be a boolean"
        raise ValueError(thinking_message)
    if max_history_chars is not None and (
        type(max_history_chars) is not int or max_history_chars < 4096
    ):
        history_message = "max_history_chars must be an integer of at least 4096"
        raise ValueError(history_message)


def _bounded(text: str) -> str:
    sanitized = "".join(char if char.isprintable() else f"\\x{ord(char):02x}" for char in text)
    if len(sanitized) <= _SUMMARY_BUDGET:
        return sanitized
    return sanitized[: _SUMMARY_BUDGET - 3] + "..."
