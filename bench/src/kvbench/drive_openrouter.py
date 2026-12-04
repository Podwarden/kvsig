"""Part 3 driver: one large open model served by several OpenRouter providers.

Each provider is a replica with its own prompt cache. Four arms replay the same sessions on
the same schedule and the same pre-drawn gaps (the scheduler is `drive_vllm.drive_sessions`):

- RR-P: round-robin over providers, each request pinned with
  `provider: {"order": [p], "allow_fallbacks": false}`.
- KC-P: the kvsig conversation-id policy (KC) over providers, pinned the same way.
- OR: OpenRouter's own routing: no `provider`, no `session_id`.
- OR-K: as OR, plus `session_id` = the kvsig `conv` of the request.

`conv` (OR-K, and KC-P's routing) is computed with `kvsig.canonicalize("openai.chat")` and
`kvsig.ids` under `kvsig.TEST_KEY` (the benchmark key) on the SALTED body, i.e. the body as
sent; never the dataset session id.

Salting: the replay reuses public trajectories, so their prefixes may already sit in a
provider's cache from someone else. `salt` prepends `[arm <nonce>] ` to the system message;
one random nonce per arm, the same for every session of that arm, so within an arm sessions
still share their head, while no arm can warm another's cache.

Spend: `GET <base>/key` (`data.usage`, USD) is read at the start (baseline), at each session's
first turn and at least every `key_interval_s` while turns start. When spend since the baseline,
or the sum of the costs the responses reported (whichever is larger), reaches `stop_usd`, no
new turn starts (in-flight ones finish and are kept) and the arm is marked stopped. If the key
endpoint cannot be read the run stops too: it never continues blind.

The API key is only ever the Authorization header of the client; errors are recorded by
exception type name only.
"""

from __future__ import annotations

import asyncio
import copy
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx
import kvsig
from kvsig import canonicalize, ids

from kvbench.drive_vllm import DEFAULT_TIMEOUT_S, Outcome, _stream_request, drive_sessions
from kvbench.policies import Decision, Request, make
from kvbench.sim import Record, draw_gaps
from kvbench.workload import Session, gap_sampler

PART = "part3"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_STOP_USD = 45.0
MAX_STOP_USD = 50.0
KEY_INTERVAL_S = 30.0
ARMS = ("RR-P", "KC-P", "OR", "OR-K")
Arm = Literal["RR-P", "KC-P", "OR", "OR-K"]
HEAD_ROLES = ("system", "developer")


class KeyReadError(RuntimeError):
    """The key endpoint could not be read (message carries no secret)."""


def salt(body: dict, nonce: str) -> dict:
    """A copy of `body` whose first system message text starts with `[arm <nonce>] `."""
    out = copy.deepcopy(body)
    prefix = f"[arm {nonce}] "
    msgs = out.setdefault("messages", [])
    for m in msgs:
        if m.get("role") != "system":
            continue
        c = m.get("content")
        if isinstance(c, str):
            m["content"] = prefix + c
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") == "text":
                    part["text"] = prefix + part.get("text", "")
                    break
            else:
                c.insert(0, {"type": "text", "text": prefix})
        else:
            m["content"] = prefix
        return out
    msgs.insert(0, {"role": "system", "content": prefix})
    return out


def _chars(x: Any) -> int:
    return len(json.dumps(x))


@dataclass(frozen=True)
class TurnInfo:
    conv: str | None
    head: str
    nodes: tuple[str, ...]
    head_chars: int
    cum_chars: tuple[int, ...]  # characters of the first i+1 body messages

    @property
    def total_chars(self) -> int:
        return self.head_chars + (self.cum_chars[-1] if self.cum_chars else 0)


def turn_info(body: dict, key: kvsig.Key) -> TurnInfo | None:
    """Ids and character sizes of a (salted) body; None if kvsig finds no ids in it."""
    canon = canonicalize(body, "openai.chat")
    if canon is None:
        return None
    got = ids(canon, key)
    msgs = body.get("messages") or []
    head = [m for m in msgs if m.get("role") in HEAD_ROLES]
    rest = [m for m in msgs if m.get("role") not in HEAD_ROLES]
    head_chars = sum(_chars(m) for m in head) + _chars(body.get("tools") or [])
    cum, run = [], 0
    for m in rest:
        run += _chars(m)
        cum.append(run)
    if len(cum) != len(got.nodes):  # misaligned: no safe prefix arithmetic
        return TurnInfo(got.conv, got.head, (), head_chars, tuple(cum))
    return TurnInfo(got.conv, got.head, tuple(got.nodes), head_chars, tuple(cum))


def _norm(name: str) -> str:
    return "".join(c for c in name.lower() if c.isalnum())


def provider_index(name: str | None, providers: list[str]) -> int:
    """Index of the provider in cfg order (case and punctuation ignored); -1 if unknown."""
    if not name:
        return -1
    want = _norm(name)
    for i, p in enumerate(providers):
        if _norm(p) == want:
            return i
    return -1


async def fetch_usage(client: httpx.AsyncClient, base_url: str) -> float:
    """`data.usage` (USD) of the key the client authenticates with."""
    try:
        resp = await client.get(f"{base_url}/key", timeout=30.0)
        if resp.status_code != 200:
            raise KeyReadError(f"HTTP {resp.status_code}")
        usage = resp.json()["data"]["usage"]
        if isinstance(usage, bool) or not isinstance(usage, int | float):
            raise KeyReadError("usage is not a number")
        return float(usage)
    except KeyReadError:
        raise
    except Exception as exc:  # noqa: BLE001 - type name only: nothing from the request is echoed
        raise KeyReadError(type(exc).__name__) from None


class Budget:
    """Spend since the baseline, with the stop rule."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        stop_usd: float,
        interval_s: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client, self.base_url = client, base_url
        self.stop_usd, self.interval_s, self.clock = stop_usd, interval_s, clock
        self.baseline: float | None = None
        self.last_usage: float | None = None
        self.reported = 0.0  # sum of costs the responses reported
        self.stopped = False
        self.reason: str | None = None
        self._last = float("-inf")
        self._lock = asyncio.Lock()

    def spend(self) -> float:
        key = 0.0 if self.last_usage is None else self.last_usage - (self.baseline or 0.0)
        return max(key, self.reported)

    def _stop(self, reason: str) -> None:
        if not self.stopped:
            self.stopped, self.reason = True, reason

    def _judge(self) -> None:
        if self.spend() >= self.stop_usd:
            self._stop("budget")

    async def _refresh(self) -> None:
        try:
            self.last_usage = await fetch_usage(self.client, self.base_url)
        except KeyReadError:
            self._stop("key_error")
            return
        self._last = self.clock()
        if self.baseline is not None:
            self._judge()

    async def start(self, baseline: float | None) -> None:
        """Read the key; the baseline is `baseline` if given, else this first reading."""
        await self._refresh()
        if self.last_usage is not None:
            self.baseline = self.last_usage if baseline is None else baseline
            self._judge()

    def add_cost(self, cost: float | None) -> None:
        if cost:
            self.reported += cost
            self._judge()

    async def gate(self, sess: Session, k: int) -> bool:
        if self.stopped:
            return False
        async with self._lock:
            if not self.stopped and (k == 0 or self.clock() - self._last >= self.interval_s):
                await self._refresh()
        return not self.stopped


class _Pass:
    """OR arms: no routing decision; one pseudo replica keeps the scheduler happy."""

    name = "OR"

    def choose(self, req: Request, load) -> Decision:
        return Decision(0, "policy", 0.0)

    def served(self, req: Request, replica: int) -> None:
        pass

    def reset(self) -> None:
        pass


def _salted(sessions_at: list[tuple[float, Session]], nonce: str):
    out = []
    for start, s in sessions_at:
        turns = tuple(replace(t, body=salt(t.body, nonce)) for t in s.turns)
        out.append((start, replace(s, turns=turns)))
    return out


def _fill_predicted(records: list[Record], infos: dict[tuple[str, int], TurnInfo | None]) -> None:
    """`predicted_tokens`: longest exact prefix shared with an earlier served turn of this arm.

    Prefix = head equal, then `nodes[i]` equal; its share of the body's characters times the
    provider's `prompt_tokens`, rounded down. Earlier = earlier in send order; errored turns
    neither get a prediction nor count as earlier.
    """
    heads: set[str] = set()
    nodes: set[tuple[str, str]] = set()
    for r in records:
        info = infos.get((r.session, r.turn))
        if r.error is not None or info is None or not info.total_chars:
            continue
        prefix = 0
        if info.head in heads:
            prefix = info.head_chars
            for i in range(len(info.nodes) - 1, -1, -1):
                if (info.head, info.nodes[i]) in nodes:
                    prefix += info.cum_chars[i]
                    break
        r.predicted_tokens = prefix * r.prompt_tokens // info.total_chars
        heads.add(info.head)
        nodes.update((info.head, n) for n in info.nodes)


async def run_openrouter(
    arm: Arm,
    sessions_at: list[tuple[float, Session]],
    cfg: dict,
    *,
    api_key: str,
    stop_usd: float = DEFAULT_STOP_USD,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    key_interval_s: float = KEY_INTERVAL_S,
    baseline: float | None = None,
    nonce: str | None = None,
    meta: dict | None = None,
    count_tokens: Callable[[dict], int] | None = None,
    gaps: list[list[float]] | None = None,
) -> list[Record]:
    """One arm over the providers; every record is kept, including failures.

    `meta` (a dict you pass in) is filled with the setting: providers, model, nonce,
    stopped_by_budget, stop_reason, spend_before, spend_after, provider_mismatches.
    `baseline` is the key usage the budget counts from; pass the same value to every arm to
    make `stop_usd` cover the whole run (default: the usage read at this arm's start).
    """
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}")
    if not 0 < stop_usd <= MAX_STOP_USD:
        raise ValueError(f"stop_usd must be in (0, {MAX_STOP_USD}]")
    model = cfg["part3"]["model"]
    providers = list(cfg["part3"]["providers"])
    if not model or not providers:
        raise ValueError("cfg part3.model and part3.providers must be set")
    meta = meta if meta is not None else {}
    nonce = nonce or secrets.token_hex(8)
    base_url = base_url.rstrip("/")
    pinned = arm in ("RR-P", "KC-P")
    key = kvsig.TEST_KEY
    if gaps is None:
        gaps = draw_gaps(
            sessions_at, gap_sampler(cfg["gap"]["mu"], cfg["gap"]["sigma"], cfg["seed"])
        )
    salted = _salted(sessions_at, nonce)
    infos: dict[tuple[str, int], TurnInfo | None] = {}
    by_body: dict[int, TurnInfo | None] = {}
    for _, s in salted:
        for t in s.turns:
            info = turn_info(t.body, key)
            infos[(s.id, t.index)] = by_body[id(t.body)] = info

    if pinned:
        policy = make(
            "RR" if arm == "RR-P" else "KC",
            len(providers),
            guard=cfg["committed"]["guard"],
            key=key,
        )
        n_replicas = len(providers)
    else:
        policy, n_replicas = _Pass(), 1
    policy.name = arm

    meta.update(
        arm=arm,
        providers=providers,
        model=model,
        nonce=nonce,
        stop_usd=stop_usd,
        stopped_by_budget=False,
        stop_reason=None,
        spend_before=None,
        spend_after=None,
        provider_mismatches=0,
    )
    client = httpx.AsyncClient(
        trust_env=False,  # env proxies must not reroute benchmark traffic
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=httpx.Timeout(None, connect=30.0),
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=64),
    )
    budget = Budget(client, base_url, stop_usd, key_interval_s)
    try:
        await budget.start(baseline)
        meta["spend_before"] = budget.baseline
        records: list[Record] = []
        if not budget.stopped:
            policy.reset()

            async def send(body: dict, replica: int) -> Outcome:
                payload = {
                    **body,
                    "model": model,
                    "max_tokens": 1,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "usage": {"include": True},
                    "temperature": 0,
                }
                if pinned:
                    payload["provider"] = {"order": [providers[replica]], "allow_fallbacks": False}
                elif arm == "OR-K":
                    info = by_body.get(id(body))
                    if info is None or info.conv is None:
                        return Outcome(error="no_conv", replica=-1)
                    payload["session_id"] = info.conv
                try:
                    async with asyncio.timeout(timeout_s):
                        out = await _stream_request(
                            client, f"{base_url}/chat/completions", payload, time.monotonic
                        )
                except Exception as exc:  # noqa: BLE001 - a failed request is a record
                    out = Outcome(error=type(exc).__name__)
                seen = provider_index(out.provider, providers)
                if pinned:
                    out.replica = replica
                    if out.error is None and out.provider and seen != replica:
                        out.error = "provider_mismatch"
                        meta["provider_mismatches"] += 1
                else:
                    out.replica = seen
                budget.add_cost(out.cost_usd)
                return out

            records = await drive_sessions(
                salted,
                gaps,
                policy,
                n_replicas,
                send,
                count_tokens=count_tokens or (lambda b: _chars(b) // 4),
                max_prompt_tokens=cfg["max_prompt_tokens"],
                part=PART,
                gate=budget.gate,
            )
            _fill_predicted(records, infos)
        try:
            budget.last_usage = await fetch_usage(client, base_url)
            meta["spend_after"] = budget.last_usage
        except KeyReadError:
            budget._stop("key_error")
        meta["stopped_by_budget"] = budget.stopped
        meta["stop_reason"] = budget.reason
        return records
    finally:
        await client.aclose()


def dry_run_estimate(
    records: list[Record],
    sessions_planned: int,
    *,
    stop_usd: float = DEFAULT_STOP_USD,
    arms: int = len(ARMS),
) -> dict:
    """Cost per turn and the projected totals from a dry run's records.

    `sessions_fit_under_stop`: sessions per arm such that `arms` arms stay under `stop_usd`.
    """
    costs = [r.cost_usd for r in records if r.cost_usd is not None]
    sessions = {r.session for r in records}
    est: dict = {
        "cost_per_turn": None,
        "turns_per_session": None,
        "projected_total_per_arm": None,
        "projected_total_all_arms": None,
        "sessions_planned": sessions_planned,
        "sessions_fit_under_stop": None,
        "stop_usd": stop_usd,
    }
    if not costs or not sessions:
        return est
    per_turn = sum(costs) / len(costs)
    turns = len(records) / len(sessions)
    per_session = per_turn * turns
    est.update(
        cost_per_turn=per_turn,
        turns_per_session=turns,
        projected_total_per_arm=per_session * sessions_planned,
        projected_total_all_arms=per_session * sessions_planned * arms,
        sessions_fit_under_stop=int(stop_usd / (per_session * arms)) if per_session else None,
    )
    return est
