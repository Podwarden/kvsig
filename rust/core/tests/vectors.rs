//! Runs every vector of vectors/v1 against the Rust core, with no Python.

use std::path::PathBuf;
use std::sync::Arc;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use kvsig_core::cbor::encode_form;
use kvsig_core::json::{self, Json, Obj};
use kvsig_core::loose::{loose_head, loose_message, Profile};
use kvsig_core::{canonicalize, canonicalize_reply, ids_of, message_id, Dialect, KeyMat, Text, V};
use serde_json::Value;

fn to_json(v: &Value) -> Json {
    match v {
        Value::Null => Json::Null,
        Value::Bool(b) => Json::Bool(*b),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Json::Int(i)
            } else {
                Json::Float(n.as_f64().unwrap_or(f64::INFINITY))
            }
        }
        Value::String(s) => Json::Str(Text::from(s.as_str())),
        Value::Array(a) => Json::Arr(a.iter().map(to_json).collect()),
        Value::Object(o) => Json::Obj(Obj {
            entries: o
                .iter()
                .map(|(k, v)| (Text::from(k.as_str()), to_json(v)))
                .collect(),
            bad_key: false,
        }),
    }
}

fn read(p: &std::path::Path) -> Value {
    let text = std::fs::read_to_string(p).unwrap();
    let mut de = serde_json::Deserializer::from_str(&text);
    de.disable_recursion_limit();
    serde::Deserialize::deserialize(&mut de).unwrap()
}

fn root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../vectors/v1")
}

fn body(v: &Value) -> Json {
    match v.get("input_raw_b64").and_then(|x| x.as_str()) {
        Some(raw) => {
            let bytes = STANDARD.decode(raw).unwrap();
            json::parse(&bytes).expect("raw vector body parses")
        }
        None => to_json(&v["input"]),
    }
}

fn b64(b: &[u8]) -> String {
    STANDARD.encode(b)
}

fn loose_form(c: &kvsig_core::Canon, p: &Profile) -> Vec<u8> {
    let (h, t) = loose_head(&c.head, &c.tools, p).unwrap();
    let m: Vec<V> = c
        .messages
        .iter()
        .map(|m| loose_message(m, p).unwrap())
        .collect();
    encode_form(&h, &t, &m).unwrap()
}

#[test]
fn all_vectors() {
    let man: Value = read(&root().join("manifest.json"));
    let keys = man["keys"].as_array().unwrap().clone();
    let profile = Arc::new(Profile::loose_v1());
    let mut n = 0;
    let mut failures: Vec<String> = Vec::new();
    for f in man["files"].as_array().unwrap() {
        let path = f["path"].as_str().unwrap();
        let v: Value = read(&root().join(path));
        let id = v["id"].as_str().unwrap().to_string();
        let d = Dialect::parse(v["dialect"].as_str().unwrap()).unwrap();
        let max = v["options"]["max_bytes"].as_u64().unwrap_or(2 << 20);
        let exp = &v["expect"];
        let scope = STANDARD
            .decode(v["scope"]["scope_b64"].as_str().unwrap_or(""))
            .unwrap();
        let canon = canonicalize(d, &body(&v), max).unwrap();
        n += 1;
        if exp["none"].as_bool().unwrap_or(false) {
            if canon.is_some() {
                failures.push(format!("{id}: expected no ids"));
            }
            continue;
        }
        let Some(c) = canon else {
            failures.push(format!("{id}: got no ids"));
            continue;
        };
        let got = encode_form(&c.head, &c.tools, &c.messages).unwrap();
        if b64(&got) != exp["canonical_bytes_b64"].as_str().unwrap() {
            failures.push(format!("{id}: canonical bytes differ"));
            continue;
        }
        if c.stateful != exp["stateful"].as_bool().unwrap() {
            failures.push(format!("{id}: stateful differs"));
        }
        if b64(&loose_form(&c, &profile)) != exp["loose_bytes_b64"].as_str().unwrap() {
            failures.push(format!("{id}: loose bytes differ"));
            continue;
        }
        for k in &keys {
            let epoch = k["epoch"].as_u64().unwrap();
            let secret = STANDARD.decode(k["key_b64"].as_str().unwrap()).unwrap();
            let km = KeyMat::new(epoch as u8, &secret);
            let out = ids_of(&c, &km, &scope, None, profile.clone())
                .unwrap()
                .to_hex();
            let want = &exp["keys"][epoch.to_string()];
            let list = |x: &[String]| serde_json::json!(x);
            let checks = [
                ("head", serde_json::json!(out.head)),
                ("sys", serde_json::json!(out.sys)),
                ("tools", serde_json::json!(out.tools)),
                ("msgs", list(&out.msgs)),
                ("nodes", list(&out.nodes)),
                ("loose_head", serde_json::json!(out.loose_head)),
                ("loose_sys", serde_json::json!(out.loose_sys)),
                ("loose_tools", serde_json::json!(out.loose_tools)),
                ("loose_msgs", list(&out.loose_msgs)),
                ("loose_nodes", list(&out.loose_nodes)),
                ("conv", serde_json::json!(out.conv)),
            ];
            for (name, got) in checks {
                if got != want[name] {
                    failures.push(format!(
                        "{id}: epoch {epoch} {name}: got {got}, want {}",
                        want[name]
                    ));
                }
            }
        }
        if let Some(rp) = v.get("reply").filter(|r| !r.is_null()) {
            let mut resp = to_json(&rp["response"]);
            if d == Dialect::OpenaiChat {
                resp = resp.field("choices").clone();
                resp = match resp {
                    Json::Arr(a) => a[0].field("message").clone(),
                    _ => Json::Null,
                };
            }
            let m = canonicalize_reply(d, &resp, max)
                .unwrap()
                .expect("reply canonicalises");
            if b64(&kvsig_core::encode(&m).unwrap()) != rp["canonical_bytes_b64"].as_str().unwrap()
            {
                failures.push(format!("{id}: reply canonical bytes differ"));
                continue;
            }
            for k in &keys {
                let epoch = k["epoch"].as_u64().unwrap();
                let secret = STANDARD.decode(k["key_b64"].as_str().unwrap()).unwrap();
                let km = KeyMat::new(epoch as u8, &secret);
                let want = &rp["keys"][epoch.to_string()];
                if message_id(&m, &km, &scope, None).unwrap() != want["msg"].as_str().unwrap() {
                    failures.push(format!("{id}: reply msg id differs"));
                }
                if message_id(&m, &km, &scope, Some(&profile)).unwrap()
                    != want["loose_msg"].as_str().unwrap()
                {
                    failures.push(format!("{id}: reply loose msg id differs"));
                }
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} vectors failed:\n{}",
        failures.len(),
        n,
        failures.join("\n")
    );
    assert_eq!(n, 232);
}
