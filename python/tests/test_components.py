"""Component ids (decision 0006): one id per tool and per head-message part."""

from __future__ import annotations

from typing import Any

from kvsig import IdCache, Key, canonicalize, ids

K = Key(1, bytes([1]) * 32)


def _tool(name: str, desc: str = "d", props: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "input_schema": {"type": "object", "properties": props or {"x": {"type": "string"}}},
    }


TOOLS = [_tool(f"t{i}") for i in range(20)]
SYSTEM = [
    {"type": "text", "text": "billing header"},
    {"type": "text", "text": "You are a coding agent."},
    {"type": "text", "text": "Long instructions."},
]


def _anth(system: Any = SYSTEM, tools: list[dict[str, Any]] = TOOLS, **kw: Any):
    body: dict[str, Any] = {
        "model": "m",
        "max_tokens": 1,
        "system": system,
        "tools": tools,
        "messages": [{"role": "user", "content": "hi"}],
    }
    c = canonicalize(body, "anthropic.messages")
    assert c is not None
    return ids(c, K, **kw)


def test_shapes() -> None:
    i = _anth()
    assert len(i.tool_ids) == 20 and len(i.loose_tool_ids) == 20
    assert len(set(i.tool_ids)) == 20
    assert [len(p) for p in i.sys_parts] == [3]
    assert [len(p) for p in i.loose_sys_parts] == [3]
    assert all(len(x) == 34 and x.startswith("01") for x in i.tool_ids)


def test_one_tool_edited() -> None:
    a = _anth()
    tools = list(TOOLS)
    tools[7] = _tool("t7", desc="changed")
    b = _anth(tools=tools)
    assert a.tools != b.tools
    diff = [k for k in range(20) if a.tool_ids[k] != b.tool_ids[k]]
    assert diff == [7]


def test_insert_and_reorder() -> None:
    a = _anth()
    b = _anth(tools=TOOLS[:3] + [_tool("new")] + TOOLS[3:])
    assert b.tool_ids[:3] == a.tool_ids[:3] and b.tool_ids[4:] == a.tool_ids[3:]
    c = _anth(tools=list(reversed(TOOLS)))
    assert c.tools != a.tools
    assert sorted(c.tool_ids) == sorted(a.tool_ids)


def test_duplicate_tool_equal_ids() -> None:
    i = _anth(tools=[TOOLS[0], TOOLS[0]])
    assert i.tool_ids[0] == i.tool_ids[1]


def test_schema_member_order_loose_only() -> None:
    a = _anth(tools=[_tool("t", props={"a": {}, "b": {}})])
    b = _anth(tools=[_tool("t", props={"b": {}, "a": {}})])
    assert a.tool_ids != b.tool_ids
    assert a.loose_tool_ids == b.loose_tool_ids


def test_tool_cross_dialect() -> None:
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    chat = canonicalize(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "t", "description": "d", "parameters": schema},
                }
            ],
        },
        "openai.chat",
    )
    resp = canonicalize(
        {
            "input": "hi",
            "tools": [{"type": "function", "name": "t", "description": "d", "parameters": schema}],
        },
        "openai.responses",
    )
    anth = canonicalize(
        {
            "model": "m",
            "max_tokens": 1,
            "tools": [{"name": "t", "description": "d", "input_schema": schema}],
            "messages": [{"role": "user", "content": "hi"}],
        },
        "anthropic.messages",
    )
    assert chat and resp and anth
    got = {ids(c, K).tool_ids for c in (chat, resp, anth)}
    assert len(got) == 1


def test_system_block_edited() -> None:
    a = _anth()
    sysb = [dict(b) for b in SYSTEM]
    sysb[1]["text"] = "You are another agent."
    b = _anth(system=sysb)
    assert [a.sys_parts[0][k] == b.sys_parts[0][k] for k in range(3)] == [True, False, True]


def test_string_equals_one_block_and_cache_control_ignored() -> None:
    a = _anth(system="Only text.")
    b = _anth(system=[{"type": "text", "text": "Only text."}])
    c = _anth(
        system=[{"type": "text", "text": "Only text.", "cache_control": {"type": "ephemeral"}}]
    )
    assert a.sys_parts == b.sys_parts == c.sys_parts


def test_role_in_part_id() -> None:
    def chat(role: str):
        c = canonicalize(
            {"messages": [{"role": role, "content": "S"}, {"role": "user", "content": "u"}]}
        )
        assert c is not None
        return ids(c, K)

    s, d = chat("system"), chat("developer")
    assert s.sys_parts != d.sys_parts
    # under loose/1 the role is kept too (0005)
    assert s.loose_sys_parts != d.loose_sys_parts


def test_reminder_only_block_absent_from_loose() -> None:
    i = _anth(
        system=[
            {"type": "text", "text": "Rules."},
            {"type": "text", "text": "<system-reminder>today</system-reminder>"},
        ]
    )
    assert len(i.sys_parts[0]) == 2
    assert len(i.loose_sys_parts[0]) == 1
    assert i.loose_sys_parts[0][0] not in i.sys_parts[0]


def test_empty_head_and_tools() -> None:
    c = canonicalize({"messages": [{"role": "user", "content": "u"}]})
    assert c is not None
    i = ids(c, K)
    assert i.tool_ids == () and i.sys_parts == () and i.loose_sys_parts == ()


def test_scope_separates() -> None:
    assert _anth().tool_ids[0] != _anth(scope=b"\x01" * 32).tool_ids[0]


def test_labels_separate_component_from_other_ids() -> None:
    # A head with one message of one part and no tools: the part payload equals
    # that message, so only the label keeps the part id apart from a msg id.
    from kvsig import message_id

    c = canonicalize(
        {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "u"}]}
    )
    assert c is not None
    i = ids(c, K)
    assert i.sys_parts[0][0] != message_id(c.head[0], K)


def test_cache_gives_same_components() -> None:
    cache = IdCache()
    a = _anth(cache=cache)
    b = _anth(cache=cache)
    assert len(cache) > 0
    assert a == b


def test_existing_ids_unchanged_by_components() -> None:
    # Pinned in vectors/v1 already; this guards the head cache layout change.
    i = _anth()
    j = _anth(tools=TOOLS)
    assert (i.head, i.sys, i.tools) == (j.head, j.sys, j.tools)
