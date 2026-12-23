# kvsig-native: the Rust core of kvsig

A drop-in accelerator for the Python `kvsig` package: the same public API, the
same canonical bytes and ids, faster. `kvsig-core` (`core/`) is a pure Rust
crate; `kvsig-native` (`py/`) wraps it with PyO3 as the module `kvsig_native`.
Not released yet.

## Using it

```bash
pip install 'kvsig[native]'     # or: pip install kvsig kvsig-native
```

`kvsig` finds `kvsig_native` at import. Nothing else changes.

| | |
|---|---|
| `KVSIG_IMPL=auto` (default) | native if the module imports and its ABI matches, else pure Python |
| `KVSIG_IMPL=python` | always the pure Python reference |
| `KVSIG_IMPL=native` | native, and `ImportError` at import if it is missing |
| `kvsig.IMPL` | `"python"` or `"native"`: the backend in use |

`Ids`, `Canon` and `Message` stay Python dataclasses and are the only public
surface. `Ids` includes the component ids of decision 0006 (`tool_ids`,
`sys_parts` and their loose forms), computed in Rust like the rest. `Keys` and `KeyRing` stay in Python; the hot path is native:
`canonicalize`, `canonicalize_reply`, `ids`, `message_id`, the loose profiles,
the CBOR encoder, canonical JSON text, and `IdCache`. The GIL is released while
the core computes (hashing, loose forms, encoding). A custom `IdCache`
subclass or a non-native cache object is still honoured: `ids` falls back to
the reference code for it.

If the native code fails on an input, `kvsig` falls back to the reference
(logging once) so results never depend on the backend.

## Installing into another project

```bash
cd apps/kvsig/rust && maturin build --release -o dist       # one abi3 wheel for 3.10+
uv pip install --python /path/to/venv/bin/python ./dist/kvsig_native-*.whl
uv pip install --python /path/to/venv/bin/python -e apps/kvsig/python
KVSIG_IMPL=native pytest                                      # in that project
```

For development: `maturin develop --release` inside an activated venv.

## Verifying

```bash
cargo test && cargo clippy --all-targets -- -D warnings          # in rust/
python conformance/run.py -- python conformance/adapters/native_adapter.py   # 318/318
KVSIG_IMPL=native pytest python/tests                            # the Python suite, unchanged
KVSIG_FUZZ_N=20000 KVSIG_IMPL=native pytest python/tests/test_native_differential.py
python python/benchmarks/bench.py                                # with KVSIG_IMPL=python|native
```

The differential test feeds random and hostile bodies (all three dialects,
replies, deep and huge inputs, lone surrogates, custom profiles) to the
reference and to the native backend and asserts identical canonical bytes, ids
or `None`, and identical error types.

## Where Python versions disagree

The vectors win. Where the interpreter itself differs, the native backend
follows the interpreter it runs in:

- `base64.b64decode(validate=True)` accepts different malformed inputs on
  3.10, 3.11 and 3.12+. On 3.10 and 3.11 the module hands those inputs back to
  Python's own decoder; plain padded base64 is decoded natively everywhere.
- `json.loads` gives up at about 1000 levels of nesting on 3.10 and 3.11
  (it depends on the caller's stack depth) and at about 10000 on 3.12+. The
  native parser follows 3.12+; bodies nested deeper than about 1000 levels may
  differ on 3.10 and 3.11. Such bodies are not plausible requests.
- `str.lower` follows the Unicode tables of the interpreter. The native code
  uses Rust's tables, which can differ for characters added in a newer
  Unicode release than the interpreter's (only affects media types).

## Performance

Apple M4, Python 3.12, median of 500 runs, 460 messages, 194 KB of JSON
(`python/benchmarks/bench.py`; the cache is warm when the same request is seen again):

| request | Python cold | Python warm | native cold | native warm |
|---|---|---|---|---|
| 194 KB, 460 messages | 7.31 ms | 3.93 ms | 1.39 ms | 0.88 ms |
| 4 KB, 4 messages | 170 us | 66 us | 34.5 us | 16.4 us |

Cold costs: about 0.67 ms to convert the body and build the `Canon`
(this part needs the GIL), about 0.7 ms for ids (parallel over up to four
threads for large requests, with the GIL released). The design target of
1.2 ms cold was not reached on this machine; see CHANGELOG.

On aarch64 (except MSVC) the crate uses the `asm` backend of `sha2`, which
uses the CPU SHA-2 instructions (about 6 times faster hashing than the
portable code on macOS).

## Hash backends (cargo features of kvsig-core)

`kvsig-core` computes SHA-256 and HMAC-SHA-256 (`core/src/crypto.rs`) with
one of two backends. The ids are byte-identical: the test suite and all
vectors run under each, and with both features on a test compares the two
implementations directly. Enabling neither is a compile error.

| feature | |
|---|---|
| `sha2-backend` (default) | the pure-Rust `sha2` crate (with its `asm` backend on aarch64, not MSVC). No build-time requirements; the published wheels use it. Never panics. |
| `aws-lc-fips` | `aws-lc-rs` (1.19 or newer in the 1.x line) with its `fips` feature: every hash and MAC goes through the AWS-LC FIPS module (`aws_lc_rs::digest::SHA256`, `aws_lc_rs::hmac::HMAC_SHA256`). `KeyMat::new`, `KeyMat::hasher` and `Hasher::id` then panic only if AWS-LC itself fails (in practice, allocation failure); a failed power-on self-test of the module aborts the process. |

`aws-lc-fips` takes priority. If another crate in the build enables
kvsig-core's defaults (or you build with `--all-features`), both features are
on and every hash still goes through AWS-LC; `sha2` is compiled but never
called. To keep `sha2` out of the dependency graph, depend with
`default-features = false`:

```toml
kvsig-core = { git = "https://github.com/Podwarden/kvsig", tag = "kvsig-native-v0.1.2", default-features = false, features = ["aws-lc-fips"] }
```

`kvsig_core::crypto::BACKEND` is `"aws-lc-fips"` or `"sha2"`; a consumer that
needs FIPS can assert on it in a test or at start-up.

Building `aws-lc-fips` compiles the FIPS module from source (`aws-lc-fips-sys`),
which needs CMake, Go and a C compiler at build time. On targets without
pregenerated bindings it also runs bindgen, which needs libclang; see the
aws-lc-rs platform table. With aws-lc-rs 1.x a project that already uses
`aws-lc-rs` with `fips` builds one copy of the module. `kvsig-native`
forwards both features (`--no-default-features --features aws-lc-fips`); the
published wheels use the default.

Speed: on an x86_64 Linux build machine, `examples/bench.rs` measured
`ids_of` (cold, with the loose forms) at about 1.08 ms with `sha2` and 1.23 ms
with `aws-lc-fips` for the 460-message request, and about 35 us against
36 to 44 us (run to run) for a 4-message one. The figures in Performance below are for
`sha2-backend`.

```bash
cargo test -p kvsig-core --no-default-features --features aws-lc-fips   # in rust/
cargo test -p kvsig-core --all-features                                 # both: differential test
```

## Layout

`core/src`: `crypto.rs` (SHA-256, HMAC-SHA-256), `text.rs` (Python strings, WTF-8), `json.rs` (canonical JSON text
and a `json.loads`-equivalent parser), `cbor.rs`, `model.rs`, `dialects/`,
`loose.rs`, `ids.rs`. `core/tests/vectors.rs` runs all 318 vectors in pure
Rust. `py/src/lib.rs` is the PyO3 module. The Python side is
`python/src/kvsig/_backend.py` (selection) and `_native_api.py` (rebinding).
