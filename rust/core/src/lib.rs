//! kvsig/1 core: the canonical form of an LLM chat request, the loose profile,
//! deterministic CBOR and keyed ids. Pure Rust, no Python. SHA-256 and
//! HMAC-SHA-256 come from `sha2` (the default) or, with the feature `aws-lc-fips`,
//! from the AWS-LC FIPS module (see [`crypto`]). The `kvsig-native`
//! crate binds it to the `kvsig` Python package.

pub mod cbor;
pub mod crypto;
pub mod dialects;
pub mod ids;
pub mod json;
pub mod loose;
pub mod model;
pub mod text;

pub use cbor::{encode, K, V};
pub use dialects::{canonicalize, canonicalize_reply, Dialect};
pub use ids::{hex, hex_id, ids_of, message_id, IdCache, IdsHex, IdsOut, KeyMat, Pending};
pub use json::{Json, Obj};
pub use loose::Profile;
pub use model::{Canon, DEFAULT_MAX_BYTES};
pub use text::Text;

/// Why an operation failed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Error {
    /// A defined "no ids" outcome (size cap, depth cap, unreadable): not an error.
    NoIds,
    /// A value of the wrong type (a bug in the caller or the library).
    Type(String),
    /// A bad value.
    Value(String),
    /// Nesting too deep for the encoder.
    Recursion,
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::NoIds => write!(f, "no ids"),
            Error::Type(s) | Error::Value(s) => write!(f, "{s}"),
            Error::Recursion => write!(f, "maximum recursion depth exceeded"),
        }
    }
}

impl std::error::Error for Error {}
