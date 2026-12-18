"""The canonical data model (decision 0002) and helpers shared by dialects.

A canonical message is ``{"role": str, "parts": [part, ...]}``. Parts are
plain dicts whose ``"t"`` names the type; see ``docs/decisions/0002``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote_to_bytes

from kvsig import jsontext
from kvsig._text import utf8
from kvsig.cbor import encode

HEAD_ROLES = ("system", "developer")

#: Default cap on the size of a canonical form: the CBOR bytes of the head
#: payload plus every body message (exact profile).
DEFAULT_MAX_BYTES = 2 << 20

Message = dict[str, Any]
Part = dict[str, Any]


@dataclass(frozen=True)
class Canon:
    """A canonicalised request: head messages, tools, body messages.

    Treat it as immutable: ``encoded`` caches the CBOR of the head payload and
    of each body message, and is not updated if the lists are changed."""

    head: list[Message]
    tools: list[dict[str, Any]]
    messages: list[Message]
    #: The request continues server-side history (OpenAI Responses
    #: ``previous_response_id`` or ``conversation``): the body is not the whole
    #: conversation, so there are no prefix or conversation ids.
    stateful: bool = False
    encoded: tuple[bytes, tuple[bytes, ...]] | None = field(default=None, compare=False, repr=False)

    def head_payload(self) -> dict[str, Any]:
        return {"head": self.head, "tools": self.tools}


class NoIds(Exception):
    """The request gets no ids: over the size cap, too deep, or unreadable."""


class Budget:
    """An early exit for oversized requests. It counts code points of strings
    that appear verbatim in the canonical form. Each one encodes to at least as
    many UTF-8 bytes, so the count never exceeds the CBOR size and the exit
    never rejects a request the exact byte check would accept."""

    __slots__ = ("left",)

    def __init__(self, max_chars: int) -> None:
        self.left = max_chars

    def charge(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise NoIds("canonical form over the size cap")


def json_text(v: Any, budget: Budget, *, sort: bool = False) -> str:
    try:
        s = jsontext.dump(v, sort=sort)
    except (jsontext.TooDeep, RecursionError) as e:
        raise NoIds("JSON value nests too deep") from e
    budget.charge(len(s))
    return s


def text_part(v: str, budget: Budget) -> Part | None:
    if not v:
        return None
    budget.charge(len(v))
    return {"t": "text", "v": v}


def _sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


_B64_WS = re.compile(r"[ \t\n\r\f\v]+")
#: ASCII whitespace: the six characters the base64 rule removes. Media types
#: and data URL tokens are stripped of these only (issue #29).
_ASCII_WS = " \t\n\r\f\v"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_token(s: str) -> str:
    """``s`` with surrounding ASCII whitespace removed and A to Z folded to
    lowercase; every other character is kept as it is (issue #29)."""
    return s.strip(_ASCII_WS).translate(_ASCII_LOWER)


def media_bytes(data: bytes, mime: str) -> Part:
    return {"t": "media", "sha256": _sha(data), "mime": ascii_token(mime), "src": "bytes"}


def media_ref(ref: str, src: str, mime: str = "") -> Part:
    return {"t": "media", "sha256": _sha(utf8(ref)), "mime": ascii_token(mime), "src": src}


def finish(canon: Canon, max_bytes: int) -> Canon | None:
    """``canon`` with its encodings attached, or None when they exceed
    ``max_bytes``. This is the normative size check."""
    head = encode(canon.head_payload())
    total = len(head)
    if total > max_bytes:
        return None
    msgs: list[bytes] = []
    for m in canon.messages:
        b = encode(m)
        total += len(b)
        if total > max_bytes:
            return None
        msgs.append(b)
    return Canon(canon.head, canon.tools, canon.messages, canon.stateful, (head, tuple(msgs)))


def media_from_url(url: Any) -> Part:
    """A media part for an image/video URL or a ``data:`` URL."""
    url = url if isinstance(url, str) else ""
    if url.startswith("data:") and "," in url:
        header, _, payload = url[5:].partition(",")
        meta = header.split(";")
        try:
            if "base64" in (ascii_token(m) for m in meta[1:]):
                data = b64decode(payload)
            else:
                data = unquote_to_bytes(payload)
            return media_bytes(data, meta[0])
        except (binascii.Error, ValueError):
            pass
    return media_ref(url, "url")


def without_cache_control(v: Any) -> Any:
    """``v`` without its own top-level ``cache_control`` member: a cache marker
    changes where a provider caches, never what the conversation is. Members
    of that name deeper inside are data and are kept."""
    if isinstance(v, dict) and "cache_control" in v:
        return {k: x for k, x in v.items() if k != "cache_control"}
    return v


def b64decode(data: Any) -> bytes:
    """Strict base64 after removing ASCII whitespace (line-wrapped data is
    common). Raises ``binascii.Error``/``ValueError`` on anything else."""
    if not isinstance(data, str):
        raise ValueError("base64 data must be a string")
    return base64.b64decode(_B64_WS.sub("", data), validate=True)


def opaque(p: Any, budget: Budget, type_: str | None = None) -> Part:
    """A value the dialect mapping does not know: kept, hashed, never dropped.
    ``type_`` names it when the value carries no ``type`` member. Cache
    markers are not part of it."""
    t = type_ if type_ is not None else (p.get("type") if isinstance(p, dict) else None)
    p = without_cache_control(p)
    # Not charged to the budget: the canonical form holds only the hash, so
    # the length of the JSON text is no lower bound of its size (issue #28).
    try:
        text = jsontext.dump(p)
    except (jsontext.TooDeep, RecursionError) as e:
        raise NoIds("JSON value nests too deep") from e
    return {"t": "opaque", "type": t if isinstance(t, str) else "", "sha256": _sha(utf8(text))}


def _reject_constant(name: str) -> Any:
    # json.loads accepts NaN and the infinities; JSON does not.
    raise ValueError(f"{name} is not a JSON literal")


def _parse_int(s: str) -> int | float:
    # Python refuses int() on more than ~4300 digits. Such a number is valid
    # JSON and too large for a double: it becomes an infinity, which prints as null.
    return int(s) if len(s) <= 4000 else float(s)


_JSON_WS = " \t\n\r"
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?")


def _is_json(text: str) -> bool:
    """Whether ``text`` is one RFC 8259 JSON value, checked without recursion,
    so any depth is fine. Accepts what ``json.loads`` with ``_reject_constant``
    accepts: no NaN or Infinity, no control characters inside strings."""
    n, i = len(text), 0
    stack: list[str] = []  # "[" or "{" for each open container
    expect = "value"  # "value", "key", "value_or_close", "key_or_close", "after"

    def skip(j: int) -> int:
        while j < n and text[j] in _JSON_WS:
            j += 1
        return j

    while True:
        i = skip(i)
        if expect in ("value", "value_or_close"):
            if i >= n:
                return False
            c = text[i]
            if expect == "value_or_close" and c == "]":
                stack.pop()
                i, expect = i + 1, "after"
                continue
            if c in "[{":
                stack.append(c)
                i += 1
                expect = "value_or_close" if c == "[" else "key_or_close"
                continue
            if c == '"':
                try:
                    _, i = json.decoder.scanstring(text, i + 1, True)
                except ValueError:
                    return False
            elif text.startswith(("true", "null"), i):
                i += 4
            elif text.startswith("false", i):
                i += 5
            else:
                m = _JSON_NUMBER.match(text, i)
                if not m:
                    return False
                i = m.end()
            expect = "after"
        elif expect in ("key", "key_or_close"):
            if i >= n:
                return False
            if expect == "key_or_close" and text[i] == "}":
                stack.pop()
                i, expect = i + 1, "after"
                continue
            if text[i] != '"':
                return False
            try:
                _, i = json.decoder.scanstring(text, i + 1, True)
            except ValueError:
                return False
            i = skip(i)
            if i >= n or text[i] != ":":
                return False
            i, expect = i + 1, "value"
        else:  # after a value
            if not stack:
                return i == n
            if i >= n:
                return False
            c = text[i]
            if c == ",":
                i += 1
                expect = "value" if stack[-1] == "[" else "key"
            elif c == "]" and stack[-1] == "[" or c == "}" and stack[-1] == "{":
                stack.pop()
                i += 1
            else:
                return False


def tool_args(raw: Any, budget: Budget) -> tuple[str, str]:
    """``("args", canonical JSON text)``, or ``("args_raw", raw)`` when a string
    does not parse as JSON."""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw, parse_constant=_reject_constant, parse_int=_parse_int)
        except RecursionError as e:
            # Validity comes before depth (Section 4.1): text that is not JSON
            # is args_raw at any depth. json.loads gives up near the recursion
            # limit on Python 3.10 and 3.11 before it reaches a syntax error.
            if not _is_json(raw):
                budget.charge(len(raw))
                return "args_raw", raw
            raise NoIds("tool arguments nest too deep") from e
        except ValueError:
            budget.charge(len(raw))
            return "args_raw", raw
        return "args", json_text(parsed, budget)
    return "args", json_text(raw, budget)
