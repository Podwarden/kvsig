# ruff: noqa: E501
"""Vectors added after the pre-review audit (issues #25 to #39, tracking issue #24).

Each one pins a rule that the text settles, or that decision 0007 settles, and
that no earlier vector pinned. None of them changes an existing vector.
"""

from __future__ import annotations

from cases import *
from cases_hand import LONE_HI, LONE_LO, anth, chat, raw_chat, relate, resp, usr

P = b"audit-bytes"


def chat_parts(parts, role="user"):
    return chat([{"role": role, "content": parts}])


def anth_user(blocks):
    return anth([{"role": "user", "content": blocks}])


# ============================================================ #25 empty strings are absent
add(
    CHAT,
    "file-data-empty-uses-file-id",
    1,
    "media",
    "An empty file_data is absent: the part falls back to the file_id reference (#25).",
    chat_parts([{"type": "file", "file": {"file_data": "", "file_id": "f1"}}]),
)
add(
    CHAT,
    "file-data-and-id-empty",
    1,
    "media",
    "file_data and file_id both empty: the part is opaque, type file (#25).",
    chat_parts([{"type": "file", "file": {"file_data": "", "file_id": ""}}]),
)
add(
    RESP,
    "input-image-url-empty-uses-file-id",
    1,
    "media",
    "input_image with an empty image_url falls back to its file_id (#25).",
    resp(
        [{"role": "user", "content": [{"type": "input_image", "image_url": "", "file_id": "f1"}]}]
    ),
)
add(
    RESP,
    "input-file-data-empty-uses-file-id",
    1,
    "media",
    "input_file with an empty file_data falls back to its file_id (#25).",
    resp([{"role": "user", "content": [{"type": "input_file", "file_data": "", "file_id": "f1"}]}]),
)

# ============================================================ #26 assistant media blocks
add(
    ANTH,
    "assistant-image-block-opaque",
    1,
    "opaque",
    "An image block in an assistant message is opaque, type image, not media (#26).",
    anth(
        [
            usr("x"),
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": b64(P)},
                    }
                ],
            },
        ]
    ),
)

# ============================================================ #27 data URL with a lone surrogate
add(
    CHAT,
    "data-url-lone-surrogate-is-url",
    1,
    "media",
    "A data URL whose data holds a lone surrogate does not decode: the whole string is a plain URL (#27).",
    raw=raw_chat('[{"type":"image_url","image_url":{"url":"data:text/plain,' + LONE_HI + '"}}]'),
)

# ============================================================ #28 opaque values and the size cap
_BIG = {"type": "weird", "x": "a" * 4000}
add(
    CHAT,
    "size-at-cap-opaque",
    1,
    "size-cap",
    "An opaque part counts as its hash, not its JSON text: a request exactly at the cap gets ids (#28).",
    chat_parts([_BIG]),
    options={"max_bytes": "AT"},
)
add(
    CHAT,
    "size-over-cap-opaque",
    1,
    "size-cap",
    "The same request one byte under its canonical size gets no ids (#28).",
    chat_parts([_BIG]),
    options={"max_bytes": "UNDER"},
)

# ============================================================ #29 mime: ASCII whitespace, A to Z
add(
    ANTH,
    "media-mime-whitespace",
    1,
    "media",
    "media_type is stripped of surrounding ASCII whitespace and A to Z are lowercased (#29).",
    anth_user(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": " \tIMAGE/PNG \n", "data": b64(P)},
            }
        ]
    ),
)
add(
    ANTH,
    "media-mime-nbsp-kept",
    1,
    "media",
    "Characters that are not ASCII whitespace are kept: a no-break space stays in the mime (#29).",
    anth_user(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": NBSP + "image/png", "data": b64(P)},
            }
        ]
    ),
)
add(
    CHAT,
    "input-audio-format-uppercase",
    1,
    "media",
    "input_audio format MP3 gives mime audio/mp3 (#29).",
    chat_parts([{"type": "input_audio", "input_audio": {"data": b64(P), "format": "MP3"}}]),
)
add(
    CHAT,
    "media-data-url-token-whitespace",
    1,
    "media",
    "A data URL token with ASCII whitespace around BASE64 still marks base64 data (#29).",
    chat_parts([{"type": "image_url", "image_url": {"url": "data:Image/PNG; BASE64 ," + b64(P)}}]),
)
add(
    CHAT,
    "media-data-url-token-nbsp",
    1,
    "media",
    "A no-break space is not stripped from a data URL token: the data is percent-decoded, not base64 (#29).",
    chat_parts(
        [{"type": "image_url", "image_url": {"url": "data:image/png;" + NBSP + "base64,QUJD"}}]
    ),
)

# ============================================================ #30 reasoning summary fallback
_SUM = [{"type": "summary_text", "text": "s"}]
add(
    RESP,
    "reasoning-empty-text-blocks-summary",
    1,
    "parts",
    "A reasoning_text item with an empty string counts: no fallback to the summary, so no part (#30).",
    resp(
        [
            usr("x"),
            {
                "type": "reasoning",
                "content": [{"type": "reasoning_text", "text": ""}],
                "summary": _SUM,
            },
        ]
    ),
)
add(
    RESP,
    "reasoning-nonstring-text-uses-summary",
    1,
    "parts",
    "A reasoning_text item whose text is not a string does not count: the summary is used (#30).",
    resp(
        [
            usr("x"),
            {
                "type": "reasoning",
                "content": [{"type": "reasoning_text", "text": 5}],
                "summary": _SUM,
            },
        ]
    ),
)

# ============================================================ #31 mapping name wins
add(
    CHAT,
    "opaque-type-mapping-name-content",
    1,
    "opaque",
    "Object content is opaque with the mapping's name content, even though it has a type (#31).",
    chat([{"role": "user", "content": {"type": "text", "text": "x"}}]),
)
add(
    CHAT,
    "opaque-type-mapping-name-tool-call",
    1,
    "opaque",
    "A tool call without function is opaque tool_call, not its own type function (#31).",
    chat(
        [
            usr("x"),
            {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "type": "function"}]},
        ]
    ),
)
add(
    CHAT,
    "opaque-type-mapping-name-audio",
    1,
    "opaque",
    "Assistant audio is opaque audio, not its own type (#31).",
    chat([usr("x"), {"role": "assistant", "content": "y", "audio": {"type": "zz", "id": "a1"}}]),
)
add(
    RESP,
    "opaque-type-mapping-name-instructions",
    1,
    "opaque",
    "Non-string instructions are opaque instructions, not their own type (#31).",
    resp([usr("x")], instructions={"type": "zz"}),
)

# ============================================================ #32 type null is present
add(
    RESP,
    "type-null-item",
    1,
    "opaque",
    'An input item with type null has a type: it is not a message but an opaque part with type "" (#32).',
    resp([usr("x"), {"type": None, "role": "assistant", "content": "a"}]),
)
add(
    ANTH,
    "type-null-tool",
    1,
    "basics",
    "A tool with type null has a type: it is an other-tool, not a custom tool (#32).",
    anth([usr("x")], tools=[{"type": None, "name": "f", "input_schema": {}}]),
)

# ============================================================ #33 invalid arguments, deep brackets
for _n in (129, 5000):
    add(
        CHAT,
        f"args-unclosed-{_n}",
        1,
        "unparsable-args",
        f"Arguments of {_n} unclosed brackets are not valid JSON: args_raw, not the depth cap (#33).",
        chat(
            [
                usr("x"),
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "f", "arguments": "[" * _n},
                        }
                    ],
                },
            ]
        ),
    )

# ============================================================ #35 lone surrogates
add(
    ANTH,
    "document-text-lone-surrogate",
    1,
    "unicode",
    "A text source with a lone surrogate is hashed after repair to U+FFFD (#35).",
    raw='{"model":"m","max_tokens":64,"messages":[{"role":"user","content":[{"type":"document","source":{"type":"text","media_type":"text/plain","data":"a'
    + LONE_HI
    + 'b"}}]}]}',
)
add(
    CHAT,
    "loose-lone-surrogates-around-block",
    2,
    "loose",
    "Lone surrogates are repaired before loose/1 removes a block, so the halves are not joined (#35).",
    raw=raw_chat('"' + LONE_HI + "<system-reminder>x</system-reminder>" + LONE_LO + '"'),
)

# ============================================================ #36 Responses assistant runs
_r1 = add(
    RESP,
    "assistant-run-open-1",
    1,
    "basics",
    "user then one assistant item (#36, first request of a pair).",
    resp([usr("u"), {"role": "assistant", "content": "A"}]),
)
_r2 = add(
    RESP,
    "assistant-run-open-2",
    1,
    "basics",
    "The same with a second assistant item appended: the run is one message, so the last node id changes (#36).",
    resp([usr("u"), {"role": "assistant", "content": "A"}, {"role": "assistant", "content": "B"}]),
)
relate(_r2, "head", _r1, True)
relate(_r2, "nodes", _r1, False)

# ============================================================ #37 empty system prompt
_s1 = add(
    CHAT,
    "empty-system-message",
    1,
    "head",
    "An empty system message is a head message with no parts (#37).",
    chat([{"role": "system", "content": ""}, usr("hi")]),
)
_s2 = add(
    ANTH,
    "empty-system-string",
    1,
    "head",
    "system as the empty string is no system message, unlike openai.chat (#37, a known non-equivalence).",
    anth([usr("hi")], system=""),
)
_s3 = add(
    ANTH,
    "empty-system-text-block",
    1,
    "head",
    "system as one empty text block is a head message with no parts, like openai.chat (#37).",
    anth([usr("hi")], system=[{"type": "text", "text": ""}]),
)
relate(_s2, "head", _s1, False)
relate(_s3, "head", _s1, True)

# ============================================================ #38 rules the text now states
for _slug, _v in (
    ("empty-string", ""),
    ("zero", 0),
    ("false", False),
    ("empty-array", []),
    ("empty-object", {}),
    ("null", None),
):
    add(
        RESP,
        f"encrypted-content-{_slug}",
        1,
        "parts",
        f"encrypted_content {_slug}: no part (#38).",
        resp([usr("x"), {"type": "reasoning", "encrypted_content": _v, "summary": []}]),
    )
for _slug, _v in (("string-zero", "0"), ("array-zero", [0]), ("one", 1), ("true", True)):
    add(
        RESP,
        f"encrypted-content-{_slug}",
        1,
        "parts",
        f"encrypted_content {_slug}: an opaque reasoning part (#38).",
        resp([usr("x"), {"type": "reasoning", "encrypted_content": _v, "summary": []}]),
    )
add(
    RESP,
    "assistant-empty-message-opens-run",
    1,
    "basics",
    "An assistant message item with no content followed by a function_call is one assistant message (#38).",
    resp(
        [
            usr("x"),
            {"type": "message", "role": "assistant", "content": []},
            {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
        ]
    ),
)
add(
    RESP,
    "refusal-without-member",
    1,
    "parts",
    "A refusal part without a refusal member is hashed as refusal null (#38).",
    resp([usr("x"), {"type": "message", "role": "assistant", "content": [{"type": "refusal"}]}]),
)
add(
    CHAT,
    "name-on-tool-message",
    1,
    "basics",
    "openai.chat keeps name on every role, the tool role included (#38).",
    chat(
        [
            usr("x"),
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "f", "content": "r"},
        ]
    ),
)
add(
    CHAT,
    "tool-nonstring-name",
    1,
    "basics",
    "A non-string tool name and description become the empty string (#38).",
    chat(
        [usr("x")],
        tools=[
            {"type": "function", "function": {"name": 5, "description": ["d"], "parameters": {}}}
        ],
    ),
)
add(
    CHAT,
    "tool-function-not-object",
    1,
    "basics",
    "A function tool whose function is not an object is an other-tool (#38).",
    chat([usr("x")], tools=[{"type": "function", "function": "f"}]),
)
add(
    CHAT,
    "data-url-uppercase-scheme",
    1,
    "media",
    "DATA: is not the data scheme: the string is a plain URL (#38).",
    chat_parts([{"type": "image_url", "image_url": {"url": "DATA:image/png;base64,QUJD"}}]),
)
add(
    CHAT,
    "data-url-first-item-is-mime",
    1,
    "media",
    "The first header item is the media type whatever it is: data:base64,QUJD has mime base64 and is percent-decoded (#38).",
    chat_parts([{"type": "image_url", "image_url": {"url": "data:base64,QUJD"}}]),
)
add(
    CHAT,
    "base64-nonzero-pad-bits",
    1,
    "media",
    "Non-zero bits in the last base64 group are ignored: QR== decodes to one byte (#38).",
    chat_parts([{"type": "image_url", "image_url": {"url": "data:image/png;base64,QR=="}}]),
)
add(
    CHAT,
    "input-audio-data-not-string",
    1,
    "media",
    "A non-string input_audio data is opaque (#38).",
    chat_parts([{"type": "input_audio", "input_audio": {"data": 5, "format": "mp3"}}]),
)
add(
    ANTH,
    "media-type-missing",
    1,
    "media",
    "A base64 source with no media_type has mime the empty string (#38).",
    anth_user([{"type": "image", "source": {"type": "base64", "data": b64(P)}}]),
)

# ============================================================ #39 rules with no vector so far
add(
    CHAT,
    "opaque-cache-control-top-level-dropped",
    1,
    "cache-control",
    "An opaque part is hashed without its top-level cache_control (#39).",
    chat_parts([{"type": "weird", "x": 1, "cache_control": {"type": "ephemeral"}}]),
)
add(
    CHAT,
    "opaque-cache-control-nested-kept",
    1,
    "cache-control",
    "A cache_control nested inside an opaque part is kept (#39).",
    chat_parts([{"type": "weird", "x": {"cache_control": {"type": "ephemeral"}}}]),
)
add(
    CHAT,
    "other-tool-keeps-cache-control",
    1,
    "cache-control",
    "An openai.chat other-tool keeps its cache_control in def (#39).",
    chat([usr("x")], tools=[{"type": "custom_x", "cache_control": {"type": "ephemeral"}}]),
)
add(
    CHAT,
    "refusal-empty-string",
    1,
    "parts",
    "refusal as the empty string is an opaque refusal part (#39).",
    chat([usr("x"), {"role": "assistant", "content": None, "refusal": ""}]),
)
add(
    CHAT,
    "refusal-null",
    1,
    "parts",
    "refusal null gives no part (#39).",
    chat([usr("x"), {"role": "assistant", "content": "y", "refusal": None}]),
)
add(
    CHAT,
    "image-url-without-url",
    1,
    "media",
    "An image_url object with no url is media, the hash of the empty string (#39).",
    chat_parts([{"type": "image_url", "image_url": {"detail": "low"}}]),
)
add(
    CHAT,
    "file-data-invalid-no-fallback",
    1,
    "media",
    "file_data that does not decode makes the part opaque; it does not fall back to file_id (#39).",
    chat_parts([{"type": "file", "file": {"file_data": "@@@", "file_id": "f1"}}]),
)
for _slug, _v in (
    ("zero", 0),
    ("zero-float", 0.0),
    ("empty-string", ""),
    ("empty-array", []),
    ("empty-object", {}),
    ("false", False),
    ("null", None),
):
    add(
        RESP,
        f"previous-response-id-{_slug}",
        1,
        "stateful",
        f"previous_response_id {_slug} is not stateful (#39).",
        resp([usr("x")], previous_response_id=_v),
    )
add(
    RESP,
    "previous-response-id-negative-zero",
    1,
    "stateful",
    "previous_response_id -0.0 is not stateful (#39).",
    raw='{"model":"m","input":[{"role":"user","content":"x"}],"previous_response_id":-0.0}',
)
for _slug, _v in (("one", 1), ("true", True), ("object", {"id": "c"})):
    add(
        RESP,
        f"previous-response-id-{_slug}",
        1,
        "stateful",
        f"previous_response_id {_slug} is stateful (#39).",
        resp([usr("x")], previous_response_id=_v),
    )
add(
    RESP,
    "input-empty-string",
    1,
    "basics",
    "input as the empty string is one user message with no parts (#39).",
    {"model": "m", "input": ""},
)
for _slug, _v in (("false", False), ("zero", 0), ("object", {})):
    add(
        ANTH,
        f"system-{_slug}-opaque",
        1,
        "head",
        f"system {_slug} is a head message with an opaque content part (#39).",
        anth([usr("x")], system=_v),
    )
add(
    ANTH,
    "system-array-bare-string",
    1,
    "head",
    "system as an array holding the empty string is a head message with no parts (#39).",
    anth([usr("x")], system=[""]),
)
for _slug, _v in (("empty-array", []), ("null", None), ("empty-string", "")):
    add(
        ANTH,
        f"user-content-{_slug}",
        1,
        "parts",
        f"user content {_slug} is one user message with no parts (#39).",
        anth([{"role": "user", "content": _v}]),
    )
add(
    ANTH,
    "user-content-absent",
    1,
    "parts",
    "user content absent is one user message with no parts (#39).",
    anth([{"role": "user"}]),
)
add(
    ANTH,
    "user-turn-text-result-text",
    1,
    "tool-refs",
    "A user turn [text, tool_result, text] is three messages (#39).",
    anth(
        [
            usr("x"),
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "a"},
                    {"type": "tool_result", "tool_use_id": "t1", "content": "r"},
                    {"type": "text", "text": "b"},
                ],
            },
        ]
    ),
)
add(
    ANTH,
    "assistant-bare-string-block",
    1,
    "opaque",
    "A bare string block in an assistant message is opaque, type block (#39).",
    anth([usr("x"), {"role": "assistant", "content": ["hi"]}]),
)
add(
    ANTH,
    "user-bare-string-block",
    1,
    "parts",
    "A bare string block in a user message is text (#39).",
    anth([{"role": "user", "content": ["hi"]}]),
)
add(
    CHAT,
    "tool-not-object",
    1,
    "basics",
    'A tool that is not an object is an other-tool with type "" and def its JSON text (#39).',
    chat([usr("x")], tools=["str"]),
)
add(
    CHAT,
    "loose-date-line-cr",
    2,
    "loose",
    "A CR is not a line end for the date rule: a date between CRLF line ends is kept (#39).",
    chat([usr("hi\r\n2025-01-02\r\nhello")]),
)
add(
    CHAT,
    "loose-date-then-nbsp",
    2,
    "loose",
    "A date followed by a no-break space is not a date line and is kept (#39).",
    chat([usr("hi\n2025-01-02" + NBSP + "\nhello")]),
)
add(
    CHAT,
    "loose-not-whitespace",
    2,
    "loose",
    "U+200B, U+FEFF and U+180E are not loose/1 whitespace (#39).",
    chat([usr("a" + ZWSP + "b" + BOM + "c" + chr(0x180E) + "d")]),
)
add(
    CHAT,
    "args-keys-code-point-order",
    2,
    "args",
    "In the loose form tool-argument keys sort by code point, not UTF-16: U+E000 < U+FFFF < U+1F600 (#39).",
    chat(
        [
            usr("x"),
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "f",
                            "arguments": '{"'
                            + EMOJI
                            + '":1,"'
                            + chr(0xFFFF)
                            + '":2,"'
                            + chr(0xE000)
                            + '":3}',
                        },
                    }
                ],
            },
        ]
    ),
)
add(
    CHAT,
    "conv-skips-empty-loose-first",
    2,
    "conv-anchor",
    "A first body message that loosens to no parts is skipped by conv (#39).",
    chat([usr("<system-reminder>x</system-reminder>"), usr("hello")]),
)
