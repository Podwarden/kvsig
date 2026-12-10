# LM Warden demo run, 2026-11-22: kvsig ids next to the engine's cache

1,216 chat requests from one synthetic agent workload, recorded by LM Warden (an LLM gateway that
computes kvsig ids for every request) in front of one vLLM engine. For each call: token counts,
the tokens the engine served from its prefix cache, LM Warden's kvsig-based estimate of what could
have been reused, and the kvsig ids, replaced by numbers.

This is the run behind evidence item E7 in
[leanprompt's evidence table](https://github.com/Podwarden/leanprompt/blob/main/docs/evidence.md).
It is small and narrow. Read "What this data cannot show" before using it.

## The run

| | |
|---|---|
| Date | 2026-11-22, 14:00 to 17:10 UTC (190 minutes) |
| Workload | A synthetic multi-turn agent generator: tool calls against fictional code repositories, 184 sessions of 1 to 14 turns, plus 27 single calls with no session. No real users and no real data. |
| Model | One hybrid Qwen model (attention plus linear-attention layers), FP8 weights |
| Engine | One vLLM v0.32.0 engine, prefix caching on, FP8 KV cache, MTP speculative decoding |
| Cache unit | 1,584-token blocks, set by vLLM from the hybrid layer alignment (not a setting) |
| Totals | 6.86M prompt tokens over the 1,212 calls with every value known; 43.6% served from the engine's cache; 79.6% reusable by LM Warden's kvsig estimate |

Two engine facts explain most of the gap between those two numbers:

- The engine caches whole 1,584-token blocks only. A prefix shorter than about two blocks gets
  little or nothing.
- With MTP speculative decoding on, this vLLM version drops the last whole matched block of every
  prefix hit (`drop_eagle_block` in `v1/core/single_type_kv_cache_manager.py`). Observed on this
  engine: cached = (whole blocks matched - 1) x 1,584.

## Files

`calls.jsonl`, one JSON object per call, in time order:

| Field | Meaning |
|---|---|
| `t_s` | Seconds from the first call of the run (finish time) |
| `session`, `turn` | Session number (renumbered) and turn index from the client's session key; `null` = the call had no session |
| `prompt_tokens`, `completion_tokens` | As reported by the engine |
| `cached_tokens` | Prompt tokens the engine served from its prefix cache |
| `reusable_tokens_est` | LM Warden's estimate: the longest prefix this key had sent before, matched in chunks of kvsig's canonical bytes, converted to tokens by its share of the request's bytes. An estimate, not a count |
| `divergence_cause` | `harness_rewrite` (the agent rewrote earlier history), `compacted` (a compaction request), or `null` (none seen) |
| `finish_reason` | As reported |
| `ttft_s`, `duration_s`, `queued_s` | Time to first token, total time, time queued in the gateway |
| `kvsig_head`, `kvsig_node`, `kvsig_parent_node`, `kvsig_session`, `kvsig_conv` | kvsig ids (exact profile) replaced by numbers. Equal numbers mean equal ids within one field; `kvsig_node` and `kvsig_parent_node` share one numbering, so a parent can be followed. `null` = no such id (a first message has no parent) |
| `compaction_request` | The request asked the model to compact the history |

**`UNKNOWN` means the value was not measured** (the engine or the gateway did not report it). It is
never a zero. `null` means the field does not apply. Counts: `cached_tokens` 4 UNKNOWN,
`finish_reason` 500, `ttft_s` 496.

## What this data cannot show

- **The E7 effect itself.** The generator turned thinking on or off at random on each turn. That
  choice was not recorded, and the generator script was not kept. So this file cannot say which
  turns toggled thinking, and E7's figure (toggling lost 47% of what those turns could reuse,
  329k tokens) cannot be recomputed from it.
- **Anything general.** One synthetic workload, one model, one engine, one configuration.
- **Text.** LM Warden never stores prompt or reply text, so there is none here, and there are no
  quality results.
- **Our cache-outcome labels.** LM Warden's stored labels (hit, partial, lost) for this run were
  written before the classifier learned the dropped-block rule above, and overstate losses. They
  are left out. `cached_tokens` and `reusable_tokens_est` are the raw values and are not affected.

## How it was made

Exported read-only from LM Warden's request history for the demo key and this time window. The key
name, client addresses, request ids and wall-clock times were removed; session keys and kvsig ids
were replaced by sequence numbers. No row was added, dropped or edited apart from that.

Licence: [CC BY 4.0](../../LICENSE-SPEC), like the specification text.
