"""Differential fuzz: the native backend and the pure-Python reference must give
byte-identical canonical forms, ids and loose forms, or both give None.

Skipped unless ``kvsig.IMPL == "native"`` (run the suite with
``KVSIG_IMPL=native``). ``KVSIG_FUZZ_N`` sets the number of cases per test
(default 400); ``KVSIG_FUZZ_SEED`` the first seed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import struct
import sys
from typing import Any

import pytest

import kvsig
from kvsig import _native_api
from kvsig.loose import LOOSE_V1, LOOSE_V2, WHITESPACE_V1, LooseProfile
from kvsig.model import DEFAULT_MAX_BYTES

if kvsig.IMPL != "native":
    pytest.skip("needs KVSIG_IMPL=native (and kvsig-native installed)", allow_module_level=True)

N = int(os.environ.get("KVSIG_FUZZ_N", "400"))
SEED0 = int(os.environ.get("KVSIG_FUZZ_SEED", "0"))
K1 = kvsig.Key(1, bytes(range(32)))
K2 = kvsig.Key(7, bytes([9]) * 32)
DIALECTS = ["openai.chat", "anthropic.messages", "openai.responses"]


@pytest.fixture(autouse=True)
def _quiet():
    # both backends log (rightly) when a hostile value trips an internal error
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


# ----------------------------------------------------------- value generators

WORDS = ["hello", "world", "Fix the bug", "def f(x):\n    return x", "ok", "a b", "tool", "x" * 40]
SPACES = [" ", "  ", "\t", "\n", "\r\n", " ", "　", "\x1c", "\x1f", " ", " ", "\x0b"]
ODD = [
    "",
    "İİ",
    "Σ",
    "café",
    "é",
    "\U0001f600",
    "\ud800",
    "\udfff",
    "\ud83d",
    "\ude00",
    chr(0xD83D) + chr(0xDE00),
    "a\ud800b",
    "\x00",
    "\x7f",
    " ",
    "﻿",
    "�",
    "<",
    "</system-reminder>",
    "</",
]
TAGS = [
    "<system-reminder>",
    "</system-reminder>",
    "<SYSTEM-REMINDER>",
    "<environment_context>",
    "</Environment_Context>",
]
DATES = [
    "2026-11-20",
    "  2026-11-20T10:00:00Z ",
    "2026-11-20 10:00",
    "2026-11-20T10:00:00.123+01:00",
    "2026-11-20T10:00:00+0100",
    "٢026-11-20",
    "2026-1-20",
    "2026-11-20T10",
    "2026-11-20 ",
]


def rstr(r: random.Random) -> str:
    n = r.choice([0, 1, 1, 2, 3, 3, 5])
    out = []
    for _ in range(n):
        k = r.random()
        if k < 0.30:
            out.append(r.choice(WORDS))
        elif k < 0.45:
            out.append(r.choice(SPACES))
        elif k < 0.65:
            out.append(r.choice(ODD))
        elif k < 0.75:
            out.append(r.choice(TAGS))
        elif k < 0.85:
            out.append("\n" + r.choice(DATES) + r.choice(["\n", "", "\r\n", " x\n"]))
        elif k < 0.9:
            out.append(
                "".join(
                    chr(r.choice([0xD800, 0xDBFF, 0xDC00, 0xDFFF, 65, 0x1F600]))
                    for _ in range(r.randint(1, 4))
                )
            )
        elif k < 0.95:
            out.append(r.choice(WORDS) * r.randint(50, 500))
        else:
            out.append("".join(chr(r.randint(0, 0x2FFF)) for _ in range(r.randint(1, 6))))
    return "".join(out)


def rnum(r: random.Random) -> Any:
    k = r.random()
    if k < 0.3:
        return r.randint(-5, 5)
    if k < 0.45:
        return r.choice(
            [
                2**53,
                2**53 + 1,
                -(2**53) - 1,
                2**63,
                2**64 + 1,
                10**30,
                -(10**30),
                10**400,
                -(10**400),
                2**1024,
            ]
        )
    if k < 0.55:
        return r.choice(
            [
                0.0,
                -0.0,
                1.0,
                0.1,
                1e21,
                1e-7,
                5e-324,
                1.7976931348623157e308,
                float("inf"),
                float("-inf"),
                float("nan"),
                123456789012345680000.0,
                0.000001,
                1.5e300,
            ]
        )
    return (
        struct.unpack(">d", struct.pack(">Q", r.getrandbits(64)))[0]
        if r.random() < 0.5
        else r.random() * 10 ** r.randint(-10, 25)
    )


def rjson(r: random.Random, depth: int = 0) -> Any:
    k = r.random()
    if depth > 4 or k < 0.35:
        c = r.random()
        if c < 0.3:
            return rstr(r)
        if c < 0.55:
            return rnum(r)
        return r.choice([None, True, False])
    if k < 0.65:
        return [rjson(r, depth + 1) for _ in range(r.randint(0, 4))]
    d: dict[str, Any] = {}
    for _ in range(r.randint(0, 4)):
        d[
            r.choice(
                [
                    "a",
                    "b",
                    "type",
                    "x",
                    "cache_control",
                    "\ud800",
                    "\udfff",
                    "é",
                    "z",
                    "10",
                    "2",
                    rstr(r),
                ]
            )
        ] = rjson(r, depth + 1)
    return d


def json_text(r: random.Random) -> str:
    """JSON text, valid or hostile, for tool-call arguments."""
    k = r.random()
    if k < 0.35:
        return json.dumps(rjson(r), ensure_ascii=r.random() < 0.5)
    if k < 0.45:
        return json.dumps(rjson(r), ensure_ascii=False).replace('"a"', '"a"') + r.choice(
            ["", " ", "\n", "x", ",", "]"]
        )
    pool = [
        '{"a":1,"a":2}',
        '{"\\ud800":1,"\\udfff":2,"\\ud800":3}',
        '{"b":1,"a":{"y":1,"x":[1,2,{"q":1}]}}',
        '"\\ud83d\\ude00"',
        '"\\ud83d" ',
        '"\\ude00\\ud83d"',
        '["\\u0000\\u001f\\u007f"]',
        "[1E400,-1E400,1e21,1e-7,-0,-0.0,0.1,1.0,100000000000000000000000]",
        "[9007199254740993,123456789012345678901234567890]",
        "01",
        "1.",
        ".5",
        "[1,]",
        '{"a":1,}',
        "NaN",
        "[Infinity]",
        "-Infinity",
        "﻿{}",
        "\x0c{}",
        '"a\tb"',
        '"\\x41"',
        '"\\u12"',
        "{'a':1}",
        "",
        "   ",
        "null",
        "true",
        "  [1 , 2 ]\n",
        "[" * r.randint(1, 300),
        "[" * r.randint(1, 200) + "]" * r.randint(1, 200),
        "[" * 129 + "]" * 129,
        "[" * 128 + "]" * 128,
        '{"a":' * 130 + "1" + "}" * 130,
        # json.loads gives up at about 1000 levels on 3.10/3.11 (depending on how deep the
        # caller already is) and at about 10000 on 3.12+; the native parser follows 3.12+.
        *(["[" * 5000, "[" * 3000 + "]" * 3000] if sys.version_info >= (3, 12) else []),
        "9" * 5000,
        "-" + "9" * 300,
        "1" + "0" * 4000,
        "1" + "0" * 3998,
        "1" + "0" * 3999,
    ]
    return r.choice(pool)


def rdata_url(r: random.Random) -> str:
    raw = bytes(r.getrandbits(8) for _ in range(r.randint(0, 40)))
    b = base64.b64encode(raw).decode()
    mime = r.choice(
        ["image/png", " Image/PNG ", "IMAGE/JPEG", "İmage/x", "AΣ", "", "x\ud800y", "téxt/Plain"]
    )
    form = r.random()
    if form < 0.3:
        return f"data:{mime};base64,{b}"
    if form < 0.4:
        return f"data:{mime};BASE64 ,{b}"
    if form < 0.5:
        return f"data:{mime};base64,{b[:4]} \n{b[4:]}"
    if form < 0.6:
        return f"data:{mime};base64,{b}="
    if form < 0.65:
        return f"data:{mime};base64,{b[:-1]}"
    if form < 0.7:
        return f"data:{mime};base64,{b}é"
    if form < 0.75:
        return f"data:{mime};base64,{b}\ud800"
    if form < 0.85:
        return f"data:{mime},%41%42%zz%4%e2%82%ac{rstr(r)}"
    if form < 0.9:
        return "data:nocomma"
    if form < 0.95:
        return "https://example.com/" + rstr(r)
    return "data:"


def b64s(r: random.Random) -> Any:
    k = r.random()
    if k < 0.1:
        return r.choice([None, 5, [], {}, "", "!!!"])
    raw = bytes(r.getrandbits(8) for _ in range(r.randint(0, 30)))
    b = base64.b64encode(raw).decode()
    if k < 0.4:
        return b
    if k < 0.6:
        return b[:2] + "\n" + b[2:] + " "
    if k < 0.7:
        return b.rstrip("=")
    if k < 0.8:
        return b + "=="
    return r.choice([b + "x", "=" + b, "é" + b, b[:-1]])


def cache_control(r: random.Random, d: dict[str, Any]) -> dict[str, Any]:
    if r.random() < 0.1:
        d["cache_control"] = {"type": "ephemeral"}
    return d


# --- chat


def chat_part(r: random.Random) -> Any:
    k = r.random()
    if k < 0.3:
        return {"type": r.choice(["text", "input_text", "output_text"]), "text": rstr(r)}
    if k < 0.35:
        return {"text": rstr(r)}
    if k < 0.4:
        return rstr(r)
    if k < 0.5:
        u = rdata_url(r)
        return {"type": "image_url", "image_url": r.choice([{"url": u}, u, {"url": 5}, None])}
    if k < 0.53:
        return {"type": "video_url", "video_url": {"url": rdata_url(r)}}
    if k < 0.6:
        return {
            "type": "input_audio",
            "input_audio": {"data": b64s(r), "format": r.choice(["wav", "", None, 3, "MP3"])},
        }
    if k < 0.68:
        f = r.choice(
            [
                {"file_data": rdata_url(r)},
                {"file_data": b64s(r)},
                {"file_id": rstr(r)},
                {},
                None,
                5,
                {"file_data": "", "file_id": "f"},
            ]
        )
        return {"type": "file", "file": f}
    if k < 0.75:
        return {
            "type": "input_image",
            "image_url": r.choice([rdata_url(r), "", None, 5]),
            "file_id": r.choice(["f1", "", None, rstr(r)]),
        }
    if k < 0.8:
        return cache_control(r, {"type": r.choice(["weird", "refusal", None, 5]), "v": rjson(r)})
    if k < 0.85:
        return r.choice([None, 5, [1], True, 1.5])
    return {"type": "text", "text": r.choice([None, 5, rstr(r)])}


def chat_content(r: random.Random) -> Any:
    k = r.random()
    if k < 0.45:
        return rstr(r) or "hi"
    if k < 0.85:
        return [chat_part(r) for _ in range(r.randint(0, 4))]
    return r.choice([None, 5, {"a": 1}, [], True, 2.5])


def chat_call(r: random.Random, ids_: list[str]) -> Any:
    k = r.random()
    cid = r.choice(["c1", "c2", "c3", "c1", rstr(r), "\ud800", "\udfff"])
    ids_.append(cid)
    if k < 0.6:
        return {
            "id": cid,
            "type": "function",
            "function": {
                "name": r.choice(["f", "g", "", None, 5, rstr(r)]),
                "arguments": r.choice([json_text(r), json_text(r), rjson(r), None, 5]),
            },
        }
    if k < 0.7:
        return {
            "id": cid,
            "type": "custom",
            "custom": {"name": "c", "input": r.choice([rstr(r), None, 5])},
        }
    if k < 0.8:
        return {"id": cid}
    return r.choice([None, 5, "s", [], {"function": 5}, {"function": {"name": "n"}}])


def chat_message(r: random.Random, ids_: list[str]) -> Any:
    if r.random() < 0.04:
        return r.choice([None, 5, "str", [], True])
    role = r.choice(
        [
            "user",
            "user",
            "assistant",
            "assistant",
            "tool",
            "system",
            "developer",
            "function",
            "",
            None,
            7,
            "USER",
        ]
    )
    m: dict[str, Any] = {"role": role}
    if r.random() < 0.9:
        m["content"] = chat_content(r)
    if r.random() < 0.15:
        m["name"] = r.choice(["n", "", None, 5, rstr(r)])
    if role == "tool" or r.random() < 0.05:
        m["tool_call_id"] = (
            r.choice(ids_ + ["c1", "zz", None, 3]) if ids_ or r.random() < 0.5 else "c1"
        )
    if role == "assistant" or r.random() < 0.05:
        if r.random() < 0.5:
            m["tool_calls"] = (
                [chat_call(r, ids_) for _ in range(r.randint(0, 3))]
                if r.random() < 0.9
                else r.choice([None, 5, {}, "x"])
            )
        for key in ("reasoning_content", "reasoning"):
            if r.random() < 0.2:
                m[key] = r.choice([rstr(r), "", None, 5])
        if r.random() < 0.1:
            m["refusal"] = rjson(r)
        if r.random() < 0.1:
            m["audio"] = rjson(r)
        if r.random() < 0.1:
            m["function_call"] = r.choice(
                [{"name": "f", "arguments": json_text(r)}, "x", 5, {}, {"arguments": rjson(r)}]
            )
    return m


def chat_tool(r: random.Random) -> Any:
    k = r.random()
    if k < 0.6:
        return {
            "type": "function",
            "function": {
                "name": r.choice(["f", "g", rstr(r), None]),
                "description": r.choice(["d", "", None, rstr(r)]),
                "parameters": r.choice(
                    [
                        rjson(r),
                        {"type": "object", "properties": {"b": {"type": "string"}, "a": {}}},
                        None,
                    ]
                ),
            },
        }
    if k < 0.7:
        return {"type": "function", "function": r.choice([5, None, "s"])}
    if k < 0.85:
        return cache_control(r, {"type": r.choice(["web_search", "code", None, 5]), "x": rjson(r)})
    return r.choice([None, 5, "s", [], {}])


def chat_body(r: random.Random) -> dict[str, Any]:
    ids_: list[str] = []
    msgs = [chat_message(r, ids_) for _ in range(r.randint(0, 8))]
    if r.random() < 0.6:
        msgs.insert(0, {"role": r.choice(["system", "developer"]), "content": chat_content(r)})
    b: dict[str, Any] = {"messages": msgs if r.random() < 0.97 else r.choice([None, 5, {}, "x"])}
    if r.random() < 0.4:
        b["tools"] = (
            [chat_tool(r) for _ in range(r.randint(0, 3))]
            if r.random() < 0.9
            else r.choice([None, 5, {}])
        )
    elif r.random() < 0.15:
        b["functions"] = [
            r.choice([{"name": "f", "parameters": rjson(r)}, 5, None, {}])
            for _ in range(r.randint(0, 3))
        ]
    return b


# --- anthropic


def an_block(r: random.Random, role: str, ids_: list[str]) -> Any:
    k = r.random()
    if k < 0.25:
        return cache_control(r, {"type": "text", "text": rstr(r)})
    if k < 0.3:
        return rstr(r)
    if k < 0.45:
        src = r.choice(
            [
                {
                    "type": "base64",
                    "media_type": r.choice(["image/png", " Image/PNG ", None, 5]),
                    "data": b64s(r),
                },
                {"type": "text", "media_type": "text/plain", "data": rstr(r)},
                {"type": "url", "url": rstr(r)},
                {"type": "file", "file_id": "f"},
                {"type": "weird"},
                None,
                5,
                {"type": "url", "url": 5},
            ]
        )
        t = r.choice(["image", "document", "document"])
        d = {"type": t, "source": src}
        if t == "document" and r.random() < 0.3:
            d[r.choice(["title", "context"])] = r.choice(["T", None])
        return cache_control(r, d)
    if k < 0.55:
        return {
            "type": "thinking",
            "thinking": r.choice([rstr(r), "", None, 5]),
            "signature": "sig",
        }
    if k < 0.65:
        cid = r.choice(["t1", "t2", "t1", rstr(r)])
        ids_.append(cid)
        return {
            "type": "tool_use",
            "id": cid,
            "name": r.choice(["f", None, 5, rstr(r)]),
            "input": rjson(r),
        }
    if k < 0.8:
        return {
            "type": "tool_result",
            "tool_use_id": r.choice(ids_ + ["t1", None, 5]) if ids_ else "t1",
            "content": r.choice(
                [rstr(r), [an_block(r, "user", ids_) for _ in range(r.randint(0, 2))], None, 5]
            ),
            **({"is_error": r.choice([True, False, 1, None])} if r.random() < 0.3 else {}),
        }
    if k < 0.9:
        return cache_control(
            r,
            {
                "type": r.choice(["redacted_thinking", "server_tool_use", "x", None, 5]),
                "data": rjson(r),
            },
        )
    return r.choice([None, 5, [1], True])


def an_message(r: random.Random, ids_: list[str]) -> Any:
    if r.random() < 0.03:
        return r.choice([None, 5, "s", []])
    role = r.choice(["user", "user", "assistant", "assistant", "system", "developer", "", None, 3])
    c: Any
    k = r.random()
    if k < 0.2:
        c = rstr(r)
    elif k < 0.9:
        c = [
            an_block(r, role if isinstance(role, str) else "user", ids_)
            for _ in range(r.randint(0, 5))
        ]
    else:
        c = r.choice([None, 5, {}, ""])
    return {"role": role, "content": c}


def an_body(r: random.Random) -> dict[str, Any]:
    ids_: list[str] = []
    b: dict[str, Any] = {
        "messages": [an_message(r, ids_) for _ in range(r.randint(0, 8))]
        if r.random() < 0.97
        else r.choice([None, "x"])
    }
    if r.random() < 0.5:
        b["system"] = r.choice(
            [
                rstr(r),
                "",
                [],
                [cache_control(r, {"type": "text", "text": rstr(r)})],
                None,
                5,
                {},
                [an_block(r, "user", ids_)],
            ]
        )
    if r.random() < 0.4:
        b["tools"] = [
            r.choice(
                [
                    {"name": "f", "description": "d", "input_schema": rjson(r)},
                    {"type": "custom", "name": "g"},
                    cache_control(r, {"type": "bash_20250124", "name": "bash"}),
                    {"name": 5},
                    None,
                    5,
                    {"type": None, "name": "n", "input_schema": None},
                ]
            )
            for _ in range(r.randint(0, 3))
        ]
    return b


# --- responses


def rs_content(r: random.Random) -> Any:
    k = r.random()
    if k < 0.3:
        return rstr(r)
    if k < 0.85:
        out = []
        for _ in range(r.randint(0, 3)):
            kk = r.random()
            if kk < 0.4:
                out.append(
                    {
                        "type": r.choice(["input_text", "output_text", "text"]),
                        "text": r.choice([rstr(r), None]),
                    }
                )
            elif kk < 0.5:
                out.append(
                    {
                        "type": "input_image",
                        "image_url": r.choice([rdata_url(r), None, ""]),
                        "file_id": r.choice(["f", None]),
                    }
                )
            elif kk < 0.65:
                out.append(
                    {
                        "type": "input_file",
                        **r.choice(
                            [
                                {"file_data": rdata_url(r)},
                                {"file_data": b64s(r)},
                                {"file_id": "f"},
                                {"file_url": "u"},
                                {},
                            ]
                        ),
                    }
                )
            elif kk < 0.75:
                out.append(
                    {"type": "refusal", **({"refusal": rstr(r)} if r.random() < 0.7 else {})}
                )
            elif kk < 0.85:
                out.append(rstr(r))
            else:
                out.append(r.choice([None, 5, {"type": "weird", "x": rjson(r)}, [1]]))
        return out
    return r.choice([None, 5, {}])


def rs_item(r: random.Random, calls: list[str]) -> Any:
    k = r.random()
    if k < 0.3:
        return (
            {
                "type": r.choice(["message", None]),
                "role": r.choice(["user", "assistant", "system", "developer", None, 3]),
                "content": rs_content(r),
            }
            if r.random() < 0.9
            else {"role": "user", "content": rs_content(r)}
        )
    if k < 0.4:
        return {"role": r.choice(["user", "assistant"]), "content": rs_content(r)}
    if k < 0.5:
        return {
            "type": "reasoning",
            **r.choice(
                [
                    {
                        "content": [
                            {"type": "reasoning_text", "text": rstr(r)},
                            {"type": "reasoning_text", "text": r.choice(["", None, rstr(r)])},
                        ]
                    },
                    {
                        "summary": [
                            {"type": "summary_text", "text": rstr(r)},
                            {"type": "x", "text": "y"},
                        ]
                    },
                    {"encrypted_content": r.choice(["enc", "", None])},
                    {"content": [], "summary": [{"type": "summary_text", "text": "s"}]},
                    {},
                    {
                        "content": [
                            {"type": "reasoning_text", "text": "\ud83d"},
                            {"type": "reasoning_text", "text": "\ude00"},
                        ]
                    },
                ]
            ),
        }
    if k < 0.62:
        cid = r.choice(["c1", "c2", rstr(r)])
        calls.append(cid)
        return {
            "type": "function_call",
            "call_id": cid,
            "name": r.choice(["f", None, 5]),
            "arguments": r.choice([json_text(r), None, 5, rjson(r)]),
        }
    if k < 0.67:
        cid = r.choice(["c1", "c2"])
        calls.append(cid)
        return {
            "type": "custom_tool_call",
            "call_id": cid,
            "name": "c",
            "input": r.choice([rstr(r), None]),
        }
    if k < 0.8:
        return {
            "type": r.choice(["function_call_output", "custom_tool_call_output"]),
            "call_id": r.choice(calls + ["c1", None, 5]) if calls else "c1",
            "output": rs_content(r),
        }
    if k < 0.9:
        return cache_control(
            r,
            {
                "type": r.choice(
                    [
                        "web_search_call",
                        "mcp_call",
                        "file_search_call",
                        "item_reference",
                        "x",
                        None,
                        5,
                    ]
                ),
                "id": rstr(r),
                "role": r.choice([None, "assistant"]),
            },
        )
    return r.choice([None, 5, "s", []])


def rs_body(r: random.Random) -> dict[str, Any]:
    calls: list[str] = []
    k = r.random()
    inp: Any
    if k < 0.1:
        inp = rstr(r)
    elif k < 0.97:
        inp = [rs_item(r, calls) for _ in range(r.randint(0, 8))]
    else:
        inp = r.choice([None, 5, {}])
    b: dict[str, Any] = {"input": inp}
    if r.random() < 0.4:
        b["instructions"] = r.choice([rstr(r), "", None, 5, [1], {"a": 1}])
    if r.random() < 0.3:
        b["tools"] = [
            r.choice(
                [
                    {
                        "type": "function",
                        "name": "f",
                        "description": "d",
                        "parameters": rjson(r),
                        "strict": True,
                    },
                    {"type": "web_search"},
                    None,
                    5,
                    {"type": "function"},
                ]
            )
            for _ in range(r.randint(0, 3))
        ]
    if r.random() < 0.15:
        b[r.choice(["previous_response_id", "conversation"])] = r.choice(
            ["resp_1", "", None, 0, {"id": "c"}, []]
        )
    return b


BODIES = {"openai.chat": chat_body, "anthropic.messages": an_body, "openai.responses": rs_body}


# ------------------------------------------------------------- hostile shapes


def deep(r: random.Random) -> Any:
    n = r.choice([127, 128, 129, 130, 200, 600, 3000])
    kind = r.choice(["list", "dict"])
    v: Any = r.choice([1, "x", None, []])
    for _ in range(n):
        v = [v] if kind == "list" else {"a": v}
    return v


def hostile(r: random.Random, body: Any) -> Any:
    """Corrupt a few nodes of a body in place."""
    nodes: list[tuple[Any, Any]] = []

    def walk(o: Any, d: int) -> None:
        if d > 6:
            return
        if isinstance(o, dict):
            for k in list(o):
                nodes.append((o, k))
                walk(o[k], d + 1)
        elif isinstance(o, list):
            for i in range(len(o)):
                nodes.append((o, i))
                walk(o[i], d + 1)

    walk(body, 0)
    for _ in range(r.choice([0, 0, 0, 1, 1, 2, 3])):
        if not nodes:
            break
        parent, k = r.choice(nodes)
        try:
            parent[k] = r.choice(
                [
                    None,
                    5,
                    "x",
                    [],
                    {},
                    True,
                    2.5,
                    deep(r),
                    rstr(r),
                    huge_str(r),
                    [None, 5, {"x": rjson(r)}],
                    {1: "int key"},
                    (1, 2),
                    b"bytes",
                    {"a": b"x"},
                    {"a": {1, 2}},
                ]
            )
        except (TypeError, IndexError):
            pass
    return body


def huge_str(r: random.Random) -> str:
    return r.choice(["x", "é", "\ud800", "<system-reminder>"]) * r.choice([1000, 50_000, 300_000])


def self_cycle(r: random.Random) -> Any:
    a: dict[str, Any] = {"messages": [{"role": "user", "content": "x"}]}
    a["messages"][0]["extra"] = a
    return a


# --------------------------------------------------------------- comparisons

PURE = _native_api.PURE
assert PURE is not None


def same_canon(a: Any, b: Any) -> None:
    assert (a is None) == (b is None), (a, b)
    if a is None:
        return
    assert a == b
    assert a.encoded == b.encoded
    assert type(a) is type(b)


def run_ids(canon: Any, ids_fn: Any, cache_cls: Any, key: Any, **kw: Any) -> Any:
    return ids_fn(canon, key, **kw)


def check_one(body: Any, dialect: str, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
    p = PURE.canonicalize(body, dialect, max_bytes=max_bytes)
    n = kvsig.canonicalize(body, dialect, max_bytes=max_bytes)
    same_canon(p, n)
    if p is None:
        return
    for key in (K1, kvsig.TEST_KEY):
        for scope in (b"", kvsig.scope_from(cache_salt="s")):
            for prof in (LOOSE_V1, LOOSE_V2):
                ip = PURE.ids(p, key, scope, profile=prof)
                inn = kvsig.ids(n, key, scope, profile=prof)
                assert ip == inn
                # native ids over a Canon the Python code built, and the reverse
                assert kvsig.ids(p, key, scope, profile=prof) == ip
                assert PURE.ids(n, key, scope, profile=prof) == ip
    # caches: cold, then warm, must not change any answer
    pc, nc = PURE.IdCache(), kvsig.IdCache()
    for _ in range(2):
        assert PURE.ids(p, K1, cache=pc) == kvsig.ids(n, K1, cache=nc)
    assert len(pc) == len(nc)
    # a Canon with no `encoded` (what loose() returns) takes another path
    lp, ln = PURE.loose(p), kvsig.loose(n)
    assert lp == ln and lp.encoded is None and ln.encoded is None
    assert PURE.ids(lp, K1) == kvsig.ids(lp, K1)
    for m in p.messages[:5]:
        assert PURE.message_id(m, K1) == kvsig.message_id(m, K1)
        assert PURE.message_id(m, K1, profile=LOOSE_V2) == kvsig.message_id(m, K1, profile=LOOSE_V2)
        assert PURE.loose_message(m, LOOSE_V2) == _loose_mod().loose_message(m, LOOSE_V2)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_random_bodies_agree(dialect: str) -> None:
    for seed in range(SEED0, SEED0 + N):
        r = random.Random(f"{dialect}/{seed}")
        body = hostile(r, BODIES[dialect](r))
        mb = r.choice([DEFAULT_MAX_BYTES] * 6 + [60, 300, 1500, 20_000, 120_000])
        try:
            check_one(body, dialect, mb)
        except AssertionError:
            print(f"seed {seed}")
            raise


@pytest.mark.parametrize("dialect", DIALECTS)
def test_replies_agree(dialect: str) -> None:
    for seed in range(SEED0, SEED0 + N):
        r = random.Random(f"reply/{dialect}/{seed}")
        ids_: list[str] = []
        if dialect == "openai.chat":
            msg: Any = chat_message(r, ids_)
        elif dialect == "anthropic.messages":
            msg = {
                "role": r.choice(["assistant", None, "x"]),
                "content": [an_block(r, "assistant", ids_) for _ in range(r.randint(0, 4))],
            }
            if r.random() < 0.1:
                msg = r.choice([None, {}, {"content": "s"}, 5])
        else:
            msg = {"output": [rs_item(r, []) for _ in range(r.randint(0, 5))]}
            if r.random() < 0.1:
                msg = r.choice([None, {}, {"output": 5}])
        msg = hostile(r, msg)
        mb = r.choice([DEFAULT_MAX_BYTES] * 4 + [30, 200, 2000])
        p = PURE.canonicalize_reply(msg, dialect, max_bytes=mb)
        n = kvsig.canonicalize_reply(msg, dialect, max_bytes=mb)
        assert p == n, seed
        if p is not None:
            assert kvsig.encode(p) == PURE.encode(p)
            for prof in (None, LOOSE_V1, LOOSE_V2):
                assert PURE.message_id(p, K2, b"s", profile=prof) == kvsig.message_id(
                    p, K2, b"s", profile=prof
                )


def test_hostile_top_level() -> None:
    cases: list[Any] = [
        None,
        5,
        "s",
        [],
        {},
        {"messages": 5},
        {"messages": []},
        {"input": []},
        {"input": ""},
        self_cycle(random.Random(0)),
        (1, 2),
        b"x",
        {"messages": [self_cycle(random.Random(1))]},
    ]
    for c in cases:
        for d in DIALECTS:
            same_canon(PURE.canonicalize(c, d), kvsig.canonicalize(c, d))
    with pytest.raises(NotImplementedError):
        kvsig.canonicalize({}, "openai.completions")


def test_deep_and_huge_bodies_agree() -> None:
    r = random.Random(99)
    for n in (126, 127, 128, 129, 130, 400, 2000):
        for d in DIALECTS:
            leaf: Any = {"a": 1}
            for _ in range(n):
                leaf = {"a": leaf}
            for body in (
                {
                    "messages": [{"role": "user", "content": [leaf]}],
                    "input": [leaf],
                    "system": [leaf],
                },
                {
                    "messages": [
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "x", "function": {"name": "f", "arguments": leaf}}
                            ],
                        }
                    ],
                    "input": [{"type": "function_call", "arguments": leaf}],
                },
                {
                    "messages": [{"role": "user", "content": "x"}],
                    "tools": [
                        {"type": "function", "function": {"name": "f", "parameters": leaf}},
                        {"name": "a", "input_schema": leaf},
                    ],
                },
            ):
                same_canon(PURE.canonicalize(body, d), kvsig.canonicalize(body, d))
    for d in DIALECTS:
        big = {
            "messages": [{"role": "user", "content": huge_str(r)}],
            "input": huge_str(r),
            "system": "s",
        }
        for mb in (DEFAULT_MAX_BYTES, 10_000, 299_999, 300_000, 300_001):
            same_canon(
                PURE.canonicalize(big, d, max_bytes=mb), kvsig.canonicalize(big, d, max_bytes=mb)
            )


# ------------------------------------------------------- loose profile, JSON text, CBOR


def rprofile(r: random.Random) -> LooseProfile:
    ws = (
        set(WHITESPACE_V1)
        if r.random() < 0.4
        else set(r.sample(sorted(WHITESPACE_V1), r.randint(1, 10)))
        | {r.choice([0x20, 0x5F, 0x3000, 0x1F600, 0x7F])}
    )
    tags = tuple(
        (
            r.choice(["<x>", "<System-Reminder>", "[[", "<é>", "<a>"]),
            r.choice(["</x>", "</SYSTEM-REMINDER>", "]]", "</é>", "</a>"]),
        )
        for _ in range(r.randint(0, 3))
    )
    roles = tuple(
        r.sample(
            [("developer", "system"), ("user", "human"), ("assistant", "bot")], r.randint(0, 2)
        )
    )
    return LooseProfile(r.choice(["loose/1", "loose/9", "x"]), tags, frozenset(ws), roles)


def test_custom_profiles_agree() -> None:
    for seed in range(SEED0, SEED0 + N):
        r = random.Random(f"prof/{seed}")
        d = r.choice(DIALECTS)
        body = BODIES[d](r)
        c = PURE.canonicalize(body, d)
        if c is None:
            continue
        prof = rprofile(r)
        t = (
            rstr(r)
            + r.choice(TAGS + ["<x>", "[[", "<a>", "</a>", "]]"])
            + rstr(r)
            + r.choice(["</x>", "]]", "</a>", ""])
        )
        assert PURE.ids(c, K1, profile=prof) == kvsig.ids(c, K1, profile=prof)
        assert PURE.loose(c, prof) == kvsig.loose(c, prof)
        assert PURE.loose_head(c, prof) == _loose_mod().loose_head(c, prof)
        assert PURE.loose_text(t, prof) == _loose_mod().loose_text(t, prof)
        assert PURE.loose_text(t) == _loose_mod().loose_text(t)


def _loose_mod() -> Any:
    import importlib

    return importlib.import_module("kvsig.loose")


def test_dump_and_numbers_agree() -> None:
    from kvsig import jsontext

    for seed in range(SEED0, SEED0 + N * 3):
        r = random.Random(f"dump/{seed}")
        v = rjson(r)
        for sort in (False, True):
            assert PURE.dump(v, sort=sort) == jsontext.dump(v, sort=sort)
        f = struct.unpack(">d", struct.pack(">Q", r.getrandbits(64)))[0]
        assert PURE.es6_number(f) == jsontext.es6_number(f)
        g = r.choice(
            [0.1, 1e21, 1e-6, 1e-7, 123e18, 5e-324, 2.0**53, 2.0**63, 1.0, 100.0]
        ) * r.choice([1, -1, 1.5, 10, 0.1])
        assert PURE.es6_number(g) == jsontext.es6_number(g)
    for bad in (b"x", {1: 2}, {"a": object()}, {"a": {1}}):
        with pytest.raises(TypeError):
            jsontext.dump(bad)
        with pytest.raises(TypeError):
            PURE.dump(bad)
    cyc: list[Any] = []
    cyc.append(cyc)
    with pytest.raises(jsontext.TooDeep):
        jsontext.dump(cyc)


def test_encode_agrees_including_errors() -> None:
    def rcbor(r: random.Random, d: int = 0) -> Any:
        k = r.random()
        if d > 3 or k < 0.4:
            return r.choice(
                [
                    0,
                    1,
                    23,
                    24,
                    255,
                    256,
                    65535,
                    65536,
                    2**32 - 1,
                    2**32,
                    2**64 - 1,
                    -1,
                    -24,
                    -25,
                    -(2**64),
                    True,
                    False,
                    rstr(r),
                    b"\x00\xff",
                    bytearray(b"ab"),
                    2**64,
                    -(2**64) - 1,
                    1.5,
                    None,
                    object(),
                    {1},
                    (),
                ]
            )
        if k < 0.6:
            return [rcbor(r, d + 1) for _ in range(r.randint(0, 3))]
        if k < 0.65:
            return tuple(rcbor(r, d + 1) for _ in range(r.randint(0, 3)))
        out: dict[Any, Any] = {}
        for _ in range(r.randint(0, 4)):
            out[
                r.choice(
                    ["a", "bb", "\ud800", "\udfff", "�", "é", "z" * 30, "k", 1, None, b"k"]
                    + [rstr(r)]
                )
            ] = rcbor(r, d + 1)
        return out

    for seed in range(SEED0, SEED0 + N * 3):
        r = random.Random(f"cbor/{seed}")
        v = rcbor(r)
        try:
            want: Any = PURE.encode(v)
        except Exception as e:  # noqa: BLE001
            want = type(e)
        try:
            got: Any = kvsig.encode(v)
        except Exception as e:  # noqa: BLE001
            got = type(e)
        assert want == got, (seed, v)
    nest: Any = []
    for _ in range(5000):
        nest = [nest]
    with pytest.raises(RecursionError):
        kvsig.encode(nest)
    with pytest.raises(RecursionError):
        PURE.encode(nest)


def test_ids_errors_agree() -> None:
    c = kvsig.canonicalize({"messages": [{"role": "user", "content": "x"}]})
    assert c is not None
    with pytest.raises(ValueError):
        PURE.ids(c, K1, b"x" * 256)
    with pytest.raises(ValueError):
        kvsig.ids(c, K1, b"x" * 256)
    # a hand-made Canon: same ids, same failures
    hand = kvsig.Canon(
        [],
        [],
        [{"role": "user", "parts": [{"t": "text", "v": "hi  there"}, {"t": "weird", "x": 1}]}],
    )
    assert PURE.ids(hand, K1) == kvsig.ids(hand, K1)
    bad = kvsig.Canon([], [], [{"role": "user", "parts": [{"v": 1}]}])
    with pytest.raises((KeyError, ValueError)):
        PURE.ids(bad, K1)
    with pytest.raises((KeyError, ValueError)):
        kvsig.ids(bad, K1)
    floaty = kvsig.Canon([], [], [{"role": "user", "parts": [], "x": 1.5}])
    with pytest.raises(TypeError):
        PURE.ids(floaty, K1)
    with pytest.raises(TypeError):
        kvsig.ids(floaty, K1)


def test_idcache_semantics_match() -> None:
    for cls in (PURE.IdCache, kvsig.IdCache):
        c = cls(max_entries=3)
        c.put(b"a", b"1")
        c.put(b"b", b"2")
        c.put(b"c", b"3")
        assert c.get(b"a") == b"1"  # a is now the newest
        c.put(b"b", b"2x")  # an update keeps b's place: b is the oldest
        c.put(b"d", b"4")
        assert c.get(b"b") is None and c.get(b"a") == b"1" and c.get(b"d") == b"4"
        assert len(c) == 3
        assert cls(max_entries=0).get(b"x") is None
