"""Routing policies shared by the simulator and both live drivers.

Every affinity policy (HDR, KC, KP, TOK) sees the same load vector and passes
through the same overload guard; they differ only in the signal they derive
their preferred replica from.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import kvsig
from kvsig import canonicalize, ids

from kvbench.tokens import Tokenizer, block_hashes

Reason = Literal["policy", "overload", "no_ids"]
Name = Literal["RR", "LL", "HDR", "KC", "KP", "TOK"]


@dataclass
class Request:
    body: dict
    session: str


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


def guarded(preferred: int, load: Sequence[int], guard: float) -> tuple[int, Reason]:
    """The one overload rule every affinity policy goes through."""
    mean = sum(load) / len(load)
    if load[preferred] > guard * max(1, mean):
        return least_loaded(load), "overload"
    return preferred, "policy"


def _micros(t0: int) -> float:
    return (time.perf_counter_ns() - t0) / 1000


class _Base:
    name = ""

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

    def _prefer(self, req: Request, load: Sequence[int]) -> int | None:
        """Preferred replica, or None when the policy has no signal for it."""
        raise NotImplementedError

    def choose(self, req: Request, load: Sequence[int]) -> Decision:
        t0 = time.perf_counter_ns()
        preferred = self._prefer(req, load)
        if preferred is None:
            return Decision(least_loaded(load), "no_ids", _micros(t0))
        replica, reason = guarded(preferred, load, self.guard)
        return Decision(replica, reason, _micros(t0))


class Header(_Affinity):
    """Rendezvous hash of the session id a client would send as a header."""

    name = "HDR"

    def _prefer(self, req: Request, load: Sequence[int]) -> int | None:
        return rendezvous(req.session, self.n)


class _KvsigPolicy(_Affinity):
    def _ids(self, req: Request):
        try:
            canon = canonicalize(req.body, "openai.chat")
            return None if canon is None else ids(canon, self.key)
        except Exception:  # noqa: BLE001 - a router never fails on a bad body
            return None


class KvsigConv(_KvsigPolicy):
    """Rendezvous hash of the content-derived conversation id."""

    name = "KC"

    def _prefer(self, req: Request, load: Sequence[int]) -> int | None:
        got = self._ids(req)
        if got is None or got.conv is None:
            return None
        return rendezvous(got.conv, self.n)


class KvsigPrefix(_KvsigPolicy):
    """Replica that last received the longest exact prefix; else KC."""

    name = "KP"

    def __init__(self, n: int, guard: float, key: kvsig.Key):
        super().__init__(n, guard, key)
        self._owner: dict[str, int] = {}

    def _prefer(self, req: Request, load: Sequence[int]) -> int | None:
        got = self._ids(req)
        if got is None or got.conv is None:
            return None
        for node in reversed(got.nodes):
            if node in self._owner:
                return self._owner[node]
        return rendezvous(got.conv, self.n)

    def served(self, req: Request, replica: int) -> None:
        got = self._ids(req)
        if got is None:
            return
        for node in got.nodes:
            self._owner[node] = replica

    def reset(self) -> None:
        self._owner.clear()


class TokenPrefix(_Affinity):
    """Replica that last received the longest block-hash prefix; else LL."""

    name = "TOK"

    def __init__(self, n: int, guard: float, key: kvsig.Key, tokenizer: Tokenizer):
        super().__init__(n, guard, key)
        self.tokenizer = tokenizer
        self._owner: dict[bytes, int] = {}

    def _blocks(self, req: Request) -> list[bytes]:
        try:
            return block_hashes(self.tokenizer.prompt_tokens(req.body))
        except Exception:  # noqa: BLE001 - a router never fails on a bad body
            return []

    def choose(self, req: Request, load: Sequence[int]) -> Decision:
        t0 = time.perf_counter_ns()
        preferred = None
        for h in reversed(self._blocks(req)):
            if h in self._owner:
                preferred = self._owner[h]
                break
        if preferred is None:
            return Decision(least_loaded(load), "policy", _micros(t0))
        replica, reason = guarded(preferred, load, self.guard)
        return Decision(replica, reason, _micros(t0))

    def served(self, req: Request, replica: int) -> None:
        for h in self._blocks(req):
            self._owner[h] = replica

    def reset(self) -> None:
        self._owner.clear()


def make(
    name: Name,
    n_replicas: int,
    *,
    guard: float,
    key: kvsig.Key,
    tokenizer: Tokenizer | None = None,
) -> Policy:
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
        if tokenizer is None:
            raise ValueError("TOK policy requires a tokenizer")
        return TokenPrefix(n_replicas, guard, key, tokenizer)
    raise ValueError(f"unknown policy {name!r}")
