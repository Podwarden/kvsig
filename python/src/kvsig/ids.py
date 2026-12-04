"""Keyed ids over the canonical form (decision 0002, "Ids").

``H(K, label, scope, payload) = epoch || HMAC-SHA-256(K, "kvsig/1" 0 label 0
len(scope) scope payload)[:16]``, rendered as 34 lowercase hex characters.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from kvsig.cbor import encode
from kvsig.keys import Key, KeyRing
from kvsig.loose import LOOSE_V1, LooseProfile, loose_head, loose_message
from kvsig.model import Canon, Message

SPEC_LABEL = "kvsig/1"
_SPEC = SPEC_LABEL.encode()


@dataclass(frozen=True)
class Ids:
    epoch: int
    head: str
    msgs: tuple[str, ...]
    nodes: tuple[str, ...]
    loose_head: str
    loose_msgs: tuple[str, ...]
    loose_nodes: tuple[str, ...]
    #: the conversation id: None when no body message has content in the loose form
    conv: str | None
    #: The two halves of the head, separately: the system/developer messages
    #: and the tool list. ``head`` covers both; these tell a caller *which* half
    #: changed between two requests ("same conversation, tools changed").
    sys: str = ""
    tools: str = ""
    loose_sys: str = ""
    loose_tools: str = ""
    #: Component ids (decision 0006): one per tool, in the order of ``tools``,
    #: and one per part of each head message (``sys_parts[m][j]``; for
    #: Anthropic, one per ``system`` block). They identify components for
    #: diagnostics. They are NOT prefix-cache keys: a component's KV state
    #: depends on everything before it.
    tool_ids: tuple[str, ...] = ()
    loose_tool_ids: tuple[str, ...] = ()
    sys_parts: tuple[tuple[str, ...], ...] = ()
    #: Follows the loose form, which drops parts that loosen to nothing, so it
    #: is not aligned with ``sys_parts`` by index. Compare as sets.
    loose_sys_parts: tuple[tuple[str, ...], ...] = ()


def scope_from(*, cache_salt: str | None = None, tenant: bytes | None = None) -> bytes:
    """The scope bytes: empty when neither input is given."""
    m: dict[str, object] = {}
    if cache_salt:
        m["cache_salt"] = cache_salt
    if tenant:
        m["tenant"] = bytes(tenant)
    return hashlib.sha256(encode(m)).digest() if m else b""


def _hasher(key: Key, label: bytes, scope: bytes) -> Callable[[bytes], bytes]:
    if len(scope) > 255:
        raise ValueError("scope longer than 255 bytes")
    pre = _SPEC + b"\x00" + label + b"\x00" + bytes([len(scope)]) + scope
    epoch = bytes([key.epoch])
    secret = key.secret
    digest = hmac.digest

    def h(payload: bytes) -> bytes:
        return epoch + digest(secret, pre + payload, "sha256")[:16]

    return h


class IdCache:
    """Exact id -> loose id, so the loose transform only runs for messages this
    process has not hashed yet. Bounded, thread-safe, holds ids only."""

    def __init__(self, max_entries: int = 65_536) -> None:
        self._max = max_entries
        self._d: OrderedDict[bytes, bytes] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, k: bytes) -> bytes | None:
        with self._lock:
            v = self._d.get(k)
            if v is not None:
                self._d.move_to_end(k)
            return v

    def put(self, k: bytes, v: bytes) -> None:
        with self._lock:
            self._d[k] = v
            while len(self._d) > self._max:
                self._d.popitem(last=False)

    def __len__(self) -> int:
        return len(self._d)


class _NoCache:
    def get(self, k: bytes) -> bytes | None:
        return None

    def put(self, k: bytes, v: bytes) -> None:
        pass


def ids(
    canon: Canon,
    key: Key,
    scope: bytes = b"",
    *,
    cache: IdCache | None = None,
    profile: LooseProfile = LOOSE_V1,
) -> Ids:
    c: IdCache | _NoCache = cache if cache is not None else _NoCache()
    lp = profile.version.encode() + b":"
    # Cache keys carry the profile's fingerprint: the same exact id has a
    # different loose id under another table.
    ck = profile.fingerprint
    h_msg = _hasher(key, b"msg", scope)
    h_node = _hasher(key, b"node", scope)
    h_lmsg = _hasher(key, lp + b"msg", scope)
    h_lnode = _hasher(key, lp + b"node", scope)

    if canon.encoded is not None:
        head_enc, msg_encs = canon.encoded
    else:
        head_enc = encode(canon.head_payload())
        msg_encs = tuple(encode(m) for m in canon.messages)

    head = _hasher(key, b"head", scope)(head_enc)
    # One cache entry per head: the loose head, loose sys, loose tools, and the
    # exact sys and tools ids, 17 bytes each, then the component ids (0006).
    hit = c.get(ck + b"h" + head)
    if hit is None:
        lh_payload = loose_head(canon, profile)
        hit = b"".join(
            (
                _hasher(key, lp + b"head", scope)(encode(lh_payload)),
                # The loose system messages alone, without the tools: the
                # conversation id is built on this, so adding or removing a tool
                # mid-session (an MCP server, tool search) does not start a new
                # conversation.
                _hasher(key, lp + b"sys", scope)(encode({"head": lh_payload["head"]})),
                _hasher(key, lp + b"tools", scope)(encode({"tools": lh_payload["tools"]})),
                _hasher(key, b"sys", scope)(encode({"head": canon.head})),
                _hasher(key, b"tools", scope)(encode({"tools": canon.tools})),
                _components(canon, lh_payload, key, scope, lp),
            )
        )
        c.put(ck + b"h" + head, hit)
    lhead, lsys, ltools, xsys, xtools = (hit[i : i + 17] for i in range(0, 85, 17))
    tool_ids, ltool_ids, sys_parts, lsys_parts = _split_components(canon, hit[85:])

    msgs = [h_msg(b) for b in msg_encs]
    nodes: list[bytes] = []
    lmsgs: list[bytes] = []
    lnodes: list[bytes] = []
    anchor: bytes | None = None
    prev, lprev = head, lhead
    for m, mid in zip(canon.messages, msgs, strict=True):
        prev = h_node(prev + mid)
        nodes.append(prev)
        # The cache value is the loose id plus one flag byte: whether the
        # loose message still has parts (the conversation anchor rule).
        hit = c.get(ck + mid)
        if hit is None:
            lmsg = loose_message(m, profile)
            hit = h_lmsg(encode(lmsg)) + (b"\x01" if lmsg["parts"] else b"\x00")
            c.put(ck + mid, hit)
        lm, has_content = hit[:-1], hit[-1] == 1
        lmsgs.append(lm)
        # An exact node fixes its whole prefix, so it fixes the loose node too.
        ln = c.get(ck + prev)
        if ln is None:
            ln = h_lnode(lprev + lm)
            c.put(ck + prev, ln)
        lnodes.append(ln)
        lprev = ln
        if anchor is None and has_content:
            anchor = lm

    # The conversation id covers the loose system messages (not the tools) and
    # the first body message with content in the loose form, so a constant
    # opener that loosens to nothing (an environment block, a reminder) does not
    # make every session one conversation.
    conv = None
    if canon.stateful:
        # The body continues history held by the server: prefix and
        # conversation ids would describe a conversation that is not there.
        nodes, lnodes = [], []
    elif anchor is not None:
        conv = _hasher(key, lp + b"conv", scope)(lsys + anchor).hex()
    return Ids(
        epoch=key.epoch,
        head=head.hex(),
        msgs=tuple(x.hex() for x in msgs),
        nodes=tuple(x.hex() for x in nodes),
        loose_head=lhead.hex(),
        loose_msgs=tuple(x.hex() for x in lmsgs),
        loose_nodes=tuple(x.hex() for x in lnodes),
        conv=conv,
        sys=xsys.hex(),
        tools=xtools.hex(),
        loose_sys=lsys.hex(),
        loose_tools=ltools.hex(),
        tool_ids=tool_ids,
        loose_tool_ids=ltool_ids,
        sys_parts=sys_parts,
        loose_sys_parts=lsys_parts,
    )


def _one_part(m: Message, p: object) -> Message:
    """A head message reduced to one of its parts: role and name kept."""
    return {**m, "parts": [p]}


def _components(
    canon: Canon, lh_payload: dict[str, object], key: Key, scope: bytes, lp: bytes
) -> bytes:
    """Component ids (decision 0006) as one byte string, in a layout that
    ``_split_components`` reads back with the shape of ``canon``:

    exact tool ids, loose tool ids, exact part ids (head order), then per head
    message a 4-byte count of its loose parts followed by their ids."""
    h_tool = _hasher(key, b"tool", scope)
    h_ltool = _hasher(key, lp + b"tool", scope)
    h_part = _hasher(key, b"part", scope)
    h_lpart = _hasher(key, lp + b"part", scope)
    out = [h_tool(encode({"tool": t})) for t in canon.tools]
    out += [h_ltool(encode({"tool": t})) for t in lh_payload["tools"]]  # type: ignore[attr-defined]
    for m in canon.head:
        out += [h_part(encode(_one_part(m, p))) for p in m["parts"]]
    for lm in lh_payload["head"]:  # type: ignore[attr-defined]
        out.append(len(lm["parts"]).to_bytes(4, "big"))
        out += [h_lpart(encode(_one_part(lm, p))) for p in lm["parts"]]
    return b"".join(out)


def _split_components(
    canon: Canon, b: bytes
) -> tuple[
    tuple[str, ...], tuple[str, ...], tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]
]:
    pos = 0

    def take(n: int) -> tuple[str, ...]:
        nonlocal pos
        out = tuple(b[pos + 17 * i : pos + 17 * (i + 1)].hex() for i in range(n))
        pos += 17 * n
        return out

    nt = len(canon.tools)
    tool_ids, ltool_ids = take(nt), take(nt)
    sys_parts = tuple(take(len(m["parts"])) for m in canon.head)
    lsys: list[tuple[str, ...]] = []
    for _ in canon.head:
        n = int.from_bytes(b[pos : pos + 4], "big")
        pos += 4
        lsys.append(take(n))
    return tool_ids, ltool_ids, sys_parts, tuple(lsys)


def ids_all_epochs(
    canon: Canon,
    ring: KeyRing,
    scope: bytes = b"",
    *,
    cache: IdCache | None = None,
    profile: LooseProfile = LOOSE_V1,
) -> dict[int, Ids]:
    """Ids under every key of ``ring``, for lookups during a rotation."""
    return {k.epoch: ids(canon, k, scope, cache=cache, profile=profile) for k in ring.keys()}


def message_id(
    msg: Message, key: Key, scope: bytes = b"", *, profile: LooseProfile | None = None
) -> str:
    """One message's id: exact, or loose under ``profile``. A reply hashed
    alone equals the same message inside the next request."""
    if profile is None:
        return _hasher(key, b"msg", scope)(encode(msg)).hex()
    lp = profile.version.encode() + b":"
    return _hasher(key, lp + b"msg", scope)(encode(loose_message(msg, profile))).hex()
