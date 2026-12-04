# 0006. Component ids: one id per tool and per system block

Status: **proposed**, open for comment. Implemented in the Python reference
package (`Ids.tool_ids`, `loose_tool_ids`, `sys_parts`, `loose_sys_parts`) and
pinned by `vectors/v1-components` (23 vectors, re-derived independently by
`vectors/tools/xcheck.py`), in the Rust core (`kvsig-native`, native ABI 2)
and in `@kvsig/core`, which pass the same vectors.

Measured cost (Python, a head of 3 system blocks of about 25 KB and 25 tools of
about 1.5 KB): 0.30 ms per new head, against 3.0 ms for the whole cold
`ids()` call; nothing on a warm cache, where the component ids come from the
head entry. In the Rust core, on the 194 KB, 460-message benchmark request:
about 45 us more per cold call (1.29 to 1.34 ms) and about 11 us more warm
(868 to 879 us), the warm part being the four extra Python tuples. In
`@kvsig/core`, which has no id cache: about 1 ms more per `ids()` call on a
25-tool, 25 KB system prompt (7.7 to 8.7 ms).

## Question

The head has three ids today (0002): `sys` over every leading system and
developer message, `tools` over the whole tool list, and `head` over both. A
request with 20 tools and a system prompt sent as three blocks therefore gets
one `tools` id and one `sys` id. When either changes, the ids say *that* the
half changed, not *which* tool or block did.

That is the question callers actually ask. On recorded traffic the tool list
changes mid-session when a harness connects an MCP server or loads a deferred
tool (0002, `conv`), and Claude Code sends its system prompt as several
Anthropic `system` blocks of which only some change between releases.
Diagnostics and routing tools have to diff the canonical forms themselves to
find the changed component, which means keeping content they otherwise would
not need.

Should kvsig give an id to each tool and to each block of the system prompt?

## Decision

1. **One id per tool.** Label `tool` (loose: `loose/1:tool`), over the CBOR of
   `{"tool": t}`, where `t` is the tool's canonical map from 0002
   (`{"name", "desc", "schema"}`, or `{"type", "def"}` for a tool that is not
   a function tool). The output is a list in the order of `tools`:
   `tool_ids[i]` and `loose_tool_ids[i]`. Equal tools give equal ids wherever
   they sit in the list, and the same tool gives the same id across dialects
   (0003).

2. **One id per part of a head message.** Label `part` (loose:
   `loose/1:part`), over the CBOR of the head message reduced to that one part:
   `{"role", "parts": [p]}`, plus `name` when the message has one. The output
   is a list of lists, one list per head message: `sys_parts[m][j]`.
   - For Anthropic, `system` is one head message with one text part per block
     (0003), so a part id is a **block id**. A system prompt sent as a string
     equals the same text sent as one block.
   - The role stays in the payload, so a block moved from `system` to
     `developer` gets a new exact id, as `sys` does (0005). Under `loose/2` it
     would keep its loose id.
   - `loose_sys_parts` follows the loose form, which drops parts that loosen to
     nothing (a block that holds only a `<system-reminder>`). Its lists are
     therefore not aligned with `sys_parts` by index. Callers compare loose
     part ids as sets.

3. **Additive only.** No existing id changes: `head`, `sys`, `tools`, `msgs`,
   `nodes`, their loose forms and `conv` stay as they are. The new labels are
   new names in the same derivation `H(K, label, scope, payload)` with the same
   key, epoch and scope, so a component id is separated from every other id by
   its label and from other tenants by its scope.

4. **Optional for conformance.** Component ids are a named extension,
   `components`, on top of a level, not part of Level 1, 2 or 3. An
   implementation that offers them must pass the component vectors. An
   implementation that does not is still conformant.

## What the ids are for, and what not

They are **identity and diagnostics**: which tool was added, removed or
edited; which system block changed between two requests; how many sessions,
keys or harnesses send a given tool definition; whether a tool list was only
reordered (same multiset of `tool_ids`, different `tools`).

They are **not cache keys for the model's KV cache.** Prefix KV is positional:
the attention state of tool 7 depends on the system prompt and the six tools
before it. The same tool at another position, or after another system prompt,
is not reusable state for a standard engine. Splicing techniques that reuse
a non-prefix span with partial recomputation (CacheBlend and similar) need
full attention throughout; they do not apply to hybrid models with a recurrent
state or to sliding-window attention. Prefix reuse stays on `head` and `nodes`. The
spec text must say this, so nobody builds a cache on a component id.

## Options considered

- **Keep the halves only.** Callers diff canonical forms. Rejected: it makes
  every caller keep content, which the ids exist to avoid.
- **One order-free tool-set id** (a hash of the sorted tool ids). Rejected as
  redundant: a caller gets the same answer by comparing `tool_ids` as a
  multiset, and it gets more (which tool differs).
- **Ids for every part of every message, body included.** Deferred. Body
  messages already have `msgs`; per-part body ids would add one HMAC per part
  on the hot path for a question (which tool result in a turn changed) nobody
  has asked yet.
- **Segments inside a text.** Splitting a block into the skills list,
  deferred-tool list, environment block and so on would parse one harness's
  prose, not the structure of the API. That breaks the rule that kvsig needs
  no client cooperation and works for any client, and it would change with
  every harness release. Rejected for kvsig core. A loose profile may remove
  known volatile spans (it already removes `<system-reminder>`), and analysis
  tools may segment text on their own, outside the ids.

## Cost

N tools and P head parts cost N + P extra HMACs per **new** head. The
reference package caches head-derived ids per head (one entry per distinct
head payload), so a conversation pays them once; the entry grows by 17 bytes
per component (34 with the loose form). The Rust core computes them in the
same pass as `tools` and `sys`, and its cache entry records its own shape (tool
and part counts), because a cache hit has no head values to read it from.

## Privacy

A component is smaller than a head, so equality says more: two requests with
the same `tool_ids[i]` share that exact tool definition, even when everything
else differs. Ids are keyed and reveal nothing to someone without the key, but
inside a deployment the holders of ids learn which tenants use the same tools.
Deployments that must not reveal that set a scope per tenant (0002), which
separates component ids like every other id.

## Vectors

The `vectors/v1` set is frozen in content for `kvsig/1` (see
[Versioning](../../SPEC.md#versioning-and-compatibility)): new vectors may only
pin what the current rules give, and component ids are a new rule. They get a
set of their own, `vectors/v1-components/`, with its own manifest (same spec
label, same test keys, same loose profile), whose `expect.keys.<epoch>` add
`tool_ids`, `loose_tool_ids`, `sys_parts` and `loose_sys_parts`. The existing
manifest does not change.

Cases, each with its relations to the baseline (in the files every slug
starts with `components-`; a few cases are split into a pair, such as
`tool-schema-order-ab`/`-ba`, and `head-two-messages` was added). Relations
may name an element (`tool_ids.7`), a slice (`tool_ids.0:20`), a different
field on the other side (`other_field`) or a list ignoring order
(`multiset:tool_ids`); the generator and the runner both check them:

| Case | Claim |
|---|---|
| `tools-20-baseline` | 20 function tools, a 3-block Anthropic system prompt. |
| `tool-desc-edited` | Tool 7's description changed: `tool_ids[7]` and `tools` differ, every other tool id is equal. |
| `tool-appended` | A tool added at the end: the first 20 tool ids are equal. |
| `tool-inserted` | A tool added at index 3: every old tool keeps its id at its new index. |
| `tools-reordered` | Same tools, another order: same multiset of tool ids, different `tools`. |
| `tool-duplicated` | The same tool twice: two equal ids. |
| `tool-not-function` | A server tool (`{"type", "def"}`) gets an id. |
| `tool-no-parameters` | OpenAI tool without `parameters` (0002, open question 3). |
| `tool-schema-member-order` | Schema members reordered: exact tool id differs, loose tool id equal. |
| `tool-cross-dialect` | One tool in Chat, Responses and Anthropic form: one id. |
| `system-block-edited` | Middle block of three changed: that part id differs, the other two are equal. |
| `system-string-vs-one-block` | Anthropic `system` as a string and as one text block: equal part ids. |
| `system-cache-control` | A `cache_control` marker on a block: part ids unchanged. |
| `system-vs-developer-part` | Same text as `system` and `developer`: exact part ids differ. |
| `system-reminder-only-block` | A block that loosens to nothing: present in `sys_parts`, absent from `loose_sys_parts`. |
| `head-empty` | No head, no tools: both lists empty. |
| `scope-separates-tools` | Same tool under two tenants: different tool ids. |

## When this is accepted

- The reference package returns the four new fields on `Ids` (empty lists
  when there is no head or no tools), in Python, the Rust core and
  `@kvsig/core`, behind no flag: they are cheap and additive.
- `vectors/v1-components/` is generated by `vectors/tools/generate.py`, and the
  conformance runner learns the `components` extension.
- [Reading the ids](../reading-the-ids.md) gains rows for "which tool
  changed" and "which system block changed", and the KV-cache warning above.
- SPEC section 7 (id derivation) lists the `tool` and `part` labels, and
  section 14 (registries) adds them to the label registry.

## Still open

1. **Body system messages.** A system or developer message injected mid-body
   is a body message (0002) and gets a `msg` id, not part ids. Should it get
   part ids too, for symmetry? Not proposed until a caller needs it.
2. **Head messages with no parts.** A head message whose parts are all empty
   contributes an empty list to `sys_parts`, so the outer index still matches
   the head. Confirm against captured traffic that no client sends one.
