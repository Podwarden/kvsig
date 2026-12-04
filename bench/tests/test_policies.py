import pytest
from kvbench.policies import Request, make
from kvbench.tokens import Tokenizer
from kvsig import TEST_KEY
from tokenizers import Tokenizer as HFTokenizer
from tokenizers import models, pre_tokenizers, trainers

TEMPLATE = (
    "{%- for m in messages -%}<|{{ m.role }}|> {{ m.content or '' }}\n{%- endfor -%}"
    "{%- if add_generation_prompt %}<|assistant|>{% endif -%}"
)
N = 4
GUARD = 2.0
AFFINITY = ["HDR", "KC", "KP", "TOK"]


@pytest.fixture(scope="module")
def tok(tmp_path_factory):
    words = " ".join(f"w{i}" for i in range(400)) + " " + TEMPLATE
    hf = HFTokenizer(models.WordLevel(unk_token="[UNK]"))
    hf.pre_tokenizer = pre_tokenizers.Whitespace()
    hf.train_from_iterator([words], trainers.WordLevelTrainer(special_tokens=["[UNK]"]))
    path = tmp_path_factory.mktemp("tok") / "tokenizer.json"
    hf.save(str(path))
    return Tokenizer.from_files(path, TEMPLATE)


def pol(name, tok, guard=GUARD):
    return make(name, N, guard=guard, key=TEST_KEY, tokenizer=tok)


def words(start, n):
    return " ".join(f"w{i}" for i in range(start, start + n))


def body(*msgs):
    out = []
    for i, text in enumerate(msgs):
        out.append({"role": "user" if i % 2 == 0 else "assistant", "content": text})
    return {"model": "bench", "messages": out}


def test_kc_sticky(tok):
    p = pol("KC", tok)
    seen = set()
    for k in range(1, 6, 2):
        d = p.choose(Request(body(*[words(i * 20, 20) for i in range(k)]), "s"), [0] * N)
        assert d.reason == "policy"
        seen.add(d.replica)
    assert len(seen) == 1


def test_kc_ignores_session_field(tok):
    p = pol("KC", tok)
    b = body("hello there")
    assert p.choose(Request(b, "a"), [0] * N).replica == p.choose(Request(b, "b"), [0] * N).replica


def test_hdr_uses_session_only(tok):
    p = pol("HDR", tok)
    picks = {p.choose(Request(body(f"m{i}"), "same"), [0] * N).replica for i in range(5)}
    assert len(picks) == 1
    spread = {p.choose(Request(body("x"), f"s{i}"), [0] * N).replica for i in range(40)}
    assert len(spread) == N


def test_kp_longest_prefix(tok):
    p = pol("KP", tok)
    a = body("shared head msg", "answer a", "a-only question")
    p.served(Request(a, "A"), 2)
    b = body("shared head msg", "different answer")
    # No exact node beyond the first message matches; first message does.
    d = p.choose(Request(b, "B"), [0] * N)
    assert (d.replica, d.reason) == (2, "policy")


def test_kp_prefers_most_recent_and_longest(tok):
    p = pol("KP", tok)
    p.served(Request(body("m0", "m1"), "A"), 1)
    p.served(Request(body("m0", "m1", "m2", "m3"), "A"), 3)
    p.served(Request(body("m0", "other"), "B"), 0)
    # Longest match is m0,m1,m2 -> replica 3 (not most recent node m0 -> 0).
    d = p.choose(Request(body("m0", "m1", "m2", "x", "y"), "C"), [0] * N)
    assert d.replica == 3


def test_kp_unseen_falls_back_to_kc(tok):
    kp, kc = pol("KP", tok), pol("KC", tok)
    b = body("never seen")
    d = kp.choose(Request(b, "s"), [0] * N)
    assert d.replica == kc.choose(Request(b, "s"), [0] * N).replica
    assert d.reason == "miss"


def test_bytes_key_rejected():
    with pytest.raises(TypeError):
        make("KC", N, guard=GUARD, key=b"\x00" * 32)


def test_tok_tokenizer_failure_is_labelled(caplog):
    class Broken:
        def prompt_tokens(self, body, add_generation_prompt=True):
            raise RuntimeError("boom")

    p = make("TOK", N, guard=GUARD, key=TEST_KEY, tokenizer=Broken())
    with caplog.at_level("WARNING"):
        ds = [p.choose(Request(body("x"), "s"), [3, 1, 2, 5]) for _ in range(3)]
        p.served(Request(body("x"), "s"), 0)
    assert [(d.replica, d.reason) for d in ds] == [(1, "no_tokens")] * 3
    assert len([r for r in caplog.records if "tokenization failed" in r.message]) == 1


def test_tok_longest_block_prefix(tok):
    p = pol("TOK", tok)
    a = body(words(0, 60), words(60, 60))
    p.served(Request(a, "A"), 3)
    b = body(words(0, 60), words(200, 60))
    d = p.choose(Request(b, "B"), [0] * N)
    assert (d.replica, d.reason) == (3, "policy")


def test_tok_unseen_is_ll(tok):
    p = pol("TOK", tok)
    load = [5, 3, 1, 2]
    d = p.choose(Request(body(words(0, 60)), "s"), load)
    assert d.replica == pol("LL", tok).choose(Request(body("x"), "s"), load).replica == 2
    assert d.reason == "miss"


def test_tok_requires_tokenizer():
    with pytest.raises(ValueError):
        make("TOK", N, guard=GUARD, key=TEST_KEY)


@pytest.mark.parametrize("name", ["KC", "KP"])
def test_no_ids_falls_back(tok, name):
    p = pol(name, tok)
    d = p.choose(Request({"not": "a chat body"}, "s"), [3, 1, 2, 5])
    assert (d.replica, d.reason) == (1, "no_ids")
    p.served(Request({"not": "a chat body"}, "s"), 1)


def test_guard_same_for_all(tok):
    load = [10, 0, 0, 0]
    for name in AFFINITY:
        p = pol(name, tok)
        # Find a request whose unguarded preference is replica 0.
        for i in range(200):
            req = Request(body(words(i, 60)), f"s{i}")
            p.served(req, 0)  # KP/TOK remember it on 0; HDR/KC ignore history
            if p.choose(req, [0] * N).replica == 0:
                break
        else:
            pytest.fail(f"{name}: no request prefers replica 0")
        d = p.choose(req, load)
        assert (d.reason, d.replica) == ("overload", 1), name


def test_guard_boundary(tok):
    p = pol("KP", tok, guard=2.0)
    b = body("boundary")
    p.served(Request(b, "s"), 0)
    # mean = 2, preferred load 4 == guard * mean -> not overloaded
    assert p.choose(Request(b, "s"), [4, 2, 1, 1]).reason == "policy"
    assert p.choose(Request(b, "s"), [5, 2, 1, 0]).reason == "overload"


def test_rr_cycles(tok):
    p = pol("RR", tok)
    got = [p.choose(Request(body("x"), "s"), [9, 0, 0, 0]).replica for _ in range(6)]
    assert got == [0, 1, 2, 3, 0, 1]
    p.reset()
    assert p.choose(Request(body("x"), "s"), [0] * N).replica == 0


def test_ll_picks_min(tok):
    p = pol("LL", tok)
    assert p.choose(Request(body("x"), "s"), [3, 1, 1, 2]).replica == 1


def test_reset_forgets(tok):
    kp, t = pol("KP", tok), pol("TOK", tok)
    b = body(words(0, 60), words(60, 60))
    for p in (kp, t):
        p.served(Request(b, "A"), 3)
        assert p.choose(Request(b, "B"), [0] * N).replica == 3
        p.reset()
    # After reset: KP falls back to KC, TOK to LL.
    assert t.choose(Request(b, "B"), [4, 4, 0, 4]).replica == 2
    assert (
        kp.choose(Request(b, "B"), [0] * N).replica
        == pol("KC", tok).choose(Request(b, "B"), [0] * N).replica
    )


def test_route_us_recorded(tok):
    d = pol("TOK", tok).choose(Request(body(words(0, 60)), "s"), [0] * N)
    assert d.route_us > 0


def test_deterministic_across_instances(tok):
    b = body("stable")
    assert (
        pol("KC", tok).choose(Request(b, "s"), [0] * N).replica
        == pol("KC", tok).choose(Request(b, "s"), [0] * N).replica
    )
