//! The canonical data model (decision 0002) and the helpers shared by dialects.

use sha2::{Digest, Sha256};

use crate::cbor::{encode, encode_head_payload, K, V};
use crate::json::{self, Json, ParseFail};
use crate::text::Text;
use crate::Error;

pub const HEAD_ROLES: [&str; 2] = ["system", "developer"];

/// Default cap on the size of a canonical form.
pub const DEFAULT_MAX_BYTES: u64 = 2 << 20;

/// An early exit for oversized requests. It counts code points, and the
/// charges are the ones the Python reference makes, so that both give no ids
/// for the same requests.
pub struct Budget {
    left: i128,
}

impl Budget {
    pub fn new(max: u64) -> Budget {
        Budget { left: max as i128 }
    }

    pub fn charge(&mut self, n: usize) -> Result<(), Error> {
        self.left -= n as i128;
        if self.left < 0 {
            Err(Error::NoIds)
        } else {
            Ok(())
        }
    }

    pub fn charge_text(&mut self, t: &Text) -> Result<(), Error> {
        self.charge(t.py_len())
    }
}

/// A canonicalised request.
#[derive(Clone, Debug)]
pub struct Canon {
    pub head: Vec<V>,
    pub tools: Vec<V>,
    pub messages: Vec<V>,
    pub stateful: bool,
    /// CBOR of the head payload, and of each body message.
    pub head_enc: Vec<u8>,
    pub msg_encs: Vec<Vec<u8>>,
}

/// A request before its encodings are attached.
pub struct RawCanon {
    pub head: Vec<V>,
    pub tools: Vec<V>,
    pub messages: Vec<V>,
    pub stateful: bool,
}

/// The canonical form with its encodings, or `None` over `max_bytes`: the
/// normative size check.
pub fn finish(c: RawCanon, max_bytes: u64) -> Result<Option<Canon>, Error> {
    let head_enc = encode_head_payload(&c.head, &c.tools)?;
    let mut total = head_enc.len() as u64;
    if total > max_bytes {
        return Ok(None);
    }
    let mut msg_encs = Vec::with_capacity(c.messages.len());
    for m in &c.messages {
        let b = encode(m)?;
        total += b.len() as u64;
        if total > max_bytes {
            return Ok(None);
        }
        msg_encs.push(b);
    }
    Ok(Some(Canon {
        head: c.head,
        tools: c.tools,
        messages: c.messages,
        stateful: c.stateful,
        head_enc,
        msg_encs,
    }))
}

// ---------------------------------------------------------------- builders

pub fn map(items: Vec<(&'static str, V)>) -> V {
    V::Map(items.into_iter().map(|(k, v)| (K::St(k), v)).collect())
}

pub fn text_v(t: &Text) -> V {
    V::Str(t.clone())
}

pub fn message(role: Text, name: Option<Text>, parts: Vec<V>) -> V {
    let mut m = vec![(K::St("role"), V::Str(role))];
    if let Some(n) = name {
        m.push((K::St("name"), V::Str(n)));
    }
    m.push((K::St("parts"), V::List(parts)));
    V::Map(m)
}

pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(data);
    h.finalize().into()
}

pub fn json_text(v: &Json, budget: &mut Budget) -> Result<String, Error> {
    let s = json::dump(v, false)?;
    budget.charge(s.chars().count())?;
    Ok(s)
}

pub fn text_part(v: &Text, budget: &mut Budget) -> Result<Option<V>, Error> {
    if v.is_empty() {
        return Ok(None);
    }
    budget.charge_text(v)?;
    Ok(Some(map(vec![("t", V::s("text")), ("v", text_v(v))])))
}

// ------------------------------------------------------------ text helpers

fn is_ws(c: u32) -> bool {
    matches!(
        c,
        0x09..=0x0D | 0x1C..=0x20 | 0x85 | 0xA0 | 0x1680 | 0x2000..=0x200A | 0x2028 | 0x2029 | 0x202F | 0x205F | 0x3000
    )
}

/// `s.strip().lower()` of a Python string.
pub fn strip_lower(t: &Text) -> Text {
    let b = t.as_bytes();
    let mut s = 0;
    let mut e = b.len();
    while s < e {
        let (c, n) = crate::text::char_at(b, s);
        if is_ws(c) {
            s += n;
        } else {
            break;
        }
    }
    while e > s {
        // step back one char
        let mut p = e - 1;
        while p > s && (b[p] & 0xC0) == 0x80 {
            p -= 1;
        }
        let (c, _) = crate::text::char_at(b, p);
        if is_ws(c) {
            e = p;
        } else {
            break;
        }
    }
    let core = &b[s..e];
    match t {
        Text::S(_) | Text::St(_) => {
            // valid UTF-8 by construction
            let st = std::str::from_utf8(core).unwrap_or("");
            Text::S(if st.is_ascii() {
                st.to_ascii_lowercase()
            } else {
                st.to_lowercase()
            })
        }
        Text::W(_) => {
            // lowercase the valid runs, keep surrogate sequences as they are
            let mut out = Vec::with_capacity(core.len());
            let mut i = 0;
            let mut run = 0;
            while i < core.len() {
                if core[i] == 0xED && i + 2 < core.len() && (0xA0..=0xBF).contains(&core[i + 1]) {
                    if let Ok(st) = std::str::from_utf8(&core[run..i]) {
                        out.extend_from_slice(st.to_lowercase().as_bytes());
                    }
                    out.extend_from_slice(&core[i..i + 3]);
                    i += 3;
                    run = i;
                } else {
                    i += 1;
                }
            }
            if let Ok(st) = std::str::from_utf8(&core[run..]) {
                out.extend_from_slice(st.to_lowercase().as_bytes());
            }
            Text::from_wtf8(out)
        }
    }
}

pub fn media_bytes(data: &[u8], mime: &Text) -> V {
    map(vec![
        ("t", V::s("media")),
        ("sha256", V::Bytes(sha256(data).to_vec())),
        ("mime", V::Str(strip_lower(mime))),
        ("src", V::s("bytes")),
    ])
}

pub fn media_ref(r: &Text, src: &'static str, mime: &Text) -> V {
    map(vec![
        ("t", V::s("media")),
        ("sha256", V::Bytes(sha256(&r.scalar_bytes()).to_vec())),
        ("mime", V::Str(strip_lower(mime))),
        ("src", V::s(src)),
    ])
}

/// Strict base64 after removing ASCII whitespace, as `base64.b64decode(...,
/// validate=True)` behaves on Python 3.12 and later: a whole number of
/// quadruples, padding only at the end, at most two `=`. (Python 3.10 and 3.11
/// differ on some malformed inputs; see rust/README.md.)
///
/// On Python 3.10 and 3.11 the host installs `LEGACY_B64`; the inputs where
/// those versions differ (anything but plain padded quadruples) are handed to
/// it, so results match the interpreter that is running.
/// A host-provided base64 decoder.
pub type B64Hook = Box<dyn Fn(&[u8]) -> Option<Vec<u8>> + Send + Sync>;

pub static LEGACY_B64: std::sync::OnceLock<B64Hook> = std::sync::OnceLock::new();

fn plain_b64(s: &[u8]) -> bool {
    let pad = s.iter().rev().take_while(|c| **c == b'=').count();
    s.len() % 4 == 0
        && pad <= 2
        && s[..s.len() - pad]
            .iter()
            .all(|c| c.is_ascii_alphanumeric() || *c == b'+' || *c == b'/')
}

pub fn b64decode(data: &Text) -> Option<Vec<u8>> {
    let src = data.as_bytes();
    let mut s: Vec<u8> = Vec::with_capacity(src.len());
    for &c in src {
        if matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0c | 0x0b) {
            continue;
        }
        if c >= 0x80 {
            return None;
        }
        s.push(c);
    }
    if let Some(hook) = LEGACY_B64.get() {
        if !plain_b64(&s) {
            return hook(&s);
        }
    }
    if s.len() % 4 != 0 {
        return None;
    }
    let mut pad = 0;
    while pad < s.len() && s[s.len() - 1 - pad] == b'=' {
        pad += 1;
    }
    if pad > 2 {
        return None;
    }
    let body = &s[..s.len() - pad];
    let mut out = Vec::with_capacity(body.len() / 4 * 3 + 3);
    let mut acc: u32 = 0;
    let mut n = 0;
    for &c in body {
        let v = match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        } as u32;
        acc = (acc << 6) | v;
        n += 1;
        if n == 4 {
            out.push((acc >> 16) as u8);
            out.push((acc >> 8) as u8);
            out.push(acc as u8);
            acc = 0;
            n = 0;
        }
    }
    match n {
        2 => out.push((acc >> 4) as u8),
        3 => {
            out.push((acc >> 10) as u8);
            out.push((acc >> 2) as u8);
        }
        _ => {}
    }
    Some(out)
}

fn unquote_to_bytes(b: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            let h = (b[i + 1] as char).to_digit(16);
            let l = (b[i + 2] as char).to_digit(16);
            if let (Some(h), Some(l)) = (h, l) {
                out.push((h * 16 + l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    out
}

fn has_surrogate(b: &[u8]) -> bool {
    let mut i = 0;
    while i + 2 < b.len() {
        if b[i] == 0xED && (0xA0..=0xBF).contains(&b[i + 1]) {
            return true;
        }
        i += 1;
    }
    false
}

/// A media part for an image/video URL or a `data:` URL.
pub fn media_from_url(url: &Json) -> V {
    let empty = Text::default();
    let url = match url {
        Json::Str(t) => t,
        _ => &empty,
    };
    let b = url.as_bytes();
    if b.starts_with(b"data:") {
        if let Some(comma) = b[5..].iter().position(|c| *c == b',') {
            let header = &b[5..5 + comma];
            let payload = &b[5 + comma + 1..];
            let mut meta = header.split(|c| *c == b';');
            let mime = Text::from_wtf8(meta.next().unwrap_or(&[]).to_vec());
            let is_b64 = meta.any(|m| {
                let t = strip_lower(&Text::from_wtf8(m.to_vec()));
                t.eq_str("base64")
            });
            let data = if is_b64 {
                b64decode(&Text::from_wtf8(payload.to_vec()))
            } else if has_surrogate(payload) {
                // str.encode("utf-8") raises on a surrogate: the data URL is a plain URL
                None
            } else {
                Some(unquote_to_bytes(payload))
            };
            if let Some(d) = data {
                return media_bytes(&d, &mime);
            }
        }
    }
    media_ref(url, "url", &Text::default())
}

pub fn without_cache_control_text(v: &Json) -> Result<String, Error> {
    match v {
        Json::Obj(o) if o.get("cache_control").is_some() => json::dump_skip(v, "cache_control"),
        _ => json::dump(v, false),
    }
}

/// A value the dialect mapping does not know: kept, hashed, never dropped.
/// `type_` names it when the value carries no `type` member. Cache markers are
/// not part of it.
pub fn opaque(p: &Json, budget: &mut Budget, type_: Option<&str>) -> Result<V, Error> {
    let t: Text = match type_ {
        Some(s) => Text::from(s),
        None => match p.field("type") {
            Json::Str(t) => t.clone(),
            _ => Text::default(),
        },
    };
    let text = without_cache_control_text(p)?;
    budget.charge(text.chars().count())?;
    Ok(map(vec![
        ("t", V::s("opaque")),
        ("type", V::Str(t)),
        ("sha256", V::Bytes(sha256(text.as_bytes()).to_vec())),
    ]))
}

/// Opaque of a synthetic `{key: value}` object.
pub fn opaque_wrapped(
    key: &str,
    value: &Json,
    budget: &mut Budget,
    type_: &str,
) -> Result<V, Error> {
    let o = Json::Obj(json::Obj {
        entries: vec![(Text::from(key), value.clone())],
        bad_key: false,
    });
    opaque(&o, budget, Some(type_))
}

pub enum Args {
    Json(String),
    Raw(Text),
}

/// `("args", canonical JSON text)`, or `("args_raw", raw)` when a string does
/// not parse as JSON.
pub fn tool_args(raw: &Json, budget: &mut Budget) -> Result<Args, Error> {
    if let Json::Str(t) = raw {
        match json::parse(t.as_bytes()) {
            Err(ParseFail::Deep | ParseFail::DeepValid) => Err(Error::NoIds),
            Err(ParseFail::Invalid) => {
                budget.charge_text(t)?;
                Ok(Args::Raw(t.clone()))
            }
            Ok(parsed) => Ok(Args::Json(json_text(&parsed, budget)?)),
        }
    } else {
        Ok(Args::Json(json_text(raw, budget)?))
    }
}

pub fn args_entry(a: Args) -> (&'static str, V) {
    match a {
        Args::Json(s) => ("args", V::Str(Text::S(s))),
        Args::Raw(t) => ("args_raw", V::Str(t)),
    }
}
