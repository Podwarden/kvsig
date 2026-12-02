//! The input value model, a JSON parser with the semantics of Python's
//! `json.loads`, and the canonical JSON text (decision 0002).

use std::collections::HashMap;

use crate::text::{push_cp, Text};
use crate::Error;

/// Containers (arrays and objects) may nest this deep when dumped; one more
/// level gives no ids.
pub const MAX_DEPTH: usize = 128;
/// `json.loads` raises RecursionError for text nested this deep (Python 3.12
/// and 3.13: 9997 or 9998 open containers). Python 3.10 and 3.11 stop near 1000;
/// this port follows 3.12 and later.
pub const PY_JSON_RECURSION: usize = 9997;

const SAFE_INT: i64 = 1 << 53;

#[derive(Clone, Debug)]
pub enum Json {
    Null,
    Bool(bool),
    Int(i64),
    /// A float, or an integer too big for i64 (already rounded to a double).
    Float(f64),
    Str(Text),
    Arr(Vec<Json>),
    /// A tuple: dumped like an array, but `isinstance(v, list)` is false.
    Tup(Vec<Json>),
    Obj(Obj),
    /// A value of a type that is not JSON (bytes, a set, ...). Never dumped.
    Unsupported {
        truthy: bool,
    },
    /// A container nested deeper than any dump can accept.
    TooDeep {
        truthy: bool,
    },
}

#[derive(Clone, Debug, Default)]
pub struct Obj {
    pub entries: Vec<(Text, Json)>,
    /// Some key was not a string: dumping the object is a TypeError.
    pub bad_key: bool,
}

impl Obj {
    pub fn get(&self, k: &str) -> Option<&Json> {
        self.entries
            .iter()
            .find(|(x, _)| x.eq_str(k))
            .map(|(_, v)| v)
    }
}

impl Json {
    pub fn get(&self, k: &str) -> Option<&Json> {
        match self {
            Json::Obj(o) => o.get(k),
            _ => None,
        }
    }

    /// `d.get(k)` of a dict: absent and null are both `Null`.
    pub fn field(&self, k: &str) -> &Json {
        static NULL: Json = Json::Null;
        self.get(k).unwrap_or(&NULL)
    }

    pub fn has(&self, k: &str) -> bool {
        self.get(k).is_some()
    }

    pub fn is_null(&self) -> bool {
        matches!(self, Json::Null)
    }

    pub fn as_str(&self) -> Option<&Text> {
        match self {
            Json::Str(t) => Some(t),
            _ => None,
        }
    }

    pub fn is_obj(&self) -> bool {
        matches!(self, Json::Obj(_))
    }

    /// `isinstance(v, str)` and equal to `s`.
    pub fn is_str(&self, s: &str) -> bool {
        matches!(self, Json::Str(t) if t.eq_str(s))
    }

    pub fn truthy(&self) -> bool {
        match self {
            Json::Null => false,
            Json::Bool(b) => *b,
            Json::Int(i) => *i != 0,
            Json::Float(f) => *f != 0.0,
            Json::Str(t) => !t.is_empty(),
            Json::Arr(a) | Json::Tup(a) => !a.is_empty(),
            Json::Obj(o) => !o.entries.is_empty() || o.bad_key,
            Json::Unsupported { truthy } | Json::TooDeep { truthy } => *truthy,
        }
    }
}

// ---------------------------------------------------------------- numbers

/// `f` printed with ECMAScript `Number.prototype.toString` (RFC 8785 3.2.2.3).
/// Non-finite values print as `null`.
pub fn es6_number(f: f64) -> String {
    if !f.is_finite() {
        return "null".into();
    }
    if f == 0.0 {
        return "0".into();
    }
    let sign = if f < 0.0 { "-" } else { "" };
    // `{:e}` prints the shortest digits that round-trip, as repr() does. When
    // two candidates of that length are equally near (an exact tie), repr()
    // takes the even one and Rust may not: the same number of digits, rounded
    // from the exact value (half to even), settles it.
    let a = f.abs();
    let short = format!("{:e}", a);
    let ndig = short
        .split_once('e')
        .map_or(1, |(m, _)| m.chars().filter(|c| *c != '.').count());
    let exact = format!("{:.*e}", ndig.saturating_sub(1), a);
    let s = if exact.parse::<f64>().ok() == Some(a) {
        exact
    } else {
        short
    };
    let (mant, exp) = s.split_once('e').unwrap_or((&s, "0"));
    let exp10: i32 = exp.parse().unwrap_or(0);
    let digits: String = mant.chars().filter(|c| *c != '.').collect();
    let k = digits.len() as i32;
    let n = exp10 + 1;
    let body = if k <= n && n <= 21 {
        format!("{}{}", digits, "0".repeat((n - k) as usize))
    } else if 0 < n && n <= 21 {
        format!("{}.{}", &digits[..n as usize], &digits[n as usize..])
    } else if -6 < n && n <= 0 {
        format!("0.{}{}", "0".repeat((-n) as usize), digits)
    } else {
        let e = n - 1;
        let mant = if k > 1 {
            format!("{}.{}", &digits[..1], &digits[1..])
        } else {
            digits.clone()
        };
        format!("{}e{}{}", mant, if e >= 0 { "+" } else { "-" }, e.abs())
    };
    format!("{sign}{body}")
}

fn number(out: &mut String, v: &Json) {
    match v {
        Json::Int(i) => {
            if (-SAFE_INT..=SAFE_INT).contains(i) {
                out.push_str(&i.to_string());
            } else {
                out.push_str(&es6_number(*i as f64));
            }
        }
        Json::Float(f) => out.push_str(&es6_number(*f)),
        _ => {}
    }
}

// ---------------------------------------------------------------- dump

fn escape_into(out: &mut String, s: &str) {
    out.push('"');
    let b = s.as_bytes();
    let mut start = 0;
    for (i, &c) in b.iter().enumerate() {
        let esc: Option<&str> = match c {
            b'"' => Some("\\\""),
            b'\\' => Some("\\\\"),
            0x08 => Some("\\b"),
            0x0c => Some("\\f"),
            b'\n' => Some("\\n"),
            b'\r' => Some("\\r"),
            b'\t' => Some("\\t"),
            0..=0x1f => None,
            _ => continue,
        };
        out.push_str(&s[start..i]);
        match esc {
            Some(e) => out.push_str(e),
            None => out.push_str(&format!("\\u{:04x}", c)),
        }
        start = i + 1;
    }
    out.push_str(&s[start..]);
    out.push('"');
}

/// Members with keys as Unicode scalars; keys that become equal after surrogate
/// repair are merged (last value wins, at the first position).
fn members<'a>(
    o: &'a Obj,
    sort: bool,
    skip: Option<&str>,
) -> Result<Vec<(std::borrow::Cow<'a, str>, &'a Json)>, Error> {
    if o.bad_key {
        return Err(Error::Type("JSON object keys must be strings".into()));
    }
    let mut v: Vec<(std::borrow::Cow<'a, str>, &'a Json)> = Vec::with_capacity(o.entries.len());
    let any_w = o.entries.iter().any(|(k, _)| matches!(k, Text::W(_)));
    for (k, val) in &o.entries {
        if let Some(s) = skip {
            if k.eq_str(s) {
                continue;
            }
        }
        v.push((k.scalar_string(), val));
    }
    if any_w {
        let mut idx: HashMap<String, usize> = HashMap::new();
        let mut merged: Vec<(std::borrow::Cow<'a, str>, &'a Json)> = Vec::with_capacity(v.len());
        for (k, val) in v {
            match idx.get(k.as_ref()) {
                Some(&i) => merged[i].1 = val,
                None => {
                    idx.insert(k.to_string(), merged.len());
                    merged.push((k, val));
                }
            }
        }
        v = merged;
    }
    if sort {
        v.sort_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));
    }
    Ok(v)
}

fn dump_into(
    v: &Json,
    sort: bool,
    depth: usize,
    skip: Option<&str>,
    out: &mut String,
) -> Result<(), Error> {
    match v {
        Json::Null => out.push_str("null"),
        Json::Bool(true) => out.push_str("true"),
        Json::Bool(false) => out.push_str("false"),
        Json::Str(t) => escape_into(out, &t.scalar_string()),
        Json::Int(_) | Json::Float(_) => number(out, v),
        Json::Obj(o) => {
            if depth >= MAX_DEPTH {
                return Err(Error::NoIds);
            }
            out.push('{');
            for (i, (k, val)) in members(o, sort, skip)?.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                escape_into(out, &k);
                out.push(':');
                dump_into(val, sort, depth + 1, None, out)?;
            }
            out.push('}');
        }
        Json::Arr(a) | Json::Tup(a) => {
            if depth >= MAX_DEPTH {
                return Err(Error::NoIds);
            }
            out.push('[');
            for (i, item) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                dump_into(item, sort, depth + 1, None, out)?;
            }
            out.push(']');
        }
        Json::TooDeep { .. } => return Err(Error::NoIds),
        Json::Unsupported { .. } => return Err(Error::Type("value is not a JSON type".into())),
    }
    Ok(())
}

/// Canonical JSON text of `v`. `Err(NoIds)` when it nests deeper than
/// `MAX_DEPTH` containers.
pub fn dump(v: &Json, sort: bool) -> Result<String, Error> {
    let mut out = String::new();
    dump_into(v, sort, 0, None, &mut out)?;
    Ok(out)
}

/// As `dump`, without the top-level member `skip` of an object.
pub fn dump_skip(v: &Json, skip: &str) -> Result<String, Error> {
    let mut out = String::new();
    dump_into(v, false, 0, Some(skip), &mut out)?;
    Ok(out)
}

// ---------------------------------------------------------------- parse

/// Why parsing failed.
#[derive(Debug, PartialEq, Eq)]
pub enum ParseFail {
    /// Not JSON (what `json.loads` reports as a ValueError).
    Invalid,
    /// Nested so deep that Python would raise RecursionError.
    Deep,
    /// Valid JSON nested deeper than `MAX_DEPTH`: it parses, and cannot be dumped.
    DeepValid,
}

struct Parser<'a> {
    b: &'a [u8],
    i: usize,
}

impl Parser<'_> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }

    fn lit(&mut self, s: &[u8]) -> bool {
        if self.b[self.i..].starts_with(s) {
            self.i += s.len();
            true
        } else {
            false
        }
    }

    fn value(&mut self, depth: usize) -> Result<Json, ParseFail> {
        if self.i >= self.b.len() {
            return Err(ParseFail::Invalid);
        }
        let c = self.b[self.i];
        match c {
            b'"' => Ok(Json::Str(self.string()?)),
            b'{' => {
                if depth >= MAX_DEPTH {
                    return Err(ParseFail::DeepValid);
                }
                self.object(depth)
            }
            b'[' => {
                if depth >= MAX_DEPTH {
                    return Err(ParseFail::DeepValid);
                }
                self.array(depth)
            }
            b'n' => {
                if self.lit(b"null") {
                    Ok(Json::Null)
                } else {
                    Err(ParseFail::Invalid)
                }
            }
            b't' => {
                if self.lit(b"true") {
                    Ok(Json::Bool(true))
                } else {
                    Err(ParseFail::Invalid)
                }
            }
            b'f' => {
                if self.lit(b"false") {
                    Ok(Json::Bool(false))
                } else {
                    Err(ParseFail::Invalid)
                }
            }
            b'-' | b'0'..=b'9' => self.number(),
            // NaN, Infinity, -Infinity are not JSON
            _ => Err(ParseFail::Invalid),
        }
    }

    /// An object key and its colon.
    fn key(&mut self) -> Result<(), ParseFail> {
        if self.i >= self.b.len() || self.b[self.i] != b'"' {
            return Err(ParseFail::Invalid);
        }
        self.string()?;
        self.ws();
        if self.i >= self.b.len() || self.b[self.i] != b':' {
            return Err(ParseFail::Invalid);
        }
        self.i += 1;
        self.ws();
        Ok(())
    }

    fn number(&mut self) -> Result<Json, ParseFail> {
        let start = self.i;
        let b = self.b;
        let mut i = self.i;
        if b[i] == b'-' {
            i += 1;
        }
        if i >= b.len() {
            return Err(ParseFail::Invalid);
        }
        match b[i] {
            b'0' => i += 1,
            b'1'..=b'9' => {
                while i < b.len() && b[i].is_ascii_digit() {
                    i += 1;
                }
            }
            _ => return Err(ParseFail::Invalid),
        }
        let mut is_float = false;
        if i + 1 < b.len() && b[i] == b'.' && b[i + 1].is_ascii_digit() {
            is_float = true;
            i += 1;
            while i < b.len() && b[i].is_ascii_digit() {
                i += 1;
            }
        }
        if i < b.len() && (b[i] == b'e' || b[i] == b'E') {
            let mut j = i + 1;
            if j < b.len() && (b[j] == b'+' || b[j] == b'-') {
                j += 1;
            }
            if j < b.len() && b[j].is_ascii_digit() {
                while j < b.len() && b[j].is_ascii_digit() {
                    j += 1;
                }
                is_float = true;
                i = j;
            }
        }
        self.i = i;
        let s = std::str::from_utf8(&b[start..i]).map_err(|_| ParseFail::Invalid)?;
        if !is_float {
            // Python: int(s) up to 4000 characters, else float(s)
            if s.len() <= 4000 {
                if let Ok(n) = s.parse::<i64>() {
                    return Ok(Json::Int(n));
                }
            }
        }
        Ok(Json::Float(
            s.parse::<f64>().map_err(|_| ParseFail::Invalid)?,
        ))
    }

    fn hex4(&self, at: usize) -> Option<u32> {
        if at + 4 > self.b.len() {
            return None;
        }
        let mut v = 0u32;
        for k in 0..4 {
            v = v * 16 + (self.b[at + k] as char).to_digit(16)?;
        }
        Some(v)
    }

    fn string(&mut self) -> Result<Text, ParseFail> {
        // at the opening quote
        self.i += 1;
        let b = self.b;
        let mut out: Vec<u8> = Vec::new();
        let mut seg = self.i;
        loop {
            if self.i >= b.len() {
                return Err(ParseFail::Invalid);
            }
            let c = b[self.i];
            match c {
                b'"' => {
                    out.extend_from_slice(&b[seg..self.i]);
                    self.i += 1;
                    return Ok(Text::from_wtf8(out));
                }
                0..=0x1f => return Err(ParseFail::Invalid),
                b'\\' => {
                    out.extend_from_slice(&b[seg..self.i]);
                    self.i += 1;
                    if self.i >= b.len() {
                        return Err(ParseFail::Invalid);
                    }
                    let e = b[self.i];
                    self.i += 1;
                    match e {
                        b'"' => out.push(b'"'),
                        b'\\' => out.push(b'\\'),
                        b'/' => out.push(b'/'),
                        b'b' => out.push(8),
                        b'f' => out.push(12),
                        b'n' => out.push(b'\n'),
                        b'r' => out.push(b'\r'),
                        b't' => out.push(b'\t'),
                        b'u' => {
                            let mut u = self.hex4(self.i).ok_or(ParseFail::Invalid)?;
                            self.i += 4;
                            if (0xD800..0xDC00).contains(&u) && self.b[self.i..].starts_with(b"\\u")
                            {
                                if let Some(lo) = self.hex4(self.i + 2) {
                                    if (0xDC00..0xE000).contains(&lo) {
                                        u = 0x10000 + ((u - 0xD800) << 10) + (lo - 0xDC00);
                                        self.i += 6;
                                    }
                                }
                            }
                            push_cp(&mut out, u);
                        }
                        _ => return Err(ParseFail::Invalid),
                    }
                    seg = self.i;
                }
                _ => self.i += 1,
            }
        }
    }

    fn array(&mut self, depth: usize) -> Result<Json, ParseFail> {
        self.i += 1;
        let mut v = Vec::new();
        self.ws();
        if self.i < self.b.len() && self.b[self.i] == b']' {
            self.i += 1;
            return Ok(Json::Arr(v));
        }
        loop {
            self.ws();
            v.push(self.value(depth + 1)?);
            self.ws();
            if self.i >= self.b.len() {
                return Err(ParseFail::Invalid);
            }
            match self.b[self.i] {
                b',' => self.i += 1,
                b']' => {
                    self.i += 1;
                    return Ok(Json::Arr(v));
                }
                _ => return Err(ParseFail::Invalid),
            }
        }
    }

    fn object(&mut self, depth: usize) -> Result<Json, ParseFail> {
        self.i += 1;
        let mut entries: Vec<(Text, Json)> = Vec::new();
        let mut index: Option<HashMap<Vec<u8>, usize>> = None;
        self.ws();
        if self.i < self.b.len() && self.b[self.i] == b'}' {
            self.i += 1;
            return Ok(Json::Obj(Obj {
                entries,
                bad_key: false,
            }));
        }
        loop {
            self.ws();
            if self.i >= self.b.len() || self.b[self.i] != b'"' {
                return Err(ParseFail::Invalid);
            }
            let k = self.string()?;
            self.ws();
            if self.i >= self.b.len() || self.b[self.i] != b':' {
                return Err(ParseFail::Invalid);
            }
            self.i += 1;
            self.ws();
            let val = self.value(depth + 1)?;
            // duplicate key: the last value wins, at the first position
            let pos = if let Some(ix) = index.as_mut() {
                ix.get(k.as_bytes()).copied()
            } else if entries.len() >= 8 {
                let mut ix = HashMap::with_capacity(entries.len() * 2);
                for (n, (kk, _)) in entries.iter().enumerate() {
                    ix.insert(kk.as_bytes().to_vec(), n);
                }
                let p = ix.get(k.as_bytes()).copied();
                index = Some(ix);
                p
            } else {
                entries.iter().position(|(kk, _)| kk == &k)
            };
            match pos {
                Some(p) => entries[p].1 = val,
                None => {
                    if let Some(ix) = index.as_mut() {
                        ix.insert(k.as_bytes().to_vec(), entries.len());
                    }
                    entries.push((k, val));
                }
            }
            self.ws();
            if self.i >= self.b.len() {
                return Err(ParseFail::Invalid);
            }
            match self.b[self.i] {
                b',' => self.i += 1,
                b'}' => {
                    self.i += 1;
                    return Ok(Json::Obj(Obj {
                        entries,
                        bad_key: false,
                    }));
                }
                _ => return Err(ParseFail::Invalid),
            }
        }
    }
}

/// Parse JSON text like Python's `json.loads(text)` with `NaN`, `Infinity` and
/// `-Infinity` rejected and integers of more than 4000 characters read as
/// floats. `text` is WTF-8 (lone surrogates allowed).
pub fn parse(text: &[u8]) -> Result<Json, ParseFail> {
    // json.loads refuses a leading BOM: it is not whitespace, so value() fails.
    let mut p = Parser { b: text, i: 0 };
    p.ws();
    match p.value(0) {
        Ok(v) => {
            p.ws();
            if p.i != text.len() {
                return Err(ParseFail::Invalid);
            }
            Ok(v)
        }
        // nested past what a dump accepts: is it JSON at all, and does Python
        // get through it?
        Err(ParseFail::DeepValid) => validate(text).and(Err(ParseFail::DeepValid)),
        Err(e) => Err(e),
    }
}

/// Whether `text` is JSON, without building it and without recursion; `Deep`
/// when it nests as deep as Python's parser can follow.
fn validate(text: &[u8]) -> Result<(), ParseFail> {
    let mut p = Parser { b: text, i: 0 };
    let mut stack: Vec<u8> = Vec::new();
    let b = text;
    p.ws();
    'value: loop {
        // expect a value
        if p.i >= b.len() {
            return Err(ParseFail::Invalid);
        }
        match b[p.i] {
            b'[' | b'{' => {
                if stack.len() + 1 >= PY_JSON_RECURSION {
                    return Err(ParseFail::Deep);
                }
                let open = b[p.i];
                p.i += 1;
                p.ws();
                let close = if open == b'[' { b']' } else { b'}' };
                if p.i < b.len() && b[p.i] == close {
                    p.i += 1;
                } else {
                    stack.push(open);
                    if open == b'{' {
                        p.key()?;
                    }
                    continue 'value;
                }
            }
            b'"' => {
                p.string()?;
            }
            b'n' => {
                if !p.lit(b"null") {
                    return Err(ParseFail::Invalid);
                }
            }
            b't' => {
                if !p.lit(b"true") {
                    return Err(ParseFail::Invalid);
                }
            }
            b'f' => {
                if !p.lit(b"false") {
                    return Err(ParseFail::Invalid);
                }
            }
            b'-' | b'0'..=b'9' => {
                p.number()?;
            }
            _ => return Err(ParseFail::Invalid),
        }
        // a value ended: close containers or continue
        loop {
            p.ws();
            let Some(&top) = stack.last() else {
                return if p.i == b.len() {
                    Ok(())
                } else {
                    Err(ParseFail::Invalid)
                };
            };
            if p.i >= b.len() {
                return Err(ParseFail::Invalid);
            }
            let c = b[p.i];
            if c == b',' {
                p.i += 1;
                p.ws();
                if top == b'{' {
                    p.key()?;
                }
                continue 'value;
            }
            if (top == b'[' && c == b']') || (top == b'{' && c == b'}') {
                p.i += 1;
                stack.pop();
                continue;
            }
            return Err(ParseFail::Invalid);
        }
    }
}
