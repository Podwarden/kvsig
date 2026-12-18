//! OpenAI Responses request and response bodies to the canonical form.

use crate::cbor::V;
use crate::dialects::chat::Seen;
use crate::json::{Json, Obj};
use crate::model::*;
use crate::text::Text;
use crate::Error;

const TEXT_TYPES: [&str; 3] = ["input_text", "output_text", "text"];
const ASSISTANT_SIDE: [&str; 3] = ["reasoning", "function_call", "custom_tool_call"];
const SERVER_ITEMS: [&str; 9] = [
    "web_search_call",
    "file_search_call",
    "computer_call",
    "code_interpreter_call",
    "image_generation_call",
    "local_shell_call",
    "mcp_call",
    "mcp_list_tools",
    "mcp_approval_request",
];
const OUTPUTS: [&str; 2] = ["function_call_output", "custom_tool_call_output"];

fn in_set(t: &Json, set: &[&str]) -> bool {
    set.iter().any(|x| t.is_str(x))
}

fn nonempty_str(j: &Json) -> Option<&Text> {
    match j {
        Json::Str(t) if !t.is_empty() => Some(t),
        _ => None,
    }
}

fn file(p: &Json, budget: &mut Budget) -> Result<V, Error> {
    if let Some(data) = nonempty_str(p.field("file_data")) {
        if data.as_bytes().starts_with(b"data:") {
            return Ok(media_from_url(p.field("file_data")));
        }
        return match b64decode(data) {
            Some(d) => Ok(media_bytes(&d, &Text::default())),
            None => opaque(p, budget, None),
        };
    }
    for (key, src) in [("file_id", "file_id"), ("file_url", "url")] {
        if let Some(v) = nonempty_str(p.field(key)) {
            return Ok(media_ref(v, src, &Text::default()));
        }
    }
    opaque(p, budget, None)
}

fn content(c: &Json, budget: &mut Budget) -> Result<Vec<V>, Error> {
    match c {
        Json::Null => return Ok(Vec::new()),
        Json::Str(s) => return Ok(text_part(s, budget)?.into_iter().collect()),
        Json::Arr(_) => {}
        _ => return Ok(vec![opaque(c, budget, Some("content"))?]),
    }
    let Json::Arr(items) = c else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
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
        if in_set(t, &TEXT_TYPES) {
            let empty = Text::default();
            let v = match p.field("text") {
                Json::Str(s) => s,
                _ => &empty,
            };
            out.extend(text_part(v, budget)?);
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
        } else if t.is_str("input_file") {
            out.push(file(p, budget)?);
        } else if t.is_str("refusal") {
            out.push(opaque_wrapped(
                "refusal",
                p.field("refusal"),
                budget,
                "refusal",
            )?);
        } else {
            out.push(opaque(p, budget, None)?);
        }
    }
    Ok(out)
}

fn reasoning(item: &Json, budget: &mut Budget) -> Result<Option<V>, Error> {
    fn texts<'a>(item: &'a Json, key: &str, kind: &str) -> Vec<&'a Text> {
        match item.field(key) {
            Json::Arr(v) => v
                .iter()
                .filter(|x| x.is_obj() && x.field("type").is_str(kind))
                .filter_map(|x| x.field("text").as_str())
                .collect(),
            _ => Vec::new(),
        }
    }
    let mut parts = texts(item, "content", "reasoning_text");
    if parts.is_empty() {
        parts = texts(item, "summary", "summary_text");
    }
    let mut joined: Vec<u8> = Vec::new();
    let mut first = true;
    for t in parts.iter().filter(|t| !t.is_empty()) {
        if !first {
            joined.extend_from_slice(b"\n\n");
        }
        joined.extend_from_slice(t.as_bytes());
        first = false;
    }
    let v = Text::from_wtf8(joined);
    if !v.is_empty() {
        budget.charge_text(&v)?;
        return Ok(Some(map(vec![("t", V::s("reasoning")), ("v", V::Str(v))])));
    }
    let enc = item.field("encrypted_content");
    if enc.truthy() {
        return Ok(Some(opaque_wrapped(
            "encrypted_content",
            enc,
            budget,
            "reasoning",
        )?));
    }
    Ok(None)
}

fn is_assistant_side(item: &Json) -> bool {
    if !item.is_obj() {
        return false;
    }
    let t = item.field("type");
    if in_set(t, &ASSISTANT_SIDE) || in_set(t, &SERVER_ITEMS) {
        return true;
    }
    (!has_type(item) || t.is_str("message")) && item.field("role").is_str("assistant")
}

struct MsgB {
    role: Text,
    parts: Vec<V>,
}

struct Builder {
    msgs: Vec<MsgB>,
    seen: Seen,
    group: Option<usize>,
    calls: i64,
}

impl Builder {
    fn new() -> Builder {
        Builder {
            msgs: Vec::new(),
            seen: Seen::new(),
            group: None,
            calls: 0,
        }
    }

    fn assistant(&mut self) -> usize {
        if let Some(g) = self.group {
            return g;
        }
        self.msgs.push(MsgB {
            role: Text::from("assistant"),
            parts: Vec::new(),
        });
        self.group = Some(self.msgs.len() - 1);
        self.calls = 0;
        self.msgs.len() - 1
    }

    fn item(&mut self, it: &Json, b: &mut Budget) -> Result<(), Error> {
        let side = is_assistant_side(it);
        if !side {
            self.group = None;
        }
        if !it.is_obj() {
            let o = opaque(it, b, Some("item"))?;
            self.msgs.push(MsgB {
                role: Text::default(),
                parts: vec![o],
            });
            return Ok(());
        }
        let t = it.field("type");
        if side {
            if t.is_str("reasoning") {
                if let Some(p) = reasoning(it, b)? {
                    let g = self.assistant();
                    self.msgs[g].parts.push(p);
                }
                return Ok(());
            }
            let g = self.assistant();
            if in_set(t, &SERVER_ITEMS) {
                let p = opaque(it, b, None)?;
                self.msgs[g].parts.push(p);
            } else if t.is_str("function_call") || t.is_str("custom_tool_call") {
                let empty = Text::default();
                let name = match it.field("name") {
                    Json::Str(s) => s,
                    _ => &empty,
                };
                b.charge_text(name)?;
                let a = if t.is_str("function_call") {
                    tool_args(it.field("arguments"), b)?
                } else {
                    let raw = match it.field("input") {
                        Json::Str(s) => s.clone(),
                        _ => Text::default(),
                    };
                    b.charge_text(&raw)?;
                    Args::Raw(raw)
                };
                let (k, v) = args_entry(a);
                let part = map(vec![
                    ("t", V::s("tool_call")),
                    ("name", text_v(name)),
                    (k, v),
                    ("ref", V::Int(self.calls as i128)),
                ]);
                self.msgs[g].parts.push(part);
                if let Json::Str(cid) = it.field("call_id") {
                    self.seen.insert(cid.as_bytes().to_vec(), self.calls);
                }
                self.calls += 1;
            } else {
                let ps = content(it.field("content"), b)?;
                self.msgs[g].parts.extend(ps);
            }
            return Ok(());
        }
        if in_set(t, &OUTPUTS) {
            let refi: i64 = match it.field("call_id") {
                Json::Str(c) => self.seen.get(c.as_bytes()).copied().unwrap_or(-1),
                _ => -1,
            };
            let parts = content(it.field("output"), b)?;
            let result = map(vec![
                ("t", V::s("tool_result")),
                ("ref", V::Int(refi as i128)),
                ("parts", V::List(parts)),
            ]);
            self.msgs.push(MsgB {
                role: Text::from("tool"),
                parts: vec![result],
            });
            return Ok(());
        }
        if !has_type(it) || t.is_str("message") {
            let role = match it.field("role") {
                Json::Str(r) => r.clone(),
                _ => Text::default(),
            };
            b.charge_text(&role)?;
            let parts = content(it.field("content"), b)?;
            self.msgs.push(MsgB { role, parts });
            return Ok(());
        }
        // A present type that is not a string (null too) is not a message (#32).
        let o = opaque(it, b, None)?;
        self.msgs.push(MsgB {
            role: Text::default(),
            parts: vec![o],
        });
        Ok(())
    }
}

fn to_v(m: MsgB) -> V {
    message(m.role, None, m.parts)
}

fn tool(t: &Json, budget: &mut Budget) -> Result<V, Error> {
    if t.is_obj() && t.field("type").is_str("function") {
        let empty = Text::default();
        let name = match t.field("name") {
            Json::Str(s) => s,
            _ => &empty,
        };
        let desc = match t.field("description") {
            Json::Str(s) => s,
            _ => &empty,
        };
        budget.charge(name.py_len() + desc.py_len())?;
        let schema = json_text(t.field("parameters"), budget)?;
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
    let synthetic: Vec<Json>;
    let items: &Vec<Json> = match body.field("input") {
        Json::Str(s) => {
            synthetic = vec![Json::Obj(Obj {
                entries: vec![
                    (Text::from("type"), Json::Str(Text::from("message"))),
                    (Text::from("role"), Json::Str(Text::from("user"))),
                    (Text::from("content"), Json::Str(s.clone())),
                ],
                bad_key: false,
            })];
            &synthetic
        }
        Json::Arr(a) => a,
        _ => return Ok(None),
    };
    let mut tools = Vec::new();
    if let Json::Arr(a) = body.field("tools") {
        for t in a {
            tools.push(tool(t, budget)?);
        }
    }
    let mut head: Vec<V> = Vec::new();
    match body.field("instructions") {
        Json::Str(s) if !s.is_empty() => {
            let tp = text_part(s, budget)?;
            head.push(message(
                Text::from("system"),
                None,
                tp.into_iter().collect(),
            ));
        }
        Json::Str(_) | Json::Null => {}
        other => {
            let o = opaque(other, budget, Some("instructions"))?;
            head.push(message(Text::from("system"), None, vec![o]));
        }
    }
    let mut bld = Builder::new();
    for it in items {
        bld.item(it, budget)?;
    }
    let mut body_msgs: Vec<V> = Vec::new();
    for m in bld.msgs {
        let is_head_role = HEAD_ROLES.iter().any(|r| m.role.eq_str(r));
        let v = to_v(m);
        if body_msgs.is_empty() && is_head_role {
            head.push(v);
        } else {
            body_msgs.push(v);
        }
    }
    let stateful =
        body.field("previous_response_id").truthy() || body.field("conversation").truthy();
    Ok(Some(RawCanon {
        head,
        tools,
        messages: body_msgs,
        stateful,
    }))
}

pub fn reply(resp: &Json, budget: &mut Budget) -> Result<V, Error> {
    let mut bld = Builder::new();
    let g = bld.assistant();
    if let Json::Arr(out) = resp.field("output") {
        for it in out {
            if is_assistant_side(it) {
                bld.group = Some(g);
                bld.item(it, budget)?;
            }
        }
    }
    let m = bld.msgs.swap_remove(g);
    Ok(to_v(m))
}
