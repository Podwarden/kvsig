//! The loose profile: the canonical form without harness noise (decision 0002).

use crate::cbor::{self, K, V};
use crate::json::{self, ParseFail};
use crate::text::{char_at, Text};
use crate::Error;

/// A compiled loose-profile table. The Python side validates the table and
/// computes the fingerprint; this holds what the transform needs.
#[derive(Debug)]
pub struct Profile {
    pub version: String,
    blocks: Vec<(Vec<u8>, Vec<u8>)>,
    ws_ascii: [bool; 128],
    ws_other: Vec<u32>,
    roles: Vec<(String, String)>,
    pub fingerprint: [u8; 8],
}

impl Profile {
    pub fn new(
        version: String,
        block_tags: Vec<(String, String)>,
        whitespace: Vec<u32>,
        role_map: Vec<(String, String)>,
        fingerprint: [u8; 8],
    ) -> Profile {
        let mut ws_ascii = [false; 128];
        let mut ws_other = Vec::new();
        for c in whitespace {
            if c < 128 {
                ws_ascii[c as usize] = true;
            } else {
                ws_other.push(c);
            }
        }
        ws_other.sort_unstable();
        Profile {
            version,
            blocks: block_tags
                .into_iter()
                .map(|(o, c)| {
                    (
                        o.to_ascii_lowercase().into_bytes(),
                        c.to_ascii_lowercase().into_bytes(),
                    )
                })
                .collect(),
            ws_ascii,
            ws_other,
            roles: role_map,
            fingerprint,
        }
    }

    /// The loose profile `loose/1`, for tests and callers without a Python table.
    pub fn loose_v1() -> Profile {
        let ws: Vec<u32> = vec![
            0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680, 0x2000,
            0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A, 0x2028,
            0x2029, 0x202F, 0x205F, 0x3000,
        ];
        Profile::new(
            "loose/1".into(),
            vec![
                ("<system-reminder>".into(), "</system-reminder>".into()),
                (
                    "<environment_context>".into(),
                    "</environment_context>".into(),
                ),
            ],
            ws,
            vec![],
            [0; 8],
        )
    }

    #[inline]
    fn is_ws(&self, c: u32) -> bool {
        if c < 128 {
            self.ws_ascii[c as usize]
        } else {
            self.ws_other.binary_search(&c).is_ok()
        }
    }

    fn role(&self, r: &str) -> Option<&str> {
        self.roles
            .iter()
            .find(|(f, _)| f == r)
            .map(|(_, t)| t.as_str())
    }
}

/// Position of the first ASCII-case-insensitive match of `needle` (lowercase)
/// in `hay` at or after `from`.
fn find_ci(hay: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if needle.is_empty() {
        return Some(from);
    }
    if hay.len() < needle.len() {
        return None;
    }
    let first = needle[0];
    let last = hay.len() - needle.len();
    let mut i = from;
    while i <= last {
        if hay[i].to_ascii_lowercase() == first
            && hay[i..i + needle.len()]
                .iter()
                .zip(needle)
                .all(|(a, b)| a.to_ascii_lowercase() == *b)
        {
            return Some(i);
        }
        i += 1;
    }
    None
}

/// `v` without open ... close blocks, in linear time. An unclosed tag leaves
/// the rest of the text as it is.
fn strip_blocks(v: &[u8], open: &[u8], close: &[u8]) -> Option<Vec<u8>> {
    let mut out: Vec<u8> = Vec::new();
    let mut pos = 0;
    while let Some(o) = find_ci(v, open, pos) {
        let Some(c) = find_ci(v, close, o + open.len()) else {
            break;
        };
        out.extend_from_slice(&v[pos..o]);
        pos = c + close.len();
    }
    if pos == 0 {
        return None;
    }
    out.extend_from_slice(&v[pos..]);
    Some(out)
}

fn digits(b: &[u8], i: usize, n: usize) -> bool {
    i + n <= b.len() && b[i..i + n].iter().all(|c| c.is_ascii_digit())
}

fn only_blank(b: &[u8]) -> bool {
    b.iter().all(|c| *c == b' ' || *c == b'\t')
}

/// The time part after the date: `[T ]HH:MM(:SS(.f+)?)?(Z|[+-]HH:?MM)?` then blanks.
fn time_ok(r: &[u8]) -> bool {
    if r.is_empty() || (r[0] != b'T' && r[0] != b' ') {
        return false;
    }
    if !(digits(r, 1, 2) && r.get(3) == Some(&b':') && digits(r, 4, 2)) {
        return false;
    }
    let mut j = 6;
    if r.get(j) == Some(&b':') && digits(r, j + 1, 2) {
        j += 3;
        if r.get(j) == Some(&b'.') && digits(r, j + 1, 1) {
            j += 1;
            while j < r.len() && r[j].is_ascii_digit() {
                j += 1;
            }
        }
    }
    match r.get(j) {
        Some(b'Z') => j += 1,
        Some(b'+') | Some(b'-') => {
            let mut k = j + 1;
            if digits(r, k, 2) {
                k += 2;
                if r.get(k) == Some(&b':') {
                    k += 1;
                }
                if digits(r, k, 2) {
                    j = k + 2;
                }
            }
        }
        _ => {}
    }
    only_blank(&r[j..])
}

/// A line holding only an ISO date or date-time.
fn is_date_line(line: &[u8]) -> bool {
    let mut i = 0;
    while i < line.len() && (line[i] == b' ' || line[i] == b'\t') {
        i += 1;
    }
    if !(digits(line, i, 4)
        && line.get(i + 4) == Some(&b'-')
        && digits(line, i + 5, 2)
        && line.get(i + 7) == Some(&b'-')
        && digits(line, i + 8, 2))
    {
        return false;
    }
    let rest = &line[i + 10..];
    only_blank(rest) || time_ok(rest)
}

/// `v` with its date-only lines emptied (lines end at LF only).
fn remove_date_lines(v: &[u8]) -> Option<Vec<u8>> {
    let mut out: Option<Vec<u8>> = None;
    let mut start = 0;
    let n = v.len();
    loop {
        let end = v[start..]
            .iter()
            .position(|c| *c == b'\n')
            .map_or(n, |p| start + p);
        let line = &v[start..end];
        if is_date_line(line) {
            let o = out.get_or_insert_with(|| v[..start].to_vec());
            let _ = o;
        } else if let Some(o) = out.as_mut() {
            o.extend_from_slice(line);
        }
        if end == n {
            break;
        }
        if let Some(o) = out.as_mut() {
            o.push(b'\n');
        }
        start = end + 1;
    }
    out
}

fn collapse(v: &[u8], p: &Profile) -> Vec<u8> {
    let mut out = Vec::with_capacity(v.len());
    let mut i = 0;
    let mut pending_space = false;
    while i < v.len() {
        let b = v[i];
        if b < 128 {
            if p.ws_ascii[b as usize] {
                pending_space = !out.is_empty();
            } else {
                if pending_space {
                    out.push(b' ');
                    pending_space = false;
                }
                out.push(b);
            }
            i += 1;
        } else {
            let (c, n) = char_at(v, i);
            if p.is_ws(c) {
                pending_space = !out.is_empty();
            } else {
                if pending_space {
                    out.push(b' ');
                    pending_space = false;
                }
                out.extend_from_slice(&v[i..i + n]);
            }
            i += n;
        }
    }
    out
}

/// One text in its loose form ("" means the text is dropped).
pub fn loose_text(v: &Text, p: &Profile) -> Text {
    Text::from_wtf8(loose_text_bytes(v, p))
}

/// The bytes of `loose_text` (WTF-8 when `v` is).
pub fn loose_text_bytes(v: &Text, p: &Profile) -> Vec<u8> {
    // Lone surrogates are repaired before any text rule runs, so removing a
    // block cannot join two halves into a new character (issue #35).
    let mut cur: std::borrow::Cow<[u8]> = v.scalar_bytes();
    if cur.contains(&b'<') {
        for (o, c) in &p.blocks {
            if let Some(n) = strip_blocks(&cur, o, c) {
                cur = std::borrow::Cow::Owned(n);
            }
        }
    }
    if let Some(n) = remove_date_lines(&cur) {
        cur = std::borrow::Cow::Owned(n);
    }
    collapse(&cur, p)
}

fn bad(msg: &str) -> Error {
    Error::Value(msg.to_owned())
}

fn resort(t: &V) -> Result<V, Error> {
    let V::Str(text) = t else {
        return Err(Error::Type("expected canonical JSON text".into()));
    };
    let parsed = json::parse(text.as_bytes()).map_err(|e| match e {
        ParseFail::Deep | ParseFail::DeepValid => Error::Recursion,
        ParseFail::Invalid => bad("JSON text does not parse"),
    })?;
    Ok(V::Str(Text::S(json::dump(&parsed, true)?)))
}

fn replace(
    m: &[(K, V)],
    key: &str,
    f: impl FnOnce(&V) -> Result<V, Error>,
) -> Result<Vec<(K, V)>, Error> {
    let mut out = Vec::with_capacity(m.len());
    let mut f = Some(f);
    let mut found = false;
    for (k, v) in m {
        if !found && k.eq_str(key) {
            found = true;
            out.push((k.clone(), (f.take().ok_or_else(|| bad("key"))?)(v)?));
        } else {
            out.push((k.clone(), v.clone()));
        }
    }
    if !found {
        return Err(bad(&format!("KeyError: {key}")));
    }
    Ok(out)
}

fn loose_parts(parts: &V, p: &Profile) -> Result<V, Error> {
    let V::List(items) = parts else {
        return Err(Error::Type("parts must be a list".into()));
    };
    let mut out = Vec::with_capacity(items.len());
    for part in items {
        let V::Map(m) = part else {
            return Err(Error::Type("part must be a map".into()));
        };
        let t = match part.get("t") {
            Some(V::Str(t)) => t,
            _ => return Err(bad("KeyError: t")),
        };
        if t.eq_str("reasoning") {
            continue;
        } else if t.eq_str("text") {
            let Some(V::Str(v)) = part.get("v") else {
                return Err(bad("KeyError: v"));
            };
            let lt = loose_text(v, p);
            if !lt.is_empty() {
                out.push(V::Map(vec![
                    (K::St("t"), V::s("text")),
                    (K::St("v"), V::Str(lt)),
                ]));
            }
        } else if t.eq_str("tool_result") {
            out.push(V::Map(replace(m, "parts", |x| loose_parts(x, p))?));
        } else if t.eq_str("tool_call") && part.get("args").is_some() {
            out.push(V::Map(replace(m, "args", resort)?));
        } else {
            out.push(part.clone());
        }
    }
    Ok(V::List(out))
}

/// A message in its loose form: everything but the parts is kept as it is,
/// except a role the profile's role map renames.
pub fn loose_message(m: &V, p: &Profile) -> Result<V, Error> {
    let V::Map(items) = m else {
        return Err(Error::Type("message must be a map".into()));
    };
    let mut out = replace(items, "parts", |x| loose_parts(x, p))?;
    if !p.roles.is_empty() {
        let role = match m.get("role") {
            Some(V::Str(t)) => Some(t.scalar_string().into_owned()),
            _ => None,
        };
        if let Some(r) = role.as_deref().and_then(|r| p.role(r)) {
            for (k, v) in out.iter_mut() {
                if k.eq_str("role") {
                    *v = V::s(r);
                }
            }
        }
    }
    Ok(V::Map(out))
}

pub fn loose_tool(t: &V) -> Result<V, Error> {
    let V::Map(items) = t else {
        return Err(Error::Type("tool must be a map".into()));
    };
    if t.get("schema").is_some() {
        Ok(V::Map(replace(items, "schema", resort)?))
    } else {
        Ok(V::Map(replace(items, "def", resort)?))
    }
}

/// The loose head: (loose head messages, loose tools).
pub fn loose_head(head: &[V], tools: &[V], p: &Profile) -> Result<(Vec<V>, Vec<V>), Error> {
    let h = head
        .iter()
        .map(|m| loose_message(m, p))
        .collect::<Result<Vec<_>, _>>()?;
    let t = tools
        .iter()
        .map(loose_tool)
        .collect::<Result<Vec<_>, _>>()?;
    Ok((h, t))
}

// ---------------------------------------------------------------------------
// The loose form straight to CBOR bytes, without building the loose values.
// What `loose_message` then `encode` give, for the hot path of `ids`.

use crate::cbor::{head, text_into};
use crate::text::fix_surrogates;

/// A part of the loose form, before it is written.
enum LP<'a> {
    Text(Vec<u8>, bool),
    Same(&'a V),
    ToolResult(&'a [(K, V)], Vec<LP<'a>>),
    ToolCall(&'a [(K, V)], String),
}

fn lparts<'a>(parts: &'a V, p: &Profile) -> Result<Vec<LP<'a>>, Error> {
    let V::List(items) = parts else {
        return Err(Error::Type("parts must be a list".into()));
    };
    let mut out = Vec::with_capacity(items.len());
    for part in items {
        let V::Map(m) = part else {
            return Err(Error::Type("part must be a map".into()));
        };
        let t = match part.get("t") {
            Some(V::Str(t)) => t,
            _ => return Err(bad("KeyError: t")),
        };
        if t.eq_str("reasoning") {
            continue;
        } else if t.eq_str("text") {
            let Some(V::Str(v)) = part.get("v") else {
                return Err(bad("KeyError: v"));
            };
            let lt = loose_text_bytes(v, p);
            if !lt.is_empty() {
                out.push(LP::Text(lt, matches!(v, Text::W(_))));
            }
        } else if t.eq_str("tool_result") {
            let Some(inner) = part.get("parts") else {
                return Err(bad("KeyError: parts"));
            };
            out.push(LP::ToolResult(m, lparts(inner, p)?));
        } else if t.eq_str("tool_call") && part.get("args").is_some() {
            let Some(V::Str(a)) = part.get("args") else {
                return Err(Error::Type("expected canonical JSON text".into()));
            };
            let parsed = json::parse(a.as_bytes()).map_err(|e| match e {
                ParseFail::Deep | ParseFail::DeepValid => Error::Recursion,
                ParseFail::Invalid => bad("JSON text does not parse"),
            })?;
            out.push(LP::ToolCall(m, json::dump(&parsed, true)?));
        } else {
            out.push(LP::Same(part));
        }
    }
    Ok(out)
}

/// A map whose member `key` is written by `f`; the rest as they are.
fn emit_map(
    m: &[(K, V)],
    key: &str,
    out: &mut Vec<u8>,
    f: &mut dyn FnMut(&mut Vec<u8>) -> Result<(), Error>,
) -> Result<(), Error> {
    let keys: Vec<std::borrow::Cow<'_, [u8]>> = m.iter().map(|(k, _)| k.scalar()).collect();
    let mut idx: Vec<usize> = (0..m.len()).collect();
    idx.sort_by(|&a, &b| {
        keys[a]
            .len()
            .cmp(&keys[b].len())
            .then_with(|| keys[a].cmp(&keys[b]))
    });
    for w in idx.windows(2) {
        if keys[w[0]] == keys[w[1]] {
            return Err(Error::Value(
                "duplicate CBOR map key after normalisation".into(),
            ));
        }
    }
    head(5, m.len() as u64, out);
    let mut done = false;
    for i in idx {
        head(3, keys[i].len() as u64, out);
        out.extend_from_slice(&keys[i]);
        if !done && m[i].0.eq_str(key) {
            done = true;
            f(out)?;
        } else {
            cbor::encode_into(&m[i].1, out)?;
        }
    }
    if !done {
        return Err(bad(&format!("KeyError: {key}")));
    }
    Ok(())
}

fn emit_lparts(l: &[LP<'_>], out: &mut Vec<u8>) -> Result<(), Error> {
    head(4, l.len() as u64, out);
    for x in l {
        match x {
            LP::Text(b, wtf8) => {
                // {"t": "text", "v": ...}
                out.extend_from_slice(&[
                    0xA2, 0x61, b't', 0x64, b't', b'e', b'x', b't', 0x61, b'v',
                ]);
                if *wtf8 {
                    let f = fix_surrogates(b);
                    head(3, f.len() as u64, out);
                    out.extend_from_slice(&f);
                } else {
                    head(3, b.len() as u64, out);
                    out.extend_from_slice(b);
                }
            }
            LP::Same(v) => cbor::encode_into(v, out)?,
            LP::ToolResult(m, inner) => emit_map(m, "parts", out, &mut |o| emit_lparts(inner, o))?,
            LP::ToolCall(m, args) => emit_map(m, "args", out, &mut |o| {
                text_into(&Text::S(args.clone()), o);
                Ok(())
            })?,
        }
    }
    Ok(())
}

/// The CBOR of `loose_message(m)`, appended to `out`; whether its loose form
/// still has parts.
pub fn encode_loose_message(m: &V, p: &Profile, out: &mut Vec<u8>) -> Result<bool, Error> {
    let V::Map(items) = m else {
        return Err(Error::Type("message must be a map".into()));
    };
    let Some(parts) = m.get("parts") else {
        return Err(bad("KeyError: parts"));
    };
    let lp = lparts(parts, p)?;
    let has = !lp.is_empty();
    let role_to: Option<String> = if p.roles.is_empty() {
        None
    } else {
        match m.get("role") {
            Some(V::Str(t)) => p.role(&t.scalar_string()).map(|s| s.to_owned()),
            _ => None,
        }
    };
    // write the message map with `parts` (and a mapped `role`) replaced
    let keys: Vec<std::borrow::Cow<'_, [u8]>> = items.iter().map(|(k, _)| k.scalar()).collect();
    let mut idx: Vec<usize> = (0..items.len()).collect();
    idx.sort_by(|&a, &b| {
        keys[a]
            .len()
            .cmp(&keys[b].len())
            .then_with(|| keys[a].cmp(&keys[b]))
    });
    for w in idx.windows(2) {
        if keys[w[0]] == keys[w[1]] {
            return Err(Error::Value(
                "duplicate CBOR map key after normalisation".into(),
            ));
        }
    }
    head(5, items.len() as u64, out);
    let (mut parts_done, mut role_done) = (false, false);
    for i in idx {
        head(3, keys[i].len() as u64, out);
        out.extend_from_slice(&keys[i]);
        if !parts_done && items[i].0.eq_str("parts") {
            parts_done = true;
            emit_lparts(&lp, out)?;
        } else if !role_done && role_to.is_some() && items[i].0.eq_str("role") {
            role_done = true;
            text_into(&Text::from(role_to.as_deref().unwrap_or("")), out);
        } else {
            cbor::encode_into(&items[i].1, out)?;
        }
    }
    Ok(has)
}
