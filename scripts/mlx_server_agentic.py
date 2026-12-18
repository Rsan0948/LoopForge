"""Upstream mlx_lm.server with a reusable cache checkpoint for tool-result turns.

Upstream segments a chat prompt into (context | thinking tail) only when the last
message is from the user; it then stores a prompt-cache checkpoint just before the
tail. In an agent loop every later request ends with a tool result, so no checkpoint
is stored. For hybrid models such as Qwen3.6-A3B (recurrent layers; the cache cannot
be trimmed) the only remaining entry is "prompt + generated tokens", which the next
request never matches exactly, because history renders the previous assistant turn
without the generation-time think block. Every turn then re-processes everything after
the last user-final checkpoint.

This wrapper applies upstream's own tail split to tool-final chat requests too. Prompt
tokens, sampling, parsing and weights are unchanged; only where the checkpoint is
stored differs. Run with the lab interpreter and the same arguments as mlx_lm.server.

Reasoning cap (``--thinking-budget N``, default 10240, 0 disables): a thinking request
whose reasoning reaches N generated tokens without closing is steered to close it: the
next tokens are forced to Qwen's documented early-exit phrase and ``</think>``, and the
model then writes its answer and tool call within the request's output allowance. Lab
data: p99 reasoning output was 9.3K tokens; one matrix call ran 16,384 tokens without a
tool call (about 5.5 minutes lost). Ollama has no equivalent control.
"""

import json
import logging
import select
import socket
import sys
import time
from contextvars import ContextVar
from pathlib import Path

import mlx.core as mx
from mlx_lm import server
from mlx_lm.models import cache

# The HTTP handler and its response iterator run on the same request thread.
# Reuse upstream's per-request stop flag; no new endpoint or watcher thread.
_request_handler = ContextVar("mlx_request_handler", default=None)
_upstream_post = server.APIHandler.do_POST
_upstream_generate = server.ResponseGenerator.generate
# One JSON line per finished request (summarize with scripts/mlx_stats.py).
_STATS_PATH = Path(__file__).resolve().parents[1] / ".loopforge/mlx-lab/artifacts/mlx-stats.jsonl"


def _request_stats(  # noqa: PLR0913, PLR0917 - every timing input stays explicit
    started, progress, first_token, last_token, finished, generated, prompt_tokens, cached_tokens
):
    """Per-request throughput from monotonic timestamps; None where not measurable.

    progress: [(time, processed, total)] prefill progress events in arrival order.
    Prefill speed is measured between the first and last distinct progress readings
    (one per prefill chunk), so it excludes queueing behind other requests and the
    prompt-cache hit. A prompt that fits in one chunk has a single reading: its
    prefill speed and queue time are reported as None rather than guessed.
    Decode speed counts the tokens after the first one over first->last token time.
    """
    prefill_tokens = max(0, prompt_tokens - max(0, cached_tokens))
    readings = []
    for at, processed, _total in progress:
        if not readings or processed > readings[-1][1]:
            readings.append((at, processed))
    prefill_tps = prefill_seconds = queue_seconds = None
    if len(readings) >= 2 and readings[-1][0] > readings[0][0]:
        prefill_tps = (readings[-1][1] - readings[0][1]) / (readings[-1][0] - readings[0][0])
        if prefill_tps > 0 and first_token is not None:
            prefill_seconds = prefill_tokens / prefill_tps
            queue_seconds = max(0.0, (first_token - started) - prefill_seconds)
    decode_seconds = decode_tps = None
    if first_token is not None and last_token is not None and generated >= 2:
        decode_seconds = last_token - first_token
        if decode_seconds > 0:
            decode_tps = (generated - 1) / decode_seconds
    return {
        "prompt_tokens": prompt_tokens,
        "cached_prompt_tokens": cached_tokens,
        "prefill_tokens": prefill_tokens,
        "generated_tokens": generated,
        "queue_seconds": queue_seconds,
        "prefill_seconds": prefill_seconds,
        "prefill_tokens_per_second": prefill_tps,
        "time_to_first_token_seconds": first_token - started if first_token is not None else None,
        "decode_seconds": decode_seconds,
        "decode_tokens_per_second": decode_tps,
        "request_seconds": finished - started,
    }


def _write_stats(record):
    try:
        _STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _STATS_PATH.open("a") as stats_file:
            stats_file.write(json.dumps(record) + "\n")
    except OSError as exc:
        logging.getLogger(__name__).warning("MLX stats not written: %s", exc)


def _request_post(self):
    token = _request_handler.set(self)
    try:
        return _upstream_post(self)
    finally:
        _request_handler.reset(token)


def _client_disconnected(handler):
    if handler is None:
        return False
    connection = handler.connection
    try:
        readable, _, _ = select.select([connection], [], [], 0)
        return bool(readable) and connection.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def _request_generate(self, request, generation_args, progress_callback=None):
    handler = _request_handler.get()
    started = time.monotonic()
    context = None
    first_token = None
    last_token = None
    generated = 0
    progress_events = []

    def check_connection():
        if _client_disconnected(handler):
            if context is not None:
                context.stop()
            msg = "MLX client disconnected"
            raise ConnectionAbortedError(msg)

    def progress(processed, total):
        progress_events.append((time.monotonic(), processed, total))
        check_connection()
        if progress_callback is not None:
            progress_callback(processed, total)

    context, responses = _upstream_generate(
        self, request, generation_args, progress_callback=progress
    )

    def measured():
        nonlocal first_token, last_token, generated
        try:
            for response in responses:
                last_token = time.monotonic()
                if first_token is None:
                    first_token = last_token
                generated += 1
                check_connection()
                yield response
        finally:
            context.stop()
            finished = time.monotonic()
            record = {
                "time_unix": time.time(),
                "request_id": getattr(handler, "request_id", None),
                **_request_stats(
                    started,
                    progress_events,
                    first_token,
                    last_token,
                    finished,
                    generated,
                    len(context.prompt),
                    context.prompt_cache_count,
                ),
                "client_disconnected": _client_disconnected(handler),
            }
            logging.getLogger(__name__).info("MLX request metrics %s", json.dumps(record))
            _write_stats(record)

    return context, measured()


server.APIHandler.do_POST = _request_post
server.ResponseGenerator.generate = _request_generate

_upstream_tokenize = server.ResponseGenerator._tokenize
_TAIL_WINDOW = 11  # upstream's thinking-tail search window


_EXIT_PHRASE = (
    "\n\nConsidering the limited time, I have to give the solution based on the "
    "thinking directly now.\n</think>\n\n"
)


class _Cap:
    budget = 10240
    exit_ids: tuple[int, ...] = ()
    end_id = -1
    # A request can load a different model, so the ids follow the tokenizer in use.
    tokenizer: object = None
    # Set by _tokenize for the request whose logits processors are built next; the
    # server runs one prompt and one decode at a time (--prompt/--decode-concurrency 1).
    thinking = False


def _reasoning_cap():
    thinking = _Cap.thinking
    generated = 0
    forced: list[int] = []
    closed = False

    def cap(tokens, logits):
        nonlocal generated, closed
        if closed or not thinking:
            return logits
        if not forced and generated and tokens.size and int(tokens[-1]) == _Cap.end_id:
            closed = True
            return logits
        generated += 1
        if generated > _Cap.budget and not forced:
            forced.extend(_Cap.exit_ids)
        if not forced:
            return logits
        token = forced.pop(0)
        closed = not forced
        # Same shape as the input logits: the batched generator concatenates rows.
        hit = mx.broadcast_to(mx.arange(logits.shape[-1]) == token, logits.shape)
        return mx.where(hit, mx.zeros_like(logits), mx.full(logits.shape, -mx.inf, logits.dtype))

    return cap


_upstream_processors = server._make_logits_processors


def _make_logits_processors(args):
    processors = _upstream_processors(args)
    if _Cap.budget > 0 and _Cap.exit_ids:
        processors = [*processors, _reasoning_cap()]
    return processors


def _tokenize(self, tokenizer, request, args):
    prompt, segments, segment_types, initial_state, vision = _upstream_tokenize(
        self, tokenizer, request, args
    )
    if not prompt:
        # Raised here, the error reaches only this request. Upstream would insert the
        # empty prompt and its generation thread would die, failing every later request
        # until restart (live 2026-10-29: a chat request without the rendered prompt).
        msg = "request renders to an empty prompt"
        raise ValueError(msg)
    _Cap.thinking = initial_state == "reasoning"
    if tokenizer is not _Cap.tokenizer:
        _Cap.tokenizer = tokenizer
        _Cap.exit_ids = tuple(tokenizer.encode(_EXIT_PHRASE, add_special_tokens=False))
        _Cap.end_id = tokenizer.convert_tokens_to_ids("</think>")
    messages = getattr(request, "messages", None) or []
    if (
        request.request_type == "chat"
        and vision is None
        and len(segments) == 1
        and messages
        and messages[-1].get("role") == "tool"
        and tokenizer.has_thinking
    ):
        tail = tokenizer.rfind_think_start(prompt, start=len(prompt) - _TAIL_WINDOW)
        if 0 < tail < len(prompt):
            return (
                prompt,
                [prompt[:tail], prompt[tail:]],
                ["user", "assistant"],
                initial_state,
                vision,
            )
    return prompt, segments, segment_types, initial_state, vision


_upstream_fetch = cache.LRUPromptCache.fetch_nearest_cache


def _fetch_nearest_cache(self, model, tokens):
    """Never leave a prompt with nothing to process.

    Upstream returns an exact match with no remaining tokens; the generator then
    rejects the empty prompt and its thread dies (an identical retry would do it).
    Reuse all but the last token instead, or run the request uncached.
    """
    prompt_cache, rest = _upstream_fetch(self, model, tokens)
    if rest or not tokens or prompt_cache is None:
        return prompt_cache, rest
    if cache.can_trim_prompt_cache(prompt_cache):
        cache.trim_prompt_cache(prompt_cache, 1)
        return prompt_cache, tokens[-1:]
    return None, tokens


cache.LRUPromptCache.fetch_nearest_cache = _fetch_nearest_cache


def _deferred(name):
    """An ArraysCache counter whose per-token steps are summed as a Python int until read."""
    raw, pending = f"_raw_{name}", f"_pending_{name}"

    def read(self):
        value = getattr(self, raw, None)
        steps = getattr(self, pending, 0)
        if value is not None and steps:
            value -= steps
            setattr(self, raw, value)
            setattr(self, pending, 0)
        return value

    def write(self, value):
        setattr(self, raw, value)
        setattr(self, pending, 0)

    return property(read, write)


def _advance(self, n):
    """Fix mlx-lm #1845 (open on 2026-12-16): a long answer kills the generation thread.

    Upstream subtracts from a lazy array on every token, but only the first recurrent
    layer's array is ever evaluated. Every other layer keeps one Metal buffer per token
    until the process reaches the 499000-buffer limit: about 17,000 tokens into one
    answer with this model's 30 recurrent layers. Remove once upstream fixes it.
    """
    for name in ("lengths", "left_padding"):
        if getattr(self, f"_raw_{name}", None) is not None:
            setattr(self, f"_pending_{name}", getattr(self, f"_pending_{name}", 0) + n)


cache.ArraysCache.lengths = _deferred("lengths")
cache.ArraysCache.left_padding = _deferred("left_padding")
cache.ArraysCache.advance = _advance
server.ResponseGenerator._tokenize = _tokenize
server._make_logits_processors = _make_logits_processors


def _configure_cap(argv: list[str]) -> list[str]:
    """Consume --thinking-budget and load the exit-phrase token ids from the model."""
    if "--thinking-budget" in argv:
        index = argv.index("--thinking-budget")
        _Cap.budget = int(argv[index + 1])
        argv = argv[:index] + argv[index + 2 :]
    from tokenizers import Tokenizer  # noqa: PLC0415 - lab interpreter only

    model = Path(argv[argv.index("--model") + 1])
    tokenizer = Tokenizer.from_file(str(model / "tokenizer.json"))
    _Cap.exit_ids = tuple(tokenizer.encode(_EXIT_PHRASE, add_special_tokens=False).ids)
    end = tokenizer.token_to_id("</think>")
    if end is None or end not in _Cap.exit_ids:
        msg = "model tokenizer has no </think> token"
        raise SystemExit(msg)
    _Cap.end_id = end
    print(
        json.dumps({"thinking_budget": _Cap.budget, "exit_tokens": len(_Cap.exit_ids)}),
        flush=True,
    )
    return argv


if __name__ == "__main__":
    sys.argv = _configure_cap(sys.argv)
    sys.argv[0] = "mlx_lm.server"
    server.main()
