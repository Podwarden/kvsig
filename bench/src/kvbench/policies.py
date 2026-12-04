"""Routing policies shared by the simulator and both live drivers.

Every affinity policy (HDR, KC, KP, TOK) sees the same load vector and passes
through the same overload guard; they differ only in the signal they derive
their preferred replica from.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import kvsig
from kvsig import canonicalize, ids

from kvbench.tokens import Tokenizer, TurnTable, block_hashes

Reason = Literal["policy", "miss", "overload", "no_ids", "no_tokens"]
log = logging.getLogger(__name__)
Name = Literal["RR", "LL", "HDR", "KC", "KP", "TOK"]

# TOK routes to the longest-match replica only when the match covers at least this share of the
# request's full blocks, else by least-loaded ("miss"), like SGLang's cache-aware router
# (ruling R20). A documented constant, not a config value: config v1 was frozen before it.
TOK_MIN_MATCH = 0.5


@dataclass
class Request:
    body: dict
    session: str
    turn: int | None = None  # index in its session; lets TOK look up a precomputed table
    # the prompt's tokens when the caller already has them (live drivers tokenize once, off the
    # event loop); TOK then hashes these instead of tokenizing again
    tokens: list[int] | None = None


@dataclass
class Decision:
    replica: int
    reason: Reason
    route_us: float


class Policy(Protocol):
    name: str

    def choose(self, req: Request, load: Sequence[int]) -> Decision: ...

    def served(self, req: Request, replica: int) -> None: ...

    def reset(self) -> None: ...


def least_loaded(load: Sequence[int]) -> int:
    """Index of the minimum load, lowest index on ties."""
    return min(range(len(load)), key=lambda i: (load[i], i))


def rendezvous(ident: str, n: int) -> int:
    """Highest-random-weight hashing; deterministic across runs."""
    raw = ident.encode()

    def weight(i: int) -> int:
        digest = hashlib.blake2b(raw + i.to_bytes(2, "little")).digest()
        return int.from_bytes(digest[:8], "big")

    return max(range(n), key=weight)


def guarded(
    preferred: int, load: Sequence[int], guard: float, reason: Reason = "policy"
) -> tuple[int, Reason]:
    """The one overload rule every affinity policy goes through."""
    mean = sum(load) / len(load)
    if load[preferred] > guard * max(1, mean):
        return least_loaded(load), "overload"
    return preferred, reason


def _micros(t0: int) -> float:
    return (time.perf_counter_ns() - t0) / 1000


class _Base:
    name = ""
    uses_tokens = False  # True: routing needs the prompt's tokens (live time includes tokenizing)

    def __init__(self, n: int):
        self.n = n

    def served(self, req: Request, replica: int) -> None:
        pass

    def reset(self) -> None:
        pass


class RoundRobin(_Base):
    name = "RR"

    def __init__(self, n: int):
        super().__init__(n)
        self._next = 0

    def choose(self, req: Request, load: Sequence[int]) -> Decision:
        t0 = time.perf_counter_ns()
        replica = self._next % self.n
        self._next += 1
        return Decision(replica, "policy", _micros(t0))

    def reset(self) -> None:
        self._next = 0


class LeastLoaded(_Base):
    name = "LL"

    def choose(self, req: Request, load: Sequence[int]) -> Decision:
        t0 = time.perf_counter_ns()
        return Decision(least_loaded(load), "policy", _micros(t0))


class _Affinity(_Base):
    def __init__(self, n: int, guard: float, key: kvsig.Key):
        super().__init__(n)
        self.guard = guard
        self.key = key

    def _prefer(self, req: Request, load: Sequence[int]) -> tuple[int, Reason] | None:
        """(preferred replica, reason if kept), or None when there are no ids."""
        raise NotImplementedError

    def choose(self, req: Request, load: Sequence[int]) -> Decision:
        t0 = time.perf_counter_ns()
        preferred = self._prefer(req, load)
        if preferred is None:
            return Decision(least_loaded(load), "no_ids", _micros(t0))
        replica, reason = guarded(preferred[0], load, self.guard, preferred[1])
        return Decision(replica, reason, _micros(t0))


class Header(_Affinity):
    """Rendezvous hash of the session id a client would send as a header."""

    name = "HDR"

    def _prefer(self, req: Request, load: Sequence[int]) -> tuple[int, Reason] | None:
        return rendezvous(req.session, self.n), "policy"


class _KvsigPolicy(_Affinity):
    _last: tuple[Request, object] | None = None

    def _ids(self, req: Request):
        """Ids of the request; `served` reuses what `choose` computed for the same request."""
        if self._last is not None and self._last[0] is req:
            return self._last[1]
        # canonicalize fails open (None) for bodies without ids; real errors raise.
        canon = canonicalize(req.body, "openai.chat")
        got = None if canon is None else ids(canon, self.key)
        self._last = (req, got)
        return got


class KvsigConv(_KvsigPolicy):
    """Rendezvous hash of the content-derived conversation id."""

    name = "KC"

    def _prefer(self, req: Request, load: Sequence[int]) -> tuple[int, Reason] | None:
        got = self._ids(req)
        if got is None or got.conv is None:
            return None
        return rendezvous(got.conv, self.n), "policy"


class KvsigPrefix(_KvsigPolicy):
    """Replica that last received the longest exact prefix; else KC."""

    name = "KP"

    def __init__(self, n: int, guard: float, key: kvsig.Key):
        super().__init__(n, guard, key)
        self._owner: dict[str, int] = {}

    def _prefer(self, req: Request, load: Sequence[int]) -> tuple[int, Reason] | None:
        got = self._ids(req)
        if got is None or got.conv is None:
            return None
        for node in reversed(got.nodes):
            if node in self._owner:
                return self._owner[node], "policy"
        return rendezvous(got.conv, self.n), "miss"

    def served(self, req: Request, replica: int) -> None:
        got = self._ids(req)
        if got is None:
            return
        for node in got.nodes:
            self._owner[node] = replica

    def reset(self) -> None:
        self._owner.clear()
        self._last = None


class TokenPrefix(_Affinity):
    """Token-prefix routing (SGLang-style, from router history).

    The replica that last received the longest block-hash prefix of the prompt, if that match
    covers at least `TOK_MIN_MATCH` of the prompt's full blocks; else LL ("miss").
    """

    name = "TOK"
    uses_tokens = True

    def __init__(
        self,
        n: int,
        guard: float,
        key: kvsig.Key,
        tokenizer: Tokenizer | None,
        table: TurnTable | None = None,
    ):
        super().__init__(n, guard, key)
        self.tokenizer = tokenizer
        self.table = table  # when set, block hashes come from it and nothing is tokenized
        self._owner: dict = {}
        self._warned: set[str] = set()
        self._last: tuple[Request, list | None] | None = None

    def _blocks(self, req: Request) -> list | None:
        """Block hashes of the prompt; None (logged once per type) if tokenizing fails.

        `served` reuses what `choose` computed for the same request object.
        """
        if self._last is not None and self._last[0] is req:
            return self._last[1]
        blocks = self._compute_blocks(req)
        self._last = (req, blocks)
        return blocks

    def _compute_blocks(self, req: Request) -> list | None:
        if self.table is not None and req.turn is not None:
            return self.table.get(req.session, req.turn)[1].tolist()
        if req.tokens is not None:
            return block_hashes(req.tokens)
        try:
            assert self.tokenizer is not None
            return block_hashes(self.tokenizer.prompt_tokens(req.body))
        except Exception as exc:  # noqa: BLE001 - one odd body must not abort a run
            kind = type(exc).__name__
            if kind not in self._warned:
                self._warned.add(kind)
                log.warning("TOK tokenization failed (%s); routing by LL: %s", kind, exc)
            return None

    def choose(self, req: Request, load: Sequence[int]) -> Decision:
        t0 = time.perf_counter_ns()
        blocks = self._blocks(req)
        if blocks is None:
            return Decision(least_loaded(load), "no_tokens", _micros(t0))
        for i in range(len(blocks) - 1, -1, -1):
            h = blocks[i]
            if h in self._owner:
                if i + 1 < TOK_MIN_MATCH * len(blocks):
                    break  # the longest match is too short to be worth following
                replica, reason = guarded(self._owner[h], load, self.guard)
                return Decision(replica, reason, _micros(t0))
        return Decision(least_loaded(load), "miss", _micros(t0))

    def served(self, req: Request, replica: int) -> None:
        for h in self._blocks(req) or []:
            self._owner[h] = replica

    def reset(self) -> None:
        self._owner.clear()
        self._last = None


def make(
    name: Name,
    n_replicas: int,
    *,
    guard: float,
    key: kvsig.Key,
    tokenizer: Tokenizer | None = None,
    token_table: TurnTable | None = None,
) -> Policy:
    if not isinstance(key, kvsig.Key):
        raise TypeError(f"key must be a kvsig.Key, got {type(key).__name__}")
    if name == "RR":
        return RoundRobin(n_replicas)
    if name == "LL":
        return LeastLoaded(n_replicas)
    if name == "HDR":
        return Header(n_replicas, guard, key)
    if name == "KC":
        return KvsigConv(n_replicas, guard, key)
    if name == "KP":
        return KvsigPrefix(n_replicas, guard, key)
    if name == "TOK":
        if tokenizer is None and token_table is None:
            raise ValueError("TOK policy requires a tokenizer or a token table")
        return TokenPrefix(n_replicas, guard, key, tokenizer, token_table)
    raise ValueError(f"unknown policy {name!r}")
