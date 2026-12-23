//! SHA-256 and HMAC-SHA-256 ([RFC6234], [RFC2104]) for the rest of the crate.
//!
//! Two backends give the same bytes; exactly one must be enabled:
//!
//! - `sha2-backend` (the default): the pure-Rust `sha2` crate, with its `asm`
//!   backend on aarch64 (not MSVC). HMAC is built on it here, by the RFC 2104
//!   construction: a key longer than the 64-byte block is hashed first, then
//!   zero-padded to 64 bytes and XORed with the inner and outer pads.
//! - `aws-lc-fips`: `aws-lc-rs` built on the AWS-LC FIPS module
//!   (`aws_lc_rs::digest::SHA256`, `aws_lc_rs::hmac::HMAC_SHA256`), so every
//!   hash and MAC of this crate runs inside the module. `sha2` is then not a
//!   dependency at all.

#[cfg(all(feature = "sha2-backend", feature = "aws-lc-fips"))]
compile_error!(
    "kvsig-core: the features `sha2-backend` and `aws-lc-fips` are both enabled; enable exactly \
     one. For the FIPS backend depend on kvsig-core with `default-features = false, features = \
     [\"aws-lc-fips\"]`, and check that no other crate in the build enables kvsig-core's default \
     features."
);

#[cfg(not(any(feature = "sha2-backend", feature = "aws-lc-fips")))]
compile_error!(
    "kvsig-core: no hash backend; enable the feature `sha2-backend` (the default) or `aws-lc-fips`."
);

#[cfg(feature = "sha2-backend")]
mod imp {
    use sha2::Digest;

    /// A streaming SHA-256.
    #[derive(Clone)]
    pub struct Sha256(sha2::Sha256);

    impl Sha256 {
        pub fn new() -> Sha256 {
            Sha256(sha2::Sha256::new())
        }

        pub fn update(&mut self, data: &[u8]) {
            self.0.update(data);
        }

        pub fn finish(self) -> [u8; 32] {
            self.0.finalize().into()
        }
    }

    /// A streaming HMAC-SHA-256 with the key pads absorbed once; cloning is cheap.
    #[derive(Clone)]
    pub struct HmacSha256 {
        inner: sha2::Sha256,
        outer: sha2::Sha256,
    }

    impl HmacSha256 {
        pub fn new(key: &[u8]) -> HmacSha256 {
            let mut k0 = [0u8; 64];
            if key.len() > 64 {
                k0[..32].copy_from_slice(&sha2::Sha256::digest(key));
            } else {
                k0[..key.len()].copy_from_slice(key);
            }
            let mut ipad = [0u8; 64];
            let mut opad = [0u8; 64];
            for i in 0..64 {
                ipad[i] = k0[i] ^ 0x36;
                opad[i] = k0[i] ^ 0x5c;
            }
            let mut inner = sha2::Sha256::new();
            inner.update(ipad);
            let mut outer = sha2::Sha256::new();
            outer.update(opad);
            HmacSha256 { inner, outer }
        }

        pub fn update(&mut self, data: &[u8]) {
            self.inner.update(data);
        }

        pub fn finish(self) -> [u8; 32] {
            let mut o = self.outer;
            o.update(self.inner.finalize());
            o.finalize().into()
        }
    }
}

#[cfg(all(feature = "aws-lc-fips", not(feature = "sha2-backend")))]
mod imp {
    use aws_lc_rs::{digest, hmac};

    /// A streaming SHA-256.
    #[derive(Clone)]
    pub struct Sha256(digest::Context);

    impl Sha256 {
        pub fn new() -> Sha256 {
            Sha256(digest::Context::new(&digest::SHA256))
        }

        pub fn update(&mut self, data: &[u8]) {
            self.0.update(data);
        }

        pub fn finish(self) -> [u8; 32] {
            let mut out = [0u8; 32];
            out.copy_from_slice(self.0.finish().as_ref());
            out
        }
    }

    /// A streaming HMAC-SHA-256 with the key pads absorbed once; cloning is cheap.
    #[derive(Clone)]
    pub struct HmacSha256(hmac::Context);

    impl HmacSha256 {
        pub fn new(key: &[u8]) -> HmacSha256 {
            HmacSha256(hmac::Context::with_key(&hmac::Key::new(
                hmac::HMAC_SHA256,
                key,
            )))
        }

        pub fn update(&mut self, data: &[u8]) {
            self.0.update(data);
        }

        pub fn finish(self) -> [u8; 32] {
            let mut out = [0u8; 32];
            out.copy_from_slice(self.0.sign().as_ref());
            out
        }
    }
}

pub use imp::{HmacSha256, Sha256};

impl Default for Sha256 {
    fn default() -> Sha256 {
        Sha256::new()
    }
}

/// SHA-256 of `data`.
pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(data);
    h.finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    fn mac(key: &[u8], parts: &[&[u8]]) -> Vec<u8> {
        let mut m = HmacSha256::new(key);
        for p in parts {
            m.update(p);
        }
        m.finish().to_vec()
    }

    /// The FIPS backend really is the module, and the module is in FIPS mode.
    #[cfg(feature = "aws-lc-fips")]
    #[test]
    fn aws_lc_in_fips_mode() {
        aws_lc_rs::try_fips_mode().expect("AWS-LC is not in FIPS mode");
    }

    #[test]
    fn sha256_fips180_examples() {
        assert_eq!(
            sha256(b"").to_vec(),
            unhex("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        );
        assert_eq!(
            sha256(b"abc").to_vec(),
            unhex("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        );
        let mut h = Sha256::new();
        h.update(b"abcdbcdecdefdefgefghfghighij");
        h.update(b"hijkijkljklmklmnlmnomnopnopq");
        assert_eq!(
            h.finish().to_vec(),
            unhex("248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1")
        );
    }

    /// RFC 4231 test cases 1 to 4, 6 and 7 (5 truncates the output, which the
    /// callers do themselves): short keys, a 20-byte key of 0xaa over 50 bytes,
    /// and the two 131-byte keys, which the RFC 2104 construction hashes first.
    #[test]
    fn hmac_rfc4231() {
        let cases: [(Vec<u8>, Vec<u8>, &str); 6] = [
            (
                vec![0x0b; 20],
                b"Hi There".to_vec(),
                "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7",
            ),
            (
                b"Jefe".to_vec(),
                b"what do ya want for nothing?".to_vec(),
                "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843",
            ),
            (
                vec![0xaa; 20],
                vec![0xdd; 50],
                "773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe",
            ),
            (
                (1u8..=25).collect(),
                vec![0xcd; 50],
                "82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b",
            ),
            (
                vec![0xaa; 131],
                b"Test Using Larger Than Block-Size Key - Hash Key First".to_vec(),
                "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54",
            ),
            (
                vec![0xaa; 131],
                b"This is a test using a larger than block-size key and a larger than block-size \
                  data. The key needs to be hashed before being used by the HMAC algorithm."
                    .to_vec(),
                "9b09ffa71b942fcb27635fbcd5b0e944bfdc63644f0713938a7f51535c3a35e2",
            ),
        ];
        for (key, data, want) in &cases {
            assert_eq!(mac(key, &[data]), unhex(want));
            // streaming, and a clone taken mid-stream, give the same bytes
            let (a, b) = data.split_at(data.len() / 3);
            let mut m = HmacSha256::new(key);
            m.update(a);
            let c = m.clone();
            m.update(b);
            assert_eq!(m.finish().to_vec(), unhex(want));
            let mut c2 = c.clone();
            c2.update(b);
            assert_eq!(c2.finish().to_vec(), unhex(want));
        }
    }

    /// Key lengths around the block size: 64 bytes is used as is, 65 is hashed.
    #[test]
    fn hmac_block_edges() {
        // independent RFC 2104 reference built only on this module's SHA-256
        fn reference(key: &[u8], data: &[u8]) -> Vec<u8> {
            let mut k0 = [0u8; 64];
            if key.len() > 64 {
                k0[..32].copy_from_slice(&sha256(key));
            } else {
                k0[..key.len()].copy_from_slice(key);
            }
            let mut i = Sha256::new();
            i.update(&k0.map(|x| x ^ 0x36));
            i.update(data);
            let mut o = Sha256::new();
            o.update(&k0.map(|x| x ^ 0x5c));
            o.update(&i.finish());
            o.finish().to_vec()
        }
        for n in [0usize, 1, 31, 32, 33, 63, 64, 65, 100, 200] {
            let key: Vec<u8> = (0..n).map(|i| (i * 7 + 3) as u8).collect();
            assert_eq!(
                mac(&key, &[b"kvsig/1\0msg\0\0", b"x"]),
                reference(&key, b"kvsig/1\0msg\0\0x"),
                "key length {n}"
            );
        }
    }
}
