// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Size accounting and persistence for [`PreparedParts`] (issue #6 P8).
//!
//! A blob holds the handle's *inputs* (outlines, rotations, `min_sep`, strategy) plus the expensive
//! pairwise NFP table. Loading re-imports the inputs through the ordinary `prepare` path and adopts
//! the table, so nothing else needs a stable encoding. The blob names the exact engine version that
//! wrote it and ends in a checksum; any mismatch is an error, never a best-effort load. The checksum
//! detects corruption, not tampering, so load only blobs you wrote. (A wrong table still cannot
//! produce overlapping parts: the CDE verifies every pose.)
//!
//! Little-endian throughout; floats as raw IEEE bits, so a round trip is exact on every platform.

use crate::control::Ctl;
use crate::nfp::PairTable;
use crate::nfp::geom::{IPt, Ring};
use crate::{PlacementStrategy, PreparedParts, Scalar, prepare_inner};

const MAGIC: &[u8; 8] = b"IRNPREP1";
const VERSION: &str = env!("CARGO_PKG_VERSION");

/// Why a serialized handle was rejected.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HandleError {
    /// Not a handle blob, truncated, or failing its checksum.
    Corrupt,
    /// Written by a different engine version; rebuild it with `prepare`.
    Version { found: String },
}

impl std::fmt::Display for HandleError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            HandleError::Corrupt => f.write_str("not a valid PreparedParts blob (corrupt data)"),
            HandleError::Version { found } => write!(
                f,
                "PreparedParts blob was written by ironnest {found}, this is {VERSION}; \
                 rebuild it with prepare()"
            ),
        }
    }
}

impl std::error::Error for HandleError {}

/// FNV-1a, 64-bit.
fn checksum(bytes: &[u8]) -> u64 {
    bytes.iter().fold(0xcbf2_9ce4_8422_2325, |h, &b| {
        (h ^ u64::from(b)).wrapping_mul(0x0000_0100_0000_01b3)
    })
}

fn put_len(out: &mut Vec<u8>, n: usize) {
    out.extend_from_slice(&(n as u64).to_le_bytes());
}

fn put_f64(out: &mut Vec<u8>, v: Scalar) {
    out.extend_from_slice(&v.to_bits().to_le_bytes());
}

struct Reader<'a>(&'a [u8]);

impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8], HandleError> {
        let (head, tail) = self.0.split_at_checked(n).ok_or(HandleError::Corrupt)?;
        self.0 = tail;
        Ok(head)
    }
    fn u64(&mut self) -> Result<u64, HandleError> {
        let b = self.take(8)?.try_into().map_err(|_| HandleError::Corrupt)?;
        Ok(u64::from_le_bytes(b))
    }
    fn f64(&mut self) -> Result<Scalar, HandleError> {
        self.u64().map(Scalar::from_bits)
    }
    fn i64(&mut self) -> Result<i64, HandleError> {
        self.u64().map(u64::cast_signed)
    }
    /// Reads a length-prefixed list; the length is bounded by the bytes left, so a corrupt length
    /// cannot trigger a huge allocation.
    fn list<T>(
        &mut self,
        mut item: impl FnMut(&mut Self) -> Result<T, HandleError>,
    ) -> Result<Vec<T>, HandleError> {
        let n = usize::try_from(self.u64()?).map_err(|_| HandleError::Corrupt)?;
        if n > self.0.len() {
            return Err(HandleError::Corrupt);
        }
        (0..n).map(|_| item(self)).collect()
    }
}

impl PreparedParts {
    /// Approximate heap size of the handle in bytes (outlines, collision shapes and, for `Nfp`, the
    /// pairwise table, which dominates). An estimate for cache budgeting, not an allocator reading.
    #[must_use]
    pub fn nbytes(&self) -> usize {
        let pt = size_of::<[Scalar; 2]>();
        let outlines: usize = self.items.iter().map(|o| o.len() * pt).sum();
        let shapes: usize = self
            .entities
            .iter()
            .flatten()
            .map(|it| {
                // Original + CD outline, each with a vertex list and (CD) surrogate circles.
                2 * (it.shape_orig.shape.vertices.len() + it.shape_cd.vertices.len()) * pt
            })
            .sum();
        let rotations: usize = self.rotations_deg.iter().map(|r| r.len() * pt).sum();
        let nfp = self.parts.as_ref().map_or(0, |p| p.nbytes());
        size_of::<Self>() + outlines + shapes + rotations + nfp
    }

    /// Number of part types in the handle (the `qty` length every nest must pass).
    #[must_use]
    pub fn n_items(&self) -> usize {
        self.items.len()
    }

    /// The minimum separation the parts were imported with.
    #[must_use]
    pub fn min_sep(&self) -> Scalar {
        self.min_sep
    }

    /// Serializes the handle (see the module docs for the format's guarantees).
    #[must_use]
    pub fn to_bytes(&self) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(MAGIC);
        put_len(&mut out, VERSION.len());
        out.extend_from_slice(VERSION.as_bytes());
        out.push(match self.strategy {
            PlacementStrategy::Sampling => 0,
            PlacementStrategy::Nfp => 1,
        });
        put_f64(&mut out, self.min_sep);
        put_len(&mut out, self.items.len());
        for (outline, rots) in self.items.iter().zip(&self.rotations_deg) {
            put_len(&mut out, outline.len());
            for p in outline {
                put_f64(&mut out, p[0]);
                put_f64(&mut out, p[1]);
            }
            put_len(&mut out, rots.len());
            for &r in rots {
                put_f64(&mut out, r);
            }
        }
        if let Some(parts) = &self.parts {
            put_len(&mut out, parts.pairs().len());
            for (&(ta, ra, tb, rb), shapes) in parts.pairs() {
                out.extend_from_slice(&ta.to_le_bytes());
                out.push(ra);
                out.extend_from_slice(&tb.to_le_bytes());
                out.push(rb);
                put_len(&mut out, shapes.len());
                for shape in shapes {
                    put_len(&mut out, shape.len());
                    for ring in shape {
                        put_len(&mut out, ring.len());
                        for p in ring {
                            out.extend_from_slice(&p.x.to_le_bytes());
                            out.extend_from_slice(&p.y.to_le_bytes());
                        }
                    }
                }
            }
        }
        let sum = checksum(&out);
        out.extend_from_slice(&sum.to_le_bytes());
        out
    }

    /// Restores a handle written by [`Self::to_bytes`] **by this same engine version**. Nests from it
    /// are byte-identical to nests from the original handle.
    ///
    /// # Errors
    /// [`HandleError`] on a foreign, stale or damaged blob.
    pub fn from_bytes(bytes: &[u8]) -> Result<Self, HandleError> {
        let mut r = Reader(bytes);
        if r.take(MAGIC.len())? != MAGIC {
            return Err(HandleError::Corrupt);
        }
        // Version before checksum: a stale blob should say so, whatever its layout.
        let version = r.list(|r| Ok(r.take(1)?[0]))?;
        if version != VERSION.as_bytes() {
            return Err(HandleError::Version {
                found: String::from_utf8_lossy(&version).into_owned(),
            });
        }
        let (body, sum) = bytes
            .split_at_checked(bytes.len() - 8)
            .ok_or(HandleError::Corrupt)?;
        if checksum(body).to_le_bytes() != sum {
            return Err(HandleError::Corrupt);
        }
        r.0 = r.0.split_last_chunk::<8>().ok_or(HandleError::Corrupt)?.0;

        let strategy = match r.take(1)?[0] {
            0 => PlacementStrategy::Sampling,
            1 => PlacementStrategy::Nfp,
            _ => return Err(HandleError::Corrupt),
        };
        let min_sep = r.f64()?;
        let (items, rotations): (Vec<_>, Vec<_>) = r
            .list(|r| {
                let outline = r.list(|r| Ok([r.f64()?, r.f64()?]))?;
                let rots = r.list(Reader::f64)?;
                Ok((outline, rots))
            })?
            .into_iter()
            .unzip();
        let pairs = match strategy {
            PlacementStrategy::Sampling => None,
            PlacementStrategy::Nfp => {
                let entries = r.list(|r| {
                    let k = r.take(6)?;
                    let key = (
                        u16::from_le_bytes([k[0], k[1]]),
                        k[2],
                        u16::from_le_bytes([k[3], k[4]]),
                        k[5],
                    );
                    let shapes = r.list(|r| {
                        r.list(|r| -> Result<Ring, HandleError> {
                            r.list(|r| Ok(IPt::new(r.i64()?, r.i64()?)))
                        })
                    })?;
                    Ok((key, shapes))
                })?;
                Some(entries.into_iter().collect::<PairTable>())
            }
        };
        if !r.0.is_empty() {
            return Err(HandleError::Corrupt);
        }
        prepare_inner(&items, &rotations, min_sep, strategy, pairs, &Ctl::none())
            .map_err(|_| HandleError::Corrupt)
    }
}
