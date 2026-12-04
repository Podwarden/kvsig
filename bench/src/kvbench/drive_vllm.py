"""Part 2 driver: replay the workload against real vLLM replicas, acting as the router.

The replay rules are the simulator's: sessions start at the `schedule` times and turn
k+1 is sent at turn k's response end plus the pre-drawn gap for (session, turn), all in
wall-clock seconds from the run start. `load` handed to the policy is the number of
requests in flight per endpoint (sent, response not finished).

`drive_sessions` is the reusable scheduler: it knows nothing about HTTP and takes a
`send(body, replica) -> Outcome` coroutine, so the OpenRouter driver can reuse it.

TTFT definition (ruling R16): the time from send to the first streamed chunk carrying
ANY generated token: non-empty `content`, `reasoning_content`, `reasoning` or
`tool_calls`. The role-only first chunk vLLM emits never counts. A 200 stream with no
such chunk is recorded with `error="no_output"`.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from kvbench.policies import Policy, Request
from kvbench.sim import Record, draw_gaps
from kvbench.workload import Session, gap_sampler

PART = "part2"
DEFAULT_TIMEOUT_S = 600.0
RESET_TIMEOUT_S = 60.0
WARMUP_TEXT = "kvbench warm-up: reply with one word."


class ResetError(RuntimeError):
    """`/reset_prefix_cache` failed on an endpoint: results without a cold cache are invalid."""


@dataclass
class Outcome:
    """What one request came to. `error` set means ttft/cached are None."""

    ttft_s: float | None = None
    total_s: float | None = None  # send to end of stream
    cached_tokens: int | None = None
    completion_tokens: int | None = None  # usage.completion_tokens
    prompt_tokens: int | None = None  # None: keep the tokenizer's count
    error: str | None = None
    cost_usd: float | None = None
    replica: int | None = None  # set: the record's replica (else the chosen one)
    provider: str | None = None  # the response's top-level `provider` (OpenRouter)


Send = Callable[[dict, int], Awaitable[Outcome]]


async def drive_sessions(
    sessions_at: list[tuple[float, Session]],
    gaps: list[list[float]],
    policy: Policy,
    n_replicas: int,
    send: Send,
    *,
    count_tokens: Callable[[dict], int],
    max_prompt_tokens: int,
    part: str = PART,
    clock: Callable[[], float] = time.monotonic,
    gate: Callable[[Session, int], Awaitable[bool]] | None = None,
    stop: asyncio.Event | None = None,
    output_tokens: int | None = None,
    prompt_tokens: Callable[[dict], list[int]] | None = None,
) -> list[Record]:
    """Run every session concurrently on the wall clock; records come back in send order.

    Never raises for a per-request failure: `send` errors, a policy that raises and a
    tokenizer that raises all become records with `error` set, and the session goes on
    with its next turn after the gap. Turns over `max_prompt_tokens` are never sent.
    `gate(session, turn)`, if given, is awaited before each turn; False ends that session
    (no record, nothing sent): the budget stop of the OpenRouter driver. `stop`, if given, is
    an event whose setting wakes every pending sleep (start times, gaps) so the sessions reach
    their next gate check at once instead of idling through the schedule. `output_tokens`, if
    given, is the fallback `Record.output_tokens` (the fixed `max_tokens`) when the response has no
    `usage.completion_tokens`; otherwise the server's count is stored.

    `prompt_tokens(body)`, if given, tokenizes the prompt once per request, in a worker thread
    (never on the event loop); its length replaces `count_tokens` and the tokens ride on the
    `Request`, so a policy that needs them (TOK) does not tokenize again. For such a policy the
    record's `route_us` is the measured tokenize time plus the `choose` (hash and match) time.
    """
    t0 = clock()

    async def nap(delay: float) -> None:
        if stop is None:
            await asyncio.sleep(delay)
            return
        try:
            await asyncio.wait_for(stop.wait(), delay)
        except TimeoutError:
            pass

    in_flight = [0] * n_replicas
    records: list[Record | None] = []

    async def one_turn(sess: Session, k: int) -> None:
        body = sess.turns[k].body
        slot = len(records)
        records.append(None)

        def fail(error: str, replica: int = -1, tokens: int = 0, **kw: Any) -> None:
            records[slot] = Record(
                part=part,
                policy=policy.name,
                session=sess.id,
                turn=k,
                replica=replica,
                prompt_tokens=tokens,
                cached_tokens=None,
                ttft_s=None,
                reason=kw.get("reason", "policy"),
                route_us=kw.get("route_us", 0.0),
                error=error,
            )

        token_list: list[int] | None = None
        tokenize_us: float | None = None
        try:
            if prompt_tokens is None:
                tokens = await asyncio.to_thread(count_tokens, body)
            else:
                token_list, tokenize_us = await asyncio.to_thread(_timed, prompt_tokens, body)
                tokens = len(token_list)
        except Exception as exc:  # noqa: BLE001 - one odd body must not abort the run
            fail(f"count_tokens:{type(exc).__name__}")
            return
        if tokens > max_prompt_tokens:
            fail("over_limit", tokens=tokens)
            return
        try:
            req = Request(body, sess.id, k, tokens=token_list)
            d = policy.choose(req, list(in_flight))
            if not 0 <= d.replica < n_replicas:
                raise ValueError(f"replica {d.replica} of {n_replicas}")
            policy.served(req, d.replica)
        except Exception as exc:  # noqa: BLE001
            fail(f"policy:{type(exc).__name__}", tokens=tokens)
            return
        # TOK's routing includes tokenizing; other policies never use the tokens
        if not getattr(policy, "uses_tokens", False):
            tokenize_us = None
        load = in_flight[d.replica]
        in_flight[d.replica] += 1
        try:
            out = await send(body, d.replica)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - `send` should not raise; if it does, record it
            out = Outcome(error=type(exc).__name__)
        finally:
            in_flight[d.replica] -= 1
        failed = out.error is not None
        records[slot] = Record(
            part=part,
            policy=policy.name,
            session=sess.id,
            turn=k,
            replica=d.replica if out.replica is None else out.replica,
            prompt_tokens=out.prompt_tokens if out.prompt_tokens is not None else tokens,
            cached_tokens=None if failed else out.cached_tokens,
            ttft_s=None if failed else out.ttft_s,
            reason=d.reason,
            route_us=d.route_us + (tokenize_us or 0.0),
            error=out.error,
            cost_usd=out.cost_usd,
            total_s=None if failed else out.total_s,
            output_tokens=(
                out.completion_tokens if out.completion_tokens is not None else output_tokens
            ),
            output_tokens_from_usage=out.completion_tokens is not None,
            load=load,
            tokenize_us=tokenize_us,
            match_us=None if tokenize_us is None else d.route_us,
        )

    async def one_session(pos: int, start: float, sess: Session) -> None:
        wait = start - (clock() - t0)
        if wait > 0:
            await nap(wait)
        for k in range(len(sess.turns)):
            if gate is not None and not await gate(sess, k):
                return
            await one_turn(sess, k)
            if k + 1 < len(sess.turns):
                await nap(gaps[pos][k])

    async with asyncio.TaskGroup() as tg:
        for pos, (start, sess) in enumerate(sessions_at):
            if sess.turns:
                tg.create_task(one_session(pos, start, sess))
    return [r for r in records if r is not None]


def _timed(fn: Callable[[dict], list[int]], body: dict) -> tuple[list[int], float]:
    """`fn(body)` and its duration in microseconds (measured in the calling thread)."""
    t0 = time.perf_counter_ns()
    out = fn(body)
    return out, (time.perf_counter_ns() - t0) / 1000


async def reset_caches(client: httpx.AsyncClient, endpoints: list[str]) -> None:
    for i, e in enumerate(endpoints):
        try:
            resp = await client.post(f"{e}/reset_prefix_cache", timeout=RESET_TIMEOUT_S)
            ok = resp.is_success
            why = f"HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            ok, why = False, type(exc).__name__
        if not ok:
            raise ResetError(
                f"POST /reset_prefix_cache failed on endpoint {i} ({why}); "
                "results without a cache reset are invalid (is VLLM_SERVER_DEV_MODE=1 set?)"
            )


class WarmupError(RuntimeError):
    """A warm-up request failed: the endpoint is not ready, so no policy may run."""


async def warm_up(
    endpoints: list[str],
    served_model: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    client: httpx.AsyncClient | None = None,
) -> None:
    """One small request to every endpoint, then every prefix cache reset.

    Run once before the first policy, so the first policy does not pay for cold kernels,
    compilation or connection setup that later policies skip. Raises `WarmupError` or
    `ResetError` on failure.
    """
    own = client is None
    if client is None:
        client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(None, connect=30.0))
    try:
        payload = {
            "model": served_model,
            "messages": [{"role": "user", "content": WARMUP_TEXT}],
            "max_tokens": 1,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0,
        }
        for i, e in enumerate(endpoints):
            try:
                async with asyncio.timeout(timeout_s):
                    out = await _stream_request(
                        client, f"{e}/v1/chat/completions", payload, time.monotonic
                    )
            except Exception as exc:  # noqa: BLE001
                out = Outcome(error=type(exc).__name__)
            if out.error is not None:
                raise WarmupError(f"warm-up request failed on endpoint {i} ({out.error})")
        await reset_caches(client, endpoints)
    finally:
        if own:
            await client.aclose()


def _has_token(chunk: dict) -> bool:
    """True if this chunk carries any generated token."""
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        if any(delta.get(k) for k in ("content", "reasoning_content", "reasoning", "tool_calls")):
            return True
    return False


async def _stream_request(
    client: httpx.AsyncClient, url: str, payload: dict, clock: Callable[[], float]
) -> Outcome:
    t_send = clock()
    t_first = None
    usage = None
    provider = None
    async with client.stream("POST", url, json=payload) as resp:
        if resp.status_code != 200:
            await resp.aread()
            return Outcome(error=str(resp.status_code))
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                return Outcome(error="stream_error")
            if chunk.get("usage"):
                usage = chunk["usage"]
            if isinstance(chunk.get("provider"), str):
                provider = chunk["provider"]
            if t_first is None and _has_token(chunk):
                t_first = clock()
    t_end = clock()
    cached = prompt = cost = completion = None
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens")
        raw_c = usage.get("completion_tokens")
        if isinstance(raw_c, int) and not isinstance(raw_c, bool):
            completion = raw_c
        raw = usage.get("cost")
        if isinstance(raw, int | float) and not isinstance(raw, bool):
            cost = float(raw)
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
    return Outcome(
        ttft_s=None if t_first is None else t_first - t_send,
        total_s=t_end - t_send,
        cached_tokens=cached,
        prompt_tokens=prompt,
        completion_tokens=completion,
        error=None if t_first is not None else "no_output",
        cost_usd=cost,
        provider=provider,
    )


async def run_vllm(
    endpoints: list[str],
    policy: Policy,
    sessions_at: list[tuple[float, Session]],
    cfg: dict,
    *,
    tok,
    served_model: str,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    gaps: list[list[float]] | None = None,
    skip_reset: bool = False,
    client: httpx.AsyncClient | None = None,
) -> list[Record]:
    """One policy over the replicas: reset every prefix cache, then replay and record.

    `cfg` supplies `fixed_output_tokens`, `max_prompt_tokens`, and (unless `gaps` is
    given) `gap` and `seed` for the same pre-drawn gaps the simulator uses. `tok` needs
    `prompt_tokens(body)`. Raises `ResetError` if a cache reset fails; nothing else.
    """
    own = client is None
    if client is None:
        client = httpx.AsyncClient(
            # the whole-request limit is the asyncio timeout below, not a per-read one
            trust_env=False,  # env proxies must not reroute benchmark traffic
            timeout=httpx.Timeout(None, connect=30.0),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=64),
        )
    try:
        if not skip_reset:
            await reset_caches(client, endpoints)
        policy.reset()
        if gaps is None:
            gaps = draw_gaps(
                sessions_at, gap_sampler(cfg["gap"]["mu"], cfg["gap"]["sigma"], cfg["seed"])
            )

        async def send(body: dict, replica: int) -> Outcome:
            payload = {
                **body,
                "model": served_model,
                "stream": True,
                "stream_options": {"include_usage": True},
                "max_tokens": cfg["fixed_output_tokens"],
                "ignore_eos": True,
                "temperature": 0,
            }
            url = f"{endpoints[replica]}/v1/chat/completions"
            try:
                async with asyncio.timeout(timeout_s):
                    return await _stream_request(client, url, payload, time.monotonic)
            except Exception as exc:  # noqa: BLE001 - a failed request is a record, never a crash
                return Outcome(error=type(exc).__name__)

        return await drive_sessions(
            sessions_at,
            gaps,
            policy,
            len(endpoints),
            send,
            count_tokens=lambda body: len(tok.prompt_tokens(body)),
            max_prompt_tokens=cfg["max_prompt_tokens"],
            output_tokens=cfg["fixed_output_tokens"],
            prompt_tokens=tok.prompt_tokens,
        )
    finally:
        if own:
            await client.aclose()
