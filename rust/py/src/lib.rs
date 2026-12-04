//! PyO3 bindings of `kvsig-core`: `kvsig_native`, the optional accelerator of
//! the `kvsig` Python package. The Python package owns the public types
//! (`Ids`, `Canon`, `Key`, `LooseProfile`); this module fills them in.

use std::borrow::Cow;
use std::ffi::c_char;
use std::sync::Arc;

use kvsig_core::cbor::{self, K, V};
use kvsig_core::ids::{IdCache, KeyMat, Pending};
use kvsig_core::json::{self, Json, Obj};
use kvsig_core::loose::{self, Profile};
use kvsig_core::{Dialect, Error, Text};
use pyo3::exceptions::{PyNotImplementedError, PyRecursionError, PyTypeError, PyValueError};
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::sync::GILOnceCell;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

pyo3::create_exception!(kvsig_native, TooDeepError, PyValueError);

/// Version of the interface between `kvsig` and this module.
const ABI: u32 = 2;

/// Containers deeper than this become a marker: no dump accepts them anyway
/// (the dump limit is 128 below the value dumped, which sits a few levels down).
const CONVERT_DEPTH: usize = 170;

static IDS_CLS: GILOnceCell<Py<PyAny>> = GILOnceCell::new();
static CANON_CLS: GILOnceCell<Py<PyAny>> = GILOnceCell::new();

fn cls<'py>(
    py: Python<'py>,
    c: &'static GILOnceCell<Py<PyAny>>,
) -> PyResult<&'py Bound<'py, PyAny>> {
    match c.get(py) {
        Some(x) => Ok(x.bind(py)),
        None => Err(PyValueError::new_err("kvsig_native.init() was not called")),
    }
}

fn to_pyerr(e: Error) -> PyErr {
    match e {
        Error::Type(s) => PyTypeError::new_err(s),
        Error::Value(s) => PyValueError::new_err(s),
        Error::Recursion => PyRecursionError::new_err("maximum recursion depth exceeded"),
        Error::NoIds => PyValueError::new_err("no ids"),
    }
}

// ------------------------------------------------------------ str <-> Text

fn text_of(s: &Bound<'_, PyString>) -> PyResult<Text> {
    match s.to_str() {
        Ok(st) => Ok(Text::S(st.to_owned())),
        Err(_) => {
            // lone surrogates: str.encode("utf-8", "surrogatepass")
            let py = s.py();
            let p = unsafe {
                ffi::PyUnicode_AsEncodedString(
                    s.as_ptr(),
                    c"utf-8".as_ptr(),
                    c"surrogatepass".as_ptr(),
                )
            };
            let b = unsafe { Bound::from_owned_ptr_or_err(py, p)? };
            let b = b.downcast_into::<PyBytes>()?;
            Ok(Text::from_wtf8(b.as_bytes().to_vec()))
        }
    }
}

/// A member name: the literals the dialects look for are not copied.
fn key_text(s: &Bound<'_, PyString>) -> PyResult<Text> {
    if let Ok(st) = s.to_str() {
        let lit: Option<&'static str> = match st {
            "role" => Some("role"),
            "content" => Some("content"),
            "type" => Some("type"),
            "text" => Some("text"),
            "name" => Some("name"),
            "id" => Some("id"),
            "function" => Some("function"),
            "arguments" => Some("arguments"),
            "tool_calls" => Some("tool_calls"),
            "tool_call_id" => Some("tool_call_id"),
            "description" => Some("description"),
            "parameters" => Some("parameters"),
            "properties" => Some("properties"),
            "input" => Some("input"),
            "input_schema" => Some("input_schema"),
            "source" => Some("source"),
            "media_type" => Some("media_type"),
            "data" => Some("data"),
            "url" => Some("url"),
            "image_url" => Some("image_url"),
            "cache_control" => Some("cache_control"),
            "tool_use_id" => Some("tool_use_id"),
            "call_id" => Some("call_id"),
            "output" => Some("output"),
            "is_error" => Some("is_error"),
            "thinking" => Some("thinking"),
            "required" => Some("required"),
            "title" => Some("title"),
            "enum" => Some("enum"),
            "items" => Some("items"),
            "default" => Some("default"),
            _ => None,
        };
        return Ok(match lit {
            Some(l) => Text::St(l),
            None => Text::S(st.to_owned()),
        });
    }
    text_of(s)
}

fn text_to_py<'py>(py: Python<'py>, t: &Text) -> PyResult<Bound<'py, PyAny>> {
    match t {
        Text::S(s) => Ok(PyString::new(py, s).into_any()),
        Text::St(s) => Ok(PyString::new(py, s).into_any()),
        Text::W(b) => {
            let p = unsafe {
                ffi::PyUnicode_DecodeUTF8(
                    b.as_ptr() as *const c_char,
                    b.len() as ffi::Py_ssize_t,
                    c"surrogatepass".as_ptr(),
                )
            };
            unsafe { Bound::from_owned_ptr_or_err(py, p) }
        }
    }
}

// ------------------------------------------------------------ Python -> Json

fn to_json(ob: &Bound<'_, PyAny>, depth: usize) -> PyResult<Json> {
    if ob.is_none() {
        return Ok(Json::Null);
    }
    if let Ok(s) = ob.downcast::<PyString>() {
        return Ok(Json::Str(text_of(s)?));
    }
    if let Ok(b) = ob.downcast::<PyBool>() {
        return Ok(Json::Bool(b.is_true()));
    }
    if ob.is_instance_of::<PyInt>() {
        return Ok(match ob.extract::<i64>() {
            Ok(i) => Json::Int(i),
            // too big for i64: the double it rounds to, or an infinity
            Err(_) => Json::Float(ob.extract::<f64>().unwrap_or_else(|_| {
                if ob.lt(0).unwrap_or(false) {
                    f64::NEG_INFINITY
                } else {
                    f64::INFINITY
                }
            })),
        });
    }
    if let Ok(f) = ob.downcast::<PyFloat>() {
        return Ok(Json::Float(f.value()));
    }
    if let Ok(d) = ob.downcast::<PyDict>() {
        if depth >= CONVERT_DEPTH {
            return Ok(Json::TooDeep {
                truthy: !d.is_empty(),
            });
        }
        let mut entries = Vec::with_capacity(d.len());
        let mut bad_key = false;
        for (k, v) in d.iter() {
            match k.downcast::<PyString>() {
                Ok(ks) => entries.push((key_text(ks)?, to_json(&v, depth + 1)?)),
                Err(_) => bad_key = true,
            }
        }
        return Ok(Json::Obj(Obj { entries, bad_key }));
    }
    if let Ok(l) = ob.downcast::<PyList>() {
        if depth >= CONVERT_DEPTH {
            return Ok(Json::TooDeep {
                truthy: !l.is_empty(),
            });
        }
        let mut v = Vec::with_capacity(l.len());
        for x in l.iter() {
            v.push(to_json(&x, depth + 1)?);
        }
        return Ok(Json::Arr(v));
    }
    if let Ok(t) = ob.downcast::<PyTuple>() {
        if depth >= CONVERT_DEPTH {
            return Ok(Json::TooDeep {
                truthy: !t.is_empty(),
            });
        }
        let mut v = Vec::with_capacity(t.len());
        for x in t.iter() {
            v.push(to_json(&x, depth + 1)?);
        }
        return Ok(Json::Tup(v));
    }
    Ok(Json::Unsupported {
        truthy: ob.is_truthy().unwrap_or(true),
    })
}

/// A request body reduced to the members `keys` the dialect reads.
fn body_to_json(d: &Bound<'_, PyDict>, keys: &[&str]) -> PyResult<Json> {
    let mut entries = Vec::new();
    for k in keys {
        if let Some(v) = d.get_item(*k)? {
            entries.push((Text::from(*k), to_json(&v, 1)?));
        }
    }
    Ok(Json::Obj(Obj {
        entries,
        bad_key: false,
    }))
}

// --------------------------------------------------------- Python <-> V

fn to_v(ob: &Bound<'_, PyAny>, depth: usize) -> PyResult<V> {
    if depth > cbor::MAX_ENCODE_DEPTH {
        return Err(PyRecursionError::new_err(
            "maximum recursion depth exceeded",
        ));
    }
    if let Ok(b) = ob.downcast::<PyBool>() {
        return Ok(V::Bool(b.is_true()));
    }
    if let Ok(s) = ob.downcast::<PyString>() {
        return Ok(V::Str(text_of(s)?));
    }
    if ob.is_instance_of::<PyInt>() {
        return match ob.extract::<i128>() {
            Ok(i) if (-(1i128 << 64)..(1i128 << 64)).contains(&i) => Ok(V::Int(i)),
            _ => Err(PyValueError::new_err("integer out of CBOR range")),
        };
    }
    if let Ok(b) = ob.downcast::<PyBytes>() {
        return Ok(V::Bytes(b.as_bytes().to_vec()));
    }
    if let Ok(b) = ob.downcast::<pyo3::types::PyByteArray>() {
        return Ok(V::Bytes(b.to_vec()));
    }
    if let Ok(l) = ob.downcast::<PyList>() {
        let mut v = Vec::with_capacity(l.len());
        for x in l.iter() {
            v.push(to_v(&x, depth + 1)?);
        }
        return Ok(V::List(v));
    }
    if let Ok(t) = ob.downcast::<PyTuple>() {
        let mut v = Vec::with_capacity(t.len());
        for x in t.iter() {
            v.push(to_v(&x, depth + 1)?);
        }
        return Ok(V::List(v));
    }
    if let Ok(d) = ob.downcast::<PyDict>() {
        // As the reference encoder: every key is checked, then duplicates after
        // normalisation, then the values are visited in sorted-key order.
        let mut keys: Vec<Text> = Vec::with_capacity(d.len());
        let mut vals: Vec<Bound<'_, PyAny>> = Vec::with_capacity(d.len());
        for (k, v) in d.iter() {
            let Ok(ks) = k.downcast::<PyString>() else {
                return Err(PyTypeError::new_err("CBOR map keys must be text"));
            };
            keys.push(text_of(ks)?);
            vals.push(v);
        }
        let scalars: Vec<_> = keys.iter().map(|k| k.scalar_bytes()).collect();
        let mut order: Vec<usize> = (0..keys.len()).collect();
        order.sort_by(|&a, &b| {
            scalars[a]
                .len()
                .cmp(&scalars[b].len())
                .then_with(|| scalars[a].cmp(&scalars[b]))
        });
        if order.windows(2).any(|w| scalars[w[0]] == scalars[w[1]]) {
            return Err(PyValueError::new_err(
                "duplicate CBOR map key after normalisation",
            ));
        }
        let mut slots: Vec<Option<V>> = (0..keys.len()).map(|_| None).collect();
        for &i in &order {
            slots[i] = Some(to_v(&vals[i], depth + 1)?);
        }
        let m = keys
            .into_iter()
            .zip(slots)
            .filter_map(|(k, v)| v.map(|v| (K::T(k), v)))
            .collect();
        return Ok(V::Map(m));
    }
    let name = ob.get_type().name()?;
    Err(PyTypeError::new_err(format!(
        "type {name} is not in the kvsig CBOR profile"
    )))
}

fn list_to_v(ob: &Bound<'_, PyAny>) -> PyResult<Vec<V>> {
    let mut out = Vec::new();
    for x in ob.try_iter()? {
        out.push(to_v(&x?, 1)?);
    }
    Ok(out)
}

/// The keys of the canonical form, as Python strings made once.
static KEYS: GILOnceCell<Vec<(&'static str, Py<PyString>)>> = GILOnceCell::new();

const KEY_NAMES: [&str; 22] = [
    "role",
    "name",
    "parts",
    "t",
    "v",
    "sha256",
    "mime",
    "src",
    "type",
    "ref",
    "args",
    "args_raw",
    "error",
    "desc",
    "schema",
    "def",
    "head",
    "tools",
    "messages",
    "text",
    "tool_call",
    "opaque",
];

fn key_obj<'py>(py: Python<'py>, s: &'static str) -> Bound<'py, PyString> {
    let keys = KEYS.get_or_init(py, || {
        KEY_NAMES
            .iter()
            .map(|k| (*k, PyString::intern(py, k).unbind()))
            .collect()
    });
    for (k, o) in keys {
        if *k == s {
            return o.bind(py).clone();
        }
    }
    PyString::intern(py, s)
}

fn from_k<'py>(py: Python<'py>, k: &K) -> PyResult<Bound<'py, PyAny>> {
    match k {
        K::St(s) => Ok(key_obj(py, s).into_any()),
        K::T(t) => text_to_py(py, t),
    }
}

fn from_v<'py>(py: Python<'py>, v: &V) -> PyResult<Bound<'py, PyAny>> {
    Ok(match v {
        V::Bool(b) => PyBool::new(py, *b).to_owned().into_any(),
        V::Int(i) => match i64::try_from(*i) {
            Ok(x) => x.into_pyobject(py)?.into_any(),
            Err(_) => i.into_pyobject(py)?.into_any(),
        },
        V::Str(t) => text_to_py(py, t)?,
        V::Bytes(b) => PyBytes::new(py, b).into_any(),
        V::List(l) => {
            let out = PyList::empty(py);
            for x in l {
                out.append(from_v(py, x)?)?;
            }
            out.into_any()
        }
        V::Map(m) => {
            let out = PyDict::new(py);
            for (k, x) in m {
                out.set_item(from_k(py, k)?, from_v(py, x)?)?;
            }
            out.into_any()
        }
    })
}

fn list_from_v<'py>(py: Python<'py>, l: &[V]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for x in l {
        out.append(from_v(py, x)?)?;
    }
    Ok(out)
}

// ------------------------------------------------------------- classes

/// The canonical form as the Rust core holds it, kept beside the Python
/// `Canon` so that `ids` does not read the Python objects again.
#[pyclass(module = "kvsig_native", name = "CanonHandle", frozen)]
struct PyCanon {
    inner: Arc<kvsig_core::Canon>,
}

/// A compiled loose profile.
#[pyclass(module = "kvsig_native", name = "Profile", frozen)]
struct PyProfile {
    inner: Arc<Profile>,
}

/// Exact id -> loose id memo: bounded, thread-safe, holds ids only.
#[pyclass(subclass, module = "kvsig_native", name = "IdCache")]
struct PyIdCache {
    inner: IdCache,
}

#[pymethods]
impl PyIdCache {
    #[new]
    #[pyo3(signature = (max_entries = 65_536))]
    fn new(max_entries: i64) -> Self {
        PyIdCache {
            inner: IdCache::new(max_entries.max(0) as usize),
        }
    }

    fn get<'py>(&self, py: Python<'py>, k: &[u8]) -> Option<Bound<'py, PyBytes>> {
        self.inner.get(k).map(|v| PyBytes::new(py, &v))
    }

    fn put(&self, k: &[u8], v: &[u8]) {
        self.inner.put(k, v);
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }
}

// ------------------------------------------------------------- functions

#[pyfunction]
fn init(py: Python<'_>, ids_cls: Bound<'_, PyAny>, canon_cls: Bound<'_, PyAny>) -> PyResult<()> {
    let _ = IDS_CLS.set(py, ids_cls.unbind());
    let _ = CANON_CLS.set(py, canon_cls.unbind());
    if py.version_info() < (3, 12) {
        // base64.b64decode(validate=True) differs here on malformed input:
        // ask the interpreter itself for those cases.
        let _ = kvsig_core::model::LEGACY_B64.set(Box::new(|s: &[u8]| {
            Python::with_gil(|py| {
                let text = std::str::from_utf8(s).ok()?;
                let b64 = py.import("base64").ok()?;
                let kw = PyDict::new(py);
                kw.set_item("validate", true).ok()?;
                let out = b64.call_method("b64decode", (text,), Some(&kw)).ok()?;
                out.extract::<Vec<u8>>().ok()
            })
        }));
    }
    Ok(())
}

#[pyfunction]
fn compile_profile(
    version: String,
    block_tags: Vec<(String, String)>,
    whitespace: Vec<u32>,
    role_map: Vec<(String, String)>,
    fingerprint: Vec<u8>,
) -> PyResult<PyProfile> {
    let fp: [u8; 8] = fingerprint
        .try_into()
        .map_err(|_| PyValueError::new_err("fingerprint must be 8 bytes"))?;
    Ok(PyProfile {
        inner: Arc::new(Profile::new(version, block_tags, whitespace, role_map, fp)),
    })
}

fn dialect_of(d: &str) -> PyResult<Dialect> {
    Dialect::parse(d).ok_or_else(|| {
        PyNotImplementedError::new_err(format!("dialect {d:?} is not implemented in this release"))
    })
}

fn clamp(n: i64) -> u64 {
    n.max(0) as u64
}

#[pyfunction]
fn canonicalize(
    py: Python<'_>,
    body: &Bound<'_, PyAny>,
    dialect: &str,
    max_bytes: i64,
) -> PyResult<Option<PyObject>> {
    let d = dialect_of(dialect)?;
    let Ok(dict) = body.downcast::<PyDict>() else {
        return Ok(None);
    };
    let json = body_to_json(dict, d.body_keys())?;
    let max = clamp(max_bytes);
    let canon = py
        .allow_threads(|| kvsig_core::canonicalize(d, &json, max))
        .map_err(to_pyerr)?;
    let Some(c) = canon else { return Ok(None) };
    let head = list_from_v(py, &c.head)?;
    let tools = list_from_v(py, &c.tools)?;
    let msgs = list_from_v(py, &c.messages)?;
    let enc_msgs: Vec<Bound<'_, PyBytes>> =
        c.msg_encs.iter().map(|b| PyBytes::new(py, b)).collect();
    let encoded = (PyBytes::new(py, &c.head_enc), PyTuple::new(py, enc_msgs)?);
    let canon = cls(py, &CANON_CLS)?.call1((head, tools, msgs, c.stateful, encoded))?;
    let handle = PyCanon { inner: Arc::new(c) };
    Ok(Some((canon, handle).into_pyobject(py)?.into_any().unbind()))
}

#[pyfunction]
fn canonicalize_reply(
    py: Python<'_>,
    msg: &Bound<'_, PyAny>,
    dialect: &str,
    max_bytes: i64,
) -> PyResult<Option<PyObject>> {
    let d = dialect_of(dialect)?;
    if !msg.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let json = to_json(msg, 0)?;
    let max = clamp(max_bytes);
    let m = py
        .allow_threads(|| kvsig_core::canonicalize_reply(d, &json, max))
        .map_err(to_pyerr)?;
    match m {
        Some(m) => Ok(Some(from_v(py, &m)?.unbind())),
        None => Ok(None),
    }
}

fn key_of(key: &Bound<'_, PyAny>) -> PyResult<KeyMat> {
    let epoch: i64 = key.getattr("epoch")?.extract()?;
    if !(0..=255).contains(&epoch) {
        return Err(PyValueError::new_err("bytes must be in range(0, 256)"));
    }
    let sec = key.getattr("secret")?;
    let secret: Cow<'_, [u8]> = sec.extract()?;
    Ok(KeyMat::new(epoch as u8, &secret))
}

fn hex_str<'py>(py: Python<'py>, id: &kvsig_core::ids::Id) -> Bound<'py, PyString> {
    let h = kvsig_core::hex_id(id);
    // lowercase hex digits are ASCII
    PyString::new(py, std::str::from_utf8(&h).unwrap_or(""))
}

fn hex_tuple<'py>(py: Python<'py>, v: &[kvsig_core::ids::Id]) -> PyResult<Bound<'py, PyTuple>> {
    let items: Vec<Bound<'py, PyString>> = v.iter().map(|x| hex_str(py, x)).collect();
    PyTuple::new(py, items)
}

/// A tuple of tuples of hex ids (component ids per head message, decision 0006).
fn hex_nested<'py>(
    py: Python<'py>,
    v: &[Vec<kvsig_core::ids::Id>],
) -> PyResult<Bound<'py, PyTuple>> {
    let items = v
        .iter()
        .map(|x| hex_tuple(py, x))
        .collect::<PyResult<Vec<_>>>()?;
    PyTuple::new(py, items)
}

fn build_ids(py: Python<'_>, out: &kvsig_core::IdsOut) -> PyResult<PyObject> {
    // Component ids (decision 0006) go by keyword: PyO3 converts tuples of at
    // most 12 elements, and the names keep the call readable.
    let kw = PyDict::new(py);
    kw.set_item("tool_ids", hex_tuple(py, &out.tool_ids)?)?;
    kw.set_item("loose_tool_ids", hex_tuple(py, &out.loose_tool_ids)?)?;
    kw.set_item("sys_parts", hex_nested(py, &out.sys_parts)?)?;
    kw.set_item("loose_sys_parts", hex_nested(py, &out.loose_sys_parts)?)?;
    let ids = cls(py, &IDS_CLS)?.call(
        (
            out.epoch,
            hex_str(py, &out.head),
            hex_tuple(py, &out.msgs)?,
            hex_tuple(py, &out.nodes)?,
            hex_str(py, &out.loose_head),
            hex_tuple(py, &out.loose_msgs)?,
            hex_tuple(py, &out.loose_nodes)?,
            out.conv.as_ref().map(|c| hex_str(py, c)),
            hex_str(py, &out.sys),
            hex_str(py, &out.tools),
            hex_str(py, &out.loose_sys),
            hex_str(py, &out.loose_tools),
        ),
        Some(&kw),
    )?;
    Ok(ids.unbind())
}

#[pyfunction]
#[pyo3(signature = (canon, key, scope, cache, profile, handle = None))]
fn ids(
    py: Python<'_>,
    canon: &Bound<'_, PyAny>,
    key: &Bound<'_, PyAny>,
    scope: Cow<'_, [u8]>,
    cache: Option<&Bound<'_, PyIdCache>>,
    profile: &Bound<'_, PyProfile>,
    handle: Option<&Bound<'_, PyCanon>>,
) -> PyResult<PyObject> {
    let km = key_of(key)?;
    let prof = profile.get().inner.clone();
    let cache = cache.map(|c| c.borrow().inner.clone());

    if let Some(h) = handle {
        // the canonical form is already on this side: no Python objects to read
        let c = h.get().inner.clone();
        let scope = scope.into_owned();
        let out = py
            .allow_threads(move || kvsig_core::ids_of(&c, &km, &scope, cache, prof))
            .map_err(to_pyerr)?;
        return build_ids(py, &out);
    }

    let stateful = canon.getattr("stateful")?.is_truthy()?;
    let head_o = canon.getattr("head")?;
    let tools_o = canon.getattr("tools")?;
    let msgs_o = canon.getattr("messages")?;
    let encoded = canon.getattr("encoded")?;

    // Values converted so far (all of them when there is no `encoded`).
    let mut all: Option<(Vec<V>, Vec<V>, Vec<V>)> = None;
    let (head_enc, msg_encs): (Vec<u8>, Vec<Vec<u8>>) = if encoded.is_none() {
        let h = list_to_v(&head_o)?;
        let t = list_to_v(&tools_o)?;
        let m = list_to_v(&msgs_o)?;
        let he = cbor::encode_head_payload(&h, &t).map_err(to_pyerr)?;
        let me = m
            .iter()
            .map(cbor::encode)
            .collect::<Result<Vec<_>, _>>()
            .map_err(to_pyerr)?;
        all = Some((h, t, m));
        (he, me)
    } else {
        let tup = encoded.downcast::<PyTuple>()?;
        let he_o = tup.get_item(0)?;
        let he: Cow<'_, [u8]> = he_o.extract()?;
        let mut me = Vec::new();
        for b in tup.get_item(1)?.try_iter()? {
            let b = b?;
            let bytes: Cow<'_, [u8]> = b.extract()?;
            me.push(bytes.into_owned());
        }
        if me.len() != msgs_o.len()? {
            return Err(PyValueError::new_err(
                "zip() arguments have different lengths",
            ));
        }
        (he.into_owned(), me)
    };

    let pending = {
        let refs: Vec<&[u8]> = msg_encs.iter().map(|v| v.as_slice()).collect();
        let (km2, prof2, cache2, scope2) = (km, prof, cache, scope.as_ref());
        py.allow_threads(move || {
            Pending::begin(km2, scope2, prof2, cache2, &head_enc, &refs, stateful)
        })
        .map_err(to_pyerr)?
    };

    let missing_idx = pending.missing_msgs();
    let mut missing_vals: Vec<V> = Vec::with_capacity(missing_idx.len());
    for &i in &missing_idx {
        match &all {
            Some((_, _, m)) => missing_vals.push(m[i].clone()),
            None => missing_vals.push(to_v(&msgs_o.get_item(i)?, 1)?),
        }
    }
    let head_vals: Option<(Vec<V>, Vec<V>)> = if pending.need_head() {
        match &all {
            Some((h, t, _)) => Some((h.clone(), t.clone())),
            None => Some((list_to_v(&head_o)?, list_to_v(&tools_o)?)),
        }
    } else {
        None
    };

    let out = py
        .allow_threads(move || {
            let miss: Vec<&V> = missing_vals.iter().collect();
            let head = head_vals
                .as_ref()
                .map(|(h, t)| (h.as_slice(), t.as_slice()));
            pending.finish(head, &miss)
        })
        .map_err(to_pyerr)?;
    build_ids(py, &out)
}

#[pyfunction]
#[pyo3(signature = (msg, key, scope, profile = None))]
fn message_id(
    py: Python<'_>,
    msg: &Bound<'_, PyAny>,
    key: &Bound<'_, PyAny>,
    scope: Cow<'_, [u8]>,
    profile: Option<&Bound<'_, PyProfile>>,
) -> PyResult<String> {
    let km = key_of(key)?;
    let v = to_v(msg, 0)?;
    let prof = profile.map(|p| p.get().inner.clone());
    let scope = scope.into_owned();
    py.allow_threads(move || kvsig_core::message_id(&v, &km, &scope, prof.as_deref()))
        .map_err(to_pyerr)
}

#[pyfunction]
#[pyo3(signature = (canon, profile, handle = None))]
fn loose_canon(
    py: Python<'_>,
    canon: &Bound<'_, PyAny>,
    profile: &Bound<'_, PyProfile>,
    handle: Option<&Bound<'_, PyCanon>>,
) -> PyResult<PyObject> {
    let prof = profile.get().inner.clone();
    let stateful = canon.getattr("stateful")?.is_truthy()?;
    let work = move |h: &[V], t: &[V], m: &[V]| -> Result<_, Error> {
        let (lh, lt) = loose::loose_head(h, t, &prof)?;
        let lm = m
            .iter()
            .map(|x| loose::loose_message(x, &prof))
            .collect::<Result<Vec<_>, _>>()?;
        Ok((lh, lt, lm))
    };
    let (lh, lt, lm) = match handle {
        Some(hd) => {
            let c = hd.get().inner.clone();
            py.allow_threads(move || work(&c.head, &c.tools, &c.messages))
                .map_err(to_pyerr)?
        }
        None => {
            let h = list_to_v(&canon.getattr("head")?)?;
            let t = list_to_v(&canon.getattr("tools")?)?;
            let m = list_to_v(&canon.getattr("messages")?)?;
            py.allow_threads(move || work(&h, &t, &m))
                .map_err(to_pyerr)?
        }
    };
    let c = cls(py, &CANON_CLS)?.call1((
        list_from_v(py, &lh)?,
        list_from_v(py, &lt)?,
        list_from_v(py, &lm)?,
        stateful,
    ))?;
    Ok(c.unbind())
}

#[pyfunction]
fn loose_head(
    py: Python<'_>,
    canon: &Bound<'_, PyAny>,
    profile: &Bound<'_, PyProfile>,
) -> PyResult<PyObject> {
    let prof = profile.get().inner.clone();
    let h = list_to_v(&canon.getattr("head")?)?;
    let t = list_to_v(&canon.getattr("tools")?)?;
    let (lh, lt) = loose::loose_head(&h, &t, &prof).map_err(to_pyerr)?;
    let d = PyDict::new(py);
    d.set_item("head", list_from_v(py, &lh)?)?;
    d.set_item("tools", list_from_v(py, &lt)?)?;
    Ok(d.into_any().unbind())
}

#[pyfunction]
fn loose_message(
    py: Python<'_>,
    msg: &Bound<'_, PyAny>,
    profile: &Bound<'_, PyProfile>,
) -> PyResult<PyObject> {
    let prof = profile.get().inner.clone();
    let v = to_v(msg, 0)?;
    let lm = loose::loose_message(&v, &prof).map_err(to_pyerr)?;
    Ok(from_v(py, &lm)?.unbind())
}

#[pyfunction]
fn loose_text(
    py: Python<'_>,
    text: &Bound<'_, PyString>,
    profile: &Bound<'_, PyProfile>,
) -> PyResult<PyObject> {
    let prof = profile.get().inner.clone();
    let t = text_of(text)?;
    let out = loose::loose_text(&t, &prof);
    Ok(text_to_py(py, &out)?.unbind())
}

#[pyfunction]
fn encode<'py>(py: Python<'py>, obj: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyBytes>> {
    let v = to_v(obj, 0)?;
    let b = py.allow_threads(|| cbor::encode(&v)).map_err(to_pyerr)?;
    Ok(PyBytes::new(py, &b))
}

#[pyfunction]
#[pyo3(signature = (value, sort = false))]
fn dump_json(value: &Bound<'_, PyAny>, sort: bool) -> PyResult<String> {
    let j = to_json(value, 0)?;
    json::dump(&j, sort).map_err(|e| match e {
        Error::NoIds => TooDeepError::new_err("JSON value nests too deep"),
        e => to_pyerr(e),
    })
}

#[pyfunction]
fn es6_number(f: f64) -> String {
    json::es6_number(f)
}

#[pymodule]
fn kvsig_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("ABI", ABI)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("TooDeepError", m.py().get_type::<TooDeepError>())?;
    m.add_class::<PyIdCache>()?;
    m.add_class::<PyProfile>()?;
    m.add_class::<PyCanon>()?;
    m.add_function(wrap_pyfunction!(init, m)?)?;
    m.add_function(wrap_pyfunction!(compile_profile, m)?)?;
    m.add_function(wrap_pyfunction!(canonicalize, m)?)?;
    m.add_function(wrap_pyfunction!(canonicalize_reply, m)?)?;
    m.add_function(wrap_pyfunction!(ids, m)?)?;
    m.add_function(wrap_pyfunction!(message_id, m)?)?;
    m.add_function(wrap_pyfunction!(loose_canon, m)?)?;
    m.add_function(wrap_pyfunction!(loose_head, m)?)?;
    m.add_function(wrap_pyfunction!(loose_message, m)?)?;
    m.add_function(wrap_pyfunction!(loose_text, m)?)?;
    m.add_function(wrap_pyfunction!(encode, m)?)?;
    m.add_function(wrap_pyfunction!(dump_json, m)?)?;
    m.add_function(wrap_pyfunction!(es6_number, m)?)?;
    Ok(())
}
