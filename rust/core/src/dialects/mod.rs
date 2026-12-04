//! Dialect adapters: one module per API request format.

pub mod anthropic;
pub mod chat;
pub mod responses;

use crate::cbor::{encode, V};
use crate::json::Json;
use crate::model::{finish, Budget, Canon};
use crate::Error;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Dialect {
    OpenaiChat,
    OpenaiResponses,
    AnthropicMessages,
}

impl Dialect {
    pub fn parse(s: &str) -> Option<Dialect> {
        match s {
            "openai.chat" => Some(Dialect::OpenaiChat),
            "openai.responses" => Some(Dialect::OpenaiResponses),
            "anthropic.messages" => Some(Dialect::AnthropicMessages),
            _ => None,
        }
    }

    /// The top-level request members this dialect reads.
    pub fn body_keys(self) -> &'static [&'static str] {
        match self {
            Dialect::OpenaiChat => &["messages", "tools", "functions"],
            Dialect::AnthropicMessages => &["messages", "tools", "system"],
            Dialect::OpenaiResponses => &[
                "input",
                "tools",
                "instructions",
                "previous_response_id",
                "conversation",
            ],
        }
    }
}

/// The canonical form of a request body, or `Ok(None)` when it gets no ids.
pub fn canonicalize(d: Dialect, body: &Json, max_bytes: u64) -> Result<Option<Canon>, Error> {
    if !body.is_obj() {
        return Ok(None);
    }
    let mut budget = Budget::new(max_bytes);
    let raw = match d {
        Dialect::OpenaiChat => chat::canonicalize(body, &mut budget),
        Dialect::AnthropicMessages => anthropic::canonicalize(body, &mut budget),
        Dialect::OpenaiResponses => responses::canonicalize(body, &mut budget),
    };
    match raw {
        Ok(Some(c)) => finish(c, max_bytes),
        Ok(None) => Ok(None),
        Err(Error::NoIds) => Ok(None),
        Err(e) => Err(e),
    }
}

/// A response's assistant message, canonicalised alone.
pub fn canonicalize_reply(d: Dialect, msg: &Json, max_bytes: u64) -> Result<Option<V>, Error> {
    if !msg.is_obj() {
        return Ok(None);
    }
    let mut budget = Budget::new(max_bytes);
    let m = match d {
        Dialect::OpenaiChat => chat::reply(msg, &mut budget),
        Dialect::AnthropicMessages => anthropic::reply(msg, &mut budget),
        Dialect::OpenaiResponses => responses::reply(msg, &mut budget),
    };
    match m {
        Ok(m) => Ok(if encode(&m)?.len() as u64 <= max_bytes {
            Some(m)
        } else {
            None
        }),
        Err(Error::NoIds) => Ok(None),
        Err(e) => Err(e),
    }
}
