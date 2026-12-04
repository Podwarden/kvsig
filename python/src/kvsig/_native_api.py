"""The public API routed through ``kvsig_native``.

The Python package keeps the public types (``Ids``, ``Canon``, ``Key``,
``LooseProfile``): the native module fills them in. ``install`` rebinds the
hot functions on the package and on the submodules that tests and callers
import them from; everything else stays the pure-Python reference.
"""

from __future__ import annotations

import importlib
import logging
import weakref
from types import ModuleType, SimpleNamespace
from typing import Any

from kvsig import cbor, jsontext
from kvsig.model import DEFAULT_MAX_BYTES, Canon, Message

log = logging.getLogger("kvsig")

# The package attributes `ids` and `loose` are the functions; take the modules.
_ids = importlib.import_module("kvsig.ids")
_loose = importlib.import_module("kvsig.loose")

_DIALECTS = ("openai.chat", "anthropic.messages", "openai.responses")


#: The pure-Python reference functions this module replaced, for tests that
#: compare the two backends. None until ``install`` has run.
PURE: SimpleNamespace | None = None


def install(pkg: ModuleType, native: ModuleType) -> None:
    global PURE
    n = native
    pure_dump, pure_es6, pure_encode = jsontext.dump, jsontext.es6_number, cbor.encode

    def pure(fn: Any) -> Any:
        """``fn`` run with the pure-Python helpers it reaches through module
        attributes (the JSON text and CBOR encoders), not the native ones."""

        def run(*args: Any, **kw: Any) -> Any:
            saved = (jsontext.dump, jsontext.es6_number, pkg.encode)  # type: ignore[attr-defined]
            jsontext.dump, jsontext.es6_number = pure_dump, pure_es6
            pkg.encode = pure_encode  # type: ignore[attr-defined]
            try:
                return fn(*args, **kw)
            finally:
                jsontext.dump, jsontext.es6_number, pkg.encode = saved  # type: ignore[attr-defined]

        return run

    PURE = SimpleNamespace(
        canonicalize=pure(pkg.canonicalize),  # type: ignore[attr-defined]
        canonicalize_reply=pure(pkg.canonicalize_reply),  # type: ignore[attr-defined]
        ids=pure(_ids.ids),
        message_id=pure(_ids.message_id),
        IdCache=_ids.IdCache,
        loose=pure(_loose.loose),
        loose_text=pure(_loose.loose_text),
        loose_message=pure(_loose.loose_message),
        loose_head=pure(_loose.loose_head),
        encode=pure_encode,
        dump=pure_dump,
        es6_number=pure_es6,
    )
    n.init(_ids.Ids, Canon)
    py_ids = _ids.ids
    native_cache = n.IdCache
    default = _loose.LOOSE_V1
    handles: dict[Any, Any] = {}
    # The Rust form of each Canon this module made, by id(canon), dropped when
    # the Canon is collected: `ids` then needs none of the Python objects.
    forms: dict[int, tuple[Any, Any]] = {}

    def form_of(canon: Any) -> Any:
        e = forms.get(id(canon))
        if e is not None and e[0]() is canon:
            return e[1]
        return None

    def remember(canon: Any, form: Any) -> None:
        k = id(canon)
        forms[k] = (weakref.ref(canon, lambda _r, k=k: forms.pop(k, None)), form)

    def handle(profile: _loose.LooseProfile) -> Any:
        h = handles.get(profile)
        if h is None:
            if len(handles) > 256:
                handles.clear()
            h = handles[profile] = n.compile_profile(
                profile.version,
                [tuple(t) for t in profile.block_tags],
                sorted(profile.whitespace),
                [tuple(t) for t in profile.role_map],
                profile.fingerprint,
            )
        return h

    def check_dialect(dialect: str) -> None:
        if dialect not in _DIALECTS:
            raise NotImplementedError(f"dialect {dialect!r} is not implemented in this release")

    def fail_open(what: str, fn: Any, *args: Any) -> Any:
        """The defined "no ids" outcomes return None quietly; anything else is a
        bug in this library: still None (an id must never fail a request), but
        logged."""
        try:
            return fn(*args)
        except RecursionError:
            return None
        except Exception:  # noqa: BLE001 -- identity must never fail a request
            log.exception("kvsig: unexpected error in %s; returning no ids", what)
            return None
        except BaseException as e:
            if type(e).__name__ == "PanicException":  # a bug in the Rust code
                log.error("kvsig: native panic in %s; returning no ids: %s", what, e)
                return None
            raise

    def canonicalize(
        body: Any, dialect: str = "openai.chat", *, max_bytes: int = DEFAULT_MAX_BYTES
    ) -> Canon | None:
        check_dialect(dialect)
        r = fail_open("canonicalize", lambda: n.canonicalize(body, dialect, max_bytes))
        if r is None:
            return None
        remember(r[0], r[1])
        return r[0]

    def canonicalize_reply(
        message: Any, dialect: str = "openai.chat", *, max_bytes: int = DEFAULT_MAX_BYTES
    ) -> Message | None:
        check_dialect(dialect)
        return fail_open(
            "canonicalize_reply", lambda: n.canonicalize_reply(message, dialect, max_bytes)
        )

    def ids(
        canon: Canon,
        key: Any,
        scope: bytes = b"",
        *,
        cache: Any = None,
        profile: _loose.LooseProfile = default,
    ) -> _ids.Ids:
        # a cache that is not the native one (a subclass, a stand-in) is read
        # through its own get/put, in Python
        if cache is not None and type(cache) is not native_cache:
            return py_ids(canon, key, scope, cache=cache, profile=profile)
        return n.ids(canon, key, scope, cache, handle(profile), form_of(canon))

    def message_id(
        msg: Message, key: Any, scope: bytes = b"", *, profile: _loose.LooseProfile | None = None
    ) -> str:
        return n.message_id(msg, key, scope, None if profile is None else handle(profile))

    def loose(canon: Canon, profile: _loose.LooseProfile = default) -> Canon:
        return n.loose_canon(canon, handle(profile), form_of(canon))

    def loose_message(m: Message, profile: _loose.LooseProfile = default) -> Message:
        return n.loose_message(m, handle(profile))

    def loose_head(canon: Canon, profile: _loose.LooseProfile = default) -> dict[str, Any]:
        return n.loose_head(canon, handle(profile))

    def loose_text(v: str, profile: _loose.LooseProfile = default) -> str:
        return n.loose_text(v, handle(profile))

    def dump(v: Any, *, sort: bool = False) -> str:
        try:
            return n.dump_json(v, sort)
        except n.TooDeepError as e:
            raise jsontext.TooDeep(str(e)) from None

    pkg.canonicalize = canonicalize  # type: ignore[attr-defined]
    pkg.canonicalize_reply = canonicalize_reply  # type: ignore[attr-defined]
    pkg.ids = ids  # type: ignore[attr-defined]
    pkg.message_id = message_id  # type: ignore[attr-defined]
    pkg.loose = loose  # type: ignore[attr-defined]
    pkg.encode = n.encode  # type: ignore[attr-defined]
    pkg.IdCache = native_cache  # type: ignore[attr-defined]

    _ids.ids = ids  # type: ignore[assignment]  # ids_all_epochs reads this global
    _ids.message_id = message_id  # type: ignore[assignment]
    _ids.IdCache = native_cache  # type: ignore[misc,assignment]
    cbor.encode = n.encode
    jsontext.dump = dump
    jsontext.es6_number = n.es6_number
    _loose.loose = loose  # type: ignore[assignment]
    _loose.loose_message = loose_message  # type: ignore[assignment]
    _loose.loose_head = loose_head  # type: ignore[assignment]
    _loose.loose_text = loose_text  # type: ignore[assignment]
    # ids_all_epochs is the reference function; it calls the rebound ids
    pkg.ids_all_epochs = _ids.ids_all_epochs  # type: ignore[attr-defined]
