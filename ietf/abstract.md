This document specifies stable identifiers for a chat conversation and its
prefixes, derived from a stateless request to a large language model (LLM)
chat API with no cooperation from the client. The same request content
produces the same identifiers whichever API dialect carried it, in every
component that holds the same deployment key, and the identifiers reveal no
content to anyone without that key. It defines a dialect-independent
canonical form for chat requests, an exact and a loose profile, keyed
identifiers derived with HMAC-SHA-256, and test vectors.
