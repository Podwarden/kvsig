"""A local stand-in for a vLLM OpenAI server: streams a fixed reply, counts resets.

One instance is one endpoint. Switches are plain attributes, changeable mid-test.
"""

from __future__ import annotations

import asyncio
import json
import time

from aiohttp import web


class FakeOpenAI:
    def __init__(
        self,
        *,
        reply: tuple[str, ...] = ("Hel", "lo", "!"),
        prompt_tokens: int = 100,
        cached_tokens: int | None = 48,
        status: int | None = None,  # answer completions with this HTTP status
        ok_first: int = 0,  # ... except the first this many, answered normally
        no_usage: bool = False,  # omit the final usage chunk
        no_details: bool = False,  # usage without prompt_tokens_details
        delay: float = 0.0,  # sleep before answering (timeouts)
        first_chunk_delay: float = 0.0,  # sleep before the first content chunk
        reasoning_only: bool = False,  # emit reasoning deltas instead of content
        reasoning_then_content: float = 0.0,  # reasoning chunk, this pause, then content
        reset_status: int = 200,
        provider: str | None = None,  # OpenRouter: top-level `provider` of every chunk
        echo_pin: bool = False,  # answer with the pinned provider.order[0] (wins over provider)
        cost: float | None = None,  # OpenRouter: usage.cost
        completion_tokens: int = 3,  # usage.completion_tokens
        key_usage: float = 0.0,  # GET /api/v1/key data.usage
        bill: float = 0.0,  # added to key_usage per completion (the key counter moves)
        key_status: int = 200,
        key_delay: float = 0.0,  # sleep before answering /key, from its second call on
        # OpenRouter model endpoints: provider name -> (prompt, input_cache_read) USD per token,
        # served as strings as OpenRouter does; a None price is left out of `pricing`
        prices: dict[str, tuple[float | None, float | None]] | None = None,
        endpoints_status: int = 200,
    ):
        self.reply = reply
        self.prompt_tokens = prompt_tokens
        self.cached_tokens = cached_tokens
        self.status = status
        self.ok_first = ok_first
        self.no_usage = no_usage
        self.no_details = no_details
        self.delay = delay
        self.first_chunk_delay = first_chunk_delay
        self.reasoning_only = reasoning_only
        self.reasoning_then_content = reasoning_then_content
        self.reset_status = reset_status
        self.provider = provider
        self.echo_pin = echo_pin
        self.cost = cost
        self.completion_tokens = completion_tokens
        self.key_usage = key_usage
        self.bill = bill
        self.key_status = key_status
        self.key_delay = key_delay
        self.prices = (
            {"Alpha": (1e-6, 1e-7), "Beta": (2e-6, 5e-7), "Gamma": (4e-6, None)}
            if prices is None
            else prices
        )
        self.endpoints_status = endpoints_status
        self.endpoints_calls: list[str] = []
        self.request_times: list[float] = []
        self.key_calls = 0
        self.key_auth: list[str | None] = []
        self.reset_calls = 0
        self.requests: list[dict] = []
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> FakeOpenAI:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._completions)
        app.router.add_post("/api/v1/chat/completions", self._completions)
        app.router.add_get("/api/v1/key", self._key)
        app.router.add_get("/api/v1/models/{model:.+}/endpoints", self._endpoints)
        app.router.add_post("/reset_prefix_cache", self._reset)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc) -> None:
        assert self._runner is not None
        await self._runner.cleanup()

    async def _reset(self, request: web.Request) -> web.Response:
        self.reset_calls += 1
        return web.Response(status=self.reset_status)

    async def _key(self, request: web.Request) -> web.Response:
        self.key_calls += 1
        if self.key_delay and self.key_calls > 1:
            await asyncio.sleep(self.key_delay)
        self.key_auth.append(request.headers.get("Authorization"))
        if self.key_status != 200:
            return web.json_response({"error": "forced"}, status=self.key_status)
        return web.json_response({"data": {"usage": self.key_usage, "limit": None}})

    async def _endpoints(self, request: web.Request) -> web.Response:
        """OpenRouter `GET /models/{author}/{slug}/endpoints` (the shape the driver assumes)."""
        model = request.match_info["model"]
        self.endpoints_calls.append(model)
        if self.endpoints_status != 200:
            return web.json_response({"error": "forced"}, status=self.endpoints_status)
        eps = []
        for name, (prompt, cache_read) in self.prices.items():
            pricing = {"completion": "0.000002"}
            if prompt is not None:
                pricing["prompt"] = f"{prompt:.12f}"
            if cache_read is not None:
                pricing["input_cache_read"] = f"{cache_read:.12f}"
            eps.append(
                {
                    "name": f"{name} | {model}",
                    "provider_name": name,
                    "tag": name.lower(),
                    "pricing": pricing,
                }
            )
        return web.json_response({"data": {"id": model, "endpoints": eps}})

    async def _completions(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.requests.append(body)
        self.request_times.append(time.monotonic())
        self.key_usage += self.bill
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status is not None and len(self.requests) > self.ok_first:
            return web.json_response({"error": "forced"}, status=self.status)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)

        async def send(obj) -> None:
            data = obj if isinstance(obj, str) else json.dumps(obj)
            await resp.write(f"data: {data}\n\n".encode())

        who = self.provider
        if self.echo_pin:
            order = (body.get("provider") or {}).get("order") or []
            who = order[0] if order else who

        def chunk(delta: dict) -> dict:
            out = {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            if who is not None:
                out["provider"] = who
            return out

        await send(chunk({"role": "assistant", "content": ""}))  # role chunk: not a token
        if self.first_chunk_delay:
            await asyncio.sleep(self.first_chunk_delay)
        if self.reasoning_then_content:
            await send(chunk({"reasoning_content": "think"}))
            await asyncio.sleep(self.reasoning_then_content)
        key = "reasoning_content" if self.reasoning_only else "content"
        for piece in self.reply:
            await send(chunk({key: piece}))
        await send(
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]},
        )
        if not self.no_usage:
            usage: dict = {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
            }
            if not self.no_details:
                usage["prompt_tokens_details"] = {"cached_tokens": self.cached_tokens}
            if self.cost is not None:
                usage["cost"] = self.cost
            final = {"choices": [], "usage": usage}
            if who is not None:
                final["provider"] = who
            await send(final)
        await send("[DONE]")
        await resp.write_eof()
        return resp
