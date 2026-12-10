# kvbench: kvsig routing benchmark

Code, workload converter and (later) results for the kvsig routing benchmark. Standalone
uv project (Python 3.12); run everything from this directory.

```
uv run pytest -q                                   # offline, fixtures only
uv run --with ruff ruff check . && uv run --with ruff ruff format --check .
scripts/check_public.sh                            # no private strings under bench/
```

## Workload source

| | |
|---|---|
| Dataset | `nebius/SWE-rebench-openhands-trajectories` (Nebius's original repository, not a mirror) |
| Pinned revision | `35455389ab51bf5e2306bfd436ef72d0f98bf882` (file `trajectories.parquet`) |
| Licence | CC-BY-4.0 (dataset card and `LICENSE` file). Attribution: Nebius, "OpenHands Trajectories with Qwen3-Coder-480B-A35B-Instruct" |
| Scaffold, model | OpenHands v0.54.0, Qwen3-Coder-480B-A35B-Instruct; 67,074 trajectories |

CC-BY-4.0 allows sharing and adapting, including commercially, with attribution, so a
converted workload may be redistributed. The other candidate, `nvidia/Open-SWE-Traces`, is
also CC-BY-4.0; the Nebius set was chosen because it is one file at one scaffold with the
OpenAI-format tool list on every row. The converted requests derive from this dataset; credit
it wherever they are published.

Row schema (what `kvbench.workload.trajectory_to_session` reads): `trajectory_id`,
`instance_id` (the task), `repo`, `tools` (OpenAI `{"type": "function", "function": ...}`
list), `trajectory` (messages with `role`, `content`, `name`, `tool_call_id`, `tool_calls`;
absent fields are null and are dropped on conversion; assistant `content` may be null;
`tool_calls[].function.arguments` is a JSON string and is kept as a string).

The tests never touch the network; `kvbench.datasets.load` downloads the pinned revision
(about 2 GB) into a cache directory on first use.

## Policies

RR (round-robin), LL (least-loaded), HDR (hash of a client session id), KC (hash of the kvsig
`conv`), KP (kvsig longest prefix id) and TOK. TOK is token-prefix routing (SGLang-style, from
router history): it tokenizes the prompt, hashes 16-token blocks and sends the request to the
replica that last received the longest block-hash match, but only when that match covers at
least 50% of the prompt's blocks (`TOK_MIN_MATCH` in `policies.py`); otherwise least-loaded.
It decides from what the router sent where, not from the replicas' KV-cache events.

## Reproduce

Prerequisites:

- [uv](https://docs.astral.sh/uv/) and Python 3.12 (`uv sync` installs the rest).
- About 2 GB of disk for the pinned dataset revision (downloaded on first use into
  `.cache/hf`) and the pinned tokenizer (downloaded from the Hugging Face Hub on first use).
- Part 2: GPUs, each running one vLLM server at the version in the config
  (`part2.vllm_version`) or later, started with `VLLM_SERVER_DEV_MODE=1` (for
  `POST /reset_prefix_cache`) and the config's `part2.flags`, which include
  `--enable-prompt-tokens-details` (cached-token counts in usage). One server per replica of the
  committed setting (`committed.replicas`).
- Part 3: an OpenRouter API key in `OPENROUTER_API_KEY`, and `part3.model` and
  `part3.providers` filled in. The run reads every provider's prices for the model at start and
  refuses to start if it cannot.

Commands, in order (`--config` defaults to `config/v1.json`; results go to `results/<config>/`):

```
uv run kvbench build-workload                         # select sessions -> workload.jsonl
uv run kvbench sim                                    # part 1: full sweep, all cells
uv run kvbench sim --timing-pass                      # part 1: routing time, committed cell
uv run kvbench run-vllm --endpoints URL1,URL2 --served-model MODEL \
    --sessions 10 --out-subdir part2-rehearsal        # rehearsal: any replica count, never reported
uv run kvbench run-vllm --endpoints URL1,...,URL4 --served-model MODEL \
    --kv-cache-tokens N                               # part 2 (committed count); N from vLLM's log
uv run kvbench run-vllm --endpoints URL1,...,URL4 --served-model MODEL \
    --fixed-output-tokens 256 --out-subdir part2-calibration   # decode calibration for c
uv run kvbench fit                                    # a, b, c into config service; fit.json
uv run kvbench run-openrouter --dry-run               # one session: cost estimate
uv run kvbench run-openrouter                         # part 3: all arms at once, one budget
uv run kvbench report                                 # REPORT-<config>.md and report.json
```

`sim` refuses to run while `service` is null, so the part 1 numbers that are reported come from
a run after `fit`. `run-vllm` writes to `part2/` only when the number of endpoints equals the
committed replica count; any other count needs an explicit `--out-subdir`. `--kv-cache-tokens`
is the per-replica KV cache size that vLLM prints at startup ("GPU KV cache size: N tokens");
the report compares it with the workload's working set.

Results layout:

```
results/<config>/
  workload.jsonl, workload_summary.json   selected sessions; build counts, conv collisions,
                                          workload SHA-256, working set in tokens
  part1/<cell>.jsonl                      simulator sweep, one file per setting
  part1-timing/<cell>.jsonl               committed cell, routing time measured
  part2/<policy>.jsonl                    live vLLM runs (read by the report)
  part2-rehearsal/, part2-calibration/    rehearsal (never reported); calibration (fit only)
  fit.json                                service-constant fit detail
  part3/<arm>.jsonl                       OpenRouter arms
  report.json                             summaries and bar verdict
```

Every record line carries its `setting`; the report checks that a part's files share one
setting and marks the part "not comparable" otherwise.

**Workload integrity.** `build-workload` writes the SHA-256 of `workload.jsonl` into
`workload_summary.json`, and every run records the hash of the workload file it read. The report
publishes the hash and marks a part "not comparable" when any of its files ran on another
workload, so a reader can check the published workload and no one can swap it after seeing
results.

**Eviction pressure.** The working set is the number of distinct 16-token prompt blocks over
every turn (what the workload would occupy in one cache that never evicts). The report states it
as a multiple of one replica's cache and of all replicas' caches together: at about 1x one
replica's cache or less, every policy finds its prefixes and routing barely matters. The
simulator also counts the tokens each request evicted (column "evicted tokens"); vLLM does not
expose that count, so part 2 shows only the working-set ratio.

Publishing rule: results are published only if the bar (config `bar`, committed before any
run) is met; otherwise the setup is rethought first. A rethink is a new, separately committed
config, never an edit of the failed one, and a later published report lists the earlier configs
that did not meet the bar (config `earlier_configs`), one line each on what changed.
