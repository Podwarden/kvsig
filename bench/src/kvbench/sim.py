"""Discrete-event simulation of routed agent sessions over replicas with a prefix cache.

Every policy runs through the same event loop, the same caches, the same
timing model and the same pre-drawn tool gaps; only `policy.choose` differs.
Nothing reads the wall clock or an unseeded random source: the gap sampler
passed in is the only randomness, and it is drawn up front in session and turn
order.

Timing model per replica:
- At most `max_seqs` requests are admitted at once; the rest wait FIFO.
- Prefill is serialized first-come first-served: a request's prefill starts at
  max(admission, end of the previous prefill on that replica) and takes
  a + b * uncached tokens. So concentrating load on one replica costs TTFT.
- Decode is assumed independent per request (c seconds per output token
  whatever the batch): batched decode is memory-bound, so a larger batch barely
  slows each sequence. This is an assumption, not a measurement.
- A cached block is usable only once computed: it carries the first-token time
  of the request that inserted it, and a hit counts only leading blocks ready
  by the hitting request's prefill start.
"""

from __future__ import annotations

import heapq
from collections import OrderedDict, deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from typing import Literal

from kvbench.policies import Decision, Policy, Request
from kvbench.tokens import Tokenizer, TurnTable, block_hashes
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
    # live runs only (None in the simulator): wall time to the last token, generated tokens
    # requested, and requests already in flight on the chosen replica when this one was sent
    total_s: float | None = None
    output_tokens: int | None = None  # usage.completion_tokens, else the requested max_tokens
    output_tokens_from_usage: bool | None = None  # False: the requested value (no usage)
    load: int | None = None
    # live TOK only: routing = tokenizing the prompt (in the driver, off the event loop) plus
    # hashing and matching (`choose`); `route_us` is their sum
    tokenize_us: float | None = None
    match_us: float | None = None
    # part 3 only: cost_usd / (prompt_tokens x the serving provider's uncached prompt price), a
    # cost independent of the provider's price level (ruling R19); None if the provider is unknown
    cost_index: float | None = None
    # simulator only: tokens evicted from the replica's cache to make room for this request
    evicted_tokens: int | None = None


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
    head (as vLLM frees a request's blocks in reverse order). Each block carries
    the time it becomes usable (its inserter's first-token time).
    """

    def __init__(self, capacity_blocks: int):
        self.capacity = capacity_blocks
        self.evictions = 0  # blocks evicted so far
        self._free: OrderedDict[Hashable, None] = OrderedDict()  # unpinned, LRU first
        self._pins: dict[Hashable, int] = {}
        self._ready: dict[Hashable, float] = {}  # every present block

    def __len__(self) -> int:
        return len(self._ready)

    def hit(self, hashes: list[Hashable], at: float) -> int:
        """Number of leading blocks present and computed by time `at`."""
        n = 0
        for h in hashes:
            ready = self._ready.get(h)
            if ready is None or ready > at:
                break
            n += 1
        return n

    def acquire(self, hashes: list[Hashable], ready_at: float) -> list[Hashable]:
        """Insert or touch and pin the leading blocks that fit; return those pinned.

        A newly inserted block becomes usable at `ready_at`; a block already
        present keeps its ready time.
        """
        held: list[Hashable] = []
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
                    evicted, _ = self._free.popitem(last=False)
                    del self._ready[evicted]
                    self.evictions += 1
                self._pins[h] = 1
                self._ready[h] = ready_at
            held.append(h)
        return held

    def release(self, held: list[Hashable]) -> None:
        for h in reversed(held):
            left = self._pins[h] - 1
            if left:
                self._pins[h] = left
            else:
                del self._pins[h]
                self._free[h] = None  # most recently used


@dataclass
class _Req:
    pos: int  # position of its session in sessions_at
    session: Session
    turn: int
    arrival: float
    decision: Decision
    slot: int  # index of its record
    held: list[Hashable] = field(default_factory=list)


@dataclass
class _Replica:
    cache: PrefixCache
    running: int = 0
    prefill_free_at: float = 0.0
    queue: deque[_Req] = field(default_factory=deque)


_ARRIVE, _FINISH = 0, 1


def draw_gaps(
    sessions_at: list[tuple[float, Session]], gap: Callable[[], float]
) -> list[list[float]]:
    """Gap before each turn k >= 1, drawn in session order then turn order.

    Drawing up front, independent of the run, gives every policy the same think
    times. `out[i][k - 1]` is the gap before turn k of the i-th session.
    """
    return [[gap() for _ in sess.turns[1:]] for _, sess in sessions_at]


def simulate(
    sessions_at: list[tuple[float, Session]],
    policy: Policy,
    s: SimSettings,
    gap: Callable[[], float],
    tok: Tokenizer | None,
    table: TurnTable | None = None,
) -> list[Record]:
    """Replay sessions through `s.replicas` simulated replicas routed by `policy`.

    Records come back in arrival order. TTFT is first token minus arrival, so it
    includes admission and prefill queueing; turn k+1 arrives at turn k's finish
    plus its pre-drawn gap. Generated tokens are not cached. See the module
    docstring for the timing model.

    With `table` (a `TurnTable` for these sessions) nothing is tokenized or hashed
    here: lengths and 64-bit block hashes come from it, and `tok` may be None.
    Results equal the table-free run apart from `route_us` (up to a 64-bit hash
    collision, negligible).
    """
    if s.max_seqs <= 0:
        raise ValueError(f"max_seqs must be positive, got {s.max_seqs}")
    if table is not None and table.block != s.block:
        raise ValueError(f"table block {table.block} differs from settings block {s.block}")
    gaps = draw_gaps(sessions_at, gap)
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
        if table is not None:
            n_tokens, arr = table.get(r.session.id, r.turn)
            hashes = arr.tolist()
        else:
            assert tok is not None
            tokens = tok.prompt_tokens(r.session.turns[r.turn].body)
            n_tokens, hashes = len(tokens), block_hashes(tokens, s.block)
        prefill_start = max(now, rep.prefill_free_at)
        # as vLLM: a hit never covers the whole prompt; the last token is always computed
        hit = min(rep.cache.hit(hashes, prefill_start), max(0, n_tokens - 1) // s.block)
        cached = hit * s.block
        first = prefill_start + s.a + s.b * (n_tokens - cached)
        rep.prefill_free_at = first
        before = rep.cache.evictions
        r.held = rep.cache.acquire(hashes, ready_at=first)
        evicted = (rep.cache.evictions - before) * s.block
        rep.running += 1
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
            evicted_tokens=evicted,
        )
        push(first + s.c * output_tokens(r.session, r.turn), _FINISH, r)

    def drain(rep: _Replica, now: float) -> None:
        while rep.queue and rep.running < s.max_seqs:
            start(rep, rep.queue.popleft(), now)

    for pos, (t, sess) in enumerate(sessions_at):
        if sess.turns:
            push(t, _ARRIVE, (pos, sess, 0))

    while heap:
        now, _, kind, payload = heapq.heappop(heap)
        if kind == _ARRIVE:
            pos, sess, k = payload
            req = Request(sess.turns[k].body, sess.id, k)
            load = [rep.running + len(rep.queue) for rep in replicas]
            d = policy.choose(req, load)
            if not 0 <= d.replica < s.replicas:
                raise ValueError(f"{policy.name} chose replica {d.replica} of {s.replicas}")
            policy.served(req, d.replica)
            rep = replicas[d.replica]
            rep.queue.append(_Req(pos, sess, k, now, d, len(records)))
            records.append(None)
            drain(rep, now)
        else:
            r = payload
            rep = replicas[r.decision.replica]
            rep.cache.release(r.held)
            rep.running -= 1
            r.held = []
            if r.turn + 1 < len(r.session.turns):
                push(now + gaps[r.pos][r.turn], _ARRIVE, (r.pos, r.session, r.turn + 1))
            drain(rep, now)

    return records  # type: ignore[return-value]  # every slot is filled once its request starts
