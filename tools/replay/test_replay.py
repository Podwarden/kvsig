import json

import kvsig
import kvsig_replay as kr

KEY = kvsig.Key(1, b"k" * 32)
SYS = {"role": "system", "content": "You are a careful assistant. " * 40}


def chat(*turns):
    msgs = [SYS]
    for i, t in enumerate(turns):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant", "content": t})
    return {"model": "m", "messages": msgs}


def usage(prompt, cached=None, details=True):
    u = {"prompt_tokens": prompt, "completion_tokens": 5}
    if details:
        u["prompt_tokens_details"] = {} if cached is None else {"cached_tokens": cached}
    return {"usage": u}


def rp(**kw):
    a = dict(ttl=None, scope="global", tolerance=50, tolerance_share=0.0)
    a.update(kw)
    return kr.Replay(KEY, **a)


def test_missing_usage_is_unknown_not_zero():
    r = rp().run(0, {"request": chat("hi"), "response": {"id": "x"}})
    assert r["prompt_tokens"] == kr.UNKNOWN and r["cached_tokens"] == kr.UNKNOWN
    assert r["reusable_tokens_est"] == kr.UNKNOWN and r["verdict"] == kr.UNKNOWN
    assert "response has no usage block" in r["unknown_because"]


def test_missing_cached_field_is_unknown_but_reported_zero_stays_zero():
    a = rp().run(0, {"request": chat("hi"), "response": usage(800, details=False)})
    assert a["prompt_tokens"] == 800 and a["cached_tokens"] == kr.UNKNOWN
    b = rp().run(0, {"request": chat("hi"), "response": usage(800, cached=0)})
    assert b["cached_tokens"] == 0 and b["verdict"] == "agree"


def test_null_and_failed_calls_are_unknown():
    r = rp().run(0, {"request": chat("hi"), "response": {"usage": {"prompt_tokens": None}}})
    assert r["prompt_tokens"] == kr.UNKNOWN
    f = rp().run(0, {"request": chat("hi"), "status": 429, "response": usage(800, 0)})
    assert f["prompt_tokens"] == kr.UNKNOWN and "HTTP 429" in f["unknown_because"][0]
    n = rp().run(0, {"request": chat("hi"), "response": None})
    assert n["cached_tokens"] == kr.UNKNOWN


def test_append_reuses_previous_prefix_and_agrees_with_provider():
    r = rp()
    r.run(0, {"session": "s", "request": chat("q1"), "response": usage(400, 0)})
    o = r.run(1, {"session": "s", "request": chat("q1", "a1", "q2"), "response": usage(420, 380)})
    assert o["reusable_messages"] == 1  # q1 (the system prompt is the head, counted separately)
    assert o["head_reusable"]
    assert o["history"]["change"] == "append"
    assert 0.8 < o["reusable_share"] < 1
    assert o["verdict"] == "agree"


def test_rewrite_is_localised():
    r = rp()
    r.run(0, {"session": "s", "request": chat("q1", "a1", "q2"), "response": usage(420, 0)})
    o = r.run(1, {"session": "s", "request": chat("q1", "a1 (edited by the agent)", "q2"), "response": usage(425, 0)})
    assert o["history"]["change"] == "rewritten"
    assert o["history"]["diverged_at_message"] == 1  # q1 kept, the assistant turn (body message 1) changed
    assert o["reusable_messages"] == 1


def test_repeat_truncated_and_head_change():
    r = rp()
    r.run(0, {"session": "s", "request": chat("q1", "a1", "q2")})
    assert r.run(1, {"session": "s", "request": chat("q1", "a1", "q2")})["history"]["change"] == "repeat"
    assert r.run(2, {"session": "s", "request": chat("q1")})["history"]["change"] == "truncated"
    other = {"model": "m", "messages": [{"role": "system", "content": "new"}, {"role": "user", "content": "q1"}]}
    assert r.run(3, {"session": "s", "request": other})["history"]["change"] == "head_changed"


def test_provider_cache_beyond_kvsig_and_below():
    r = rp()
    o = r.run(0, {"request": chat("q1"), "response": usage(400, 380)})
    assert o["verdict"] == "cached_beyond_kvsig"  # nothing earlier in the file
    r.run(1, {"request": chat("q2"), "response": usage(400, 0)})
    p = r.run(2, {"request": chat("q2", "a", "q3"), "response": usage(420, 0)})
    assert p["verdict"] == "reusable_not_cached"


def test_ttl_expires_prefixes():
    r = rp(ttl=300)
    r.run(0, {"ts": 0, "request": chat("q1"), "response": usage(400, 0)})
    assert r.run(1, {"ts": 1000, "request": chat("q1", "a", "q2"), "response": usage(420, 0)})["reusable_messages"] == 0
    r2 = rp(ttl=300)
    r2.run(0, {"ts": 0, "request": chat("q1")})
    assert r2.run(1, {"ts": 100, "request": chat("q1", "a", "q2")})["reusable_messages"] == 1


def test_anthropic_total_input_and_missing_fields():
    body = {"model": "claude-x", "system": "S" * 500, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    u = {"input_tokens": 20, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0, "output_tokens": 3}
    o = rp().run(0, {"request": body, "response": {"usage": u}})
    assert o["dialect"] == "anthropic.messages" and o["prompt_tokens"] == 1020 and o["cached_tokens"] == 1000
    m = rp().run(0, {"request": body, "dialect": "anthropic.messages", "response": {"usage": {"input_tokens": 20}}})
    assert m["prompt_tokens"] == kr.UNKNOWN and m["cached_tokens"] == kr.UNKNOWN


def test_deepseek_and_responses_layouts():
    d = kr.read_usage({"response": {"usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 64, "prompt_cache_miss_tokens": 36}}}, "openai.chat")
    assert (d.source, d.prompt_tokens, d.cached_tokens) == ("deepseek", 100, 64)
    r = kr.read_usage({"response": {"usage": {"input_tokens": 90, "input_tokens_details": {"cached_tokens": 0}}}}, "openai.responses")
    assert (r.prompt_tokens, r.cached_tokens) == (90, 0)


def test_no_ids_and_skipped():
    r = rp()
    assert r.run(0, {"request": {"foo": 1}})["status"] == "no_ids"
    assert r.run(1, {"response": {}})["status"] == "skipped"


def test_cli_writes_no_prompt_text_and_counts_unknowns(tmp_path):
    secret = "TOP-SECRET-PROMPT-TEXT"
    recs = [
        {"id": "a", "session": "s", "ts": 1, "provider": "p", "request": chat(secret), "response": usage(400, 0)},
        {"id": "b", "session": "s", "ts": 2, "provider": "p", "request": chat(secret, "a", "q"), "response": {}},
    ]
    inp = tmp_path / "in.jsonl"
    inp.write_text("\n".join(json.dumps(r) for r in recs) + "\nnot json\n")
    out, summ = tmp_path / "out.jsonl", tmp_path / "s.md"
    assert kr.main([str(inp), "--out", str(out), "--summary", str(summ)]) == 0
    text = out.read_text() + summ.read_text()
    assert secret not in text
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows[1]["cached_tokens"] == kr.UNKNOWN
    assert "| cached_tokens | 1 | 1 |" in summ.read_text()
