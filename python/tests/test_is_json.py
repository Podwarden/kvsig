"""The non-recursive validity check agrees with json.loads, at any depth."""

import json
import random

import pytest

from kvsig.model import Budget, _is_json, _reject_constant, tool_args

CASES = [
    "",
    " ",
    "1",
    "-0",
    "01",
    "1.",
    ".5",
    "1e5",
    "1E+5",
    "-1.5e-3",
    "--1",
    "+1",
    "true",
    "false",
    "null",
    "tru",
    "nul",
    "NaN",
    "Infinity",
    "-Infinity",
    '""',
    '"a"',
    '"\\u00e9"',
    '"\\ud800"',
    '"\\x"',
    '"a',
    '"\t"',
    '"\\n"',
    "[]",
    "[ ]",
    "[1]",
    "[1,]",
    "[,1]",
    "[1 2]",
    "[[]]",
    "[[]",
    "[]]",
    "{}",
    '{"a":1}',
    '{"a" : 1 , "b":[true]}',
    '{"a"}',
    '{"a":}',
    "{1:2}",
    '{"a":1,}',
    "{,}",
    '{"a":1}}',
    "[}",
    "{]",
    " [1] ",
    "[1] x",
    "1 1",
    '["a",{"b":[null,{"c":-2.5e3}]}]',
    "\ufeff[]",
    "[\u00a0]",
    "[1]\n",
]


def _loads_ok(text):
    try:
        json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False
    return True


@pytest.mark.parametrize("text", CASES)
def test_agrees_with_json_loads(text):
    assert _is_json(text) == _loads_ok(text)


def test_agrees_on_random_text():
    rng = random.Random(7)
    alphabet = '[]{},:" 0123456789.-eEtruefalsn\\'
    for _ in range(20000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
        assert _is_json(text) == _loads_ok(text), text


@pytest.mark.parametrize("depth", [2000, 5000, 100000])
def test_deep(depth):
    assert not _is_json("[" * depth)
    assert not _is_json("[" * depth + "]" * (depth - 1))
    assert _is_json("[" * depth + "]" * depth)
    assert _is_json('{"a":' * depth + "1" + "}" * depth)


def test_deep_invalid_arguments_are_raw():
    raw = "[" * 5000
    assert tool_args(raw, Budget(1_000_000)) == ("args_raw", raw)
