//! Keyed ids over the canonical form (decision 0002, "Ids").
//!
//! `H(K, label, scope, payload) = epoch || HMAC-SHA-256(K, "kvsig/1" 0 label 0
//! len(scope) scope payload)[:16]`, rendered as 34 lowercase hex characters.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use sha2::{Digest, Sha256};
use smallvec::SmallVec;

use crate::cbor::{encode, encode_head_payload, encode_map1, encode_map_one, K, V};
use crate::loose::{encode_loose_message, loose_head, loose_message, Profile};
use crate::model::sha256;
use crate::Error;

pub const SPEC_LABEL: &str = "kvsig/1";

pub type Id = [u8; 17];

// ------------------------------------------------------------------ cache

const NIL: usize = usize::MAX;

/// Cache keys are a profile fingerprint, a tag and an id (26 bytes at most for
/// the ones this crate makes); values are up to five ids and a flag. Both stay
/// inline: no allocation per entry.
pub type CKey = SmallVec<[u8; 32]>;
pub type CVal = SmallVec<[u8; 96]>;

struct Node {
    key: CKey,
    val: CVal,
    prev: usize,
    next: usize,
}

struct Lru {
    max: usize,
    map: HashMap<CKey, usize>,
    nodes: Vec<Node>,
    free: Vec<usize>,
    oldest: usize,
    newest: usize,
}

impl Lru {
    fn put(&mut self, k: CKey, v: CVal) {
        if let Some(&i) = self.map.get(k.as_slice()) {
            self.nodes[i].val = v;
        } else {
            let node = Node {
                key: k.clone(),
                val: v,
                prev: NIL,
                next: NIL,
            };
            let i = if let Some(f) = self.free.pop() {
                self.nodes[f] = node;
                f
            } else {
                self.nodes.push(node);
                self.nodes.len() - 1
            };
            self.map.insert(k, i);
            self.push_newest(i);
        }
        while self.map.len() > self.max {
            let o = self.oldest;
            if o == NIL {
                break;
            }
            self.unlink(o);
            let key = std::mem::take(&mut self.nodes[o].key);
            self.nodes[o].val = CVal::new();
            self.map.remove(key.as_slice());
            self.free.push(o);
        }
    }

    fn unlink(&mut self, i: usize) {
        let (p, n) = (self.nodes[i].prev, self.nodes[i].next);
        if p != NIL {
            self.nodes[p].next = n;
        } else {
            self.oldest = n;
        }
        if n != NIL {
            self.nodes[n].prev = p;
        } else {
            self.newest = p;
        }
    }

    fn push_newest(&mut self, i: usize) {
        self.nodes[i].prev = self.newest;
        self.nodes[i].next = NIL;
        if self.newest != NIL {
            self.nodes[self.newest].next = i;
        } else {
            self.oldest = i;
        }
        self.newest = i;
    }
}

/// Exact id -> loose id, so the loose transform only runs for messages this
/// process has not hashed yet. Bounded and thread-safe, holds ids only. Reads
/// move an entry to the newest end; a write to an existing key keeps its place
/// (an `OrderedDict` assignment).
#[derive(Clone)]
pub struct IdCache(Arc<Mutex<Lru>>);

impl IdCache {
    pub fn new(max_entries: usize) -> IdCache {
        IdCache(Arc::new(Mutex::new(Lru {
            max: max_entries,
            map: HashMap::new(),
            nodes: Vec::new(),
            free: Vec::new(),
            oldest: NIL,
            newest: NIL,
        })))
    }

    pub fn get(&self, k: &[u8]) -> Option<Vec<u8>> {
        let mut l = self.0.lock().unwrap_or_else(|e| e.into_inner());
        let i = *l.map.get(k)?;
        l.unlink(i);
        l.push_newest(i);
        Some(l.nodes[i].val.to_vec())
    }

    pub fn put(&self, k: &[u8], v: &[u8]) {
        self.0
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .put(CKey::from_slice(k), CVal::from_slice(v));
    }

    /// `get` for many keys under one lock, in order.
    pub fn get_many(&self, keys: &[CKey]) -> Vec<Option<CVal>> {
        let mut l = self.0.lock().unwrap_or_else(|e| e.into_inner());
        let mut out = Vec::with_capacity(keys.len());
        for k in keys {
            out.push(match l.map.get(k.as_slice()).copied() {
                Some(i) => {
                    l.unlink(i);
                    l.push_newest(i);
                    Some(l.nodes[i].val.clone())
                }
                None => None,
            });
        }
        out
    }

    /// `put` for many entries under one lock, in order.
    pub fn put_many(&self, entries: Vec<(CKey, CVal)>) {
        let mut l = self.0.lock().unwrap_or_else(|e| e.into_inner());
        for (k, v) in entries {
            l.put(k, v);
        }
    }

    pub fn len(&self) -> usize {
        self.0.lock().unwrap_or_else(|e| e.into_inner()).map.len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

// ------------------------------------------------------------------- hmac

/// HMAC-SHA-256 with the key pads absorbed once; cloning a hasher is cheap.
#[derive(Clone)]
pub struct KeyMat {
    pub epoch: u8,
    inner: Sha256,
    outer: Sha256,
}

impl KeyMat {
    pub fn new(epoch: u8, secret: &[u8]) -> KeyMat {
        let mut k0 = [0u8; 64];
        if secret.len() > 64 {
            k0[..32].copy_from_slice(&sha256(secret));
        } else {
            k0[..secret.len()].copy_from_slice(secret);
        }
        let mut ipad = [0u8; 64];
        let mut opad = [0u8; 64];
        for i in 0..64 {
            ipad[i] = k0[i] ^ 0x36;
            opad[i] = k0[i] ^ 0x5c;
        }
        let mut inner = Sha256::new();
        inner.update(ipad);
        let mut outer = Sha256::new();
        outer.update(opad);
        KeyMat {
            epoch,
            inner,
            outer,
        }
    }

    /// A hasher for one label under one scope.
    pub fn hasher(&self, label: &[u8], scope: &[u8]) -> Result<Hasher, Error> {
        if scope.len() > 255 {
            return Err(Error::Value("scope longer than 255 bytes".into()));
        }
        let mut inner = self.inner.clone();
        inner.update(SPEC_LABEL.as_bytes());
        inner.update([0u8]);
        inner.update(label);
        inner.update([0u8]);
        inner.update([scope.len() as u8]);
        inner.update(scope);
        Ok(Hasher {
            epoch: self.epoch,
            inner,
            outer: self.outer.clone(),
        })
    }
}

pub struct Hasher {
    epoch: u8,
    inner: Sha256,
    outer: Sha256,
}

impl Hasher {
    pub fn id(&self, parts: &[&[u8]]) -> Id {
        let mut i = self.inner.clone();
        for p in parts {
            i.update(p);
        }
        let d = i.finalize();
        let mut o = self.outer.clone();
        o.update(d);
        let d2 = o.finalize();
        let mut id = [0u8; 17];
        id[0] = self.epoch;
        id[1..].copy_from_slice(&d2[..16]);
        id
    }
}

pub fn hex(b: &[u8]) -> String {
    const D: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(b.len() * 2);
    for x in b {
        s.push(D[(x >> 4) as usize] as char);
        s.push(D[(x & 15) as usize] as char);
    }
    s
}

// -------------------------------------------------------------------- ids

/// The ids of a request, as raw 17-byte ids (epoch byte and 16 MAC bytes).
#[derive(Debug, Clone)]
pub struct IdsOut {
    pub epoch: u8,
    pub head: Id,
    pub msgs: Vec<Id>,
    pub nodes: Vec<Id>,
    pub loose_head: Id,
    pub loose_msgs: Vec<Id>,
    pub loose_nodes: Vec<Id>,
    pub conv: Option<Id>,
    pub sys: Id,
    pub tools: Id,
    pub loose_sys: Id,
    pub loose_tools: Id,
    /// Component ids (decision 0006): one per tool, in the order of `tools`.
    pub tool_ids: Vec<Id>,
    pub loose_tool_ids: Vec<Id>,
    /// One list per head message, one id per part (one per Anthropic `system` block).
    pub sys_parts: Vec<Vec<Id>>,
    /// Follows the loose form, which drops parts that loosen to nothing.
    pub loose_sys_parts: Vec<Vec<Id>>,
}

/// The ids as lowercase hex text (34 characters each).
#[derive(Debug, Clone)]
pub struct IdsHex {
    pub epoch: u8,
    pub head: String,
    pub msgs: Vec<String>,
    pub nodes: Vec<String>,
    pub loose_head: String,
    pub loose_msgs: Vec<String>,
    pub loose_nodes: Vec<String>,
    pub conv: Option<String>,
    pub sys: String,
    pub tools: String,
    pub loose_sys: String,
    pub loose_tools: String,
    pub tool_ids: Vec<String>,
    pub loose_tool_ids: Vec<String>,
    pub sys_parts: Vec<Vec<String>>,
    pub loose_sys_parts: Vec<Vec<String>>,
}

impl IdsOut {
    pub fn to_hex(&self) -> IdsHex {
        let hs = |v: &[Id]| v.iter().map(|x| hex(x)).collect::<Vec<_>>();
        IdsHex {
            epoch: self.epoch,
            head: hex(&self.head),
            msgs: hs(&self.msgs),
            nodes: hs(&self.nodes),
            loose_head: hex(&self.loose_head),
            loose_msgs: hs(&self.loose_msgs),
            loose_nodes: hs(&self.loose_nodes),
            conv: self.conv.as_ref().map(|x| hex(x)),
            sys: hex(&self.sys),
            tools: hex(&self.tools),
            loose_sys: hex(&self.loose_sys),
            loose_tools: hex(&self.loose_tools),
            tool_ids: hs(&self.tool_ids),
            loose_tool_ids: hs(&self.loose_tool_ids),
            sys_parts: self.sys_parts.iter().map(|x| hs(x)).collect(),
            loose_sys_parts: self.loose_sys_parts.iter().map(|x| hs(x)).collect(),
        }
    }
}

/// 34 lowercase hex characters of an id, on the stack.
pub fn hex_id(id: &Id) -> [u8; 34] {
    const D: &[u8; 16] = b"0123456789abcdef";
    let mut out = [0u8; 34];
    for (i, x) in id.iter().enumerate() {
        out[i * 2] = D[(x >> 4) as usize];
        out[i * 2 + 1] = D[(x & 15) as usize];
    }
    out
}

/// The first half of `ids`: everything that needs only the encoded canonical
/// form, plus the cache lookups. It says what the second half still needs from
/// the canonical values: the head (when its entry is not cached) and the
/// messages whose loose id is not cached.
pub struct Pending {
    key: KeyMat,
    scope: Vec<u8>,
    profile: Arc<Profile>,
    cache: Option<IdCache>,
    stateful: bool,
    head: Id,
    msgs: Vec<Id>,
    nodes: Vec<Id>,
    head_hit: Option<CVal>,
    msg_hits: Vec<Option<CVal>>,
    node_hits: Vec<Option<CVal>>,
}

fn ck_key(ck: &[u8], tag: &[u8], id: &Id) -> CKey {
    let mut k = CKey::new();
    k.extend_from_slice(ck);
    k.extend_from_slice(tag);
    k.extend_from_slice(id);
    k
}

impl Pending {
    pub fn begin(
        key: KeyMat,
        scope: &[u8],
        profile: Arc<Profile>,
        cache: Option<IdCache>,
        head_enc: &[u8],
        msg_encs: &[&[u8]],
        stateful: bool,
    ) -> Result<Pending, Error> {
        let ck = profile.fingerprint;
        let h_msg = key.hasher(b"msg", scope)?;
        let h_node = key.hasher(b"node", scope)?;
        let head = key.hasher(b"head", scope)?.id(&[head_enc]);
        let mut msgs = Vec::with_capacity(msg_encs.len());
        let mut nodes = Vec::with_capacity(msg_encs.len());
        let mut prev = head;
        for enc in msg_encs {
            let mid = h_msg.id(&[enc]);
            prev = h_node.id(&[&prev, &mid]);
            msgs.push(mid);
            nodes.push(prev);
        }
        let n = msgs.len();
        let (mut head_hit, mut msg_hits, mut node_hits) = (None, vec![None; n], vec![None; n]);
        if let Some(c) = &cache {
            // one lock for every lookup: the head entry, each message, each loose node
            let mut keys: Vec<CKey> = Vec::with_capacity(1 + 2 * n);
            keys.push(ck_key(&ck, b"h", &head));
            keys.extend(msgs.iter().map(|m| ck_key(&ck, b"", m)));
            keys.extend(nodes.iter().map(|m| ck_key(&ck, b"", m)));
            let mut got = c.get_many(&keys).into_iter();
            head_hit = got.next().flatten();
            for h in msg_hits.iter_mut() {
                *h = got.next().flatten();
            }
            for h in node_hits.iter_mut() {
                *h = got.next().flatten();
            }
        }
        Ok(Pending {
            key,
            scope: scope.to_vec(),
            profile,
            cache,
            stateful,
            head,
            msgs,
            nodes,
            head_hit,
            msg_hits,
            node_hits,
        })
    }

    pub fn need_head(&self) -> bool {
        self.head_hit.is_none()
    }

    pub fn missing_msgs(&self) -> Vec<usize> {
        self.msg_hits
            .iter()
            .enumerate()
            .filter(|(_, h)| h.is_none())
            .map(|(i, _)| i)
            .collect()
    }

    /// Finish. `head`/`tools` are the exact head messages and tools, needed
    /// when `need_head()`. `missing[k]` is the canonical message `missing_msgs()[k]`.
    pub fn finish(self, head: Option<(&[V], &[V])>, missing: &[&V]) -> Result<IdsOut, Error> {
        let Pending {
            key,
            scope,
            profile,
            cache,
            stateful,
            head: head_id,
            msgs,
            nodes,
            head_hit,
            msg_hits,
            node_hits,
        } = self;
        let ck = profile.fingerprint;
        let lp = lp_label(&profile, b"");
        let lab = |s: &[u8]| -> Vec<u8> {
            let mut v = lp.clone();
            v.extend_from_slice(s);
            v
        };
        let h_lmsg = key.hasher(&lab(b"msg"), &scope)?;
        let h_lnode = key.hasher(&lab(b"node"), &scope)?;
        let mut puts: Vec<(CKey, CVal)> = Vec::new();

        let hit = match head_hit {
            Some(h) => h,
            None => {
                let (hv, tv) = head.ok_or_else(|| Error::Value("head values missing".into()))?;
                let (lh, lt) = loose_head(hv, tv, &profile)?;
                let mut b = CVal::new();
                b.extend_from_slice(
                    &key.hasher(&lab(b"head"), &scope)?
                        .id(&[&encode_head_payload(&lh, &lt)?]),
                );
                b.extend_from_slice(
                    &key.hasher(&lab(b"sys"), &scope)?
                        .id(&[&encode_map1("head", &lh)?]),
                );
                b.extend_from_slice(
                    &key.hasher(&lab(b"tools"), &scope)?
                        .id(&[&encode_map1("tools", &lt)?]),
                );
                b.extend_from_slice(&key.hasher(b"sys", &scope)?.id(&[&encode_map1("head", hv)?]));
                b.extend_from_slice(
                    &key.hasher(b"tools", &scope)?
                        .id(&[&encode_map1("tools", tv)?]),
                );
                components_into(&key, &scope, &lab, hv, tv, &lh, &lt, &mut b)?;
                puts.push((ck_key(&ck, b"h", &head_id), b.clone()));
                b
            }
        };
        if hit.len() < 85 {
            return Err(Error::Value("corrupt cache entry".into()));
        }
        let comp = split_components(&hit[85..])?;
        let part = |i: usize| -> Id {
            let mut id = [0u8; 17];
            id.copy_from_slice(&hit[i * 17..i * 17 + 17]);
            id
        };
        let (lhead, lsys, ltools, xsys, xtools) = (part(0), part(1), part(2), part(3), part(4));

        let mut lmsgs: Vec<Id> = Vec::with_capacity(msgs.len());
        let mut lnodes: Vec<Id> = Vec::with_capacity(msgs.len());
        let mut anchor: Option<Id> = None;
        let mut prev_l = lhead;
        let mut miss = 0;
        let loose_ids = loose_ids_parallel(missing, &profile, &h_lmsg);
        for (i, mid) in msgs.iter().enumerate() {
            let (lm, has_content): (Id, bool) = match &msg_hits[i] {
                Some(h) if h.len() == 18 => {
                    let mut x = [0u8; 17];
                    x.copy_from_slice(&h[..17]);
                    (x, h[17] == 1)
                }
                Some(_) => return Err(Error::Value("corrupt cache entry".into())),
                None => {
                    let r = loose_ids
                        .get(miss)
                        .ok_or_else(|| Error::Value("message values missing".into()))?;
                    miss += 1;
                    let (lmid, has) = r.clone()?;
                    let mut e = CVal::from_slice(&lmid);
                    e.push(has as u8);
                    puts.push((ck_key(&ck, b"", mid), e));
                    (lmid, has)
                }
            };
            lmsgs.push(lm);
            let ln: Id = match &node_hits[i] {
                Some(v) if v.len() == 17 => {
                    let mut x = [0u8; 17];
                    x.copy_from_slice(v);
                    x
                }
                _ => {
                    let x = h_lnode.id(&[&prev_l, &lm]);
                    puts.push((ck_key(&ck, b"", &nodes[i]), CVal::from_slice(&x)));
                    x
                }
            };
            lnodes.push(ln);
            prev_l = ln;
            if anchor.is_none() && has_content {
                anchor = Some(lm);
            }
        }
        if let Some(c) = &cache {
            if !puts.is_empty() {
                c.put_many(puts);
            }
        }

        let mut conv = None;
        let (nodes, lnodes) = if stateful {
            (Vec::new(), Vec::new())
        } else {
            if let Some(a) = anchor {
                conv = Some(key.hasher(&lab(b"conv"), &scope)?.id(&[&lsys, &a]));
            }
            (nodes, lnodes)
        };
        Ok(IdsOut {
            epoch: key.epoch,
            head: head_id,
            msgs,
            nodes,
            loose_head: lhead,
            loose_msgs: lmsgs,
            loose_nodes: lnodes,
            conv,
            sys: xsys,
            tools: xtools,
            loose_sys: lsys,
            loose_tools: ltools,
            tool_ids: comp.tool_ids,
            loose_tool_ids: comp.loose_tool_ids,
            sys_parts: comp.sys_parts,
            loose_sys_parts: comp.loose_sys_parts,
        })
    }
}

/// Component ids (decision 0006), appended to the head cache entry after its
/// five ids. The layout carries its own shape, because a cache hit has no head
/// values to read it from: `u32` tool count, the exact then the loose tool ids,
/// `u32` head message count, then per message a `u32` count and its exact part
/// ids, a `u32` count and its loose part ids. Counts are big-endian.
#[allow(clippy::too_many_arguments)]
fn components_into(
    key: &KeyMat,
    scope: &[u8],
    lab: &dyn Fn(&[u8]) -> Vec<u8>,
    hv: &[V],
    tv: &[V],
    lh: &[V],
    lt: &[V],
    out: &mut CVal,
) -> Result<(), Error> {
    let h_tool = key.hasher(b"tool", scope)?;
    let h_ltool = key.hasher(&lab(b"tool"), scope)?;
    let h_part = key.hasher(b"part", scope)?;
    let h_lpart = key.hasher(&lab(b"part"), scope)?;
    let count = |n: usize, out: &mut CVal| -> Result<(), Error> {
        let n = u32::try_from(n).map_err(|_| Error::Value("too many components".into()))?;
        out.extend_from_slice(&n.to_be_bytes());
        Ok(())
    };
    count(tv.len(), out)?;
    for t in tv {
        out.extend_from_slice(&h_tool.id(&[&encode_map_one("tool", t)?]));
    }
    for t in lt {
        out.extend_from_slice(&h_ltool.id(&[&encode_map_one("tool", t)?]));
    }
    if lh.len() != hv.len() {
        return Err(Error::Value("loose head length differs".into()));
    }
    count(hv.len(), out)?;
    for (m, lm) in hv.iter().zip(lh) {
        for (msg, h) in [(m, &h_part), (lm, &h_lpart)] {
            let parts = match msg.get("parts") {
                Some(V::List(p)) => p.as_slice(),
                _ => &[],
            };
            count(parts.len(), out)?;
            for p in parts {
                out.extend_from_slice(&h.id(&[&encode(&one_part(msg, p))?]));
            }
        }
    }
    Ok(())
}

/// A head message reduced to one of its parts: role and name kept.
fn one_part(m: &V, p: &V) -> V {
    match m {
        V::Map(entries) => V::Map(
            entries
                .iter()
                .map(|(k, v)| {
                    if k.eq_str("parts") {
                        (K::St("parts"), V::List(vec![p.clone()]))
                    } else {
                        (k.clone(), v.clone())
                    }
                })
                .collect(),
        ),
        other => other.clone(),
    }
}

struct Components {
    tool_ids: Vec<Id>,
    loose_tool_ids: Vec<Id>,
    sys_parts: Vec<Vec<Id>>,
    loose_sys_parts: Vec<Vec<Id>>,
}

fn split_components(b: &[u8]) -> Result<Components, Error> {
    let bad = || Error::Value("corrupt cache entry".into());
    let mut pos = 0usize;
    let count = |pos: &mut usize| -> Result<usize, Error> {
        let s = b.get(*pos..*pos + 4).ok_or_else(bad)?;
        *pos += 4;
        Ok(u32::from_be_bytes([s[0], s[1], s[2], s[3]]) as usize)
    };
    let take = |pos: &mut usize, n: usize| -> Result<Vec<Id>, Error> {
        let mut v = Vec::with_capacity(n);
        for _ in 0..n {
            let s = b.get(*pos..*pos + 17).ok_or_else(bad)?;
            let mut id = [0u8; 17];
            id.copy_from_slice(s);
            v.push(id);
            *pos += 17;
        }
        Ok(v)
    };
    let nt = count(&mut pos)?;
    let tool_ids = take(&mut pos, nt)?;
    let loose_tool_ids = take(&mut pos, nt)?;
    let nh = count(&mut pos)?;
    let (mut sys_parts, mut loose_sys_parts) = (Vec::new(), Vec::new());
    for _ in 0..nh {
        let n = count(&mut pos)?;
        sys_parts.push(take(&mut pos, n)?);
        let n = count(&mut pos)?;
        loose_sys_parts.push(take(&mut pos, n)?);
    }
    if pos != b.len() {
        return Err(bad());
    }
    Ok(Components {
        tool_ids,
        loose_tool_ids,
        sys_parts,
        loose_sys_parts,
    })
}

/// The loose ids of many messages, spread over threads when there are enough
/// of them to pay for it. Results are in input order.
fn loose_ids_parallel(missing: &[&V], p: &Profile, h: &Hasher) -> Vec<Result<(Id, bool), Error>> {
    let n = missing.len();
    let threads = if n < 96 {
        1
    } else {
        std::thread::available_parallelism()
            .map(|x| x.get())
            .unwrap_or(1)
            .min(4)
            .min(n / 48)
            .max(1)
    };
    let run = |chunk: &[&V]| -> Vec<Result<(Id, bool), Error>> {
        let mut scratch = Vec::new();
        chunk
            .iter()
            .map(|m| loose_message_id(m, p, h, &mut scratch))
            .collect()
    };
    if threads == 1 {
        return run(missing);
    }
    let per = n.div_ceil(threads);
    std::thread::scope(|sc| {
        let hs: Vec<_> = missing
            .chunks(per)
            .map(|c| sc.spawn(move || run(c)))
            .collect();
        let mut out = Vec::with_capacity(n);
        for h in hs {
            match h.join() {
                Ok(v) => out.extend(v),
                Err(e) => std::panic::resume_unwind(e),
            }
        }
        out
    })
}

/// The loose id of a message, and whether its loose form still has parts.
fn loose_message_id(
    m: &V,
    p: &Profile,
    h: &Hasher,
    scratch: &mut Vec<u8>,
) -> Result<(Id, bool), Error> {
    scratch.clear();
    let has = encode_loose_message(m, p, scratch)?;
    Ok((h.id(&[scratch.as_slice()]), has))
}

fn lp_label(p: &Profile, tail: &[u8]) -> Vec<u8> {
    let mut v = p.version.as_bytes().to_vec();
    v.push(b':');
    v.extend_from_slice(tail);
    v
}

/// All ids of a canonical form given as values (no Python in the loop).
pub fn ids_of(
    canon: &crate::model::Canon,
    key: &KeyMat,
    scope: &[u8],
    cache: Option<IdCache>,
    profile: Arc<Profile>,
) -> Result<IdsOut, Error> {
    let encs: Vec<&[u8]> = canon.msg_encs.iter().map(|v| v.as_slice()).collect();
    let p = Pending::begin(
        key.clone(),
        scope,
        profile,
        cache,
        &canon.head_enc,
        &encs,
        canon.stateful,
    )?;
    let missing: Vec<&V> = p
        .missing_msgs()
        .into_iter()
        .map(|i| &canon.messages[i])
        .collect();
    let head = if p.need_head() {
        Some((canon.head.as_slice(), canon.tools.as_slice()))
    } else {
        None
    };
    p.finish(head, &missing)
}

/// One message's id: exact, or loose under `profile`.
pub fn message_id(
    msg: &V,
    key: &KeyMat,
    scope: &[u8],
    profile: Option<&Profile>,
) -> Result<String, Error> {
    match profile {
        None => Ok(hex(&key.hasher(b"msg", scope)?.id(&[&encode(msg)?]))),
        Some(p) => {
            let h = key.hasher(&lp_label(p, b"msg"), scope)?;
            Ok(hex(&h.id(&[&encode(&loose_message(msg, p)?)?])))
        }
    }
}
