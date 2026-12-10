"""Turn public agent trajectories into request workloads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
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


def malformed(traj: dict) -> bool:
    """True if a row lacks `trajectory_id` or `instance_id`, or cannot become a workload: a message without `role`, or no assistant reply
    after position 0 (there would be no request to send)."""
    msgs = traj.get("trajectory")
    if not isinstance(msgs, list) or "instance_id" not in traj or "trajectory_id" not in traj:
        return True
    if any(not isinstance(m, dict) or not m.get("role") for m in msgs):
        return True
    return not any(m["role"] == "assistant" for m in msgs[1:])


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


def _session_row(s: Session) -> dict:
    """A session with each message stored once: turn k is a cut position into `messages`.

    `messages` is the longest turn's prompt plus its output; `body` is the request body around
    the messages (model, tools; `messages` is a placeholder there, kept for key order). A turn
    that is not such a slice (hand-built sessions) is stored whole under `turn`.
    """
    if not s.turns:
        return {"id": s.id, "task": s.task, "scaffold": s.scaffold, "turns": []}
    longest = max(s.turns, key=lambda t: len(t.body.get("messages") or []))
    msgs = list(longest.body.get("messages") or [])
    if longest.output is not None:
        msgs.append(longest.output)
    shape = {k: (None if k == "messages" else v) for k, v in longest.body.items()}
    turns = []
    for t in s.turns:
        cut = len(t.body.get("messages") or [])
        sliced = (
            t.session == s.id
            and "messages" in t.body
            and {k: (None if k == "messages" else v) for k, v in t.body.items()} == shape
            and list(t.body.keys()) == list(shape)
            and t.body["messages"] == msgs[:cut]
        )
        if not sliced:
            turns.append({"turn": asdict(t)})
            continue
        entry: dict = {
            "index": t.index,
            "cut": cut,
            "prompt_chars": t.prompt_chars,
            "output_tokens": t.output_tokens,
        }
        if t.output is not None and cut < len(msgs) and msgs[cut] == t.output:
            entry["output_next"] = True  # the output is messages[cut]
        else:
            entry["output"] = t.output
        turns.append(entry)
    return {
        "id": s.id,
        "task": s.task,
        "scaffold": s.scaffold,
        "messages": msgs,
        "body": shape,
        "turns": turns,
    }


def _session_from_row(row: dict) -> Session:
    if "messages" not in row:  # the earlier layout: every turn body written out in full
        turns = tuple(Turn(**t.get("turn", t)) for t in row["turns"])
        return Session(row["id"], row["task"], row["scaffold"], turns)
    msgs, shape = row["messages"], row["body"]
    out = []
    for e in row["turns"]:
        if "turn" in e:
            out.append(Turn(**e["turn"]))
            continue
        cut = e["cut"]
        body = {k: (msgs[:cut] if k == "messages" else v) for k, v in shape.items()}
        output = msgs[cut] if e.get("output_next") else e.get("output")
        out.append(Turn(row["id"], e["index"], body, e["prompt_chars"], e["output_tokens"], output))
    return Session(row["id"], row["task"], row["scaffold"], tuple(out))


def write_workload(path: Path, sessions: list[Session]) -> None:
    """One session per line, each message once (see `_session_row`); size is linear in messages."""
    with path.open("w") as f:
        for s in sessions:
            f.write(json.dumps(_session_row(s)) + "\n")


def read_workload(path: Path) -> list[Session]:
    """The sessions `write_workload` wrote; turn bodies are slices of one message list."""
    out = []
    with path.open() as f:
        for line in f:
            if line.strip():
                out.append(_session_from_row(json.loads(line)))
    return out


def workload_sha256(path: Path) -> str:
    """SHA-256 of the workload file's bytes, as hex: published so a reader can check that every
    result was run on the workload that was built, and that it was not swapped afterwards."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
