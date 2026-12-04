import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from kvbench.tokens import Tokenizer, block_hashes, fill_output_tokens
from kvbench.workload import trajectory_to_session
from tokenizers import Tokenizer as HFTokenizer
from tokenizers import models, pre_tokenizers, trainers

FIXTURE = Path(__file__).parent / "fixtures" / "trajectory_small.json"

TEMPLATE = (
    "{%- if tools %}TOOLS {{ tools | tojson }}\n{% endif -%}"
    "{%- for m in messages -%}"
    "<|{{ m.role }}|> {{ m.content or '' }}"
    "{%- for c in m.tool_calls or [] %} CALL {{ c.function.name }} {{ c.function.arguments | tojson }}{% endfor %}\n"
    "{%- endfor -%}"
    "{%- if add_generation_prompt %}<|assistant|>{% endif -%}"
)


@pytest.fixture(scope="module")
def tok(tmp_path_factory):
    """A tiny word-level tokenizer trained on the fixture text; no network."""
    corpus = [FIXTURE.read_text(), TEMPLATE]
    hf = HFTokenizer(models.WordLevel(unk_token="[UNK]"))
    hf.pre_tokenizer = pre_tokenizers.Whitespace()
    hf.train_from_iterator(
        corpus, trainers.WordLevelTrainer(special_tokens=["[UNK]", "<|assistant|>"])
    )
    path = tmp_path_factory.mktemp("tok") / "tokenizer.json"
    hf.save(str(path))
    return Tokenizer.from_files(path, TEMPLATE)


@pytest.fixture
def session():
    traj = json.loads(FIXTURE.read_text())
    return trajectory_to_session(traj, session_id="s1", scaffold="openhands")


def test_block_hashes_chain():
    a = list(range(48))
    b = list(range(32)) + [999] * 16
    ha, hb = block_hashes(a), block_hashes(b)
    assert len(ha) == len(hb) == 3
    assert ha[:2] == hb[:2]
    assert ha[2] != hb[2]


def test_block_hashes_depend_on_whole_prefix():
    a = [1] * 16 + [7] * 16
    b = [2] * 16 + [7] * 16
    assert block_hashes(a)[1] != block_hashes(b)[1]


def test_block_hashes_definition():
    tokens = list(range(32))
    h0 = hashlib.sha256(b"" + b"".join(t.to_bytes(4, "little") for t in tokens[:16])).digest()
    h1 = hashlib.sha256(h0 + b"".join(t.to_bytes(4, "little") for t in tokens[16:])).digest()
    assert block_hashes(tokens) == [h0, h1]


def test_partial_block_ignored():
    assert len(block_hashes(list(range(31)))) == 1
    assert block_hashes(list(range(15))) == []
    assert len(block_hashes(list(range(31)), block=8)) == 3


def test_prompt_tokens_prefix(tok, session):
    turns = session.turns
    for a, b in zip(turns, turns[1:], strict=False):
        ta = tok.prompt_tokens(a.body, add_generation_prompt=False)
        tb = tok.prompt_tokens(b.body)
        assert len(ta) < len(tb)
        assert tb[: len(ta)] == ta


def test_prompt_tokens_generation_prompt_and_tools(tok, session):
    body = session.turns[0].body
    with_gp = tok.prompt_tokens(body)
    without = tok.prompt_tokens(body, add_generation_prompt=False)
    assert with_gp[:-1] == without
    assert tok.prompt_tokens({k: v for k, v in body.items() if k != "tools"}) != with_gp
    assert tok.count("Fix the failing test") > 0


def test_tool_call_arguments_render_as_objects(tok, session):
    # the template sees parsed arguments (as vLLM passes them), not a JSON string
    rendered = tok.render(session.turns[1].body)
    assert 'CALL execute_bash {"command": "ls"}' in rendered
    assert "\\" not in rendered


def test_bos_token_and_loopcontrols(tok, tmp_path):
    path = tmp_path / "tokenizer.json"
    tok._tok.save(str(path))
    tpl = (
        "{{ bos_token }}{% for m in messages %}{% if m.role == 'system' %}{% continue %}{% endif %}"
        "{{ m.content }}{% break %}{% endfor %}{{ eos_token }}{{ strftime_now('%Y') | length }}"
    )
    t = Tokenizer.from_files(path, tpl, bos_token="<s>", eos_token="</s>")
    body = {"messages": [{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}]}
    assert t.render(body) == "<s>hi</s>4"
    assert Tokenizer.from_files(path, tpl).render(body) == "hi4"


def test_fill_output_tokens(tok, session):
    filled = fill_output_tokens(session, tok)
    assert [t.body for t in filled.turns] == [t.body for t in session.turns]
    assert all(t.output_tokens > 0 for t in filled.turns)
    # content-only output counts its text
    plain = replace(session.turns[0], output={"role": "assistant", "content": "Now run the tests."})
    assert fill_output_tokens(replace(session, turns=(plain,)), tok).turns[
        0
    ].output_tokens == tok.count("Now run the tests.")
    none = replace(session.turns[0], output=None)
    assert fill_output_tokens(replace(session, turns=(none,)), tok).turns[0].output_tokens == 0


@pytest.mark.skipif(
    os.environ.get("KVBENCH_NETWORK") != "1", reason="needs network (KVBENCH_NETWORK=1)"
)
def test_real_tokenizer_prefix(session):
    model = os.environ["KVBENCH_TOKENIZER_MODEL"]
    revision = os.environ["KVBENCH_TOKENIZER_REVISION"]
    real = Tokenizer(model, revision)
    turns = session.turns
    ta = real.prompt_tokens(turns[0].body, add_generation_prompt=False)
    tb = real.prompt_tokens(turns[1].body)
    assert tb[: len(ta)] == ta


def test_strftime_now_is_pinned_per_tokenizer(tok, tmp_path, monkeypatch):
    """The template date is fixed when the tokenizer is built: no prefix change at midnight."""
    import datetime as dt

    from kvbench import tokens

    path = tmp_path / "tokenizer.json"
    tok._tok.save(str(path))
    days = iter([dt.datetime(2026, 12, 4, 23, 59, 59), dt.datetime(2026, 12, 5, 0, 0, 1)])

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return next(days)

    monkeypatch.setattr(tokens, "datetime", Clock)
    t = Tokenizer.from_files(path, "{{ strftime_now('%d') }}")
    body = {"messages": []}
    assert t.render(body) == "04"
    assert t.render(body) == "04"  # the clock moved past midnight; the template did not
