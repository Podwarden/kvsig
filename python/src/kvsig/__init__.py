"""kvsig: keyed, content-derived ids for LLM chat conversations.

Reference implementation of the kvsig specification (``kvsig/1``, draft 0.1).
Pure functions, no third-party dependencies. Hostile input never raises: it
yields ``None``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

from kvsig import _backend
from kvsig.cbor import encode
from kvsig.dialects import SUPPORTED, Dialect
from kvsig.dialects import anthropic_messages as _anthropic_messages
from kvsig.dialects import openai_chat as _openai_chat
from kvsig.dialects import openai_responses as _openai_responses
from kvsig.ids import SPEC_LABEL, IdCache, Ids, ids, ids_all_epochs, message_id, scope_from
from kvsig.keys import TEST_KEY, InMemoryKeyProvider, Key, KeyProvider, KeyRing
from kvsig.loose import LOOSE_V1, LOOSE_V2, LooseProfile, loose
from kvsig.model import DEFAULT_MAX_BYTES, Budget, Canon, Message, NoIds, finish

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_MAX_BYTES",
    "LOOSE_V1",
    "LOOSE_V2",
    "SUPPORTED",
    "SPEC_LABEL",
    "TEST_KEY",
    "__version__",
    "IMPL",
    "Canon",
    "Dialect",
    "IdCache",
    "Ids",
    "InMemoryKeyProvider",
    "Key",
    "KeyProvider",
    "KeyRing",
    "LooseProfile",
    "Message",
    "canonicalize",
    "canonicalize_reply",
    "conversation_id",
    "encode",
    "ids",
    "ids_all_epochs",
    "loose",
    "message_id",
    "scope_from",
]

log = logging.getLogger("kvsig")

T = TypeVar("T")


_ADAPTERS: dict[str, Any] = {
    "openai.chat": _openai_chat,
    "anthropic.messages": _anthropic_messages,
    "openai.responses": _openai_responses,
}


assert set(_ADAPTERS) == set(SUPPORTED), "dialects.SUPPORTED and _ADAPTERS disagree"


def _adapter(dialect: str) -> Any:
    a = _ADAPTERS.get(dialect)
    if a is None:
        raise NotImplementedError(f"dialect {dialect!r} is not implemented in this release")
    return a


def _fail_open(what: str, fn: Callable[[], T | None]) -> T | None:
    """Run ``fn``; the defined "no ids" outcomes return None quietly. Anything
    else is a bug in this library: it still returns None (an id must never
    fail a request) but is logged, so a broken deployment is visible."""
    try:
        return fn()
    except (NoIds, RecursionError):
        return None
    except Exception:  # noqa: BLE001 -- identity must never fail a request
        log.exception("kvsig: unexpected error in %s; returning no ids", what)
        return None


def canonicalize(
    body: Any, dialect: Dialect = "openai.chat", *, max_bytes: int = DEFAULT_MAX_BYTES
) -> Canon | None:
    """The canonical form of a request body, or None when the request gets no
    ids: not a chat body, over ``max_bytes`` of canonical CBOR, or nested too
    deep. Raises only for an unknown ``dialect``."""
    adapter = _adapter(dialect)

    def run() -> Canon | None:
        if not isinstance(body, dict):
            return None
        c = adapter.canonicalize(body, Budget(max_bytes))
        return None if c is None else finish(c, max_bytes)

    return _fail_open("canonicalize", run)


def canonicalize_reply(
    message: Any, dialect: Dialect = "openai.chat", *, max_bytes: int = DEFAULT_MAX_BYTES
) -> Message | None:
    """A response's assistant message, canonicalised alone, so that its
    ``message_id`` equals the id of the same message in the next request.

    ``message`` is the assistant message (``openai.chat``: ``choices[i].message``),
    the whole response (``anthropic.messages``), or the whole response with its
    ``output`` items (``openai.responses``)."""
    adapter = _adapter(dialect)

    def run() -> Message | None:
        if not isinstance(message, dict):
            return None
        m = adapter.reply(message, Budget(max_bytes))
        return m if len(encode(m)) <= max_bytes else None

    return _fail_open("canonicalize_reply", run)


def conversation_id(i: Ids) -> str | None:
    return i.conv


#: The implementation behind the functions above: ``"native"`` when
#: ``kvsig_native`` is installed (the Rust core), else ``"python"``.
#: ``KVSIG_IMPL=python|native|auto`` forces the choice; see ``kvsig._backend``.
IMPL: str = _backend.IMPL

if _backend.native is not None:
    import sys as _sys

    from kvsig import _native_api

    _native_api.install(_sys.modules[__name__], _backend.native)
