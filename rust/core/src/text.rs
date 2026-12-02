//! Strings as Python holds them: Unicode code points that may include lone
//! surrogates. Valid text is a plain `String`; text with surrogates is kept as
//! WTF-8 (each surrogate as its own three bytes, exactly what Python's
//! `encode("utf-8", "surrogatepass")` gives).

use std::borrow::Cow;

#[derive(Clone, Debug)]
pub enum Text {
    S(String),
    W(Vec<u8>),
    /// A literal: the names of members the dialects look for, kept without a copy.
    St(&'static str),
}

impl PartialEq for Text {
    fn eq(&self, o: &Text) -> bool {
        self.as_bytes() == o.as_bytes()
    }
}

impl Eq for Text {}

impl std::hash::Hash for Text {
    fn hash<H: std::hash::Hasher>(&self, h: &mut H) {
        self.as_bytes().hash(h)
    }
}

impl Default for Text {
    fn default() -> Self {
        Text::S(String::new())
    }
}

impl From<&str> for Text {
    fn from(s: &str) -> Self {
        Text::S(s.to_owned())
    }
}

impl From<String> for Text {
    fn from(s: String) -> Self {
        Text::S(s)
    }
}

/// True when `b[i..]` starts a WTF-8 surrogate sequence (U+D800..U+DFFF).
#[inline]
fn is_surr(b: &[u8], i: usize) -> bool {
    b[i] == 0xED && i + 2 < b.len() && (0xA0..=0xBF).contains(&b[i + 1])
}

#[inline]
fn is_hi(b: &[u8], i: usize) -> bool {
    b[i] == 0xED && i + 2 < b.len() && (0xA0..=0xAF).contains(&b[i + 1])
}

#[inline]
fn is_lo(b: &[u8], i: usize) -> bool {
    b[i] == 0xED && i + 2 < b.len() && (0xB0..=0xBF).contains(&b[i + 1])
}

impl Text {
    pub fn from_wtf8(v: Vec<u8>) -> Text {
        match String::from_utf8(v) {
            Ok(s) => Text::S(s),
            Err(e) => Text::W(e.into_bytes()),
        }
    }

    pub fn as_bytes(&self) -> &[u8] {
        match self {
            Text::S(s) => s.as_bytes(),
            Text::St(s) => s.as_bytes(),
            Text::W(b) => b,
        }
    }

    pub fn is_empty(&self) -> bool {
        self.as_bytes().is_empty()
    }

    pub fn eq_str(&self, s: &str) -> bool {
        match self {
            Text::S(x) => x == s,
            Text::St(x) => *x == s,
            Text::W(_) => false,
        }
    }

    /// Number of code points (Python's `len`).
    pub fn py_len(&self) -> usize {
        match self {
            Text::S(s) => {
                if s.is_ascii() {
                    s.len()
                } else {
                    s.as_bytes().iter().filter(|b| (**b & 0xC0) != 0x80).count()
                }
            }
            Text::St(s) => s.chars().count(),
            Text::W(b) => b.iter().filter(|x| (**x & 0xC0) != 0x80).count(),
        }
    }

    /// UTF-8 of the text as Unicode scalars: a surrogate pair becomes the code
    /// point it stands for, a lone surrogate becomes U+FFFD (decision 0001).
    pub fn scalar_bytes(&self) -> Cow<'_, [u8]> {
        match self {
            Text::S(s) => Cow::Borrowed(s.as_bytes()),
            Text::St(s) => Cow::Borrowed(s.as_bytes()),
            Text::W(b) => Cow::Owned(fix_surrogates(b)),
        }
    }

    pub fn scalar_string(&self) -> Cow<'_, str> {
        match self {
            Text::S(s) => Cow::Borrowed(s.as_str()),
            Text::St(s) => Cow::Borrowed(s),
            // fix_surrogates yields valid UTF-8 by construction
            Text::W(b) => Cow::Owned(String::from_utf8(fix_surrogates(b)).unwrap_or_default()),
        }
    }

    pub fn concat(parts: &[&Text]) -> Text {
        let mut v = Vec::new();
        for p in parts {
            v.extend_from_slice(p.as_bytes());
        }
        Text::from_wtf8(v)
    }
}

/// Replace WTF-8 surrogate sequences: pairs combine, lone ones become U+FFFD.
pub fn fix_surrogates(b: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if is_surr(b, i) {
            if is_hi(b, i) && i + 5 < b.len() && is_lo(b, i + 3) {
                let hi = (((b[i] & 0x0F) as u32) << 12)
                    | (((b[i + 1] & 0x3F) as u32) << 6)
                    | (b[i + 2] & 0x3F) as u32;
                let lo = (((b[i + 3] & 0x0F) as u32) << 12)
                    | (((b[i + 4] & 0x3F) as u32) << 6)
                    | (b[i + 5] & 0x3F) as u32;
                let cp = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00);
                let ch = char::from_u32(cp).unwrap_or('\u{FFFD}');
                let mut buf = [0u8; 4];
                out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                i += 6;
            } else {
                out.extend_from_slice("\u{FFFD}".as_bytes());
                i += 3;
            }
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    out
}

/// Append a code point that may be a surrogate, as WTF-8.
pub fn push_cp(out: &mut Vec<u8>, cp: u32) {
    if let Some(c) = char::from_u32(cp) {
        let mut buf = [0u8; 4];
        out.extend_from_slice(c.encode_utf8(&mut buf).as_bytes());
    } else {
        out.push(0xE0 | ((cp >> 12) as u8));
        out.push(0x80 | (((cp >> 6) & 0x3F) as u8));
        out.push(0x80 | ((cp & 0x3F) as u8));
    }
}

/// Decode the char at `i` in WTF-8 bytes: (code point, byte length).
#[inline]
pub fn char_at(b: &[u8], i: usize) -> (u32, usize) {
    let c = b[i];
    if c < 0x80 {
        (c as u32, 1)
    } else if c < 0xE0 {
        ((((c & 0x1F) as u32) << 6) | (b[i + 1] & 0x3F) as u32, 2)
    } else if c < 0xF0 {
        (
            (((c & 0x0F) as u32) << 12)
                | (((b[i + 1] & 0x3F) as u32) << 6)
                | (b[i + 2] & 0x3F) as u32,
            3,
        )
    } else {
        (
            (((c & 0x07) as u32) << 18)
                | (((b[i + 1] & 0x3F) as u32) << 12)
                | (((b[i + 2] & 0x3F) as u32) << 6)
                | (b[i + 3] & 0x3F) as u32,
            4,
        )
    }
}
