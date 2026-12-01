# Bounded context and local inference recovery

History-mode adapters can enforce a working-context budget below the provider's
hard context window. Admission selects optional opening evidence before the first
request, and later checkpoints remove complete action/result exchanges. Canonical
instructions, runtime policy, and the current verification failure remain preserved.
If those mandatory items alone exceed the budget, admission fails before inference.
Repository text and model guidance do not become policy through preservation or
compaction. Full evidence stays retrievable through the caller's existing tools.

The local MLX server wrapper detects disconnected clients during prompt processing
and generation, stops the abandoned request, and records timing, generated-token,
prompt-token, and cache-reuse measurements. These observations do not grant authority
or replace the runtime's budget ledger.

## Optional inference-only recovery

`OllamaModel` accepts `local_recovery_seconds` and a closed sequence of
`local_recovery_steps`: a nudge, a restart, or a nudge followed by a restart.
Recovery is disabled by default. It requires a free local history-mode provider,
explicit context/output ceilings, and bounded context admission. Paid providers
cannot enable it.

Before inference, the application must call `restore_local_recovery(run_id,
completed_steps=..., remaining_seconds=...)` with a projection of the authoritative
journal and the original active run deadline. The remaining allowance must include
any still-active first-write deadline. A resumed process restores completed steps
instead of receiving another recovery sequence. The adapter does not own the run
clock or authorize additional attempts.

A read timeout can prepare the next existing runtime retry with a code-owned
correction or a fresh conversation. Each sequential request has its own bounded
allowance, capped by the caller's remaining original run allowance. Restarting chat
does not restart the run, workspace, permissions, elapsed time, or token/attempt
counters. A late completion is discarded when its original request/run allowance
has expired. Abandoned inference never produces an executable action.

Canceled inference has no trustworthy provider usage receipt. The adapter therefore
charges the declared context and output ceilings without cache credit. The runtime
journals and debits that usage before deciding whether an existing retry is allowed.
This is a conservative upper-bound charge, not a claim about actual tokens generated.

Fresh conversations preserve typed mandatory context and a bounded, untrusted
operation index. Historical file references are navigation aids, not proof of current
contents or success. No recovery step increases runtime authority. Mechanical recovery
does not guarantee productive work; applications should retain their existing progress
checks and immutable hard limits.

## Command diagnostics

The repair verifier sanitizes command output before applying its existing character
allowance. Oversized excerpts keep both the beginning and the end, with an explicit
middle-omission marker. This preserves setup context and trailing assertion/error
summaries without increasing the allowance. Verification still uses the original exit
status and exact completion markers, never shortened excerpts or printed success claims.
