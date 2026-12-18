# 0007. Clarifications from the pre-review audit

Status: **accepted** on 2026-12-17. The issues were opened on 2026-12-11; the
maintainers merged the change after 6 days rather than the 14 that
[CONTRIBUTING](../../CONTRIBUTING.md) asks for normative changes. Comments on
the normative items (#29, #30, #31, #32, #35) are still welcome on their issues.

Tracking issue: [#24](https://github.com/Podwarden/kvsig/issues/24).

## Question

Before an outside review, kvsig was audited in two ways: an implementation
written from `SPEC.md` alone, and property-based differential tests of the
Python, Rust and TypeScript implementations. Both found places where the text
allows more than one reading, where the implementations disagree, and where no
vector pins the rule (#25 to #40). Which reading is kvsig/1?

## What may change under `kvsig/1`

Section 12 of the spec fixes the canonical bytes and ids of every input that a
vector of `vectors/v1` covers, and leaves "dialects, part types and request
fields that no vector covers" to the reference library until a vector pins
them. No input below was covered by a vector, and no existing vector changes:
the 232 files of revision 0.1 are byte-identical. The rules are pinned by 86
new vectors, vector set revision 0.2 (318 vectors). The ids of a request that
uses one of these shapes can differ from what a 0.1 release of a library gave.

## Decision

Bugs (the text was clear; an implementation differed):

| Issue | Rule | Changed |
|---|---|---|
| #25 | An empty `file_data`, `image_url`, `file_id` or `file_url` is absent; the next alternative applies. | JS |
| #26 | `image` and `document` blocks in an Anthropic assistant message are opaque. | JS |
| #27 | A data URL whose data holds a lone surrogate is a plain URL. JS now keeps lone surrogates through parsing, as Section 4.1 requires, and repairs them when it encodes, merging keys that become equal at that point. | JS |
| #28 | The JSON text of an opaque value is not counted against the size cap: the canonical form holds only its hash. | Python, Rust |
| #33 | Arguments that are not valid JSON are `args_raw` however deeply their brackets open; only valid JSON deeper than 128 gives no ids. | JS |

Normative choices (the text allowed more than one reading):

| Issue | Choice | Changed | Alternative not taken |
|---|---|---|---|
| #29 | `mime` and data-URL tokens are stripped of the six ASCII whitespace characters of the base64 rule only, and only A to Z are lowercased. This applies to explicit fields (`media_type`, `input_audio.format`) as well as data URLs. | Python, Rust (Unicode strip and lowercasing), JS (no normalisation of explicit fields) | Python's `str.strip().lower()`: language-specific tables that a third implementation cannot reproduce from the text. |
| #30 | A `reasoning_text` item counts when its `text` is a string, the empty string included; only then is the summary not used. | JS | "Any item of that type blocks the fallback" (the literal text): it lets a non-string `text` hide the summary. |
| #31 | Where a mapping names an opaque part (`content`, `tool_call`, `audio`, `instructions`, ...), the name wins over the value's own `type`. | text only | Use the value's `type` (the old 3.3 wording): no implementation did. |
| #32 | A `type` member that is present is present even when it is `null`: such a Responses item is not a message, such an Anthropic tool is an other-tool. A non-string `type` gives opaque type `""`, as all three already did for content parts. | Python, Rust (Responses items, Anthropic tools), JS (Anthropic tools) | Treat `null` as absent everywhere: it would change the content-part rule that all three agree on. |
| #35 | An Anthropic text source is hashed after the repair of Section 5.2. Lone surrogates are repaired before the loose text rules run. | Python, Rust (text source, loose order), JS (none) | Keep `surrogatepass`: a hash that a language which repairs first cannot reproduce. |

Editorial (no implementation changed; the text now says what all of them do):
#33 also states that members the spec does not read do not count towards the
depth limit, and that a parser MAY refuse a body it cannot handle; #34 (text that is not RFC 8259 JSON gets no ids), #36
(prefix stability holds at message boundaries; an open Responses assistant run),
#37 (an empty system prompt is a known non-equivalence, item 8 of Section 4.6),
#38 (truthiness, absent members, names, data URL and base64 details), #39
(vectors only) and #40 (vector counts in the README).

## Consequences

- Libraries: the next releases of `kvsig`, `kvsig-native` and `@kvsig/core`
  carry these fixes and pass revision 0.2. Released versions pass revision 0.1
  and give different ids only for the shapes above.
