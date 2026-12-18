"""Summarize local MLX server throughput from its per-request stats file.

The server (scripts/mlx_server_agentic.py) appends one JSON line per finished
request to .loopforge/mlx-lab/artifacts/mlx-stats.jsonl. This prints the most
recent requests and median / p10 / p90 speeds.

    python scripts/mlx_stats.py                 # last 24h, 15 most recent rows
    python scripts/mlx_stats.py --since 1h --rows 30
    python scripts/mlx_stats.py --since all --json

Columns:
  prefill t/s  prompt tokens processed per second (cache hits excluded);
               blank when the prompt fit in one prefill chunk (not measurable)
  decode t/s   generated tokens per second after the first token
  queue s      time spent waiting behind other requests before prefill began
  ttft s       arrival to first token (queue + prefill)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, cast

DEFAULT_PATH = Path(__file__).resolve().parents[1] / ".loopforge/mlx-lab/artifacts/mlx-stats.jsonl"
_UNITS = {"m": 60, "h": 3600, "d": 86400}


def parse_since(text: str, now: float) -> float:
    if text == "all":
        return 0.0
    unit = text[-1]
    if unit not in _UNITS or not text[:-1].isdigit():
        msg = f"--since must look like 30m, 6h, 7d or all (got {text!r})"
        raise argparse.ArgumentTypeError(msg)
    return now - int(text[:-1]) * _UNITS[unit]


def load(path: Path, since: float) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.exists():
        return records
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        typed = cast("dict[str, Any]", record)
        if typed.get("time_unix", 0) >= since:
            records.append(typed)
    return records


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = fraction * (len(ordered) - 1)
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    usable = [r for r in records if not r.get("client_disconnected")]
    summary: dict[str, Any] = {
        "requests": len(records),
        "disconnected": len(records) - len(usable),
        "prompt_tokens": sum(r.get("prompt_tokens") or 0 for r in usable),
        "cached_prompt_tokens": sum(r.get("cached_prompt_tokens") or 0 for r in usable),
        "generated_tokens": sum(r.get("generated_tokens") or 0 for r in usable),
    }
    for key in (
        "decode_tokens_per_second",
        "prefill_tokens_per_second",
        "time_to_first_token_seconds",
        "queue_seconds",
    ):
        values = [r[key] for r in usable if isinstance(r.get(key), (int, float))]
        summary[key] = (
            {
                "n": len(values),
                "median": statistics.median(values),
                "p10": percentile(values, 0.1),
                "p90": percentile(values, 0.9),
            }
            if values
            else None
        )
    return summary


def _fmt(value: Any, digits: int = 1) -> str:
    return "" if value is None else f"{value:,.{digits}f}"


def render(records: list[dict[str, Any]], rows: int) -> str:
    header = (
        f"{'time':<8} {'prompt':>7} {'cached':>7} {'out':>6} {'prefill t/s':>11} "
        f"{'decode t/s':>10} {'queue s':>8} {'ttft s':>7} {'total s':>8}"
    )
    lines = [header]
    for r in records[-rows:]:
        stamp = time.strftime("%H:%M:%S", time.localtime(r.get("time_unix", 0)))
        flag = "  (client left)" if r.get("client_disconnected") else ""
        lines.append(
            f"{stamp:<8} {r.get('prompt_tokens', 0):>7,} {r.get('cached_prompt_tokens', 0):>7,} "
            f"{r.get('generated_tokens', 0):>6,} {_fmt(r.get('prefill_tokens_per_second'), 0):>11} "
            f"{_fmt(r.get('decode_tokens_per_second')):>10} {_fmt(r.get('queue_seconds')):>8} "
            f"{_fmt(r.get('time_to_first_token_seconds')):>7} "
            f"{_fmt(r.get('request_seconds')):>8}{flag}"
        )
    s = summarize(records)
    lines.append("")
    lines.append(
        f"{s['requests']} requests ({s['disconnected']} abandoned by the client, excluded below); "
        f"{s['generated_tokens']:,} tokens generated; "
        f"{s['cached_prompt_tokens']:,} of {s['prompt_tokens']:,} prompt tokens served from cache"
    )
    labels = {
        "decode_tokens_per_second": ("decode", "t/s", 1),
        "prefill_tokens_per_second": ("prefill", "t/s", 0),
        "time_to_first_token_seconds": ("ttft", "s", 1),
        "queue_seconds": ("queue", "s", 1),
    }
    for key, (label, unit, digits) in labels.items():
        stat = s[key]
        if stat is None:
            lines.append(f"  {label:<8} no measurable requests")
            continue
        lines.append(
            f"  {label:<8} median {_fmt(stat['median'], digits)} {unit}   "
            f"p10 {_fmt(stat['p10'], digits)}   p90 {_fmt(stat['p90'], digits)}   (n={stat['n']})"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--since", default="24h", help="30m, 6h, 7d or all (default 24h)")
    parser.add_argument("--rows", type=int, default=15, help="recent requests to list (default 15)")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    parser.add_argument("--file", type=Path, default=DEFAULT_PATH, help="stats file to read")
    args = parser.parse_args(argv)
    records = load(args.file, parse_since(args.since, time.time()))
    if args.json:
        print(json.dumps(summarize(records), indent=2))
        return 0
    if not records:
        print(f"No requests recorded in {args.file} for --since {args.since}.")
        return 0
    print(render(records, args.rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
