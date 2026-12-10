# kvsig-replay

Compares, call by call, what [kvsig](../../SPEC.md) says a recorded LLM request could have reused
from earlier requests with what the provider says it actually served from its cache. It also marks
where an agent rewrote or truncated its own history.

It reads requests you already recorded. It sends nothing anywhere, calls no model, and writes no
prompt text or ids to its output: the kvsig key is random for each run unless you pass one.

```sh
pip install kvsig
python kvsig_replay.py calls.jsonl --out replay.jsonl --summary replay-summary.md
python kvsig_replay.py examples/agent.jsonl          # a five-call example
```

## Unknown is not zero

A value the record does not carry is written as the string `UNKNOWN`. A count the provider reported
as 0 stays 0. Examples of `UNKNOWN`: no response recorded, a response with no `usage` block, a
failed call (HTTP 4xx or 5xx), a provider that does not report cached tokens at all, an Anthropic
response missing one of its three input fields. The summary sums only calls where every value
involved is known, and says how many it left out and why.

## Input: one recorded call per line

```json
{"id": "42", "session": "run-7", "ts": "2026-12-10T10:00:05Z", "provider": "openrouter",
 "dialect": "openai.chat", "status": 200,
 "request": { "model": "...", "messages": [...], "tools": [...] },
 "response": { "usage": { "prompt_tokens": 1400, "prompt_tokens_details": { "cached_tokens": 1024 } } }}
```

| Field | Required | Notes |
|---|---|---|
| `request` | yes | The request body exactly as sent. Byte-exact bodies give exact ids |
| `response` | no | The response body, or just `{"usage": {...}}`. For a stream, put the final usage chunk here. Missing = UNKNOWN usage |
| `dialect` | no | `openai.chat`, `openai.responses` or `anthropic.messages`; guessed from the body if absent |
| `session` | no | Groups consecutive calls of one agent run; enables the history columns |
| `ts` | no | Epoch seconds or ISO 8601. Calls are sorted by it; needed for `--ttl` |
| `status` | no | HTTP status; 4xx and 5xx make usage UNKNOWN |
| `id`, `provider`, `model`, `attempt` | no | Copied to the output |

Usage layouts read, by field names from each provider's documentation:

| Layout | Prompt tokens | Cached tokens |
|---|---|---|
| OpenAI Chat Completions and compatible (OpenRouter, DeepInfra, vLLM, ...) | `prompt_tokens` | `prompt_tokens_details.cached_tokens` (OpenRouter also `cache_write_tokens`) |
| OpenAI Responses | `input_tokens` | `input_tokens_details.cached_tokens` |
| Anthropic Messages | `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` | `cache_read_input_tokens` |
| DeepSeek | `prompt_tokens` | `prompt_cache_hit_tokens` |

## Output

`replay.jsonl`, one line per call:

| Field | Meaning |
|---|---|
| `reusable_messages` | Body messages (after the system prompt and tools) whose whole prefix was sent before, by exact kvsig/1 node id |
| `head_reusable` | The system prompt plus tool list was sent before |
| `reusable_share` | That prefix's share of the request's canonical bytes (exact) |
| `reusable_tokens_est` | `reusable_share` x `prompt_tokens`: an estimate, UNKNOWN when the prompt count is |
| `prompt_tokens`, `cached_tokens`, `cache_write_tokens` | From the provider, or UNKNOWN |
| `verdict` | `agree`, `reusable_not_cached`, `cached_beyond_kvsig`, or UNKNOWN (see below) |
| `history.change` | Against the previous call of the same session: `first`, `append`, `repeat` (same request again), `truncated`, `rewritten` (with `diverged_at_message`, the first changed body message), `head_changed` (system prompt or tools differ) |
| `history.kept_bytes_share_of_previous`, `history.bytes_vs_previous` | How much of the previous request survived, and how the size changed |

`replay-summary.md`: known and UNKNOWN counts per value, the reasons, totals over fully known calls,
the verdicts and the history changes.

## Options

- `--scope global|session`: match prefixes against every earlier call in the file (default; like a
  provider cache shared by one key) or only within the same session.
- `--ttl SECONDS`: forget a prefix not seen for this long (a provider's cache lifetime).
- `--tolerance N` and `--tolerance-share F`: the gap that still counts as `agree` (default the larger
  of 1,024 tokens and 10% of the prompt; providers cache in blocks and have minimum sizes).
- `--key-hex`: a fixed key, so two runs give the same internal ids. Never needed for the output.

## Limits

- `reusable_tokens_est` assumes tokens are spread evenly over the canonical bytes. Treat small gaps
  as noise; a tokenizer-exact count is future work.
- Reuse is matched per whole message. Part of a changed message can still be cached by the provider.
- Only earlier *requests* in the file count. A cache warmed by traffic outside the file, or one that
  also holds the previous reply, shows up as `cached_beyond_kvsig`.
- `reusable_not_cached` cannot tell eviction, another replica, a prefix under the provider's
  minimum, a shorter cache lifetime or block rounding apart.

Apache-2.0, like the rest of the code in this repository.
