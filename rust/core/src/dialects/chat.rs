//! OpenAI Chat Completions request and response bodies to the canonical form.

use std::collections::HashMap;

use crate::cbor::V;
use crate::json::{Json, Obj};
use crate::model::*;
use crate::text::Text;
use crate::Error;

pub type Seen = HashMap<Vec<u8>, i64>;

const TEXT_TYPES: [&str; 3] = ["text", "input_text", "output_text"];

fn is_text_type(t: &Json) -> bool {
    TEXT_TYPES.iter().any(|x| t.is_str(x))
}

fn nonempty_str(j: &Json) -> Option<&Text> {
    match j {
        Json::Str(t) if !t.is_empty() => Some(t),
        _ => None,
    }
}

fn file(p: &Json, budget: &mut Budget) -> Result<V, Error> {
    if let f @ Json::Obj(_) = p.field("file") {
        if let Some(data) = nonempty_str(f.field("file_data")) {
            if data.as_bytes().starts_with(b"data:") {
                return Ok(media_from_url(f.field("file_data")));
            }
            return match b64decode(data) {
                Some(d) => Ok(media_bytes(&d, &Text::default())),
                None => opaque(p, budget, None),
            };
        }
        if let Some(fid) = nonempty_str(f.field("file_id")) {
            return Ok(media_ref(fid, "file_id", &Text::default()));
        }
    }
    opaque(p, budget, None)
}

pub fn content_parts(content: &Json, budget: &mut Budget) -> Result<Vec<V>, Error> {
    let mut out = Vec::new();
    match content {
        Json::Null => return Ok(out),
        Json::Str(s) => {
            out.extend(text_part(s, budget)?);
            return Ok(out);
        }
        Json::Arr(_) => {}
        _ => {
            out.push(opaque(content, budget, Some("content"))?);
            return Ok(out);
        }
    }
    let Json::Arr(items) = content else {
        return Ok(out);
    };
    for p in items {
        if let Json::Str(s) = p {
            out.extend(text_part(s, budget)?);
            continue;
        }
        if !p.is_obj() {
            out.push(opaque(p, budget, Some("part"))?);
            continue;
        }
        let t = p.field("type");
        if is_text_type(t) || (!p.has("type") && matches!(p.field("text"), Json::Str(_))) {
            let empty = Text::default();
            let v = match p.field("text") {
                Json::Str(s) => s,
                _ => &empty,
            };
            out.extend(text_part(v, budget)?);
        } else if t.is_str("image_url") {
            let iu = p.field("image_url");
            out.push(media_from_url(if iu.is_obj() {
                iu.field("url")
            } else {
                iu
            }));
        } else if t.is_str("video_url") {
            let vu = p.field("video_url");
            out.push(media_from_url(if vu.is_obj() {
                vu.field("url")
            } else {
                vu
            }));
        } else if t.is_str("input_audio") && p.field("input_audio").is_obj() {
            let a = p.field("input_audio");
            let fmt = a.field("format");
            let data = a.field("data");
            let decoded = if !data.truthy() {
                Some(Vec::new())
            } else if let Json::Str(s) = data {
                b64decode(s)
            } else {
                None
            };
            match decoded {
                Some(d) => {
                    let mime = match nonempty_str(fmt) {
                        Some(f) => Text::concat(&[&Text::from("audio/"), f]),
                        None => Text::default(),
                    };
                    out.push(media_bytes(&d, &mime));
                }
                None => out.push(opaque(p, budget, None)?),
            }
        } else if t.is_str("file") {
            out.push(file(p, budget)?);
        } else if t.is_str("input_image") {
            let url = p.field("image_url");
            let fid = p.field("file_id");
            if nonempty_str(url).is_some() {
                out.push(media_from_url(url));
            } else if let Some(f) = nonempty_str(fid) {
                out.push(media_ref(f, "file_id", &Text::default()));
            } else {
                out.push(opaque(p, budget, None)?);
            }
        } else {
            out.push(opaque(p, budget, None)?);
        }
    }
    Ok(out)
}

fn call(name: &Json, a: Args, refi: i64, budget: &mut Budget) -> Result<V, Error> {
    let empty = Text::default();
    let name = match name {
        Json::Str(t) => t,
        _ => &empty,
    };
    budget.charge_text(name)?;
    let (k, v) = args_entry(a);
    Ok(map(vec![
        ("t", V::s("tool_call")),
        ("name", text_v(name)),
        (k, v),
        ("ref", V::Int(refi as i128)),
    ]))
}

fn tool_call(c: &Json, refi: i64, budget: &mut Budget) -> Result<V, Error> {
    if !c.is_obj() {
        return opaque(c, budget, Some("tool_call"));
    }
    let f = c.field("function");
    if f.is_obj() {
        let a = tool_args(f.field("arguments"), budget)?;
        return call(f.field("name"), a, refi, budget);
    }
    let custom = c.field("custom");
    if custom.is_obj() {
        let raw = match custom.field("input") {
            Json::Str(t) => t.clone(),
            _ => Text::default(),
        };
        budget.charge_text(&raw)?;
        return call(custom.field("name"), Args::Raw(raw), refi, budget);
    }
    opaque(c, budget, Some("tool_call"))
}

pub fn message_v(m: &Json, seen: &mut Seen, budget: &mut Budget) -> Result<V, Error> {
    if !m.is_obj() {
        let o = opaque(m, budget, Some("message"))?;
        return Ok(message(Text::default(), None, vec![o]));
    }
    let role = match m.field("role") {
        Json::Str(t) => t.clone(),
        _ => Text::default(),
    };
    budget.charge_text(&role)?;
    let mut name = None;
    if let Some(n) = nonempty_str(m.field("name")) {
        budget.charge_text(n)?;
        name = Some(n.clone());
    }
    if role.eq_str("tool") || role.eq_str("function") {
        let mut refi: i64 = -1;
        if role.eq_str("tool") {
            if let Json::Str(cid) = m.field("tool_call_id") {
                refi = seen.get(cid.as_bytes()).copied().unwrap_or(-1);
            }
        }
        let parts = content_parts(m.field("content"), budget)?;
        let result = map(vec![
            ("t", V::s("tool_result")),
            ("ref", V::Int(refi as i128)),
            ("parts", V::List(parts)),
        ]);
        return Ok(message(role, name, vec![result]));
    }
    let assistant = role.eq_str("assistant");
    let mut parts: Vec<V> = Vec::new();
    if assistant {
        for key in ["reasoning_content", "reasoning"] {
            if let Some(r) = nonempty_str(m.field(key)) {
                budget.charge_text(r)?;
                parts.push(map(vec![("t", V::s("reasoning")), ("v", text_v(r))]));
                break;
            }
        }
    }
    parts.extend(content_parts(m.field("content"), budget)?);
    if assistant {
        let refusal = m.field("refusal");
        if !refusal.is_null() {
            parts.push(opaque_wrapped("refusal", refusal, budget, "refusal")?);
        }
        let audio = m.field("audio");
        if !audio.is_null() {
            parts.push(opaque(audio, budget, Some("audio"))?);
        }
        let mut index: i64 = 0;
        if let Json::Arr(calls) = m.field("tool_calls") {
            for c in calls {
                parts.push(tool_call(c, index, budget)?);
                if let Json::Str(id) = c.field("id") {
                    seen.insert(id.as_bytes().to_vec(), index);
                }
                index += 1;
            }
        }
        let fc = m.field("function_call");
        if !fc.is_null() {
            if fc.is_obj() {
                let a = tool_args(fc.field("arguments"), budget)?;
                parts.push(call(fc.field("name"), a, index, budget)?);
            } else {
                parts.push(opaque(fc, budget, Some("function_call"))?);
            }
        }
    }
    Ok(message(role, name, parts))
}

fn tool(t: &Json, budget: &mut Budget) -> Result<V, Error> {
    let f = if t.is_obj() && t.field("type").is_str("function") {
        t.field("function")
    } else {
        &Json::Null
    };
    if f.is_obj() {
        let empty = Text::default();
        let name = match f.field("name") {
            Json::Str(s) => s,
            _ => &empty,
        };
        let desc = match f.field("description") {
            Json::Str(s) => s,
            _ => &empty,
        };
        budget.charge(name.py_len() + desc.py_len())?;
        let schema = json_text(f.field("parameters"), budget)?;
        return Ok(map(vec![
            ("name", text_v(name)),
            ("desc", text_v(desc)),
            ("schema", V::Str(Text::S(schema))),
        ]));
    }
    let t_type = match t.field("type") {
        Json::Str(s) if t.is_obj() => s.clone(),
        _ => Text::default(),
    };
    Ok(map(vec![
        ("type", V::Str(t_type)),
        ("def", V::Str(Text::S(json_text(t, budget)?))),
    ]))
}

pub fn canonicalize(body: &Json, budget: &mut Budget) -> Result<Option<RawCanon>, Error> {
    let Json::Arr(msgs_in) = body.field("messages") else {
        return Ok(None);
    };
    let mut tools = Vec::new();
    match body.field("tools") {
        Json::Arr(a) => {
            for t in a {
                tools.push(tool(t, budget)?);
            }
        }
        _ => {
            if let Json::Arr(legacy) = body.field("functions") {
                for f in legacy {
                    let wrapped = Json::Obj(Obj {
                        entries: vec![
                            (Text::from("type"), Json::Str(Text::from("function"))),
                            (Text::from("function"), f.clone()),
                        ],
                        bad_key: false,
                    });
                    tools.push(tool(&wrapped, budget)?);
                }
            }
        }
    }
    let mut head = Vec::new();
    let mut body_msgs = Vec::with_capacity(msgs_in.len());
    let mut seen = Seen::new();
    for m in msgs_in {
        let c = message_v(m, &mut seen, budget)?;
        let is_head_role = match c.get("role") {
            Some(V::Str(t)) => HEAD_ROLES.iter().any(|r| t.eq_str(r)),
            _ => false,
        };
        if body_msgs.is_empty() && is_head_role {
            head.push(c);
        } else {
            body_msgs.push(c);
        }
    }
    Ok(Some(RawCanon {
        head,
        tools,
        messages: body_msgs,
        stateful: false,
    }))
}

pub fn reply(m: &Json, budget: &mut Budget) -> Result<V, Error> {
    message_v(m, &mut Seen::new(), budget)
}
