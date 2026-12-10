from dataclasses import asdict

import pytest
from kvbench.policies import Decision, make
from kvbench.sim import PrefixCache, SimSettings, draw_gaps, simulate
from kvbench.tokens import Tokenizer, TurnTable, block_hashes, block_hashes64
from kvbench.workload import Session, Turn, gap_sampler, schedule
from kvsig import TEST_KEY
from tokenizers import Tokenizer as HFTokenizer
from tokenizers import models, pre_tokenizers, trainers

TEMPLATE = (
    "{%- for m in messages -%}<|{{ m.role }}|> {{ m.content or '' }}\n{%- endfor -%}"
    "{%- if add_generation_prompt %}<|assistant|>{% endif -%}"
)
BLOCK = 16


@pytest.fixture(scope="module")
def tok(tmp_path_factory):
    words = " ".join(f"w{i}" for i in range(2000)) + " " + TEMPLATE
    hf = HFTokenizer(models.WordLevel(unk_token="[UNK]"))
    hf.pre_tokenizer = pre_tokenizers.Whitespace()
    hf.train_from_iterator([words], trainers.WordLevelTrainer(special_tokens=["[UNK]"]))
    path = tmp_path_factory.mktemp("tok") / "tokenizer.json"
    hf.save(str(path))
    return Tokenizer.from_files(path, TEMPLATE)


def words(start, n):
    return " ".join(f"w{i}" for i in range(start, start + n))


def session(sid, base, n_turns, chunk=80):
    """Turn k carries 2k+1 messages of distinct words; each session uses its own word range."""
    msgs, turns = [], []
    for k in range(n_turns):
        if k:
            msgs.append({"role": "assistant", "content": words(base + (2 * k - 1) * chunk, chunk)})
        msgs.append({"role": "user", "content": words(base + 2 * k * chunk, chunk)})
        body = {"model": "bench", "messages": list(msgs)}
        turns.append(Turn(sid, k, body, len(str(msgs)), output_tokens=7 + k))
    return Session(sid, sid, "test", tuple(turns))


def settings(**kw):
    base = dict(
        replicas=1,
        cache_tokens=1_000_000,
        max_seqs=8,
        a=0.01,
        b=0.001,
        c=0.02,
        output="fixed",
        fixed_output_tokens=10,
    )
    base.update(kw)
    return SimSettings(**base)


def policy(name, n):
    return make(name, n, guard=2.0, key=TEST_KEY)


def const_gap(value=1.0):
    return lambda: value


def floored_common_prefix(a, b):
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n // BLOCK * BLOCK


def test_second_turn_hits(tok):
    s = session("s", 0, 2)
    recs = simulate([(0.0, s)], policy("RR", 1), settings(), const_gap(), tok)
    assert [(r.turn, r.replica) for r in recs] == [(0, 0), (1, 0)]
    t0 = tok.prompt_tokens(s.turns[0].body)
    t1 = tok.prompt_tokens(s.turns[1].body)
    assert recs[0].cached_tokens == 0
    assert recs[0].prompt_tokens == len(t0)
    assert recs[1].prompt_tokens == len(t1)
    want = floored_common_prefix(t0, t1)
    assert want >= BLOCK * 4
    assert recs[1].cached_tokens == want


def test_rr_misses_across_replicas(tok):
    s = session("s", 0, 2)
    recs = simulate([(0.0, s)], policy("RR", 2), settings(replicas=2), const_gap(), tok)
    assert [r.replica for r in recs] == [0, 1]
    assert recs[1].cached_tokens == 0


def test_eviction(tok):
    """Cache holds two first-turn prompts; a third evicts the least recently used one."""
    a, b, c = session("a", 0, 2), session("b", 500, 2), session("c", 1000, 1)
    sizes = {len(block_hashes(tok.prompt_tokens(x.turns[0].body))) for x in (a, b, c)}
    assert len(sizes) == 1
    p = sizes.pop()
    gaps = iter([100.0, 10.0])  # a's next turn comes late, b's early
    recs = simulate(
        [(0.0, a), (1.0, b), (2.0, c)],
        policy("RR", 1),
        settings(cache_tokens=2 * p * BLOCK),
        lambda: next(gaps),
        tok,
    )
    by = {(r.session, r.turn): r for r in recs}
    assert by[("b", 1)].cached_tokens == p * BLOCK  # b survived c's insert
    assert by[("a", 1)].cached_tokens == 0  # a, the oldest, was evicted


def test_deterministic(tok):
    sessions = [session(f"s{i}", i * 300, 3) for i in range(6)]

    def run():
        sched = schedule(sessions, rate_per_s=2.0, seed=7)
        recs = simulate(
            sched,
            policy("RR", 3),
            settings(replicas=3, max_seqs=1, cache_tokens=1600),
            gap_sampler(0.0, 1.0, seed=7),
            tok,
        )
        # route_us is the policy's own measured wall time, the one non-simulated field
        return [{**asdict(r), "route_us": None} for r in recs]

    first = run()
    assert len(first) == 18
    assert any(r["cached_tokens"] for r in first)  # some hits survive the small cache
    assert len({r["ttft_s"] for r in first}) > 1
    assert first == run()


def test_ttft_includes_queueing(tok):
    s1, s2 = session("x", 0, 1), session("y", 500, 1)
    st = settings(max_seqs=1, a=0.5, b=0.0, c=0.1, fixed_output_tokens=10)
    recs = simulate([(0.0, s1), (0.0, s2)], policy("RR", 1), st, const_gap(), tok)
    by = {r.session: r for r in recs}
    assert by["x"].ttft_s == pytest.approx(0.5)
    # y waits for x to prefill (0.5) and decode (1.0), then prefills itself
    assert by["y"].ttft_s == pytest.approx(2.0)


def test_prefill_counts_uncached_tokens(tok):
    s = session("s", 0, 2)
    st = settings(a=0.0, b=1.0, c=0.0)
    recs = simulate([(0.0, s)], policy("RR", 1), st, const_gap(), tok)
    for r in recs:
        assert r.ttft_s == pytest.approx(r.prompt_tokens - r.cached_tokens)


def test_output_tokens_real_vs_fixed(tok):
    """y queues behind x on one slot, so y's TTFT is x's decode time."""
    x, y = session("x", 0, 1), session("y", 500, 1)  # x's turn 0 has 7 output tokens
    for mode, want in (("real", 7.0), ("fixed", 3.0)):
        st = settings(max_seqs=1, a=0.0, b=0.0, c=1.0, output=mode, fixed_output_tokens=3)
        recs = simulate([(0.0, x), (0.0, y)], policy("RR", 1), st, const_gap(), tok)
        assert {r.session: r.ttft_s for r in recs} == {"x": 0.0, "y": want}


def test_gap_drawn_only_between_turns(tok):
    calls = []

    def gap():
        calls.append(None)
        return 0.5

    simulate([(0.0, session("s", 0, 3))], policy("RR", 1), settings(), gap, tok)
    assert len(calls) == 2


def test_load_counts_running_and_queued(tok):
    seen = []

    class Spy:
        name = "SPY"

        def choose(self, req, load):
            seen.append(list(load))
            return Decision(0, "policy", 0.0)

        def served(self, req, replica):
            pass

        def reset(self):
            seen.clear()

    sessions = [(0.0, session(f"s{i}", i * 300, 1)) for i in range(3)]
    recs = simulate(sessions, Spy(), settings(replicas=2, max_seqs=1), const_gap(), tok)
    assert seen == [[0, 0], [1, 0], [2, 0]]
    assert {r.policy for r in recs} == {"SPY"}
    assert all(r.part == "sim" and r.error is None and r.reason == "policy" for r in recs)


def test_policy_reset_and_fresh_cache(tok):
    s = session("s", 0, 1)
    p = policy("RR", 2)
    first = simulate([(0.0, s)], p, settings(replicas=2), const_gap(), tok)
    second = simulate([(0.0, s)], p, settings(replicas=2), const_gap(), tok)
    assert first[0].replica == second[0].replica == 0
    assert second[0].cached_tokens == 0


def test_cache_lru_pins_and_partial_insert():
    c = PrefixCache(4)
    a = [b"a0", b"a1", b"a2"]
    held = c.acquire(a, 0.0)
    assert held == a
    b = [b"b0", b"b1", b"b2"]
    # a is pinned: only one free slot, so b gets its first block and skips the rest
    held_b = c.acquire(b, 0.0)
    assert held_b == [b"b0"]
    assert c.hit(a, 0.0) == 3 and c.hit(b, 0.0) == 1
    c.release(held)
    c.release(held_b)
    # tail blocks are freed first-to-evict, so a's head outlives its tail
    c.acquire([b"c0"], 0.0)
    assert c.hit(a, 0.0) == 2 and c.hit(b, 0.0) == 1


def test_cache_hit_refreshes_recency():
    c = PrefixCache(4)
    c.release(c.acquire([b"a0", b"a1"], 0.0))
    c.release(c.acquire([b"b0", b"b1"], 0.0))
    c.release(c.acquire([b"a0", b"a1"], 0.0))  # a touched: b is now the LRU
    c.release(c.acquire([b"c0", b"c1"], 0.0))
    assert c.hit([b"a0", b"a1"], 0.0) == 2
    assert c.hit([b"b0", b"b1"], 0.0) == 0


def test_hit_capped_below_full_prompt(tok):
    """A fully cached, block-aligned prompt still recomputes its last block, as in vLLM."""
    body = next(
        b
        for n in range(40, 80)
        if len(
            tok.prompt_tokens(
                b := {"model": "bench", "messages": [{"role": "user", "content": words(0, n)}]}
            )
        )
        % BLOCK
        == 0
    )
    turns = tuple(Turn("s", k, body, 0, output_tokens=1) for k in range(2))
    recs = simulate(
        [(0.0, Session("s", "s", "test", turns))], policy("RR", 1), settings(), const_gap(), tok
    )
    n = len(tok.prompt_tokens(body))
    assert recs[0].prompt_tokens == recs[1].prompt_tokens == n
    assert recs[1].cached_tokens == n - BLOCK


def test_cache_block_usable_only_once_ready():
    c = PrefixCache(8)
    c.acquire([b"a0", b"a1"], 5.0)
    assert c.hit([b"a0", b"a1"], 4.9) == 0
    assert c.hit([b"a0", b"a1"], 5.0) == 2
    # a later toucher does not move an existing block's ready time
    c.acquire([b"a0", b"a1", b"a2"], 9.0)
    assert c.hit([b"a0", b"a1", b"a2"], 6.0) == 2


def test_cache_reinsert_after_eviction_sets_new_ready_time():
    c = PrefixCache(1)
    c.release(c.acquire([b"a0"], 1.0))
    c.release(c.acquire([b"b0"], 2.0))  # evicts a0
    c.release(c.acquire([b"a0"], 7.0))
    assert c.hit([b"a0"], 6.0) == 0
    assert c.hit([b"a0"], 7.0) == 1


def test_prefill_serialized_per_replica(tok):
    """Two requests admitted together: the second prefills after the first."""
    x, y = session("x", 0, 1), session("y", 500, 1)
    st = settings(max_seqs=2, a=0.5, b=0.0, c=0.1, fixed_output_tokens=10)
    recs = simulate([(0.0, x), (0.0, y)], policy("RR", 1), st, const_gap(), tok)
    by = {r.session: r.ttft_s for r in recs}
    assert by == {"x": pytest.approx(0.5), "y": pytest.approx(1.0)}


def test_concurrent_same_prefix_hits_only_computed_blocks(tok):
    """y arrives while x is still prefilling the same prompt; y's prefill waits for x's,
    and only then may it use x's blocks."""
    body = session("x", 0, 1).turns[0].body
    x = Session("x", "x", "test", (Turn("x", 0, body, 0, 1),))
    y = Session("y", "y", "test", (Turn("y", 0, body, 0, 1),))
    n = len(tok.prompt_tokens(body))
    st = settings(max_seqs=2, a=0.0, b=0.01, c=0.0)
    recs = simulate([(0.0, x), (0.001, y)], policy("RR", 1), st, const_gap(), tok)
    rx, ry = recs
    assert rx.cached_tokens == 0
    x_first = rx.ttft_s
    assert x_first == pytest.approx(0.01 * n)
    # y's prefill starts at x's first token, when x's blocks become ready
    hit = min(n // BLOCK, (n - 1) // BLOCK) * BLOCK
    assert ry.cached_tokens == hit
    assert 0.001 + ry.ttft_s == pytest.approx(x_first + 0.01 * (n - hit))


def test_gaps_identical_across_policies(tok):
    sessions = [session(f"s{i}", i * 300, 3) for i in range(4)]
    sched = schedule(sessions, rate_per_s=5.0, seed=3)
    assert draw_gaps(sched, gap_sampler(0.0, 1.0, seed=9)) == draw_gaps(
        sched, gap_sampler(0.0, 1.0, seed=9)
    )
    table = draw_gaps(sched, iter(range(100)).__next__)
    assert table == [[0, 1], [2, 3], [4, 5], [6, 7]]  # session order, then turn order

    for name in ("RR", "LL"):
        n_gaps, at_first_choose = _gap_draws_before_routing(sched, policy(name, 2), tok)
        assert n_gaps == 8
        assert at_first_choose == {8}  # every gap drawn before any routing decision


def _gap_draws_before_routing(sched, inner, tok):
    """Run the sim; return how many gaps were drawn and the counts seen at each choose."""
    calls, seen = [], set()

    def gap():
        calls.append(None)
        return 1.0

    class Watch:
        name = inner.name

        def choose(self, req, load):
            seen.add(len(calls))
            return inner.choose(req, load)

        def served(self, req, replica):
            inner.served(req, replica)

        def reset(self):
            inner.reset()

    simulate(sched, Watch(), settings(replicas=2), gap, tok)
    return len(calls), seen


def test_max_seqs_must_be_positive(tok):
    with pytest.raises(ValueError, match="max_seqs"):
        simulate([], policy("RR", 1), settings(max_seqs=0), const_gap(), tok)


def test_block_hashes64_is_prefix_of_chained_sha256():
    toks = list(range(100, 100 + 70))
    full = block_hashes(toks, 16)
    short = block_hashes64(toks, 16)
    assert short.dtype.name == "uint64"
    assert [int(x) for x in short] == [int.from_bytes(h[:8], "little") for h in full]
    assert len(block_hashes64(list(range(15)), 16)) == 0


def test_turn_table_lookup(tok):
    s = session("s", 0, 3)
    table = TurnTable.build([s], tok, 16)
    for k, t in enumerate(s.turns):
        n, hs = table.get("s", k)
        toks = tok.prompt_tokens(t.body)
        assert n == len(toks)
        assert list(hs) == list(block_hashes64(toks, 16))
    assert table.block == 16


def policies_with_tok(name, n, tok, table=None):
    return make(name, n, guard=1.5, key=TEST_KEY, tokenizer=tok, token_table=table)


def stripped(recs):
    return [{**asdict(r), "route_us": None} for r in recs]


@pytest.mark.parametrize("name", ["RR", "LL", "HDR", "KC", "KP", "TOK"])
def test_table_gives_identical_records(tok, name):
    sessions = [session(f"s{i}", i * 300, 4) for i in range(6)]
    sched = schedule(sessions, rate_per_s=2.0, seed=7)
    st = settings(replicas=3, max_seqs=2, cache_tokens=1600)
    table = TurnTable.build(sessions, tok, st.block)
    plain = simulate(sched, policies_with_tok(name, 3, tok), st, gap_sampler(0.0, 1.0, seed=7), tok)
    fast = simulate(
        sched,
        policies_with_tok(name, 3, None, table),
        st,
        gap_sampler(0.0, 1.0, seed=7),
        None,
        table=table,
    )
    assert any(r.cached_tokens for r in plain)
    assert stripped(plain) == stripped(fast)


def test_table_block_must_match_settings(tok):
    s = session("s", 0, 2)
    table = TurnTable.build([s], tok, 8)
    with pytest.raises(ValueError, match="block"):
        simulate([(0.0, s)], policy("RR", 1), settings(), const_gap(), None, table=table)


def test_tok_with_table_does_not_tokenize(tok):
    s = session("s", 0, 2)
    table = TurnTable.build([s], tok, 16)

    class Boom:
        def prompt_tokens(self, *a, **k):
            raise AssertionError("tokenized")

    recs = simulate(
        [(0.0, s)],
        make("TOK", 1, guard=2.0, key=TEST_KEY, token_table=table),
        settings(),
        const_gap(),
        Boom(),
        table=table,
    )
    assert len(recs) == 2 and recs[1].cached_tokens


def test_tok_requires_tokenizer_or_table():
    with pytest.raises(ValueError):
        make("TOK", 1, guard=2.0, key=TEST_KEY)


def test_cache_counts_evictions():
    c = PrefixCache(2)
    c.release(c.acquire(["a", "b"], 0.0))
    assert c.evictions == 0
    c.release(c.acquire(["c"], 0.0))
    assert c.evictions == 1


def test_records_carry_evicted_tokens(tok):
    """The request that forces an eviction records the evicted tokens; others record 0."""
    a, b, c = session("a", 0, 1), session("b", 500, 1), session("c", 1000, 1)
    p = len(block_hashes(tok.prompt_tokens(a.turns[0].body)))
    recs = simulate(
        [(0.0, a), (1.0, b), (2.0, c)],
        policy("RR", 1),
        settings(cache_tokens=2 * p * BLOCK),
        const_gap(),
        tok,
    )
    by = {r.session: r for r in recs}
    assert by["a"].evicted_tokens == 0 and by["b"].evicted_tokens == 0
    assert by["c"].evicted_tokens == p * BLOCK
