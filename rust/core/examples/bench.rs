//! Times the stages of canonicalize + ids on a JSON request body, with no
//! Python: `cargo run --release --example bench -- body.json`.

use std::sync::Arc;
use std::time::Instant;

use kvsig_core::loose::{loose_head, loose_message, Profile};
use kvsig_core::{ids_of, json, IdCache, KeyMat, Pending};

fn main() {
    let path = std::env::args().nth(1).expect("body.json");
    let bytes = std::fs::read(path).unwrap();
    let body = json::parse(&bytes).expect("valid JSON");
    let profile = Arc::new(Profile::loose_v1());
    let key = KeyMat::new(1, &(0..32).collect::<Vec<u8>>());
    let n = 300;
    let mut t_canon = 0.0;
    let mut t_ids = 0.0;
    let mut t_loose = 0.0;
    let mut t_text = 0.0;
    let mut t_raw_canon = 0.0;
    let mut t_begin = 0.0;
    let mut t_raw = 0.0;
    for _ in 0..n {
        let t = Instant::now();
        let mut b = kvsig_core::model::Budget::new(2 << 20);
        let raw = kvsig_core::dialects::chat::canonicalize(&body, &mut b)
            .unwrap()
            .unwrap();
        t_raw_canon += t.elapsed().as_secs_f64();
        let t = Instant::now();
        let c = kvsig_core::model::finish(raw, 2 << 20).unwrap().unwrap();
        t_canon += t.elapsed().as_secs_f64();
        let t = Instant::now();
        let _ = loose_head(&c.head, &c.tools, &profile).unwrap();
        for m in &c.messages {
            let _ = loose_message(m, &profile).unwrap();
        }
        t_loose += t.elapsed().as_secs_f64();
        let t = Instant::now();
        let mut tot = 0usize;
        fn walk(v: &kvsig_core::V, p: &Profile, tot: &mut usize) {
            match v {
                kvsig_core::V::Map(m) => {
                    if let Some(kvsig_core::V::Str(t)) = v.get("v") {
                        *tot += kvsig_core::loose::loose_text_bytes(t, p).len();
                    }
                    for (_, x) in m {
                        walk(x, p, tot);
                    }
                }
                kvsig_core::V::List(l) => {
                    for x in l {
                        walk(x, p, tot);
                    }
                }
                _ => {}
            }
        }
        for m in &c.messages {
            walk(m, &profile, &mut tot);
        }
        t_text += t.elapsed().as_secs_f64();
        let _ = tot;
        let t = Instant::now();
        let encs: Vec<&[u8]> = c.msg_encs.iter().map(|v| v.as_slice()).collect();
        let p = Pending::begin(
            key.clone(),
            b"",
            profile.clone(),
            None,
            &c.head_enc,
            &encs,
            false,
        )
        .unwrap();
        t_begin += t.elapsed().as_secs_f64();
        let _ = p;
        let t = Instant::now();
        let mut h = <sha2::Sha256 as sha2::Digest>::new();
        for e in &encs {
            sha2::Digest::update(&mut h, e);
        }
        let _ = sha2::Digest::finalize(h);
        t_raw += t.elapsed().as_secs_f64();
        let t = Instant::now();
        let _ = ids_of(&c, &key, b"", Some(IdCache::new(65536)), profile.clone()).unwrap();
        t_ids += t.elapsed().as_secs_f64();
    }
    let us = |x: f64| x / n as f64 * 1e6;
    println!(
        "dialect canonicalize (no encode) {:.0} us; finish/encode {:.0} us",
        us(t_raw_canon),
        us(t_canon)
    );
    println!("loose_text over all texts {:.0} us", us(t_text));
    println!(
        "begin (exact hashing, no cache) {:.0} us; raw sha256 over all msgs {:.0} us",
        us(t_begin),
        us(t_raw)
    );
    println!(
        "canonicalize {:.0} us, loose only {:.0} us, ids_of cold (incl. loose) {:.0} us",
        us(t_canon),
        us(t_loose),
        us(t_ids)
    );
}
