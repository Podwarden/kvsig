import asyncio
import json
import time

import pytest
from fake_openai import FakeOpenAI
from kvbench import cli
from kvbench.drive_vllm import WARMUP_TEXT, ResetError, run_vllm
from kvbench.policies import make
from kvbench.workload import Session, Turn
from kvsig import TEST_KEY

CFG = {
    "fixed_output_tokens": 16,
    "max_prompt_tokens": 1000,
    "gap": {"mu": -6.0, "sigma": 0.1},  # ~2.5 ms gaps: fast tests
    "seed": 1,
}


class WordTok:
    """Token count = words in all message contents; enough to exercise the limit."""

    def prompt_tokens(self, body):
        return list(" ".join(str(m.get("content") or "") for m in body["messages"]).split())


def session(sid, n_turns=2, words=10):
    turns = []
    for k in range(n_turns):
        body = {
            "model": "bench",
            "messages": [{"role": "user", "content": " ".join(f"{sid}w{i}" for i in range(words))}],
        }
        turns.append(Turn(sid, k, body, 0, 5))
    return Session(sid, sid, "test", tuple(turns))


def rr(n):
    return make("RR", n, guard=2.0, key=TEST_KEY)


def run(servers, policy, sessions_at, cfg=CFG, **kw):
    async def go():
        return await run_vllm(
            [s.url for s in servers],
            policy,
            sessions_at,
            cfg,
            tok=WordTok(),
            served_model="served",
            **kw,
        )

    async def with_servers():
        for s in servers:
            await s.__aenter__()
        try:
            return await go()
        finally:
            for s in servers:
                await s.__aexit__(None, None, None)

    return asyncio.run(with_servers())


def test_reset_called_on_all():
    servers = [FakeOpenAI(), FakeOpenAI(), FakeOpenAI()]
    run(servers, rr(3), [(0.0, session("a"))])
    assert [s.reset_calls for s in servers] == [1, 1, 1]


def test_reset_failure_aborts_with_message():
    servers = [FakeOpenAI(), FakeOpenAI(reset_status=404)]
    with pytest.raises(ResetError, match="reset_prefix_cache"):
        run(servers, rr(2), [(0.0, session("a"))])
    assert all(not s.requests for s in servers)


def test_ttft_and_cached_recorded():
    srv = FakeOpenAI(cached_tokens=48, prompt_tokens=123, first_chunk_delay=0.15)
    recs = run([srv], rr(1), [(0.0, session("a", 2))])
    assert [r.turn for r in recs] == [0, 1]
    for r in recs:
        assert r.part == "part2" and r.policy == "RR" and r.error is None
        assert r.cached_tokens == 48 and r.prompt_tokens == 123
        assert r.ttft_s is not None and 0.15 <= r.ttft_s < 1.0
        assert r.replica == 0 and r.route_us >= 0 and r.reason == "policy"


def test_request_body():
    srv = FakeOpenAI()
    run([srv], rr(1), [(0.0, session("a", 1))])
    body = srv.requests[0]
    assert body["model"] == "served" and body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["max_tokens"] == 16 and body["ignore_eos"] is True and body["temperature"] == 0
    assert body["messages"]


def test_ttft_is_first_generated_token_of_any_kind():
    """Reasoning arrives first, content 0.4 s later: TTFT is the reasoning chunk (R16)."""
    srv = FakeOpenAI(reasoning_then_content=0.4, first_chunk_delay=0.1)
    (r,) = run([srv], rr(1), [(0.0, session("a", 1))])
    assert r.error is None and 0.1 <= r.ttft_s < 0.35  # not the ~0.5 s content time


def test_reasoning_only_stream_has_ttft():
    (r,) = run([FakeOpenAI(reasoning_only=True)], rr(1), [(0.0, session("a", 1))])
    assert r.error is None and r.ttft_s is not None


def test_error_recorded_and_run_continues():
    bad, good = FakeOpenAI(status=500), FakeOpenAI()
    recs = run([bad, good], rr(2), [(0.0, session("a", 2)), (0.0, session("b", 2))])
    assert len(recs) == 4
    by_replica = {0: [], 1: []}
    for r in recs:
        by_replica[r.replica].append(r)
    assert by_replica[0] and by_replica[1]
    for r in by_replica[0]:
        assert r.error == "500" and r.cached_tokens is None and r.ttft_s is None
    for r in by_replica[1]:
        assert r.error is None and r.ttft_s is not None
    # a failed turn does not end its session
    assert sorted(r.turn for r in recs if r.session == "a") == [0, 1]


def test_429_is_an_error_record():
    (r,) = run([FakeOpenAI(status=429)], rr(1), [(0.0, session("a", 1))])
    assert r.error == "429" and r.ttft_s is None


def test_timeout_recorded_and_session_continues():
    srv = FakeOpenAI(delay=0.5)
    recs = run([srv], rr(1), [(0.0, session("a", 2))], timeout_s=0.1)
    assert [r.error for r in recs] == ["TimeoutError", "TimeoutError"]
    assert all(r.ttft_s is None and r.cached_tokens is None for r in recs)


def test_connection_error_recorded():
    async def go():
        return await run_vllm(
            ["http://127.0.0.1:1"], rr(1), [(0.0, session("a", 1))], CFG, tok=WordTok(),
            served_model="m", skip_reset=True,
        )  # fmt: skip

    (r,) = asyncio.run(go())
    assert r.error == "ConnectError" and r.ttft_s is None


def test_missing_usage_is_none():
    srv = FakeOpenAI(no_usage=True)
    (r,) = run([srv], rr(1), [(0.0, session("a", 1, words=10))])
    assert r.error is None and r.cached_tokens is None
    assert r.prompt_tokens == 10  # tokenizer count
    assert r.ttft_s is not None


def test_missing_details_is_none():
    (r,) = run([FakeOpenAI(no_details=True)], rr(1), [(0.0, session("a", 1))])
    assert r.cached_tokens is None and r.prompt_tokens == 100


def test_never_sends_over_limit():
    srv = FakeOpenAI()
    s = Session(
        "s",
        "s",
        "t",
        (session("s", 1, words=10).turns[0], session("s", 2, words=2000).turns[1]),
    )
    recs = run([srv], rr(1), [(0.0, s)])
    assert len(srv.requests) == 1
    assert recs[1].error == "over_limit" and recs[1].prompt_tokens == 2000
    assert recs[1].ttft_s is None and recs[0].error is None


def test_load_counts_in_flight():
    """LL sends the second concurrent request elsewhere because the first is still in flight."""
    servers = [FakeOpenAI(delay=0.3), FakeOpenAI(delay=0.3)]
    ll = make("LL", 2, guard=2.0, key=TEST_KEY)
    recs = run(servers, ll, [(0.0, session("a", 1)), (0.05, session("b", 1))])
    assert sorted(r.replica for r in recs) == [0, 1]


def test_start_times_and_gaps_follow_wall_clock():
    srv = FakeOpenAI()
    cfg = {**CFG, "gap": {"mu": -1.2, "sigma": 0.0001}}  # gap ~ 0.30 s
    t0 = time.monotonic()
    recs = run([srv], rr(1), [(0.2, session("a", 2))], cfg=cfg)
    assert len(recs) == 2
    assert time.monotonic() - t0 >= 0.2 + 0.29


def test_policy_reset_called():
    pol = make("KP", 2, guard=2.0, key=TEST_KEY)
    pol._owner["stale"] = 1
    run([FakeOpenAI(), FakeOpenAI()], pol, [(0.0, session("a", 1))])
    assert "stale" not in pol._owner


def test_cli_run_vllm_writes_jsonl(tmp_path, monkeypatch, capsys):
    cfg = {**json.loads(open(cli.DEFAULT_CONFIG).read())}
    cfg.update(CFG)
    cfg["rate_per_s"] = {"low": 50.0, "high": 50.0}
    cfg["committed"] = {**cfg["committed"], "replicas": 2}
    cfg_path = tmp_path / "t.json"
    cfg_path.write_text(json.dumps(cfg))
    from kvbench.workload import write_workload

    work = tmp_path / "res" / "t"
    work.mkdir(parents=True)
    write_workload(work / "workload.jsonl", [session("a", 2), session("b", 2), session("c", 2)])
    monkeypatch.setattr(cli, "Tokenizer", lambda *a: WordTok())

    servers = [FakeOpenAI(), FakeOpenAI()]

    async def go():
        for s in servers:
            await s.__aenter__()
        try:
            return await asyncio.to_thread(
                cli.main,
                [
                    "run-vllm",
                    "--config",
                    str(cfg_path),
                    "--results-dir",
                    str(tmp_path / "res"),
                    "--endpoints",
                    ",".join(s.url for s in servers),
                    "--served-model",
                    "m",
                    "--policies",
                    "RR,LL",
                    "--sessions",
                    "2",
                    "--fixed-output-tokens",
                    "4",
                    "--out-subdir",
                    "part2-calibration",
                ],
            )
        finally:
            for s in servers:
                await s.__aexit__(None, None, None)

    assert asyncio.run(go()) == 0
    out = work / "part2-calibration"
    assert sorted(p.name for p in out.glob("*.jsonl")) == ["LL.jsonl", "RR.jsonl"]
    rows = [json.loads(line) for line in (out / "RR.jsonl").read_text().splitlines()]
    assert len(rows) == 4  # 2 sessions x 2 turns
    assert rows[0]["part"] == "part2" and rows[0]["policy"] == "RR"
    assert rows[0]["setting"]["replicas"] == 2
    assert rows[0]["setting"]["route_timing"] == "measured"
    assert "127.0.0.1" not in json.dumps(rows)
    assert "errors: none" in capsys.readouterr().out
    # warm-up first: one request per endpoint, then a reset, before the first policy
    assert all(srv.requests[0]["messages"][0]["content"] == WARMUP_TEXT for srv in servers)
    assert servers[0].requests[1]["max_tokens"] == 4
    assert servers[0].reset_calls == 3  # after the warm-up, then once per policy run
    assert rows[0]["setting"]["policy_order"] == ["RR", "LL"]
    assert rows[0]["setting"]["warmup"] is True


def test_cli_error_breakdown(tmp_path, monkeypatch, capsys):
    cfg = json.loads(open(cli.DEFAULT_CONFIG).read())
    cfg.update(CFG)
    cfg["rate_per_s"] = {"low": 50.0, "high": 50.0}
    cfg_path = tmp_path / "t.json"
    cfg_path.write_text(json.dumps(cfg))
    from kvbench.workload import write_workload

    work = tmp_path / "res" / "t"
    work.mkdir(parents=True)
    write_workload(work / "workload.jsonl", [session("a", 2)])
    monkeypatch.setattr(cli, "Tokenizer", lambda *a: WordTok())
    srv = FakeOpenAI(status=429, ok_first=1)  # the warm-up succeeds, every request after is 429

    async def go():
        async with srv:
            return await asyncio.to_thread(
                cli.main,
                ["run-vllm", "--config", str(cfg_path), "--results-dir", str(tmp_path / "res"),
                 "--endpoints", srv.url, "--served-model", "m", "--policies", "RR",
                 "--out-subdir", "part2-rehearsal"],
            )  # fmt: skip

    assert asyncio.run(go()) == 0
    assert "RR: 2 records, errors: 429=2" in capsys.readouterr().out


def test_output_tokens_is_the_servers_count_else_the_requested_one():
    (r,) = run([FakeOpenAI(completion_tokens=5)], rr(1), [(0.0, session("a", 1, words=10))])
    assert r.output_tokens == 5 and r.output_tokens_from_usage is True  # asked for 16
    (r,) = run([FakeOpenAI(no_usage=True)], rr(1), [(0.0, session("a", 1, words=10))])
    assert r.output_tokens == 16 and r.output_tokens_from_usage is False  # fallback, marked


class CountingIntTok:
    """Integer tokens (one per word); records each call and the thread it ran on."""

    def __init__(self):
        import threading

        self.threads: list = []
        self._threading = threading

    def prompt_tokens(self, body):
        import zlib

        self.threads.append(self._threading.current_thread())
        text = " ".join(str(m.get("content") or "") for m in body["messages"])
        return [zlib.crc32(w.encode()) % 50000 for w in text.split()]


def test_tok_live_tokenizes_once_off_the_loop_and_times_both_steps():
    import threading

    tok = CountingIntTok()
    pol = make("TOK", 2, guard=2.0, key=TEST_KEY, tokenizer=tok)

    async def go():
        servers = [FakeOpenAI(), FakeOpenAI()]
        for s in servers:
            await s.__aenter__()
        try:
            return await run_vllm(
                [s.url for s in servers], pol, [(0.0, session("a", 3, words=40))], CFG,
                tok=tok, served_model="m",
            )  # fmt: skip
        finally:
            for s in servers:
                await s.__aexit__(None, None, None)

    recs = asyncio.run(go())
    assert len(recs) == 3 and all(r.error is None for r in recs)
    assert len(tok.threads) == 3  # once per request: neither choose nor served tokenized again
    assert all(t is not threading.main_thread() for t in tok.threads)
    for r in recs:
        assert r.tokenize_us is not None and r.tokenize_us > 0 and r.match_us is not None
        assert r.route_us == pytest.approx(r.tokenize_us + r.match_us)


def test_non_token_policies_do_not_count_tokenize_time():
    (r,) = run([FakeOpenAI()], rr(1), [(0.0, session("a", 1))])
    assert r.tokenize_us is None and r.match_us is None


def _cli_run(tmp_path, monkeypatch, n_endpoints, extra=(), warm_status=None):
    cfg = json.loads(open(cli.DEFAULT_CONFIG).read())
    cfg.update(CFG)
    cfg["rate_per_s"] = {"low": 50.0, "high": 50.0}
    cfg_path = tmp_path / "t.json"
    cfg_path.write_text(json.dumps(cfg))
    from kvbench.workload import write_workload

    work = tmp_path / "res" / "t"
    work.mkdir(parents=True, exist_ok=True)
    write_workload(work / "workload.jsonl", [session("a", 2)])
    monkeypatch.setattr(cli, "Tokenizer", lambda *a: WordTok())
    servers = [FakeOpenAI(status=warm_status) for _ in range(n_endpoints)]

    async def go():
        for srv in servers:
            await srv.__aenter__()
        try:
            return await asyncio.to_thread(
                cli.main,
                ["run-vllm", "--config", str(cfg_path), "--results-dir", str(tmp_path / "res"),
                 "--endpoints", ",".join(srv.url for srv in servers), "--served-model", "m",
                 "--policies", "RR,KC", *extra],
            )  # fmt: skip
        finally:
            for srv in servers:
                await srv.__aexit__(None, None, None)

    return asyncio.run(go()), servers, work


def test_cli_part2_default_only_with_the_committed_replica_count(tmp_path, monkeypatch, capsys):
    code, servers, work = _cli_run(tmp_path, monkeypatch, 2)  # committed: 4 replicas
    assert code == 2 and all(not srv.requests for srv in servers)
    assert "--out-subdir" in capsys.readouterr().err and not (work / "part2").exists()
    code, servers, work = _cli_run(tmp_path, monkeypatch, 2, ["--out-subdir", "part2"])
    assert code == 2 and not (work / "part2").exists()  # explicit part2 with 2 replicas: refused
    code, servers, work = _cli_run(tmp_path, monkeypatch, 4)
    assert code == 0 and sorted(p.name for p in (work / "part2").glob("*")) == [
        "KC.jsonl",
        "RR.jsonl",
    ]
    row = json.loads((work / "part2" / "KC.jsonl").read_text().splitlines()[0])
    assert row["setting"]["replicas"] == 4 and row["setting"]["policy_order"] == ["RR", "KC"]


def test_cli_rehearsal_subdir_with_fewer_replicas(tmp_path, monkeypatch):
    code, _, work = _cli_run(tmp_path, monkeypatch, 2, ["--out-subdir", "part2-rehearsal"])
    assert code == 0 and (work / "part2-rehearsal" / "RR.jsonl").exists()


def test_cli_failed_warmup_aborts_before_any_policy(tmp_path, monkeypatch, capsys):
    code, servers, work = _cli_run(tmp_path, monkeypatch, 4, warm_status=500)
    assert code == 1 and "warm-up" in capsys.readouterr().err
    assert sum(len(srv.requests) for srv in servers) == 1  # the first warm-up only
    assert not (work / "part2").exists()
