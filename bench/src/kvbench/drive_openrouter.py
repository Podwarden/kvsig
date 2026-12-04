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

Concurrency (ruling R17): the arms run at the same time on the same schedule, sharing ONE
`Budget` (one baseline, one sum of reported costs, one stop flag), so a budget stop truncates
every arm at the same point. See `run_arms`; `run_openrouter` runs a single arm.

Spend: `GET <base>/key` (`data.usage`, USD) is read once at the start (baseline) and then by a
background task every `key_interval_s` (at most 10 s), plus at once whenever a response arrives
without `usage.cost`. `Budget.gate` never waits on the network: it decides from the latest
reading and the sum of reported costs. When spend since the baseline, or that sum (whichever
is larger), reaches `stop_usd`, no new turn starts (in-flight ones finish and are kept), pending
sleeps are woken and the sessions end. If the key endpoint cannot be read the run stops too:
it never continues blind. A failed closing read is recorded as `spend_after_error` only.

Prices (ruling R19): providers charge different prices for the same tokens, so a raw cost
comparison between arms would partly measure the price mix. At run start, before anything is
sent, `fetch_prices` reads every configured provider's uncached prompt price and cache-read
price for the model from OpenRouter's model-endpoints API; they go into every arm's meta as
`prices`, and the run refuses to start if any provider's prompt price cannot be read. Each
record gets `cost_index` = cost_usd / (prompt_tokens x the serving provider's prompt price):
1.0 is "billed as if nothing was cached", whatever the provider's price level.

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
KEY_INTERVAL_S = 10.0
ARMS = ("RR-P", "KC-P", "OR", "OR-K")
Arm = Literal["RR-P", "KC-P", "OR", "OR-K"]
HEAD_ROLES = ("system", "developer")


class KeyReadError(RuntimeError):
    """The key endpoint could not be read (message carries no secret)."""


class PriceReadError(RuntimeError):
    """Provider prices for the model could not be read: the run must not start."""


def salt(body: dict, nonce: str) -> dict:
    """A copy of `body` with `[arm <nonce>] ` at the very start of the prompt.

    If the first message is a system message its text gets the prefix; otherwise a new system
    message carrying it is inserted at index 0 (a later system message is never salted).
    """
    out = copy.deepcopy(body)
    prefix = f"[arm {nonce}] "
    msgs = out.setdefault("messages", [])
    if msgs and msgs[0].get("role") == "system":
        m = msgs[0]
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


def _price(value: Any) -> float | None:
    """OpenRouter prices are decimal strings (USD per token); None if absent or unreadable."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


async def fetch_prices(
    client: httpx.AsyncClient, base_url: str, model: str, providers: list[str]
) -> dict[str, dict[str, float | None]]:
    """`{provider: {"prompt": USD/token, "cache_read": USD/token or None}}` for `model`.

    Reads `GET {base_url}/models/{model}/endpoints`. Assumed response shape (OpenRouter's
    model-endpoints API): `{"data": {"endpoints": [{"provider_name": str, "tag": str,
    "pricing": {"prompt": str, "input_cache_read": str, ...}}, ...]}}`; a provider matches an
    endpoint by `provider_name` (case and punctuation ignored) or by the first part of `tag`.
    Raises `PriceReadError` (fail safe: the run does not start) if the endpoint cannot be read,
    a configured provider is not listed, its prompt price is missing or not positive, or it
    lists several endpoints with different prompt prices (which one served is unknown).
    """
    try:
        resp = await client.get(f"{base_url}/models/{model}/endpoints", timeout=30.0)
        if resp.status_code != 200:
            raise PriceReadError(f"model endpoints: HTTP {resp.status_code}")
        endpoints = resp.json()["data"]["endpoints"]
        if not isinstance(endpoints, list):
            raise PriceReadError("model endpoints: no endpoint list")
    except PriceReadError:
        raise
    except Exception as exc:  # noqa: BLE001 - type name only: nothing from the request is echoed
        raise PriceReadError(f"model endpoints: {type(exc).__name__}") from None
    out: dict[str, dict[str, float | None]] = {}
    for p in providers:
        want = _norm(p)
        found = []
        for e in endpoints:
            if not isinstance(e, dict):
                continue
            tag = str(e.get("tag") or "").split("/")[0]
            if want in (_norm(str(e.get("provider_name") or "")), _norm(tag)):
                pricing = e.get("pricing") or {}
                found.append(
                    (_price(pricing.get("prompt")), _price(pricing.get("input_cache_read")))
                )
        if not found:
            raise PriceReadError(f"provider {p!r} is not listed for {model}")
        prompts = {f[0] for f in found}
        if len(prompts) != 1 or not next(iter(prompts)):
            raise PriceReadError(f"provider {p!r}: no single positive prompt price")
        cache_reads = {f[1] for f in found}
        out[p] = {
            "prompt": found[0][0],
            "cache_read": found[0][1] if len(cache_reads) == 1 else None,
        }
    return out


def fill_cost_index(
    records: list[Record], providers: list[str], prices: dict[str, dict[str, float | None]]
) -> None:
    """`cost_index` of every successful costed record whose serving provider is known."""
    for r in records:
        r.cost_index = None
        if r.error is not None or r.cost_usd is None or not r.prompt_tokens:
            continue
        if not 0 <= r.replica < len(providers):
            continue
        price = (prices.get(providers[r.replica]) or {}).get("prompt")
        if price:
            r.cost_index = r.cost_usd / (r.prompt_tokens * price)


class Budget:
    """Spend since the baseline, with the stop rule, shared by every arm of a run."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        stop_usd: float,
        interval_s: float = KEY_INTERVAL_S,
    ):
        self.client, self.base_url = client, base_url
        self.stop_usd = stop_usd
        self.interval_s = min(interval_s, KEY_INTERVAL_S)
        self.baseline: float | None = None
        self.last_usage: float | None = None
        self.reported = 0.0  # sum of costs the responses reported
        self.stopped = False
        self.reason: str | None = None
        self.stop_event = asyncio.Event()  # set on stop: wakes the scheduler's sleeps
        self._poke = asyncio.Event()
        self._task: asyncio.Task | None = None

    def spend(self) -> float:
        key = 0.0 if self.last_usage is None else self.last_usage - (self.baseline or 0.0)
        return max(key, self.reported)

    def _stop(self, reason: str) -> None:
        if not self.stopped:
            self.stopped, self.reason = True, reason
            self.stop_event.set()

    def _judge(self) -> None:
        if self.baseline is not None and self.spend() >= self.stop_usd:
            self._stop("budget")

    async def _refresh(self) -> None:
        try:
            self.last_usage = await fetch_usage(self.client, self.base_url)
        except KeyReadError:
            self._stop("key_error")  # fail safe: never continue blind
            return
        self._judge()

    async def start(self, baseline: float | None) -> None:
        """Read the key (awaited: nothing is sent before it); baseline is `baseline` if given."""
        await self._refresh()
        if self.last_usage is not None:
            self.baseline = self.last_usage if baseline is None else baseline
            self._judge()
        if not self.stopped:
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while not self.stopped:
            try:
                await asyncio.wait_for(self._poke.wait(), self.interval_s)
            except TimeoutError:
                pass
            self._poke.clear()
            await self._refresh()

    def poke(self) -> None:
        """Ask the background task for a reading now."""
        self._poke.set()

    def add_cost(self, cost: float | None) -> None:
        if cost:
            self.reported += cost
            self._judge()

    async def gate(self, sess: Session, k: int) -> bool:
        """May this turn start? Decided from what is known; never waits on the network."""
        self._judge()
        return not self.stopped

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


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


def _new_client(api_key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        trust_env=False,  # env proxies must not reroute benchmark traffic
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=httpx.Timeout(None, connect=30.0),
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=64),
    )


def _check(arm: str, stop_usd: float, cfg: dict) -> tuple[str, list[str]]:
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}")
    if not 0 < stop_usd <= MAX_STOP_USD:
        raise ValueError(f"stop_usd must be in (0, {MAX_STOP_USD}]")
    model = cfg["part3"]["model"]
    providers = list(cfg["part3"]["providers"] or [])
    if not model or not providers:
        raise ValueError("cfg part3.model and part3.providers must be set")
    return model, providers


async def _run_arm(
    arm: str,
    sessions_at: list[tuple[float, Session]],
    cfg: dict,
    *,
    client: httpx.AsyncClient,
    budget: Budget,
    base_url: str,
    timeout_s: float,
    nonce: str | None,
    meta: dict,
    count_tokens: Callable[[dict], int] | None,
    gaps: list[list[float]] | None,
    prices: dict[str, dict[str, float | None]],
) -> list[Record]:
    model, providers = _check(arm, budget.stop_usd, cfg)
    nonce = nonce or secrets.token_hex(8)
    pinned = arm in ("RR-P", "KC-P")
    key = kvsig.TEST_KEY
    if gaps is None:
        gaps = draw_gaps(
            sessions_at, gap_sampler(cfg["gap"]["mu"], cfg["gap"]["sigma"], cfg["seed"])
        )
    salted = _salted(sessions_at, nonce)
    infos: dict[tuple[str, int], TurnInfo | None] = {}
    by_body: dict[int, TurnInfo | None] = {}
    for _, sess in salted:
        for t in sess.turns:
            infos[(sess.id, t.index)] = by_body[id(t.body)] = turn_info(t.body, key)

    if pinned:
        n_replicas = len(providers)
        policy = make(
            "RR" if arm == "RR-P" else "KC", n_replicas, guard=cfg["committed"]["guard"], key=key
        )
    else:
        policy, n_replicas = _Pass(), 1
    policy.name = arm
    meta.update(
        arm=arm,
        providers=providers,
        model=model,
        nonce=nonce,
        stop_usd=budget.stop_usd,
        provider_mismatches=0,
        prices=prices,
    )
    if budget.stopped:
        return []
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
        delivered = out.error is None
        seen = provider_index(out.provider, providers)
        if pinned:
            out.replica = replica
            # a pinned response without a `provider` field is accepted unchecked
            if delivered and out.provider and seen != replica:
                out.error = "provider_mismatch"
                meta["provider_mismatches"] += 1
        else:
            out.replica = seen
        if out.cost_usd is None:
            if delivered or out.error == "no_output":
                budget.poke()  # a response without usage.cost: do not wait for the next tick
        else:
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
        stop=budget.stop_event,
    )
    _fill_predicted(records, infos)
    fill_cost_index(records, providers, prices)
    return records


async def _finish(client: httpx.AsyncClient, budget: Budget, base_url: str, metas: list[dict]):
    """Closing key read and the shared budget facts, written into every arm's meta."""
    after, error = None, False
    try:
        after = await fetch_usage(client, base_url)
    except KeyReadError:
        error = True  # recorded only; it says nothing about whether the budget was hit
    for m in metas:
        m.update(
            stopped_by_budget=budget.stopped,
            stop_reason=budget.reason,
            spend_before=budget.baseline,
            spend_after=after,
            spend_after_error=error,
            reported_cost_usd=budget.reported,
        )


async def run_arms(
    arms: list[str],
    sessions_at: list[tuple[float, Session]],
    cfg: dict,
    *,
    api_key: str,
    stop_usd: float = DEFAULT_STOP_USD,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    key_interval_s: float = KEY_INTERVAL_S,
    baseline: float | None = None,
    nonces: dict[str, str] | None = None,
    count_tokens: Callable[[dict], int] | None = None,
    gaps: list[list[float]] | None = None,
) -> dict[str, tuple[list[Record], dict]]:
    """The arms CONCURRENTLY on the same schedule, one nonce each, one shared `Budget`.

    Returns `{arm: (records, meta)}`; every arm keeps all its records. A stop (budget, or an
    unreadable key) ends every arm at the same point. Never raises for an unreadable key.
    Raises `PriceReadError`, before anything is sent, if provider prices cannot be read.
    """
    checked = [_check(arm, stop_usd, cfg) for arm in arms]  # every arm: one model, providers
    base_url = base_url.rstrip("/")
    metas: dict[str, dict] = {a: {} for a in arms}
    client = _new_client(api_key)
    budget = Budget(client, base_url, stop_usd, key_interval_s)
    try:
        prices = await fetch_prices(client, base_url, *checked[0]) if checked else {}
        await budget.start(baseline)
        if gaps is None:
            gaps = draw_gaps(
                sessions_at, gap_sampler(cfg["gap"]["mu"], cfg["gap"]["sigma"], cfg["seed"])
            )
        results = await asyncio.gather(
            *(
                _run_arm(
                    arm,
                    sessions_at,
                    cfg,
                    client=client,
                    budget=budget,
                    base_url=base_url,
                    timeout_s=timeout_s,
                    nonce=(nonces or {}).get(arm),
                    meta=metas[arm],
                    count_tokens=count_tokens,
                    gaps=gaps,
                    prices=prices,
                )
                for arm in arms
            )
        )
        await budget.close()
        await _finish(client, budget, base_url, list(metas.values()))
        return {arm: (recs, metas[arm]) for arm, recs in zip(arms, results, strict=True)}
    finally:
        await budget.close()
        await client.aclose()


async def run_openrouter(
    arm: Arm,
    sessions_at: list[tuple[float, Session]],
    cfg: dict,
    *,
    api_key: str,
    stop_usd: float = DEFAULT_STOP_USD,
    nonce: str | None = None,
    meta: dict | None = None,
    **kw: Any,
) -> list[Record]:
    """One arm (see `run_arms`, which is how a real run is made); `meta` is filled in.

    meta: arm, providers, model, nonce, stop_usd, prices, stopped_by_budget, stop_reason,
    spend_before, spend_after, spend_after_error, provider_mismatches, reported_cost_usd.
    """
    out = await run_arms(
        [arm],
        sessions_at,
        cfg,
        api_key=api_key,
        stop_usd=stop_usd,
        nonces=None if nonce is None else {arm: nonce},
        **kw,
    )
    records, m = out[arm]
    if meta is not None:
        meta.update(m)
    return records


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
