# ruff: noqa: E501
"""Case definitions for the component-id vectors (decision 0006).

They go to ``vectors/v1-components``, never to ``vectors/v1``: the cases are
registered through the shared helpers in ``cases.py`` and then moved out of
its lists into this module's own ``CASES`` and ``GROUPS``.
"""

from __future__ import annotations

import cases
from cases import ALL3, ANTH, CHAT, RESP, add, neutral, u

_n_cases, _n_groups = len(cases.CASES), len(cases.GROUPS)

CAT_T, CAT_S = "component-tools", "component-sys"
P = "components-"  # slug prefix, so ids never clash with vectors/v1


def tool(i, desc=None, props=None):
    return (
        f"t{i:02d}",
        desc if desc is not None else f"Tool number {i}",
        {"type": "object", "properties": props or {"x": {"type": "string"}}},
    )


TOOLS20 = [tool(i) for i in range(20)]
SYS = "You are a coding agent."


def rel(field, other, same, other_field=None):
    r = {"field": field, "other": other, "same": same}
    if other_field is not None:
        r["other_field"] = other_field
    return r


def with_rel(vid, *rels):
    for c in cases.CASES:
        if c["id"] == vid:
            c["relations"].extend(rels)
            return
    raise KeyError(vid)


# ------------------------------------------------------------------- tools
neutral(
    P + "tools-20-baseline",
    1,
    CAT_T,
    "Twenty function tools and a system prompt, in all three dialects: one canonical form, so one list of tool ids.",
    [u("hi")],
    system=SYS,
    tools=TOOLS20,
    dialects=ALL3,
)
BASE = f"{CHAT}/{P}tools-20-baseline"
with_rel(f"{ANTH}/{P}tools-20-baseline", rel("tool_ids", BASE, True))
with_rel(f"{RESP}/{P}tools-20-baseline", rel("tool_ids", BASE, True))

edited = list(TOOLS20)
edited[7] = tool(7, desc="Tool number 7, edited")
neutral(
    P + "tool-desc-edited",
    1,
    CAT_T,
    "Tool 7's description changed: tool_ids[7] and tools differ, the other tool ids and sys are equal.",
    [u("hi")],
    system=SYS,
    tools=edited,
)
with_rel(
    f"{CHAT}/{P}tool-desc-edited",
    rel("tools", BASE, False),
    rel("head", BASE, False),
    rel("sys", BASE, True),
    rel("tool_ids.7", BASE, False),
    rel("tool_ids.0:7", BASE, True),
    rel("tool_ids.8:20", BASE, True),
)

neutral(
    P + "tool-appended",
    1,
    CAT_T,
    "A tool added at the end: the first twenty tool ids are equal, the tools id differs.",
    [u("hi")],
    system=SYS,
    tools=TOOLS20 + [tool(20)],
)
with_rel(
    f"{CHAT}/{P}tool-appended",
    rel("tools", BASE, False),
    rel("tool_ids.0:20", BASE, True, "tool_ids"),
)

neutral(
    P + "tool-inserted",
    1,
    CAT_T,
    "A tool inserted at index 3: every old tool keeps its id at its new index.",
    [u("hi")],
    system=SYS,
    tools=TOOLS20[:3] + [tool(99)] + TOOLS20[3:],
)
with_rel(
    f"{CHAT}/{P}tool-inserted",
    rel("tool_ids.0:3", BASE, True),
    rel("tool_ids.4:21", BASE, True, "tool_ids.3:20"),
)

neutral(
    P + "tools-reordered",
    1,
    CAT_T,
    "The same tools in reverse order: the same multiset of tool ids, a different tools id.",
    [u("hi")],
    system=SYS,
    tools=list(reversed(TOOLS20)),
)
with_rel(
    f"{CHAT}/{P}tools-reordered",
    rel("tools", BASE, False),
    rel("tool_ids", BASE, False),
    rel("multiset:tool_ids", BASE, True),
)

neutral(
    P + "tool-duplicated",
    1,
    CAT_T,
    "The same tool twice: two equal tool ids.",
    [u("hi")],
    tools=[tool(0), tool(0)],
)
DUP = f"{CHAT}/{P}tool-duplicated"
with_rel(DUP, rel("tool_ids.0", DUP, True, "tool_ids.1"))

add(
    RESP,
    P + "tool-not-function",
    1,
    CAT_T,
    "A server tool next to a function tool: each gets an id; the server tool's covers {type, def}.",
    {
        "model": "m",
        "input": "hi",
        "tools": [
            {
                "type": "function",
                "name": "t00",
                "description": "Tool number 0",
                "parameters": tool(0)[2],
            },
            {"type": "web_search"},
        ],
    },
)
with_rel(
    f"{RESP}/{P}tool-not-function", rel("tool_ids.0", BASE, True), rel("tool_ids.1", BASE, False)
)

add(
    CHAT,
    P + "tool-no-parameters",
    1,
    CAT_T,
    "A Chat function tool without parameters gets a tool id (schema is the text null, 0002 open question 3).",
    {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "now", "description": "Current time"}}],
    },
)

for slug, props in (
    ("tool-schema-order-ab", {"a": {"type": "string"}, "b": {"type": "integer"}}),
    ("tool-schema-order-ba", {"b": {"type": "integer"}, "a": {"type": "string"}}),
):
    neutral(
        P + slug,
        2,
        CAT_T,
        "Schema members in another order: the exact tool id differs, the loose tool id is equal.",
        [u("hi")],
        tools=[tool(0, props=props)],
    )
with_rel(
    f"{CHAT}/{P}tool-schema-order-ba",
    rel("tool_ids", f"{CHAT}/{P}tool-schema-order-ab", False),
    rel("loose_tool_ids", f"{CHAT}/{P}tool-schema-order-ab", True),
)

neutral(
    P + "scope-separates-tools",
    1,
    CAT_T,
    "The baseline under a tenant scope: every tool id differs.",
    [u("hi")],
    system=SYS,
    tools=TOOLS20,
    scope={"tenant": b"tenant-a"},
)
with_rel(
    f"{CHAT}/{P}scope-separates-tools",
    rel("tool_ids.0", BASE, False),
    rel("tool_ids.19", BASE, False),
)

add(
    CHAT,
    P + "head-empty",
    1,
    CAT_T,
    "No system message and no tools: tool_ids, sys_parts and their loose forms are empty lists.",
    {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
)


# ------------------------------------------------------------------- system blocks
def anth_sys(system):
    return {
        "model": "m",
        "max_tokens": 64,
        "system": system,
        "messages": [{"role": "user", "content": "hi"}],
    }


BLOCKS = ["Billing header.", "You are a coding agent.", "Long instructions."]


def blocks(texts, cache_on=None):
    out = []
    for i, t in enumerate(texts):
        b = {"type": "text", "text": t}
        if i == cache_on:
            b["cache_control"] = {"type": "ephemeral"}
        out.append(b)
    return out


S3 = add(
    ANTH,
    P + "system-3-blocks",
    1,
    CAT_S,
    "An Anthropic system prompt of three blocks: one head message, one part id per block.",
    anth_sys(blocks(BLOCKS)),
)
add(
    ANTH,
    P + "system-block-edited",
    1,
    CAT_S,
    "The middle block changed: its part id differs, the first and last are equal.",
    anth_sys(blocks([BLOCKS[0], "You are another agent.", BLOCKS[2]])),
    relations=[
        rel("sys", S3, False),
        rel("sys_parts.0.0", S3, True),
        rel("sys_parts.0.1", S3, False),
        rel("sys_parts.0.2", S3, True),
    ],
)
add(
    ANTH,
    P + "system-cache-control",
    1,
    CAT_S,
    "A cache_control marker on the second block changes no part id.",
    anth_sys(blocks(BLOCKS, cache_on=1)),
    relations=[rel("sys_parts", S3, True)],
)
ONE_STR = add(
    ANTH,
    P + "system-string",
    1,
    CAT_S,
    "System as a string: one part id.",
    anth_sys("Only text."),
)
ONE_BLK = add(
    ANTH,
    P + "system-one-block",
    1,
    CAT_S,
    "System as one text block equals the same text as a string.",
    anth_sys(blocks(["Only text."])),
    relations=[rel("sys_parts", ONE_STR, True)],
)
cases.GROUPS.append([ONE_STR, ONE_BLK])

SYSM = add(
    CHAT,
    P + "head-system-role",
    2,
    CAT_S,
    "A head message with role system.",
    {
        "model": "m",
        "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
    },
)
add(
    CHAT,
    P + "head-developer-role",
    2,
    CAT_S,
    "The same text with role developer: exact and loose/1 part ids differ (the role is in the payload).",
    {
        "model": "m",
        "messages": [{"role": "developer", "content": "S"}, {"role": "user", "content": "hi"}],
    },
    relations=[rel("sys_parts", SYSM, False), rel("loose_sys_parts", SYSM, False)],
)
add(
    ANTH,
    P + "system-reminder-only-block",
    2,
    CAT_S,
    "A block that loosens to nothing: two exact part ids, one loose part id.",
    anth_sys(blocks(["Rules.", "<system-reminder>Today is Thursday.</system-reminder>"])),
)
add(
    CHAT,
    P + "head-two-messages",
    1,
    CAT_S,
    "Two head messages: one list of part ids per message, the outer index follows the head.",
    {
        "model": "m",
        "messages": [
            {
                "role": "system",
                "content": [{"type": "text", "text": "A"}, {"type": "text", "text": "B"}],
            },
            {"role": "developer", "content": "C"},
            {"role": "user", "content": "hi"},
        ],
    },
)

# Move this module's cases out of the shared v1 lists.
CASES = cases.CASES[_n_cases:]
GROUPS = cases.GROUPS[_n_groups:]
del cases.CASES[_n_cases:]
del cases.GROUPS[_n_groups:]
