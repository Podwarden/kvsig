#!/usr/bin/env python3
"""Benchmark of canonicalize + ids on a coding-agent request.

    KVSIG_IMPL=python python benchmarks/bench.py
    KVSIG_IMPL=native python benchmarks/bench.py

The large case is about 200 KB of JSON with 460 messages (user turns with
harness reminders, assistant tool calls, code in tool results) and a tool list.
It is built from a fixed seed: the same body every run, no captured traffic.
The request body is built before the clock starts (parsing it is the caller's).

cold: a fresh ``IdCache`` per call, so every loose id is computed.
warm: the same request again with the cache from the first call.
no cache: ``ids`` without a cache.
"""

from __future__ import annotations

import json
import random
import statistics
import sys
import time
from typing import Any

import kvsig
from kvsig import IdCache, Key, canonicalize, ids

KEY = Key(1, bytes(range(32)))

CODE = (
    "def handler(request, *, timeout=30):\n"
    "    '''Dispatch the request to the replica that holds its cache.'''\n"
    "    for attempt in range(3):\n"
    "        try:\n"
    "            return route(request.conversation_id, timeout=timeout)\n"
    "        except TimeoutError as exc:\n"
    "            log.warning('retry %d: %s', attempt, exc)\n"
    "    raise RuntimeError('no replica')\n"
)


def build(n_messages: int, target_bytes: int, n_tools: int) -> dict[str, Any]:
    r = random.Random(7)
    per = max(40, target_bytes // max(n_messages, 1) - 120)
    msgs: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": "You are a coding agent. " + "Follow the repository conventions. " * 40,
        }
    ]
    i = 0
    while len(msgs) < n_messages:
        i += 1
        day = i % 28 + 1
        reminder = (
            f"<system-reminder>\nToday's date: 2026-11-{day:02d}\n"
            "plan mode off\n</system-reminder>\n"
        )
        msgs.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": reminder + f"Please fix test {i}.  " + CODE[: r.randint(20, 200)],
                    }
                ],
            }
        )
        if len(msgs) >= n_messages:
            break
        cid = f"call_{i}"
        msgs.append(
            {
                "role": "assistant",
                "content": f"I will look at file {i}.",
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps(
                                {"path": f"src/mod{i}.py", "limit": 200, "offset": 0}
                            ),
                        },
                    }
                ],
            }
        )
        if len(msgs) >= n_messages:
            break
        body = (CODE * (per // len(CODE) + 1))[:per]
        msgs.append({"role": "tool", "tool_call_id": cid, "content": body})
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{k}",
                "description": "Does a thing with files and the shell. " * 4,
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"arg{j}": {"type": "string", "description": "an argument " * 5}
                        for j in range(8)
                    },
                    "required": ["arg0"],
                },
            },
        }
        for k in range(n_tools)
    ]
    return {"model": "m", "messages": msgs, "tools": tools, "stream": True}


def bench(fn: Any, n: int) -> tuple[float, float]:
    """(median, p10) in microseconds over ``n`` calls."""
    fn()
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1e6)
    ts.sort()
    return statistics.median(ts), ts[len(ts) // 10]


def run(name: str, body: dict[str, Any], n: int) -> dict[str, float]:
    size = len(json.dumps(body))
    c = canonicalize(body)
    assert c is not None
    print(
        f"\n{name}: {size / 1024:.0f} KB of JSON, {len(body['messages'])} messages, "
        f"backend {kvsig.IMPL}"
    )
    out: dict[str, float] = {}

    def cold() -> None:
        c = canonicalize(body)
        ids(c, KEY, cache=IdCache())  # type: ignore[arg-type]

    shared = IdCache()
    ids(c, KEY, cache=shared)

    def warm() -> None:
        c = canonicalize(body)
        ids(c, KEY, cache=shared)

    def nocache() -> None:
        c = canonicalize(body)
        ids(c, KEY)  # type: ignore[arg-type]

    def canon_only() -> None:
        canonicalize(body)

    def ids_only() -> None:
        ids(c, KEY, cache=IdCache())

    for label, fn in (
        ("canonicalize + ids, cold", cold),
        ("canonicalize + ids, warm", warm),
        ("canonicalize + ids, no cache", nocache),
        ("canonicalize only", canon_only),
        ("ids only, cold", ids_only),
    ):
        med, p10 = bench(fn, n)
        out[label] = med
        print(f"  {label:32s} median {med:9.1f} us   best-10% {p10:9.1f} us")
    return out


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    res = {
        "large": run("large", build(460, 295_000, 25), n),
        "small": run("small", build(4, 1_000, 2), n * 5),
    }
    print("\n" + json.dumps({"impl": kvsig.IMPL, **res}))


if __name__ == "__main__":
    main()
