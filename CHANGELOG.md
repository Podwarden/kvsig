# Changelog

All notable changes to the specification and the reference implementations.
The library follows SemVer; spec versions are labelled `kvsig/N`.

## 0.3.0 (2026-12-24)

kvsig 0.3.0, kvsig-native 0.3.0 and @kvsig/core 0.3.0: one version for every kvsig package. No change to ids, canonical bytes or any API; the native interface version is unchanged. kvsig 0.3.0 requires kvsig-native 0.3.0.

### @kvsig/core 0.3.0 (2026-12-24)

No change but the version.

- `tools/replay`: kvsig-replay, which compares kvsig's reusable prefix with the cached tokens a
  provider reported, call by call, from recorded requests. Missing values are UNKNOWN, never 0.
  Not part of the specification and not in the packages.
- `data/lmwarden-demo-2026-11-22`: 1,216 calls of a synthetic agent run with kvsig ids (renumbered)
  next to a vLLM engine's cached tokens.

## kvsig-native 0.1.2 (2026-12-22)

`kvsig-native` 0.1.2 and its Rust core: an opt-in FIPS hash backend. No change
to ids, canonical bytes or the Python interface (native interface version
unchanged); the wheels are built as before.

- `kvsig-core`: the cargo feature `aws-lc-fips`. Every SHA-256 and HMAC-SHA-256
  of the crate then runs in the AWS-LC FIPS module through `aws-lc-rs` 1.19 or
  newer (for LM Warden's FIPS mode). The default backend, `sha2-backend`, is
  unchanged. `aws-lc-fips` takes priority when both are on; with
  `default-features = false`, `sha2` is not a dependency at all. Neither
  backend is a compile error. The build needs CMake, Go and a C compiler
  (libclang too, on targets without pregenerated bindings).
- Ids are byte-identical under both backends: all vectors, RFC 4231, fixed
  values at the block-size edges, and a test comparing the two implementations
  in one binary.
- New public API: `kvsig_core::crypto` (`Sha256`, `HmacSha256`, `sha256` and
  `BACKEND`). `model::sha256` stays.
- `kvsig-native` forwards both features; its default is `sha2-backend`.
- Speed with `aws-lc-fips`: `ids_of` about 14 percent slower on a large request
  on x86_64 Linux, up to about 25 percent on a small one
  (35 us against 36 to 44 us).

## 0.2.2 (2026-12-18)

`kvsig` 0.2.1 was tagged but never published: its release test failed on
Python 3.11 (see #33 below). 0.2.2 is the first release with these fixes.

`kvsig` 0.2.2, `kvsig-native` 0.1.1 and `@kvsig/core` 0.1.1: the fixes from
the pre-review audit. All three pass the 318 vectors of `vectors/v1` revision
0.2 at Level 3; the 232 vectors of revision 0.1 are unchanged. `kvsig[native]`
now requires `kvsig-native>=0.1.1,<0.2`, so the two backends give the same
ids; publish `kvsig-native` first. No API change in `kvsig` or `kvsig-native`.

### kvsig-native 0.1.1

The Rust fixes below (#28, #29, #32, #35). Native interface version unchanged.

### @kvsig/core 0.1.1 (TypeScript)

The JS fixes below (#25, #26, #27, #29, #30, #32, #33), and the component ids
of decision 0006 (`tool_ids`, `loose_tool_ids`, `sys_parts`, `loose_sys_parts`),
which were on `main` after 0.1.0. It passes `vectors/v1-components` as well.

### Pre-review audit (decision 0007, issues #24 to #40)

Vector set revision 0.2: 86 new vectors in `vectors/v1` (318 in all). No
existing vector changes; the 232 files of revision 0.1 are byte-identical.
The ids of requests with the shapes below can differ from a 0.1 release.

- JS: an empty `file_data`, `image_url`, `file_id` or `file_url` is absent
  (#25); `image` and `document` blocks in an Anthropic assistant message are
  opaque (#26); lone surrogates are kept through parsing and repaired when
  encoded, so a data URL holding one is a plain URL (#27); arguments that are
  not valid JSON are `args_raw` at any bracket depth (#33); an empty
  `reasoning_text` blocks the summary fallback (#30); explicit `media_type` and
  `input_audio.format` are normalised (#29).
- Python and Rust: an opaque value's JSON text no longer counts against the
  size cap (#28); `mime` strips ASCII whitespace and lowercases A to Z only
  (#29); `type: null` is a present type for Responses items and Anthropic
  tools (#32); an Anthropic text source is hashed after surrogate repair, and
  lone surrogates are repaired before the loose rules (#35).
- Python 3.10 and 3.11: arguments that are not JSON are `args_raw` at any
  bracket depth (#33). `json.loads` reaches the recursion limit there before
  the syntax error, so the 0.2.1 tag failed its release test and was not
  published.
- Spec: the rules above, plus validity before depth for arguments (#33), the
  outcome for text that is not JSON (#34), prefix stability at message
  boundaries (#36), the empty system prompt as a known non-equivalence (#37),
  and the rules the implementations already shared (#38).
- README: vector counts (#40). Python README: how to reject `NaN`, `Infinity`
  and a byte order mark with `json.loads` (#34).

## 0.2.0 (2026-12-03)

`kvsig` 0.2.0 and the first release of `kvsig-native`, 0.1.0. `kvsig[native]`
requires `kvsig-native>=0.1,<0.2`; publish `kvsig-native` first. No id or
canonical byte of any existing vector changes: `vectors/v1` is byte-identical.
The `@kvsig/core` notes below cover its 0.1.0 npm release; its component ids
ship with its next release.

### kvsig-native 0.1.0 (Rust core, drop-in accelerator for `kvsig`)

A Rust implementation of the whole hot path, in `rust/` (`kvsig-core`, pure
Rust) with PyO3 bindings (`kvsig-native`, module `kvsig_native`, abi3 for
Python 3.10 and later). It passes all 232 vectors in pure Rust and through the
conformance runner (`conformance/adapters/native_adapter.py`), the Python test
suite passes unchanged under `KVSIG_IMPL=python` and `KVSIG_IMPL=native` on
3.10 to 3.13, and a differential test checks byte-identical canonical bytes
and ids on random and hostile bodies. About 5 times faster on a 194 KB,
460-message request (7.3 ms to 1.4 ms cold, 3.9 ms to 0.9 ms warm on an
Apple M4); the 1.2 ms cold target is not yet met. No change to the spec, the
vectors or any id or canonical byte.

Additions to the `kvsig` Python package, all backwards compatible:

- `kvsig.IMPL`: `"python"` or `"native"`, the backend in use.
- Environment variable `KVSIG_IMPL=python|native|auto` (default `auto`):
  `native` raises `ImportError` at import when the module is missing.
- Extra `kvsig[native]` installs `kvsig-native`.
- Private modules `kvsig._backend` and `kvsig._native_api`.

Where the interpreter differs (`b64decode(validate=True)`, the `json.loads`
nesting limit, `str.lower` tables) the native backend follows the running
interpreter; see `rust/README.md`.

### Component ids (decision 0006, proposed)

The Python package returns four new fields on `Ids`: `tool_ids` and
`loose_tool_ids` (one id per tool, in the order of `tools`), and `sys_parts`
and `loose_sys_parts` (one id per part of each head message, so one per
Anthropic `system` block). They are additive: no existing id or vector
changes, and `vectors/v1` is byte-identical. They are pinned by a separate
vector set, `vectors/v1-components` (23 vectors, manifest
`"extension": "components"`), which the conformance runner runs only for an
adapter that declares the `components` extension. `xcheck.py` re-derives them
independently. Component ids are for identity and diagnostics, not prefix-cache
keys. The Rust core returns them too: `kvsig-native` passes
`vectors/v1-components` in pure Rust and through the conformance runner, and
its native interface version goes to 2 (`NATIVE_ABI` / `ABI`), so a `kvsig`
with component ids never loads a `kvsig_native` without them. `@kvsig/core`
returns them too (same field names), passes `vectors/v1-components` in its own
tests and through the conformance runner, and declares the `components`
extension. It has no id cache, so they cost about 1 ms more per `ids()` call on
a head of 25 tools and a 25 KB system prompt (7.7 to 8.7 ms).

### @kvsig/core 0.1.0 (TypeScript, draft 0.1 of `kvsig/1`)

A second, independent implementation in TypeScript, in `js/`, for npm as
`@kvsig/core` (`npm install @kvsig/core`). Pure TypeScript with one runtime
dependency (`@noble/hashes` 1.8.0, for SHA-256 and HMAC), ESM and CommonJS builds with type declarations, Node 18 or later
and other JavaScript runtimes. It passes all 232 vectors of `vectors/v1`
(revision 0.1) at Level 3 for the three dialects, and gives the same `loose/2`
ids as the Python `LOOSE_V2`. Conformance adapter:
`conformance/adapters/ts_adapter.mjs`. Released on `js-v*` tags; see
RELEASING.md. No change to the spec, the vectors or the Python package.

A request body with `NaN` or `Infinity` gets no ids here (strict RFC 8259
parsing of raw bodies), while the Python 0.1 package accepts them. Decided for
0.2: Python will match and a vector will pin it.

## 0.1.0 (draft 0.1 of `kvsig/1`)

The first release. The Python package is published on PyPI as `kvsig`
(`pip install kvsig`), pure Python, no runtime dependencies, typed, for Python
3.10 to 3.13.

What 0.1 promises (full text: SPEC.md, "Versioning and compatibility"):

- **Stable ids.** Under the spec label `kvsig/1` and the loose profile
  `loose/1` (the default), the canonical bytes and ids pinned by `vectors/v1`
  revision 0.1 (232 vectors) do not change in any later release. A change to
  them ships under a new label or loose profile version, with its own vectors.
- **Experimental `loose/2`.** `LOOSE_V2` (decision 0005, proposed) is included,
  has no vectors yet, and may change until the decision is accepted.
- **Defaults.** Changing the default loose profile is a breaking change: before
  1.0 it happens only in a minor release, with a CHANGELOG entry.

Changes in this release:

- The spec status is "draft 0.1". Until each section of SPEC.md is written, the
  decisions 0001 to 0005 and the vectors are the rules, and the vectors win
  where the two disagree. New section: Versioning and compatibility.
- `vectors/v1/manifest.json` gains `"revision": "0.1"`. No vector file changed.
  The conformance runner prints the vector set revision and the adapter
  version (new optional `version` field of the `info` answer).
- `kvsig.__version__`. Package metadata for PyPI; the wheel ships `py.typed`,
  `LICENSE` and `NOTICE`.
- A release workflow: tag `vX.Y.Z` builds the sdist and wheel, tests the built
  wheel on Python 3.10 to 3.13, runs the conformance runner against it and
  publishes to PyPI with Trusted Publishing. A manual run publishes to TestPyPI.

Everything below was developed before 0.1.0:

- Repository created: licences, governance, specification outline.
- Decision 0001: canonical bytes are a restricted deterministic CBOR profile.
- Decision 0002 (proposed): draft canonical rules.
- Python reference implementation: CBOR encoder, canonical JSON text, the
  `openai.chat` dialect, the `loose/1` profile, keyed ids, key rings, `IdCache`.
- Dialects `anthropic.messages` and `openai.responses` (decision 0003).
- `Ids` gains `sys`, `tools`, `loose_sys` and `loose_tools`.
- **Changed ids (pre-release, intentional):** the conversation id is now built
  from the loose system messages and the first message with content, without
  the tools. Conversation ids from earlier development builds do not match.
  The labels are not bumped because nothing has been released; from 0.1 on, a
  change like this needs a new label or profile version.
- Test vectors `vectors/v1`, the conformance runner (`conformance/run.py`, with a
  Python adapter), the vector generator and an independent cross-check
  (decision 0004, proposed).
- **Changed ids (pre-release, intentional), found by the vectors:**
  tool arguments `NaN`, `Infinity` and `-Infinity` are no longer treated as JSON
  (they become `args_raw`); an integer of more than 4300 digits is valid JSON and
  prints as `null` instead of making the arguments `args_raw`; the loose form
  keeps a message's `name`.
- Decision 0005 (proposed): a `loose/2` profile that reads a `developer`
  message as a `system` message, so a system prompt sent as Responses
  `instructions`, as a leading developer item, or as a Chat `system` or
  `developer` message gives one conversation id. Shipped as `LOOSE_V2`
  (`LooseProfile.role_map`); `LOOSE_V1` stays the default and unchanged.
- Vectors `system-as-instructions`, `system-as-developer-item`,
  `system-as-system-message` and `system-as-developer-message` pin the
  `loose/1` behaviour: the instructions and developer shapes have different
  head ids and conversation ids. No existing vector changed.
- Vectors `system-as-developer-item-request-options`,
  `system-as-instructions-tool-turn`, `system-as-developer-item-tool-turn`,
  `system-as-instructions-no-tools` and `system-as-developer-item-no-tools`:
  Responses request options, a tool turn and a tool-less request under both
  system prompt shapes. No existing vector changed.
