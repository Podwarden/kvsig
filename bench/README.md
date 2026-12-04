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
