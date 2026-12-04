//! The restricted deterministic CBOR profile of decision 0001, over the
//! canonical value model `V`.

use crate::text::Text;
use crate::Error;

/// A map key: a literal of the canonical form, or text from a caller's value.
#[derive(Clone, Debug)]
pub enum K {
    St(&'static str),
    T(Text),
}

impl K {
    pub fn scalar(&self) -> std::borrow::Cow<'_, [u8]> {
        match self {
            K::St(s) => std::borrow::Cow::Borrowed(s.as_bytes()),
            K::T(t) => t.scalar_bytes(),
        }
    }

    pub fn eq_str(&self, s: &str) -> bool {
        match self {
            K::St(x) => *x == s,
            K::T(t) => t.eq_str(s),
        }
    }
}

/// A value of the CBOR profile: integers, byte and text strings, arrays, maps
/// with text keys, booleans.
#[derive(Clone, Debug)]
pub enum V {
    Bool(bool),
    Int(i128),
    Str(Text),
    Bytes(Vec<u8>),
    List(Vec<V>),
    Map(Vec<(K, V)>),
}

impl V {
    pub fn s(t: &str) -> V {
        V::Str(Text::S(t.to_owned()))
    }

    pub fn get(&self, k: &str) -> Option<&V> {
        match self {
            V::Map(m) => m.iter().find(|(x, _)| x.eq_str(k)).map(|(_, v)| v),
            _ => None,
        }
    }
}

/// Maximum nesting `encode` accepts before it reports a RecursionError.
pub const MAX_ENCODE_DEPTH: usize = 900;

pub fn head(major: u8, n: u64, out: &mut Vec<u8>) {
    let mt = major << 5;
    if n < 24 {
        out.push(mt | n as u8);
    } else if n < 0x100 {
        out.push(mt | 24);
        out.push(n as u8);
    } else if n < 0x1_0000 {
        out.push(mt | 25);
        out.extend_from_slice(&(n as u16).to_be_bytes());
    } else if n < 0x1_0000_0000 {
        out.push(mt | 26);
        out.extend_from_slice(&(n as u32).to_be_bytes());
    } else {
        out.push(mt | 27);
        out.extend_from_slice(&n.to_be_bytes());
    }
}

pub fn text_into(t: &Text, out: &mut Vec<u8>) {
    let b = t.scalar_bytes();
    head(3, b.len() as u64, out);
    out.extend_from_slice(&b);
}

fn enc(v: &V, depth: usize, out: &mut Vec<u8>) -> Result<(), Error> {
    if depth > MAX_ENCODE_DEPTH {
        return Err(Error::Recursion);
    }
    match v {
        V::Bool(true) => out.push(0xF5),
        V::Bool(false) => out.push(0xF4),
        V::Str(t) => text_into(t, out),
        V::Int(i) => {
            if *i >= 0 {
                if *i > u64::MAX as i128 {
                    return Err(Error::Value("integer out of CBOR range".into()));
                }
                head(0, *i as u64, out);
            } else {
                let n = -1 - *i;
                if n > u64::MAX as i128 {
                    return Err(Error::Value("integer out of CBOR range".into()));
                }
                head(1, n as u64, out);
            }
        }
        V::Bytes(b) => {
            head(2, b.len() as u64, out);
            out.extend_from_slice(b);
        }
        V::List(l) => {
            head(4, l.len() as u64, out);
            for x in l {
                enc(x, depth + 1, out)?;
            }
        }
        V::Map(m) => {
            // Sorting by the encoded key equals sorting by (length, bytes):
            // the text head is monotonic in the length.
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
            for i in idx {
                head(3, keys[i].len() as u64, out);
                out.extend_from_slice(&keys[i]);
                enc(&m[i].1, depth + 1, out)?;
            }
        }
    }
    Ok(())
}

/// The canonical bytes of `v`.
pub fn encode(v: &V) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    enc(v, 0, &mut out)?;
    Ok(out)
}

pub fn encode_into(v: &V, out: &mut Vec<u8>) -> Result<(), Error> {
    enc(v, 0, out)
}

/// The CBOR of `{key: list}`: the head payload halves and the like.
pub fn encode_map1(key: &'static str, list: &[V]) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    head(5, 1, &mut out);
    head(3, key.len() as u64, &mut out);
    out.extend_from_slice(key.as_bytes());
    head(4, list.len() as u64, &mut out);
    for x in list {
        enc(x, 2, &mut out)?;
    }
    Ok(out)
}

/// The CBOR of `{key: value}` with one value (component ids, decision 0006).
pub fn encode_map_one(key: &'static str, v: &V) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    head(5, 1, &mut out);
    head(3, key.len() as u64, &mut out);
    out.extend_from_slice(key.as_bytes());
    enc(v, 1, &mut out)?;
    Ok(out)
}

/// The CBOR of `{"head": head, "tools": tools}` (keys sort: head, tools).
pub fn encode_head_payload(head_l: &[V], tools: &[V]) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    head(5, 2, &mut out);
    head(3, 4, &mut out);
    out.extend_from_slice(b"head");
    head(4, head_l.len() as u64, &mut out);
    for x in head_l {
        enc(x, 2, &mut out)?;
    }
    head(3, 5, &mut out);
    out.extend_from_slice(b"tools");
    head(4, tools.len() as u64, &mut out);
    for x in tools {
        enc(x, 2, &mut out)?;
    }
    Ok(out)
}

/// The CBOR of `{"head", "tools", "messages"}` (conformance form).
pub fn encode_form(head_l: &[V], tools: &[V], messages: &[V]) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    head(5, 3, &mut out);
    head(3, 4, &mut out);
    out.extend_from_slice(b"head");
    head(4, head_l.len() as u64, &mut out);
    for x in head_l {
        enc(x, 2, &mut out)?;
    }
    head(3, 5, &mut out);
    out.extend_from_slice(b"tools");
    head(4, tools.len() as u64, &mut out);
    for x in tools {
        enc(x, 2, &mut out)?;
    }
    head(3, 8, &mut out);
    out.extend_from_slice(b"messages");
    head(4, messages.len() as u64, &mut out);
    for x in messages {
        enc(x, 2, &mut out)?;
    }
    Ok(out)
}
