"""Turn public agent trajectories into request workloads."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import numpy as np

MODEL = "bench"


@dataclass(frozen=True)
class Turn:
    session: str
    index: int
    body: dict
    prompt_chars: int
    output_tokens: int
    output: dict | None = None


@dataclass(frozen=True)
class Session:
    id: str
    task: str
    scaffold: str
    turns: tuple[Turn, ...]


def _clean_message(msg: dict) -> dict:
    """Drop absent fields (the dataset stores them as null); keep null content."""
    out = {k: v for k, v in msg.items() if v is not None}
    if msg.get("role") == "assistant" and "content" not in out:
        out["content"] = None
    return out


def trajectory_to_session(traj: dict, *, session_id: str, scaffold: str) -> Session:
    """Request k carries every message before assistant turn k, plus the tools.

    Tool-call arguments stay the strings the dataset holds, as a client would send them.
    `output_tokens` is filled later by the tokenizer pass.
    """
    messages = [_clean_message(m) for m in traj["trajectory"]]
    tools = traj.get("tools") or []
    turns = []
    for pos, msg in enumerate(messages):
        if msg["role"] != "assistant":
            continue
        prefix = messages[:pos]
        body: dict = {"model": MODEL, "messages": prefix}
        if tools:
            body["tools"] = tools
        turns.append(
            Turn(
                session=session_id,
                index=len(turns),
                body=body,
                prompt_chars=len(json.dumps(prefix)),
                output_tokens=0,
                output=msg,
            )
        )
    return Session(id=session_id, task=traj["instance_id"], scaffold=scaffold, turns=tuple(turns))


def dedupe_by_task(sessions: list[Session]) -> list[Session]:
    """Keep the first trajectory per task instance."""
    seen: set[str] = set()
    out = []
    for s in sessions:
        if s.task not in seen:
            seen.add(s.task)
            out.append(s)
    return out


def apply_length_rule(
    sessions: list[Session],
    *,
    max_prompt_tokens: int,
    rule: Literal["truncate", "drop"],
    count_tokens: Callable[[dict], int],
) -> tuple[list[Session], int]:
    """Handle sessions whose prompt outgrows the context.

    `count_tokens` maps a request body to its prompt length in tokens. `drop` removes a
    session with any over-long turn; `truncate` keeps the turns before the first over-long
    one (and drops the session if none is left). Returns the sessions and how many were affected.
    """
    out: list[Session] = []
    affected = 0
    for s in sessions:
        keep = len(s.turns)
        for i, t in enumerate(s.turns):
            if count_tokens(t.body) > max_prompt_tokens:
                keep = i
                break
        if keep == len(s.turns):
            out.append(s)
            continue
        affected += 1
        if rule == "truncate" and keep > 0:
            out.append(Session(s.id, s.task, s.scaffold, s.turns[:keep]))
    return out, affected


def schedule(
    sessions: list[Session], *, rate_per_s: float, seed: int
) -> list[tuple[float, Session]]:
    """Poisson session starts: exponential gaps with mean 1/rate, first start at the first gap."""
    rng = np.random.default_rng(seed)
    starts = np.cumsum(rng.exponential(1.0 / rate_per_s, size=len(sessions)))
    return [(float(t), s) for t, s in zip(starts, sessions, strict=True)]


def gap_sampler(mu: float, sigma: float, seed: int) -> Callable[[], float]:
    """Lognormal tool gap in seconds (mu, sigma are the parameters of the underlying normal)."""
    rng = np.random.default_rng(seed)
    return lambda: float(rng.lognormal(mu, sigma))
