//! SHA-256 and HMAC-SHA-256 ([RFC6234], [RFC2104]) for the rest of the crate.
//!
//! Two backends give the same bytes:
//!
//! - `sha2-backend` (the default): the pure-Rust `sha2` crate, with its `asm`
//!   backend on aarch64 (not MSVC). HMAC is built on it here, by the RFC 2104
//!   construction: a key longer than the 64-byte block is hashed first, then
//!   zero-padded to 64 bytes and XORed with the inner and outer pads.
//! - `aws-lc-fips`: `aws-lc-rs` built on the AWS-LC FIPS module
//!   (`aws_lc_rs::digest::SHA256`, `aws_lc_rs::hmac::HMAC_SHA256`), so every
//!   hash and MAC of this crate runs inside the module.
//!
//! `aws-lc-fips` takes priority: when both features are on (another crate in
//! the build uses kvsig-core's defaults, or `--all-features`), every hash and
//! MAC still goes through AWS-LC, and the `sha2` code is compiled but never
//! called. To keep `sha2` out of the dependency graph as well, depend with
//! `default-features = false, features = ["aws-lc-fips"]`. [`BACKEND`] names the
//! backend in use. Enabling neither is a compile error.
//!
//! Panics: the `sha2` backend never panics. With `aws-lc-fips`,
//! [`HmacSha256::new`] and cloning an [`HmacSha256`] panic if AWS-LC itself
//! fails (`HMAC_Init_ex`, `HMAC_CTX_copy_ex`; in practice only on allocation
//! failure), and a failed power-on self-test of the FIPS module aborts the
//! process. Through them, so can `KeyMat::new`, `KeyMat::hasher` and
//! `Hasher::id`.

#[cfg(not(any(feature = "sha2-backend", feature = "aws-lc-fips")))]
compile_error!(
    "kvsig-core: no hash backend; enable the feature `sha2-backend` (the default) or `aws-lc-fips`."
);

/// The backend this build hashes with: `"aws-lc-fips"` or `"sha2"`. A consumer
/// that needs FIPS can assert on it in a test or at start-up.
pub const BACKEND: &str = if cfg!(feature = "aws-lc-fips") {
    "aws-lc-fips"
} else {
    "sha2"
};

#[cfg(feature = "sha2-backend")]
#[cfg_attr(feature = "aws-lc-fips", allow(dead_code))]
mod sha2_imp {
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

#[cfg(feature = "aws-lc-fips")]
mod aws_imp {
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

#[cfg(feature = "aws-lc-fips")]
pub use aws_imp::{HmacSha256, Sha256};
#[cfg(all(feature = "sha2-backend", not(feature = "aws-lc-fips")))]
pub use sha2_imp::{HmacSha256, Sha256};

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

    /// Key lengths around the block size: up to 64 bytes the key is used as is,
    /// from 65 it is hashed first. The expected values are fixed (computed with
    /// Python's `hmac.new(key, msg, "sha256")`), so both backends check against
    /// the same constants.
    #[test]
    fn hmac_block_edges() {
        let cases: [(usize, &str); 10] = [
            (
                0,
                "8b467e155aaac8cacacd3ea59abd961cc5421c14cc6e7af287c20eba5bcfd412",
            ),
            (
                1,
                "343379343146d620b374a124655961f40f3a344d762f11c7fb4cae299e948830",
            ),
            (
                31,
                "11e1da43062661d1215b4e6258b25aafd8daba27552a855e776c37acd36d188e",
            ),
            (
                32,
                "02245ff6010559f4beac14f2331d0efe00981f6846ad6e47b9d8df0a2942be46",
            ),
            (
                33,
                "f8e87071590f6018766e48ca431cdd1089b1c3d4c3b4ae3a86922e129cd1aa06",
            ),
            (
                63,
                "3a98b3d3e73807a92566ac7ed9909e2a7178b3ed3379b353cf48ab48a2e1983a",
            ),
            (
                64,
                "aad3cc4152170f4541b82faadbf7c870c5c1e0be26e9ea02970dceb3549642ab",
            ),
            (
                65,
                "0ff723465e58f2579fb0b747dd7aa1e0870c5b9ddc0930d449af0924115fbdbd",
            ),
            (
                100,
                "96fe663c854cbe44de1fcb5c9d832806d077208c9f49d21d7869a3542b7f53fa",
            ),
            (
                200,
                "b189b6ec5f3541aeaa099f3c44cae399f4b0aea55b6af54fdc50d78108d3c81d",
            ),
        ];
        for (n, want) in cases {
            let key: Vec<u8> = (0..n).map(|i| (i * 7 + 3) as u8).collect();
            assert_eq!(
                mac(&key, &[b"kvsig/1\0msg\0\0", b"x"]),
                unhex(want),
                "key length {n}"
            );
        }
    }

    #[test]
    fn backend_name() {
        let want = if cfg!(feature = "aws-lc-fips") {
            "aws-lc-fips"
        } else {
            "sha2"
        };
        assert_eq!(BACKEND, want);
    }

    /// With both features on, both implementations are in one binary: compare
    /// them directly over many key lengths, messages, split points and clones.
    #[cfg(all(feature = "sha2-backend", feature = "aws-lc-fips"))]
    #[test]
    fn sha2_and_aws_lc_agree() {
        use super::{aws_imp, sha2_imp};
        let mut x: u64 = 0x9e37_79b9_7f4a_7c15;
        let mut next = move || {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            x
        };
        for klen in 0..=200usize {
            let key: Vec<u8> = (0..klen).map(|_| next() as u8).collect();
            let mlen = (next() % 700) as usize;
            let msg: Vec<u8> = (0..mlen).map(|_| next() as u8).collect();
            let cut = (next() as usize) % (mlen + 1);
            let (a, b) = msg.split_at(cut);

            let mut s = sha2_imp::HmacSha256::new(&key);
            let mut w = aws_imp::HmacSha256::new(&key);
            s.update(a);
            w.update(a);
            let mut s2 = s.clone();
            let mut w2 = w.clone();
            s.update(b);
            w.update(b);
            let r = s.finish();
            assert_eq!(r, w.finish(), "hmac, key length {klen}");
            s2.update(b);
            w2.update(b);
            assert_eq!(s2.finish(), r);
            assert_eq!(w2.finish(), r);

            let mut s = sha2_imp::Sha256::new();
            let mut w = aws_imp::Sha256::new();
            s.update(a);
            w.update(a);
            s.update(b);
            w.update(b);
            assert_eq!(s.finish(), w.finish(), "sha256, length {mlen}");
        }
    }
}
