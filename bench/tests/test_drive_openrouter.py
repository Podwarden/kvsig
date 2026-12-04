import asyncio
import json

import pytest
from fake_openai import FakeOpenAI
from kvbench import cli
from kvbench.drive_openrouter import dry_run_estimate, run_openrouter, salt
from kvbench.sim import Record
from kvbench.workload import Session, Turn
from kvsig import TEST_KEY, canonicalize, ids

PROVIDERS = ["alpha", "beta", "gamma"]
CFG = {
    "fixed_output_tokens": 1,
    "max_prompt_tokens": 100000,
    "gap": {"mu": -6.0, "sigma": 0.1},  # ~2.5 ms gaps
    "seed": 1,
    "committed": {"guard": 2.0},
    "part3": {"model": "vendor/big-model", "providers": PROVIDERS},
}
SECRET = "sk-or-SECRET-KEY-VALUE"


def session(sid, n_turns=2, words=10, system="You are an agent."):
    msgs = [{"role": "system", "content": system}]
    turns = []
    for k in range(n_turns):
        msgs = msgs + [
            {"role": "user", "content": " ".join(f"{sid}w{k}x{i}" for i in range(words))}
        ]
        turns.append(Turn(sid, k, {"model": "bench", "messages": list(msgs)}, 0, 5))
        msgs = msgs + [{"role": "assistant", "content": f"{sid}a{k}"}]
    return Session(sid, sid, "test", tuple(turns))


def go(arm, sessions_at, server, cfg=CFG, **kw):
    meta: dict = {}
    kw.setdefault("stop_usd", 45.0)
    kw.setdefault("key_interval_s", 0.02)

    async def main():
        async with server:
            recs = await run_openrouter(
                arm,
                sessions_at,
                cfg,
                api_key=SECRET,
                base_url=server.url + "/api/v1",
                meta=meta,
                **kw,
            )
            return recs

    return asyncio.run(main()), meta


# --- salt ---


def test_salt_changes_prefix_keeps_rest():
    a, b = session("a").turns[0].body, session("b", system="You are an agent.").turns[0].body
    sa, sb = salt(a, "n1"), salt(b, "n1")
    assert sa["messages"][0]["content"] == "[arm n1] You are an agent."
    assert sa["messages"][0]["content"] == sb["messages"][0]["content"]  # shared head, bytewise
    assert salt(a, "n2")["messages"][0] != sa["messages"][0]
    assert a["messages"][0]["content"] == "You are an agent."  # input untouched
    assert sa["messages"][1:] == a["messages"][1:]


def test_salt_adds_system_message_and_handles_parts():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    out = salt(body, "n")
    assert out["messages"][0] == {"role": "system", "content": "[arm n] "}
    assert out["messages"][1:] == body["messages"]
    parts = {"messages": [{"role": "system", "content": [{"type": "text", "text": "S"}]}]}
    assert salt(parts, "n")["messages"][0]["content"][0]["text"] == "[arm n] S"


def test_salt_goes_to_the_very_start_of_the_prompt():
    body = {
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "late system"},
        ]
    }
    out = salt(body, "n")
    assert out["messages"][0] == {"role": "system", "content": "[arm n] "}
    assert out["messages"][1:] == body["messages"]  # the later system message is not salted


# --- fields per arm ---


def test_pinning_fields_per_arm():
    s = [(0.0, session("a")), (0.0, session("b"))]
    for arm in ("RR-P", "KC-P"):
        recs, meta = go(arm, s, FakeOpenAI(echo_pin=True, cost=0.01))
        assert recs and all(r.error is None for r in recs)
    srv = FakeOpenAI(echo_pin=True, cost=0.01)
    recs, _ = go("RR-P", s, srv)
    for body in srv.requests:
        assert body["provider"]["allow_fallbacks"] is False
        assert body["provider"]["order"][0] in PROVIDERS and len(body["provider"]["order"]) == 1
        assert body["model"] == "vendor/big-model"
        assert body["max_tokens"] == 1 and body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        assert body["usage"] == {"include": True} and body["temperature"] == 0
        assert "session_id" not in body
    pinned = sorted(b["provider"]["order"][0] for b in srv.requests)
    assert pinned == sorted(PROVIDERS[r.replica] for r in recs)  # replica = pinned index
    for arm in ("OR", "OR-K"):
        srv = FakeOpenAI(provider="Alpha", cost=0.01)
        go(arm, s, srv)
        assert all("provider" not in b for b in srv.requests)
    srv = FakeOpenAI(provider="Alpha")
    go("OR", s, srv)
    assert all("session_id" not in b for b in srv.requests)


def test_kc_p_same_conversation_same_provider():
    srv = FakeOpenAI(echo_pin=True)
    recs, _ = go("KC-P", [(0.0, session("a", n_turns=4))], srv)
    assert len({r.replica for r in recs}) == 1
    assert len({tuple(b["provider"]["order"]) for b in srv.requests}) == 1


def conv_of(body):
    return ids(canonicalize({"messages": body["messages"]}, "openai.chat"), TEST_KEY).conv


def test_or_k_sends_conv_as_session_id():
    srv = FakeOpenAI(provider="Beta")
    s = [(0.0, session("sess-a", n_turns=3)), (0.0, session("sess-b", n_turns=3))]
    recs, meta = go("OR-K", s, srv)
    assert len(srv.requests) == 6
    for b in srv.requests:
        assert b["session_id"] == conv_of(b)  # of the salted body as sent
        assert "sess-" not in b["session_id"] and b["session_id"] not in ("sess-a", "sess-b")
    by_sess = {}
    for b in srv.requests:
        by_sess.setdefault(b["messages"][1]["content"].split("w")[0], set()).add(b["session_id"])
    assert all(len(v) == 1 for v in by_sess.values())  # stable over the session
    assert len({b["session_id"] for b in srv.requests}) == 2
    assert all(r.replica == 1 for r in recs)  # provider "Beta" -> index 1


def test_nonce_one_per_arm_and_recorded():
    srv = FakeOpenAI(provider="alpha")
    s = [(0.0, session("a")), (0.0, session("b"))]
    _, meta = go("OR", s, srv)
    heads = {b["messages"][0]["content"] for b in srv.requests}
    assert len(heads) == 1
    assert heads == {f"[arm {meta['nonce']}] You are an agent."}
    srv2 = FakeOpenAI(provider="alpha")
    _, meta2 = go("OR", s, srv2)
    assert meta2["nonce"] != meta["nonce"]
    assert meta["providers"] == PROVIDERS and meta["model"] == "vendor/big-model"


# --- provider -> replica ---


def test_or_replica_from_response_provider():
    s = [(0.0, session("a", n_turns=1))]
    recs, _ = go("OR", s, FakeOpenAI(provider="gamma"))
    assert recs[0].replica == 2 and recs[0].policy == "OR" and recs[0].part == "part3"
    recs, _ = go("OR", s, FakeOpenAI(provider="Unknown-Co"))
    assert recs[0].replica == -1
    recs, _ = go("OR", s, FakeOpenAI(provider=None))
    assert recs[0].replica == -1


def test_pinning_failure_is_provider_mismatch():
    s = [(0.0, session("a", n_turns=1))]
    recs, meta = go("RR-P", s, FakeOpenAI(provider="gamma"))  # RR picks alpha first
    assert recs[0].error == "provider_mismatch" and recs[0].replica == 0
    assert recs[0].ttft_s is None
    assert meta["provider_mismatches"] == 1


# --- usage ---


def test_cost_and_cached_recorded():
    recs, _ = go("OR", [(0.0, session("a"))], FakeOpenAI(provider="alpha", cost=0.0123))
    assert all(r.cost_usd == pytest.approx(0.0123) and r.cached_tokens == 48 for r in recs)
    assert all(r.ttft_s is not None and r.prompt_tokens == 100 for r in recs)
    recs, _ = go("OR", [(0.0, session("a"))], FakeOpenAI(provider="alpha", no_details=True))
    assert all(r.cached_tokens is None and r.cost_usd is None for r in recs)


def test_429_recorded():
    recs, _ = go("RR-P", [(0.0, session("a"))], FakeOpenAI(status=429))
    assert [r.error for r in recs] == ["429", "429"]
    assert all(r.ttft_s is None and r.cost_usd is None for r in recs)


# --- budget ---


def test_budget_stop():
    # the key counter starts at 10 and each request bills 20: spend reaches 45 after 3 requests
    srv = FakeOpenAI(provider="alpha", cost=20.0, key_usage=10.0, bill=20.0)
    recs, meta = go("OR", [(0.0, session("a", n_turns=8))], srv, stop_usd=45.0)
    assert len(recs) == 3 == len(srv.requests)
    assert meta["stopped_by_budget"] is True
    assert meta["spend_before"] == 10.0 and meta["spend_after"] == 70.0
    assert all(r.error is None for r in recs)  # in-flight records kept, nothing lost


def test_budget_not_hit_runs_everything():
    srv = FakeOpenAI(provider="alpha", key_usage=5.0, bill=0.01)
    recs, meta = go("OR", [(0.0, session("a", n_turns=4))], srv)
    assert len(recs) == 4 and meta["stopped_by_budget"] is False
    assert srv.key_calls >= 2


def test_budget_counts_reported_costs_when_key_lags():
    srv = FakeOpenAI(provider="alpha", cost=30.0, key_usage=0.0, bill=0.0)  # key never moves
    recs, meta = go("OR", [(0.0, session("a", n_turns=8))], srv, stop_usd=45.0)
    assert len(recs) == 2 and meta["stopped_by_budget"] is True


def test_key_endpoint_failure_stops_without_sending():
    srv = FakeOpenAI(provider="alpha", key_status=500)
    recs, meta = go("OR", [(0.0, session("a"))], srv)
    assert recs == [] and srv.requests == []
    assert meta["stopped_by_budget"] is True and meta["stop_reason"] == "key_error"


SLOW = {**CFG, "gap": {"mu": -1.5, "sigma": 0.05}}  # ~0.22 s between turns


def test_key_endpoint_failure_midrun_stops():
    srv = FakeOpenAI(provider="alpha", cost=0.01)
    original_key = srv._key

    async def key(request):
        if srv.requests:  # after the first request the key endpoint breaks
            srv.key_status = 500
        return await original_key(request)

    srv._key = key
    recs, meta = go("OR", [(0.0, session("a", n_turns=5))], srv, cfg=SLOW)
    assert len(recs) == 1 and meta["stopped_by_budget"] is True
    assert meta["stop_reason"] == "key_error"


def test_response_without_cost_triggers_immediate_refresh():
    # no usage.cost: the key counter is the only signal; the background tick is an hour away
    srv = FakeOpenAI(provider="alpha", key_usage=0.0, bill=50.0)
    recs, meta = go("OR", [(0.0, session("a", n_turns=5))], srv, cfg=SLOW, key_interval_s=3600.0)
    assert len(recs) == 1 and meta["stopped_by_budget"] is True and meta["stop_reason"] == "budget"


def test_gate_never_waits_on_the_key_endpoint():
    srv = FakeOpenAI(provider="alpha", cost=0.01, key_delay=1.0)
    recs, meta = go("OR", [(0.0, session("a", n_turns=4))], srv, key_interval_s=0.01)
    assert len(recs) == 4
    assert max(srv.request_times) - min(srv.request_times) < 0.5  # schedule not held by /key


def test_stop_ends_promptly_instead_of_idling_through_the_schedule():
    import time

    long_gap = {**CFG, "gap": {"mu": 3.0, "sigma": 0.05}}  # ~20 s gaps
    srv = FakeOpenAI(provider="alpha", cost=100.0)
    t0 = time.monotonic()
    recs, meta = go(
        "OR", [(0.0, session("a", n_turns=4)), (0.5, session("b", 4))], srv, cfg=long_gap
    )
    assert time.monotonic() - t0 < 5.0
    assert meta["stopped_by_budget"] is True and 1 <= len(recs) <= 2


def test_failed_closing_read_is_not_a_budget_stop():
    srv = FakeOpenAI(provider="alpha", cost=0.01)
    original_key = srv._key
    calls = []

    async def key(request):
        calls.append(1)
        if len(calls) > 1:  # baseline fine, every later read (incl. the closing one) fails
            srv.key_status = 500
        return await original_key(request)

    srv._key = key
    recs, meta = go("OR", [(0.0, session("a", n_turns=1))], srv, key_interval_s=3600.0)
    assert len(recs) == 1 and meta["spend_after"] is None and meta["spend_after_error"] is True
    assert meta["stopped_by_budget"] is False


def test_baseline_given_is_the_start_of_spend():
    srv = FakeOpenAI(provider="alpha", key_usage=100.0)
    s = [(0.0, session("a", n_turns=2))]
    recs, meta = go("OR", s, srv, baseline=50.0, stop_usd=45.0)  # 50 spent already >= 45
    assert recs == [] and meta["stopped_by_budget"] is True and meta["spend_before"] == 50.0
    recs, meta = go("OR", s, FakeOpenAI(provider="alpha", key_usage=100.0), baseline=60.0)
    assert len(recs) == 2 and meta["stopped_by_budget"] is False


def test_key_checked_at_least_every_interval():
    srv = FakeOpenAI(provider="alpha", cost=0.01)
    go("OR", [(0.0, session("a", n_turns=6))], srv, key_interval_s=3600.0)
    assert srv.key_calls == 2  # baseline and closing read; gates never fetch


# --- the key never leaks ---


def test_api_key_only_in_authorization_header():
    srv = FakeOpenAI(provider="alpha", cost=0.01)
    recs, meta = go("OR-K", [(0.0, session("a"))], srv)
    assert set(srv.key_auth) == {f"Bearer {SECRET}"}
    dumped = json.dumps([r.__dict__ for r in recs]) + json.dumps(meta, default=str)
    dumped += json.dumps(srv.requests)
    assert SECRET not in dumped


def test_api_key_not_in_error_records():
    srv = FakeOpenAI(provider="alpha", delay=0.5)
    recs, meta = go("OR", [(0.0, session("a"))], srv, timeout_s=0.05)
    assert recs and all(r.error is not None for r in recs)
    assert SECRET not in json.dumps([r.__dict__ for r in recs]) + json.dumps(meta, default=str)


# --- predicted tokens ---


def chars(msgs):
    return sum(len(json.dumps(m)) for m in msgs)


def padded_session(sid, nonce="0123456789abcdef"):
    """Turn 1 is exactly 3/5 of turn 2's characters (after salting with `nonce`)."""
    sysm = {"role": "system", "content": f"[arm {nonce}] sys"}
    u1 = {"role": "user", "content": "q" * 50}
    while chars([sysm, u1]) % 3:
        u1["content"] += "q"
    t1 = chars([sysm, u1])
    a1 = {"role": "assistant", "content": "r" * 20}
    u2 = {"role": "user", "content": "z"}
    u2["content"] += "z" * (t1 * 5 // 3 - chars([sysm, u1, a1, u2]))
    assert chars([sysm, u1, a1, u2]) * 3 == t1 * 5
    head = {"role": "system", "content": "sys"}
    turns = (
        Turn(sid, 0, {"model": "bench", "messages": [head, u1]}, 0, 5),
        Turn(sid, 1, {"model": "bench", "messages": [head, u1, a1, u2]}, 0, 5),
    )
    return Session(sid, sid, "test", turns)


def test_predicted_tokens():
    nonce = "0123456789abcdef"
    sess = padded_session("a", nonce)
    recs, _ = go("OR", [(0.0, sess)], FakeOpenAI(provider="alpha", prompt_tokens=101), nonce=nonce)
    r0, r1 = sorted(recs, key=lambda r: r.turn)
    assert r0.predicted_tokens == 0  # nothing earlier in this arm
    assert r1.predicted_tokens == 60  # floor(0.6 * 101)


def test_predicted_tokens_head_only_across_sessions():
    nonce = "0123456789abcdef"
    s1, s2 = padded_session("a", nonce), padded_session("b", nonce)
    other = {"role": "user", "content": "different " * 10}
    s2 = Session(
        "b",
        "b",
        "test",
        tuple(
            Turn("b", t.index, {**t.body, "messages": [t.body["messages"][0], other]}, 0, 5)
            for t in s2.turns[:1]
        ),
    )
    recs, _ = go(
        "OR",
        [(0.0, s1), (0.5, s2)],
        FakeOpenAI(provider="alpha", prompt_tokens=100),
        nonce=nonce,
    )
    b0 = next(r for r in recs if r.session == "b")
    head = chars([{"role": "system", "content": f"[arm {nonce}] sys"}])
    assert b0.predicted_tokens == 100 * head // chars(
        [{"role": "system", "content": f"[arm {nonce}] sys"}, other]
    )


# --- dry run ---


def rec(session, turn, cost, error=None):
    return Record("part3", "RR-P", session, turn, 0, 1000, 10, 0.5, "policy", 0.0, error, cost)


def test_dry_run_estimate():
    recs = [rec("a", 0, 0.02), rec("a", 1, 0.04), rec("a", 2, 0.06), rec("a", 3, None, "429")]
    est = dry_run_estimate(recs, 10, stop_usd=45.0, arms=4)
    assert est["cost_per_turn"] == pytest.approx(0.04)
    assert est["turns_per_session"] == 4
    assert est["projected_total_per_arm"] == pytest.approx(0.04 * 4 * 10)
    assert est["projected_total_all_arms"] == pytest.approx(0.04 * 4 * 10 * 4)
    assert est["sessions_fit_under_stop"] == int(45.0 / (0.04 * 4 * 4))
    assert dry_run_estimate([], 10)["cost_per_turn"] is None


# --- cli ---


def test_cli_registered():
    args = cli.build_parser().parse_args(["run-openrouter", "--dry-run"])
    assert args.stop_usd == 45.0 and args.arms == "RR-P,KC-P,OR,OR-K" and args.dry_run


def test_cli_requires_env_key(monkeypatch, capsys):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert cli.main(["run-openrouter", "--dry-run"]) == 2
    assert "OPENROUTER_API_KEY" in capsys.readouterr().err


# --- cli end to end (fake server on a background loop) ---


@pytest.fixture
def served():
    import threading

    srv = FakeOpenAI(provider="alpha", echo_pin=True, cost=0.5, key_usage=3.0, bill=0.5)
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(srv.__aenter__())
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    ready.wait(5)
    yield srv
    asyncio.run_coroutine_threadsafe(srv.__aexit__(None, None, None), loop).result(5)
    loop.call_soon_threadsafe(loop.stop)
    t.join(5)


def cli_setup(tmp_path):
    from kvbench.workload import write_workload

    cfg = json.loads(cli.Path(cli.DEFAULT_CONFIG).read_text())
    cfg["part3"] = {"model": "vendor/big-model", "providers": PROVIDERS}
    cfg["gap"] = {"mu": -6.0, "sigma": 0.1}
    cfg["rate_per_s"] = {"low": 50.0, "high": 50.0}
    path = tmp_path / "v1.json"
    path.write_text(json.dumps(cfg))
    wl = tmp_path / "workload.jsonl"
    write_workload(wl, [session("a", 3), session("b", 3)])
    return ["--config", str(path), "--results-dir", str(tmp_path / "res"), "--workload", str(wl)]


def test_cli_dry_run_prints_estimate(tmp_path, served, monkeypatch, capsys):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    argv = ["run-openrouter", "--dry-run", "--base-url", served.url + "/api/v1"]
    assert cli.main(argv + cli_setup(tmp_path)) == 0
    cap = capsys.readouterr()
    est = json.loads(cap.out.strip().splitlines()[-1])["dry_run"]
    assert est["cost_per_turn"] == 0.5 and est["turns_per_session"] == 3
    assert est["sessions_planned"] == 2 and est["sessions_fit_under_stop"] == 45 // 6
    assert len(served.requests) == 3 and SECRET not in cap.out + cap.err


def test_cli_arms_run_concurrently_and_a_stop_truncates_all_at_one_point(
    tmp_path, served, monkeypatch, capsys
):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    argv = ["run-openrouter", "--arms", "OR,OR-K", "--stop-usd", "2.0"]
    argv += ["--base-url", served.url + "/api/v1"] + cli_setup(tmp_path)
    assert cli.main(argv) == 1  # stopped by budget
    out = tmp_path / "res" / "v1" / "part3"
    rows = {
        arm: [json.loads(line) for line in (out / f"{arm}.jsonl").read_text().splitlines()]
        for arm in ("OR", "OR-K")
    }
    for arm, rs in rows.items():
        assert rs and rs[0]["setting"]["stopped_by_budget"] is True and rs[0]["policy"] == arm
    assert rows["OR"][0]["setting"]["nonce"] != rows["OR-K"][0]["setting"]["nonce"]
    total = sum(map(len, rows.values()))
    assert 4 <= total < 12  # 12 planned (2 sessions x 3 turns x 2 arms); 0.5 each, cap 2.0
    assert abs(len(rows["OR"]) - len(rows["OR-K"])) <= 2  # neither arm starved
    assert SECRET not in "".join((out / f"{a}.jsonl").read_text() for a in rows)
    assert SECRET not in capsys.readouterr().out


def test_run_arms_share_one_budget_and_schedule():
    from kvbench.drive_openrouter import run_arms

    srv = FakeOpenAI(provider="alpha", echo_pin=True, cost=1.0, bill=1.0)
    s = [(0.0, session("a", n_turns=6)), (0.0, session("b", n_turns=6))]

    async def main():
        async with srv:
            return await run_arms(
                ["RR-P", "KC-P", "OR", "OR-K"],
                s,
                {**CFG, "gap": {"mu": -3.0, "sigma": 0.05}},
                api_key=SECRET,
                stop_usd=20.0,
                base_url=srv.url + "/api/v1",
                key_interval_s=0.02,
            )

    out = asyncio.run(main())
    counts = {a: len(r) for a, (r, _) in out.items()}
    assert 20 <= sum(counts.values()) <= 28  # one shared sum, not 20 per arm
    assert max(counts.values()) - min(counts.values()) <= 4
    assert len({m["nonce"] for _, m in out.values()}) == 4
    assert all(m["stopped_by_budget"] for _, m in out.values())


# --- provider prices and the cost index (ruling R19) ---


def test_prices_recorded_and_cost_index_per_record():
    srv = FakeOpenAI(echo_pin=True, cost=0.01, prompt_tokens=100)
    recs, meta = go("RR-P", [(0.0, session("a", n_turns=3))], srv)
    assert srv.endpoints_calls == ["vendor/big-model"]
    assert meta["prices"] == {
        "alpha": {"prompt": pytest.approx(1e-6), "cache_read": pytest.approx(1e-7)},
        "beta": {"prompt": pytest.approx(2e-6), "cache_read": pytest.approx(5e-7)},
        "gamma": {"prompt": pytest.approx(4e-6), "cache_read": None},
    }
    price = {0: 1e-6, 1: 2e-6, 2: 4e-6}
    for r in recs:
        assert r.cost_index == pytest.approx(0.01 / (100 * price[r.replica]))


def test_cost_index_of_or_arms_uses_the_serving_provider():
    s = [(0.0, session("a", n_turns=1))]
    (r,), _ = go("OR", s, FakeOpenAI(provider="Beta", cost=0.02, prompt_tokens=200))
    assert r.cost_index == pytest.approx(0.02 / (200 * 2e-6))
    (r,), _ = go("OR", s, FakeOpenAI(provider="Unknown-Co", cost=0.02))
    assert r.cost_usd == pytest.approx(0.02) and r.cost_index is None
    (r,), _ = go("OR", s, FakeOpenAI(provider="Beta", status=500))
    assert r.cost_index is None


@pytest.mark.parametrize(
    "server",
    [
        dict(endpoints_status=500),
        dict(prices={"Alpha": (1e-6, 1e-7), "Beta": (2e-6, None)}),  # gamma not listed
        dict(prices={"Alpha": (None, 1e-7), "Beta": (2e-6, None), "Gamma": (1e-6, None)}),
    ],
)
def test_unreadable_prices_refuse_to_start(server):
    from kvbench.drive_openrouter import PriceReadError

    srv = FakeOpenAI(echo_pin=True, cost=0.01, **server)
    with pytest.raises(PriceReadError):
        go("RR-P", [(0.0, session("a"))], srv)
    assert srv.requests == []


def test_cli_refuses_when_prices_cannot_be_read(tmp_path, served, monkeypatch, capsys):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    served.endpoints_status = 404
    argv = ["run-openrouter", "--arms", "RR-P", "--base-url", served.url + "/api/v1"]
    assert cli.main(argv + cli_setup(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "price" in err and SECRET not in err
    assert served.requests == [] and not (tmp_path / "res" / "v1" / "part3").exists()
