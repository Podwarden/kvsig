"""Discrete-event simulation of routed agent sessions over replicas with a prefix cache.

Every policy runs through the same event loop, the same caches and the same
timing model; only `policy.choose` differs. Nothing reads the wall clock or an
unseeded random source: the tool gap sampler passed in is the only randomness.
"""

from __future__ import annotations

import heapq
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from kvbench.policies import Decision, Policy, Request
from kvbench.tokens import Tokenizer, block_hashes
from kvbench.workload import Session


@dataclass
class Record:
    part: str
    policy: str
    session: str
    turn: int
    replica: int
    prompt_tokens: int
    cached_tokens: int | None
    ttft_s: float | None
    reason: str
    route_us: float
    error: str | None
    cost_usd: float | None = None
    predicted_tokens: int | None = None


@dataclass
class SimSettings:
    replicas: int
    cache_tokens: int
    max_seqs: int
    a: float
    b: float
    c: float
    output: Literal["fixed", "real"]
    fixed_output_tokens: int
    block: int = 16


class PrefixCache:
    """Block cache keyed by chained block hash; LRU eviction over unpinned blocks.

    A block is pinned while a running request references it. Released blocks go
    to the most-recent end tail-first, so a prompt's tail is evicted before its
    head (as vLLM frees a request's blocks in reverse order).
    """

    def __init__(self, capacity_blocks: int):
        self.capacity = capacity_blocks
        self._free: OrderedDict[bytes, None] = OrderedDict()  # unpinned, LRU first
        self._pins: dict[bytes, int] = {}

    def __len__(self) -> int:
        return len(self._free) + len(self._pins)

    def _has(self, h: bytes) -> bool:
        return h in self._pins or h in self._free

    def hit(self, hashes: list[bytes]) -> int:
        """Number of leading blocks present."""
        n = 0
        for h in hashes:
            if not self._has(h):
                break
            n += 1
        return n

    def acquire(self, hashes: list[bytes]) -> list[bytes]:
        """Insert or touch and pin the leading blocks that fit; return those pinned."""
        held: list[bytes] = []
        for h in hashes:
            if h in self._pins:
                self._pins[h] += 1
            elif h in self._free:
                del self._free[h]
                self._pins[h] = 1
            else:
                if len(self) >= self.capacity:
                    if not self._free:
                        break  # everything else is pinned: skip the rest of the prompt
                    self._free.popitem(last=False)
                self._pins[h] = 1
            held.append(h)
        return held

    def release(self, held: list[bytes]) -> None:
        for h in reversed(held):
            left = self._pins[h] - 1
            if left:
                self._pins[h] = left
            else:
                del self._pins[h]
                self._free[h] = None  # most recently used


@dataclass
class _Req:
    session: Session
    turn: int
    arrival: float
    decision: Decision
    slot: int  # index of its record
    held: list[bytes] = field(default_factory=list)


@dataclass
class _Replica:
    cache: PrefixCache
    running: int = 0
    queue: deque[_Req] = field(default_factory=deque)


_ARRIVE, _FINISH = 0, 1


def simulate(
    sessions_at: list[tuple[float, Session]],
    policy: Policy,
    s: SimSettings,
    gap: Callable[[], float],
    tok: Tokenizer,
) -> list[Record]:
    """Replay sessions through `s.replicas` simulated replicas routed by `policy`.

    Records come back in arrival order. TTFT includes queueing; prefill costs
    a + b * uncached tokens, decode c * output tokens; turn k+1 arrives at turn
    k's finish plus `gap()`. Generated tokens are not cached.
    """
    policy.reset()
    replicas = [_Replica(PrefixCache(s.cache_tokens // s.block)) for _ in range(s.replicas)]
    records: list[Record | None] = []
    heap: list[tuple[float, int, int, object]] = []
    seq = 0

    def push(t: float, kind: int, payload: object) -> None:
        nonlocal seq
        heapq.heappush(heap, (t, seq, kind, payload))
        seq += 1

    def output_tokens(sess: Session, k: int) -> int:
        if s.output == "fixed":
            return s.fixed_output_tokens
        return sess.turns[k].output_tokens

    def start(rep: _Replica, r: _Req, now: float) -> None:
        # each turn is tokenized and hashed exactly once (a turn starts once); the
        # hashes live only on the running request, so memory stays bounded
        tokens = tok.prompt_tokens(r.session.turns[r.turn].body)
        n_tokens, hashes = len(tokens), block_hashes(tokens, s.block)
        # as vLLM: a hit never covers the whole prompt; the last token is always computed
        hit = min(rep.cache.hit(hashes), max(0, n_tokens - 1) // s.block)
        cached = hit * s.block
        r.held = rep.cache.acquire(hashes)
        rep.running += 1
        first = now + s.a + s.b * (n_tokens - cached)
        d = r.decision
        records[r.slot] = Record(
            part="sim",
            policy=policy.name,
            session=r.session.id,
            turn=r.turn,
            replica=d.replica,
            prompt_tokens=n_tokens,
            cached_tokens=cached,
            ttft_s=first - r.arrival,
            reason=d.reason,
            route_us=d.route_us,
            error=None,
        )
        push(first + s.c * output_tokens(r.session, r.turn), _FINISH, r)

    def drain(rep: _Replica, now: float) -> None:
        while rep.queue and rep.running < s.max_seqs:
            start(rep, rep.queue.popleft(), now)

    for t, sess in sessions_at:
        if sess.turns:
            push(t, _ARRIVE, (sess, 0))

    while heap:
        now, _, kind, payload = heapq.heappop(heap)
        if kind == _ARRIVE:
            sess, k = payload
            req = Request(sess.turns[k].body, sess.id)
            load = [rep.running + len(rep.queue) for rep in replicas]
            d = policy.choose(req, load)
            if not 0 <= d.replica < s.replicas:
                raise ValueError(f"{policy.name} chose replica {d.replica} of {s.replicas}")
            policy.served(req, d.replica)
            rep = replicas[d.replica]
            rep.queue.append(_Req(sess, k, now, d, len(records)))
            records.append(None)
            drain(rep, now)
        else:
            r = payload
            rep = replicas[r.decision.replica]
            rep.cache.release(r.held)
            rep.running -= 1
            r.held = []
            if r.turn + 1 < len(r.session.turns):
                push(now + gap(), _ARRIVE, (r.session, r.turn + 1))
            drain(rep, now)

    return records  # type: ignore[return-value]  # every slot is filled once its request starts
