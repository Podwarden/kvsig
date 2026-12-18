//! Anthropic Messages request and response bodies to the canonical form.

use crate::cbor::V;
use crate::dialects::chat::Seen;
use crate::json::Json;
use crate::model::*;
use crate::text::Text;
use crate::Error;

fn source(block: &Json, budget: &mut Budget) -> Result<V, Error> {
    let src = block.field("source");
    if !src.is_obj() {
        return opaque(block, budget, None);
    }
    let kind = src.field("type");
    let mime = match src.field("media_type") {
        Json::Str(t) => t.clone(),
        _ => Text::default(),
    };
    if kind.is_str("base64") {
        return match src.field("data") {
            Json::Str(d) => match b64decode(d) {
                Some(bytes) => Ok(media_bytes(&bytes, &mime)),
                None => opaque(block, budget, None),
            },
            _ => opaque(block, budget, None),
        };
    }
    if kind.is_str("text") {
        if let Json::Str(d) = src.field("data") {
            // Lone surrogates are repaired before hashing (Section 5.2, issue #35).
            return Ok(media_bytes(&d.scalar_bytes(), &mime));
        }
    }
    if kind.is_str("url") {
        if let Json::Str(u) = src.field("url") {
            return Ok(media_ref(u, "url", &Text::default()));
        }
    }
    if kind.is_str("file") {
        if let Json::Str(u) = src.field("file_id") {
            return Ok(media_ref(u, "file_id", &Text::default()));
        }
    }
    opaque(block, budget, None)
}

/// A user or tool-result block other than `tool_result`. `None` is an empty
/// text, which is dropped.
fn content_block(b: &Json, budget: &mut Budget) -> Result<Option<V>, Error> {
    if let Json::Str(s) = b {
        return text_part(s, budget);
    }
    if !b.is_obj() {
        return Ok(Some(opaque(b, budget, Some("block"))?));
    }
    let t = b.field("type");
    if t.is_str("text") {
        let empty = Text::default();
        let v = match b.field("text") {
            Json::Str(s) => s,
            _ => &empty,
        };
        return text_part(v, budget);
    }
    if t.is_str("image") {
        return Ok(Some(source(b, budget)?));
    }
    if t.is_str("document") && !(b.has("title") || b.has("context")) {
        return Ok(Some(source(b, budget)?));
    }
    Ok(Some(opaque(b, budget, None)?))
}

fn blocks(content: &Json, budget: &mut Budget) -> Result<Vec<V>, Error> {
    match content {
        Json::Null => Ok(Vec::new()),
        Json::Str(s) => Ok(text_part(s, budget)?.into_iter().collect()),
        Json::Arr(items) => {
            let mut out = Vec::new();
            for b in items {
                out.extend(content_block(b, budget)?);
            }
            Ok(out)
        }
        _ => Ok(vec![opaque(content, budget, Some("content"))?]),
    }
}

fn user_turn(
    role: &Text,
    content: &Json,
    seen: &Seen,
    budget: &mut Budget,
) -> Result<Vec<V>, Error> {
    let Json::Arr(items) = content else {
        return Ok(vec![message_plain(role, blocks(content, budget)?)]);
    };
    let mut out: Vec<V> = Vec::new();
    let mut pending: Vec<V> = Vec::new();
    let mut pending_open = false;
    for b in items {
        if b.is_obj() && b.field("type").is_str("tool_result") {
            if pending_open {
                out.push(message_plain(role, std::mem::take(&mut pending)));
                pending_open = false;
            }
            let refi: i64 = match b.field("tool_use_id") {
                Json::Str(t) => seen.get(t.as_bytes()).copied().unwrap_or(-1),
                _ => -1,
            };
            let mut result = vec![
                ("t", V::s("tool_result")),
                ("ref", V::Int(refi as i128)),
                ("parts", V::List(blocks(b.field("content"), budget)?)),
            ];
            if matches!(b.field("is_error"), Json::Bool(true)) {
                result.push(("error", V::Bool(true)));
            }
            out.push(message(Text::from("tool"), None, vec![map(result)]));
        } else {
            pending_open = true;
            if let Some(p) = content_block(b, budget)? {
                pending.push(p);
            }
        }
    }
    if pending_open {
        out.push(message_plain(role, pending));
    }
    if out.is_empty() {
        out.push(message_plain(role, Vec::new()));
    }
    Ok(out)
}

fn message_plain(role: &Text, parts: Vec<V>) -> V {
    message(role.clone(), None, parts)
}

fn assistant_turn(
    role: &Text,
    content: &Json,
    seen: &mut Seen,
    budget: &mut Budget,
) -> Result<V, Error> {
    let Json::Arr(items) = content else {
        return Ok(message_plain(role, blocks(content, budget)?));
    };
    let mut parts: Vec<V> = Vec::new();
    let mut index: i64 = 0;
    for b in items {
        if !b.is_obj() {
            parts.push(opaque(b, budget, Some("block"))?);
            continue;
        }
        let t = b.field("type");
        if t.is_str("thinking") {
            if let Json::Str(v) = b.field("thinking") {
                if !v.is_empty() {
                    budget.charge_text(v)?;
                    parts.push(map(vec![("t", V::s("reasoning")), ("v", text_v(v))]));
                }
            }
        } else if t.is_str("text") {
            let empty = Text::default();
            let v = match b.field("text") {
                Json::Str(s) => s,
                _ => &empty,
            };
            parts.extend(text_part(v, budget)?);
        } else if t.is_str("tool_use") {
            let empty = Text::default();
            let name = match b.field("name") {
                Json::Str(s) => s,
                _ => &empty,
            };
            budget.charge_text(name)?;
            let args = json_text(b.field("input"), budget)?;
            parts.push(map(vec![
                ("t", V::s("tool_call")),
                ("name", text_v(name)),
                ("args", V::Str(Text::S(args))),
                ("ref", V::Int(index as i128)),
            ]));
            if let Json::Str(id) = b.field("id") {
                seen.insert(id.as_bytes().to_vec(), index);
            }
            index += 1;
        } else {
            parts.push(opaque(b, budget, None)?);
        }
    }
    Ok(message_plain(role, parts))
}

fn messages(m: &Json, seen: &mut Seen, budget: &mut Budget) -> Result<Vec<V>, Error> {
    if !m.is_obj() {
        let o = opaque(m, budget, Some("message"))?;
        return Ok(vec![message(Text::default(), None, vec![o])]);
    }
    let role = match m.field("role") {
        Json::Str(t) => t.clone(),
        _ => Text::default(),
    };
    budget.charge_text(&role)?;
    if role.eq_str("assistant") {
        return Ok(vec![assistant_turn(
            &role,
            m.field("content"),
            seen,
            budget,
        )?]);
    }
    user_turn(&role, m.field("content"), seen, budget)
}

fn system(s: &Json, budget: &mut Budget) -> Result<Vec<V>, Error> {
    let empty = match s {
        Json::Null => true,
        Json::Str(t) => t.is_empty(),
        Json::Arr(a) => a.is_empty(),
        _ => false,
    };
    if empty {
        return Ok(Vec::new());
    }
    Ok(vec![message(
        Text::from("system"),
        None,
        blocks(s, budget)?,
    )])
}

fn tool(t: &Json, budget: &mut Budget) -> Result<V, Error> {
    if t.is_obj() {
        let ty = t.field("type");
        // A type member that is present is a type, even when null (#32).
        if !has_type(t) || ty.is_str("custom") {
            if let Json::Str(name) = t.field("name") {
                let empty = Text::default();
                let desc = match t.field("description") {
                    Json::Str(s) => s,
                    _ => &empty,
                };
                budget.charge(name.py_len() + desc.py_len())?;
                let schema = json_text(t.field("input_schema"), budget)?;
                return Ok(map(vec![
                    ("name", text_v(name)),
                    ("desc", text_v(desc)),
                    ("schema", V::Str(Text::S(schema))),
                ]));
            }
        }
    }
    let t_type = match t.field("type") {
        Json::Str(s) if t.is_obj() => s.clone(),
        _ => Text::default(),
    };
    let def = without_cache_control_text(t)?;
    budget.charge(def.chars().count())?;
    Ok(map(vec![
        ("type", V::Str(t_type)),
        ("def", V::Str(Text::S(def))),
    ]))
}

pub fn canonicalize(body: &Json, budget: &mut Budget) -> Result<Option<RawCanon>, Error> {
    let Json::Arr(msgs_in) = body.field("messages") else {
        return Ok(None);
    };
    let mut tools = Vec::new();
    if let Json::Arr(a) = body.field("tools") {
        for t in a {
            tools.push(tool(t, budget)?);
        }
    }
    let mut head = system(body.field("system"), budget)?;
    let mut body_msgs: Vec<V> = Vec::with_capacity(msgs_in.len());
    let mut seen = Seen::new();
    for m in msgs_in {
        for c in messages(m, &mut seen, budget)? {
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
    }
    Ok(Some(RawCanon {
        head,
        tools,
        messages: body_msgs,
        stateful: false,
    }))
}

pub fn reply(m: &Json, budget: &mut Budget) -> Result<V, Error> {
    let role = match m.field("role") {
        Json::Str(t) => t.clone(),
        _ => Text::from("assistant"),
    };
    assistant_turn(&role, m.field("content"), &mut Seen::new(), budget)
}
