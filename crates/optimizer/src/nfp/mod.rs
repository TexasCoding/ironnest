// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! `nfp` — the exact no-fit-polygon construction substrate (feature #4, docs/03; N1).
//!
//! Layering (leaf → root): [`geom`] (integer primitives + canonicalization) → [`minkowski`]
//! (edge-merge fast path, orientation-normalized convolution union-fill, □E inflation, frame-trick
//! IFP) → this module (the **[`NfpCache`]**: per-(type, rotation) quantized footprints, IFPs with
//! keep-out zones folded in, eagerly-built pairwise NFPs with mirror derivation, and the
//! per-placement **feasible-region query**). The placer that consumes the region (candidate walk +
//! CDE verification + `PlacementStrategy` wiring) is N2.
//!
//! DETERMINISM(ironnest): pure integer geometry after exactly two quantization sites (shape
//! vertices at build; off-grid obstacle poses at query — docs/03 §8 rule 2); `i128` for every
//! self-written predicate (rule 4); cardinal rotations by exact swap/negate (rule 3); the i64
//! i_overlay engine with default (single-threaded) solver (rule 5); every cached or returned shape
//! canonicalized (rule 6); `BTreeMap` keyed by rotation INDICES; no PRNG anywhere. The cache has
//! no interior mutability: built once per call, it crosses the sanctioned multi-start threads as
//! immutable `&NfpCache` (rule 9).
//!
//! Doc-hidden pub: exposed only so the integration test suite (`tests/nfp_props.rs`) can drive the
//! substrate directly; NOT a stable API.

pub mod geom;
pub mod minkowski;
pub(crate) mod place;

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::sync::Arc;

use ironnest_cde::entities::{Container, Item};
use ironnest_geo::Scalar;
use ironnest_geo::Transformation;
use ironnest_geo::geo_traits::Transformable;

use crate::control::{Ctl, Phase};
use geom::{IPt, Ring, canonicalize_shapes, quantize, reflect, translate};
use minkowski::{Shapes, difference, difference_query, ifp_frame_trick, inflate_box, nfp_pair};

/// Contact backoff □E half-width in grid units (docs/03 §4): initial 16 ≈ 1.5e-5 input units —
/// ≥ 4× every identified representation-error term, 4 orders below the consumer's part gap, and
/// freely raisable (even 16× stays under the acceptance harness's resolution).
pub const NFP_BACKOFF_E: i64 = 16;

/// Upper bound for the frame-trick ring width, grid units (2^18 = 0.25 input unit). The effective
/// margin is `min(this, min-part-min-dimension / 2)` — strictly thinner than any part, which is
/// what licenses omitting the A-seed for the holed frame shape (docs/03 §11.1 lesson).
pub const NFP_FRAME_MARGIN_MAX: i64 = 1 << 18;

/// Domain gate: every coordinate entering a boolean op must stay far inside the i64 engine's
/// exact-arithmetic range. 2^61 leaves > 30 bits of headroom over any realistic input (docs/03
/// §3.1; the review-corrected bound).
const MAX_OP_COORD: i64 = 1 << 61;

/// NFP-mode build errors. The mode HARD-ERRORS on out-of-domain input rather than silently
/// degrading (mode fallback would create density cliffs — docs/03 §3.1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NfpError {
    /// The derived worst-case boolean-op coordinate exceeds the validated domain.
    InputDomain { worst_case_grid: i64 },
    /// The run control stopped the build; nothing was produced.
    Cancelled,
}

impl fmt::Display for NfpError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            NfpError::InputDomain { worst_case_grid } => write!(
                f,
                "NFP mode input domain exceeded: worst-case scaled coordinate {worst_case_grid} \
                 >= 2^61 grid units — shrink the problem coordinates (docs/03 §3.1)"
            ),
            NfpError::Cancelled => f.write_str("NFP build cancelled"),
        }
    }
}

/// A placed obstacle for the region query: item type, rotation-set index, and its pose translation
/// on the grid (poses placed by the NFP placer are grid-exact; fallback/sep poses are quantized
/// once by the caller — the second sanctioned quantization site).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PlacedObstacle {
    pub item_id: usize,
    pub rot_idx: usize,
    pub tx: i64,
    pub ty: i64,
}

/// `[type][rot_idx]` → quantized ring. Behind an `Arc` so pair-table workers can own their inputs.
type Footprints = Vec<Vec<Option<Ring>>>;

/// `(placed_type, placed_rot, moving_type, moving_rot)` → NFP.
pub(crate) type PairTable = BTreeMap<(u16, u8, u16, u8), Shapes>;

/// The CONTAINER-INDEPENDENT half of the NFP cache (docs/03 §6): quantized footprints,
/// □E-inflated movers, loss offsets, and the full pairwise NFP table. In a multi-sheet nest this
/// is built ONCE and shared (via `Arc`) across every sheet; only the IFPs are per-sheet.
pub struct PartsGeometry {
    /// `[type][rot_idx]` → quantized CD footprint (canonical CCW). `None` for failed imports or
    /// out-of-range rotation indices.
    foot: Arc<Footprints>,
    /// `[type][rot_idx]` → footprint ⊕ □E (the mover form).
    foot_e: Arc<Footprints>,
    /// `[type][rot_idx]` → integer `(x_max, y_max)` of the UNINFLATED footprint — the loss offsets.
    bbox_max: Vec<Vec<(i64, i64)>>,
    /// `(placed_type, placed_rot, moving_type, moving_rot)` → NFP with the MOVING side inflated.
    pairs: PairTable,
    /// Max |coordinate| over all footprints (grid) — the parts term of the domain gate.
    max_part: i64,
    /// Min bbox dimension over all footprints (grid) — bounds the frame margin.
    min_part_dim: i64,
}

/// The per-problem NFP cache: shared [`PartsGeometry`] + this container's IFPs (quality-zone
/// keep-outs folded in). Immutable after build; crosses the sanctioned multi-start threads as
/// `&NfpCache` (docs/03 §8 rule 9).
pub struct NfpCache {
    parts: Arc<PartsGeometry>,
    /// `[type][rot_idx]` → feasible container region for the □E-inflated mover (zones folded in).
    ifp: Vec<Vec<Option<Shapes>>>,
}

impl PartsGeometry {
    pub(crate) fn pairs(&self) -> &PairTable {
        &self.pairs
    }

    /// Approximate heap size in bytes.
    pub(crate) fn nbytes(&self) -> usize {
        let ring = |r: &Ring| size_of::<Ring>() + r.capacity() * size_of::<IPt>();
        let feet: usize = [&*self.foot, &*self.foot_e]
            .into_iter()
            .flatten()
            .flatten()
            .flatten()
            .map(ring)
            .sum();
        let pairs: usize = self
            .pairs
            .values()
            .map(|shapes| {
                size_of::<((u16, u8, u16, u8), Shapes)>()
                    + shapes
                        .iter()
                        .map(|s| size_of::<Vec<Ring>>() + s.iter().map(ring).sum::<usize>())
                        .sum::<usize>()
            })
            .sum();
        feet + pairs
    }

    /// Builds the container-independent geometry. `rotations_deg`/`rotations_rad` are the
    /// per-item normalized sets (parallel to `entities`); degrees drive the exact-cardinal fast
    /// path, radians the libm path for arbitrary angles — the SAME radian values the CDE verify
    /// transform uses, so both sides see identical rotated f64 vertices (docs/03 §3.1).
    ///
    /// Deterministic: iteration in ascending (type, rot) / key order throughout; no PRNG.
    ///
    /// Cardinal dispatch is an INTENTIONAL exact-literal comparison: only the exact user-supplied
    /// cardinal degree literals take the swap/negate path; anything else (89.999…, 45.0) falls to
    /// the libm path — correctness never depends on the comparison matching.
    pub fn build(
        entities: &[Option<Item>],
        rotations_deg: &[Vec<Scalar>],
        rotations_rad: &[Vec<Scalar>],
    ) -> Result<Self, NfpError> {
        Self::build_ctl(entities, rotations_deg, rotations_rad, None, &Ctl::none())
    }

    /// [`Self::build`] under a run control. `pairs` supplies an already-computed pair table (a
    /// deserialized handle) and skips the pairwise phase; the caller vouches that it belongs to
    /// these inputs.
    #[allow(clippy::too_many_lines, clippy::float_cmp)] // see `build`
    pub(crate) fn build_ctl(
        entities: &[Option<Item>],
        rotations_deg: &[Vec<Scalar>],
        rotations_rad: &[Vec<Scalar>],
        pairs: Option<PairTable>,
        ctl: &Ctl,
    ) -> Result<Self, NfpError> {
        let n_types = entities.len();

        // ---- Quantized footprints per (type, rotation index). ----
        let mut foot: Vec<Vec<Option<Ring>>> = Vec::with_capacity(n_types);
        for (t, ent) in entities.iter().enumerate() {
            let n_rots = rotations_deg.get(t).map_or(0, Vec::len);
            let mut per_rot: Vec<Option<Ring>> = Vec::with_capacity(n_rots);
            match ent {
                None => per_rot.resize(n_rots, None),
                Some(item) => {
                    // Out of the domain by any rotation: refuse before grid arithmetic can overflow.
                    let far = item
                        .shape_cd
                        .vertices
                        .iter()
                        .fold(0.0, |m: Scalar, p| m.max(p.0.abs()).max(p.1.abs()));
                    if quantize(far) >= MAX_OP_COORD / 2 {
                        return Err(NfpError::InputDomain {
                            worst_case_grid: quantize(far).saturating_mul(2),
                        });
                    }
                    // Cardinal path: quantize the 0° footprint once, derive 90/180/270 by exact
                    // integer swap/negate (docs/03 §8 rule 3).
                    let zero: Ring = item
                        .shape_cd
                        .vertices
                        .iter()
                        .map(|p| IPt::new(quantize(p.0), quantize(p.1)))
                        .collect();
                    for r in 0..n_rots {
                        if ctl.stopped() {
                            return Err(NfpError::Cancelled);
                        }
                        let deg = rotations_deg[t][r];
                        let ring = if deg == 0.0 {
                            zero.clone()
                        } else if deg == 90.0 {
                            zero.iter().map(|p| IPt::new(-p.y, p.x)).collect()
                        } else if deg == 180.0 {
                            zero.iter().map(|p| IPt::new(-p.x, -p.y)).collect()
                        } else if deg == 270.0 {
                            zero.iter().map(|p| IPt::new(p.y, -p.x)).collect()
                        } else {
                            // Arbitrary angle: libm-rotate the f64 vertices (the existing
                            // deterministic trig rule), then quantize.
                            let rot = Transformation::from_rotation(rotations_rad[t][r]);
                            item.shape_cd
                                .vertices
                                .iter()
                                .map(|p| {
                                    let mut q = *p;
                                    q.transform(&rot);
                                    IPt::new(quantize(q.0), quantize(q.1))
                                })
                                .collect()
                        };
                        per_rot.push(Some(cover_if_flat(ring)));
                    }
                }
            }
            foot.push(per_rot);
        }

        // ---- Parts-side domain gate (docs/03 §3.1); the container side is checked in
        // `NfpCache::assemble` (per sheet). Must run BEFORE any Minkowski arithmetic below.
        let mut max_part = 0i64;
        let mut min_part_dim = i64::MAX;
        for per_rot in &foot {
            for ring in per_rot.iter().flatten() {
                let (mut x0, mut y0, mut x1, mut y1) = (i64::MAX, i64::MAX, i64::MIN, i64::MIN);
                for p in ring {
                    max_part = max_part.max(p.x.saturating_abs()).max(p.y.saturating_abs());
                    x0 = x0.min(p.x);
                    y0 = y0.min(p.y);
                    x1 = x1.max(p.x);
                    y1 = y1.max(p.y);
                }
                min_part_dim = min_part_dim.min((x1 - x0).min(y1 - y0));
            }
        }
        let parts_worst = (2i64.saturating_mul(max_part)).saturating_add(NFP_BACKOFF_E);
        if parts_worst >= MAX_OP_COORD {
            return Err(NfpError::InputDomain {
                worst_case_grid: parts_worst,
            });
        }

        // ---- □E-inflated movers + integer loss offsets. ----
        let mut foot_e: Vec<Vec<Option<Ring>>> = Vec::with_capacity(n_types);
        let mut bbox_max: Vec<Vec<(i64, i64)>> = Vec::with_capacity(n_types);
        for per_rot in &foot {
            let mut fe: Vec<Option<Ring>> = Vec::with_capacity(per_rot.len());
            let mut bm: Vec<(i64, i64)> = Vec::with_capacity(per_rot.len());
            for ring in per_rot {
                if ctl.stopped() {
                    return Err(NfpError::Cancelled);
                }
                match ring {
                    None => {
                        fe.push(None);
                        bm.push((0, 0));
                    }
                    Some(r) => {
                        fe.push(Some(inflate_box(r, NFP_BACKOFF_E)));
                        let (mut mx, mut my) = (i64::MIN, i64::MIN);
                        for p in r {
                            mx = mx.max(p.x);
                            my = my.max(p.y);
                        }
                        bm.push((mx, my));
                    }
                }
            }
            foot_e.push(fe);
            bbox_max.push(bm);
        }

        let (foot, foot_e) = (Arc::new(foot), Arc::new(foot_e));
        let pairs = match pairs {
            Some(p) => p,
            None => build_pairs(&foot, &foot_e, ctl)?,
        };

        Ok(Self {
            foot,
            foot_e,
            bbox_max,
            pairs,
            max_part,
            min_part_dim,
        })
    }
}

/// A part thinner than the grid can lose its whole area to rounding, and the Minkowski sums need some.
/// Its bounding box grown by one unit stands in for it: larger than the part, so never short of space.
fn cover_if_flat(ring: Ring) -> Ring {
    if geom::area2(&ring) != 0 {
        return ring;
    }
    let (mut x0, mut y0, mut x1, mut y1) = (i64::MAX, i64::MAX, i64::MIN, i64::MIN);
    for p in &ring {
        x0 = x0.min(p.x);
        y0 = y0.min(p.y);
        x1 = x1.max(p.x);
        y1 = y1.max(p.y);
    }
    vec![
        IPt::new(x0 - 1, y0 - 1),
        IPt::new(x1 + 1, y0 - 1),
        IPt::new(x1 + 1, y1 + 1),
        IPt::new(x0 - 1, y1 + 1),
    ]
}

/// One pair job's output: the NFP and, off the diagonal, its derived mirror.
type PairResult = (Shapes, Option<Shapes>);

/// The eager pairwise NFP table. Every unordered `(type, rot)` pair is computed ONCE, in the
/// ascending-key direction; its mirror is derived by reflection (NFP(B←A) = −NFP(A←B), exact for the
/// symmetric □E — docs/03 §6). The job list, the computed direction and the keyed merge do not depend
/// on scheduling, so the table is identical for every worker count.
fn build_pairs(
    foot: &Arc<Footprints>,
    foot_e: &Arc<Footprints>,
    ctl: &Ctl,
) -> Result<PairTable, NfpError> {
    if ctl.stopped() {
        return Err(NfpError::Cancelled);
    }
    let mut live: Vec<(usize, usize)> = foot
        .iter()
        .enumerate()
        .flat_map(|(t, per)| {
            per.iter()
                .enumerate()
                .filter(|(_, ring)| ring.is_some())
                .map(move |(r, _)| (t, r))
        })
        .collect();
    // Table keys hold the rotation index as `u8`, so past 256 rotations poses alias. The lowest pose
    // owns an aliased key (the historical first-write-wins rule); keeping only the owners means each
    // key is written once, so arrival order cannot matter.
    let mut claimed = BTreeSet::new();
    live.retain(|&pose| claimed.insert(pair_index(pose)));
    let jobs: Vec<PairJob> = (0..live.len())
        .flat_map(|a| (a..live.len()).map(move |b| (a, b)))
        .map(|(a, b)| PairJob {
            placed: live[a],
            moving: live[b],
        })
        .collect();
    let jobs = Arc::new(jobs);
    // At most ~64 progress events per build, by count (no clock), always from the calling thread.
    let stride = jobs.len().div_ceil(64).max(1);
    let mut pairs = PairTable::new();
    let mut done = 0usize;
    let mut merge = |job: PairJob, (nfp, mirror): PairResult| {
        let (a, b) = (pair_index(job.placed), pair_index(job.moving));
        pairs.insert((a.0, a.1, b.0, b.1), nfp);
        if let Some(m) = mirror {
            pairs.insert((b.0, b.1, a.0, a.1), m);
        }
        if done.is_multiple_of(stride) {
            ctl.report(Phase::Prepare, 0, 0);
        }
        done += 1;
    };
    run_pair_jobs(foot, foot_e, &jobs, ctl, &mut merge)?;
    if ctl.stopped() {
        return Err(NfpError::Cancelled);
    }
    Ok(pairs)
}

#[derive(Clone, Copy)]
struct PairJob {
    placed: (usize, usize),
    moving: (usize, usize),
}

impl PairJob {
    fn run(self, foot: &Footprints, foot_e: &Footprints) -> PairResult {
        let ((ta, ra), (tb, rb)) = (self.placed, self.moving);
        let nfp = nfp_pair(
            foot[ta][ra].as_ref().expect("live footprint"),
            foot_e[tb][rb].as_ref().expect("live footprint"),
        );
        let mirror = (self.placed != self.moving).then(|| {
            canonicalize_shapes(
                nfp.iter()
                    .map(|shape| shape.iter().map(|ring| reflect(ring)).collect())
                    .collect(),
            )
        });
        (nfp, mirror)
    }
}

#[cfg(not(feature = "parallel"))]
fn run_pair_jobs(
    foot: &Arc<Footprints>,
    foot_e: &Arc<Footprints>,
    jobs: &Arc<Vec<PairJob>>,
    ctl: &Ctl,
    merge: &mut dyn FnMut(PairJob, PairResult),
) -> Result<(), NfpError> {
    for &job in jobs.iter() {
        if ctl.stopped() {
            return Err(NfpError::Cancelled);
        }
        merge(job, job.run(foot, foot_e));
    }
    Ok(())
}

/// Runs the pair jobs on worker threads and merges on the calling thread.
///
/// DETERMINISM(ironnest): the second sanctioned use of threads (with the multi-start loop). Each job
/// is a pure integer function of two immutable rings: no PRNG, no float, nothing reduced across
/// threads. Results arrive in any order but land in a keyed `BTreeMap`, each key written once.
///
/// The workers OWN their inputs (`Arc`s) instead of being scoped, so that a cancel is prompt: one
/// pair of large concave parts is a single `i_overlay` call of up to seconds that cannot be
/// interrupted. The caller returns at once and each worker drops out after its current pair.
#[cfg(feature = "parallel")]
fn run_pair_jobs(
    foot: &Arc<Footprints>,
    foot_e: &Arc<Footprints>,
    jobs: &Arc<Vec<PairJob>>,
    ctl: &Ctl,
    merge: &mut dyn FnMut(PairJob, PairResult),
) -> Result<(), NfpError> {
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::mpsc;

    /// How often a waiting caller re-checks its cancel token. Affects cancel latency only.
    const CANCEL_POLL: std::time::Duration = std::time::Duration::from_millis(20);

    let host = std::thread::available_parallelism().map_or(1, std::num::NonZeroUsize::get);
    let next = Arc::new(AtomicUsize::new(0));
    let abandoned = Arc::new(AtomicBool::new(false));
    let (tx, rx) = mpsc::channel();
    for _ in 0..ctl.workers(jobs.len(), host) {
        let (foot, foot_e, jobs) = (foot.clone(), foot_e.clone(), jobs.clone());
        let (next, abandoned, tx) = (next.clone(), abandoned.clone(), tx.clone());
        std::thread::spawn(move || {
            while !abandoned.load(Ordering::Relaxed) {
                let Some(&job) = jobs.get(next.fetch_add(1, Ordering::Relaxed)) else {
                    return;
                };
                if tx.send((job, job.run(&foot, &foot_e))).is_err() {
                    return;
                }
            }
        });
    }
    drop(tx);

    let mut received = 0;
    while received < jobs.len() {
        if ctl.stopped() {
            abandoned.store(true, Ordering::Relaxed);
            return Err(NfpError::Cancelled);
        }
        match rx.recv_timeout(CANCEL_POLL) {
            Ok((job, result)) => {
                merge(job, result);
                received += 1;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            // Every sender is gone with results missing: a worker panicked.
            Err(mpsc::RecvTimeoutError::Disconnected) => panic!("an NFP worker thread panicked"),
        }
    }
    Ok(())
}

#[allow(clippy::cast_possible_truncation)] // type/rot counts are tiny (u16/u8 by contract)
fn pair_index((t, r): (usize, usize)) -> (u16, u8) {
    (t as u16, r as u8)
}

impl NfpCache {
    /// Builds the full cache for one container: [`PartsGeometry::build`] + [`NfpCache::assemble`].
    pub fn build(
        entities: &[Option<Item>],
        rotations_deg: &[Vec<Scalar>],
        rotations_rad: &[Vec<Scalar>],
        container: &Container,
    ) -> Result<Self, NfpError> {
        let parts = Arc::new(PartsGeometry::build(
            entities,
            rotations_deg,
            rotations_rad,
        )?);
        Self::assemble(parts, container, &[], &Ctl::none())
    }

    /// Assembles the per-container cache over shared [`PartsGeometry`] — this container's domain
    /// gate, frame margin, and IFPs (quality-zone keep-outs folded in). In a multi-sheet nest the
    /// parts are built once and this runs per sheet (docs/03 §6). `pins` are the quantized, posed
    /// footprints of fixed parts at angles OUTSIDE their allowed set (the others use the pair table):
    /// permanent obstacles, folded in exactly like keep-outs.
    pub(crate) fn assemble(
        parts: Arc<PartsGeometry>,
        container: &Container,
        pins: &[Ring],
        ctl: &Ctl,
    ) -> Result<Self, NfpError> {
        if ctl.stopped() {
            return Err(NfpError::Cancelled);
        }
        let container_int: Ring = container
            .outer_cd
            .vertices
            .iter()
            .map(|p| IPt::new(quantize(p.0), quantize(p.1)))
            .collect();
        // Keep-outs: a hole's footprint can reach past the container's, by up to its clearance and more.
        let mut zones_int: Vec<Ring> = container.quality_zones[0]
            .iter()
            .flat_map(|z| &z.shapes_cd)
            .map(|s| {
                s.vertices
                    .iter()
                    .map(|p| IPt::new(quantize(p.0), quantize(p.1)))
                    .collect()
            })
            .collect();
        zones_int.extend_from_slice(pins);
        let mut max_container = 0i64;
        for p in container_int.iter().chain(zones_int.iter().flatten()) {
            max_container = max_container
                .max(p.x.saturating_abs())
                .max(p.y.saturating_abs());
        }
        let frame_margin = NFP_FRAME_MARGIN_MAX.min((parts.min_part_dim / 2).max(1));
        let worst_case = max_container
            .saturating_add(2i64.saturating_mul(parts.max_part))
            .saturating_add(NFP_BACKOFF_E)
            .saturating_add(frame_margin);
        if worst_case >= MAX_OP_COORD {
            return Err(NfpError::InputDomain {
                worst_case_grid: worst_case,
            });
        }

        // IFPs (quads-only face-classified frame trick), zone keep-outs folded in per (type, rot).
        let mut ifp: Vec<Vec<Option<Shapes>>> = Vec::with_capacity(parts.foot_e.len());
        for per_rot in parts.foot_e.iter() {
            let mut per: Vec<Option<Shapes>> = Vec::with_capacity(per_rot.len());
            for mover in per_rot {
                let Some(m) = mover else {
                    per.push(None);
                    continue;
                };
                if ctl.stopped() {
                    return Err(NfpError::Cancelled);
                }
                let base = ifp_frame_trick(&container_int, m, frame_margin);
                // Each keep-out zone is an ordinary obstacle NFP subtracted once, at build. Polled
                // per zone: one pair of large concave outlines can take a large fraction of a second.
                let mut zone_nfps: Vec<Vec<Ring>> = Vec::with_capacity(zones_int.len());
                for z in &zones_int {
                    if ctl.stopped() {
                        return Err(NfpError::Cancelled);
                    }
                    zone_nfps.push(nfp_pair(z, m).into_iter().flatten().collect());
                }
                per.push(Some(if zone_nfps.is_empty() {
                    base
                } else {
                    difference(&base, &zone_nfps)
                }));
            }
            ifp.push(per);
        }

        Ok(Self { parts, ifp })
    }

    /// The feasible region for `(item_id, rot_idx)` given the placed obstacles: IFP ∖ ⋃ translated
    /// pair NFPs — ONE flat boolean pass over pristine cached geometry (docs/03 §5.1). Query-path
    /// cleanup only (zero-area drop) — the placer's [`candidates`] re-sorts vertices by cost, so
    /// full Booth canonicalization is waste on this throwaway region (docs/04 1c). Empty when the
    /// part cannot be placed at this rotation.
    #[must_use]
    pub fn feasible_region(
        &self,
        item_id: usize,
        rot_idx: usize,
        placed: &[PlacedObstacle],
    ) -> Shapes {
        let Some(Some(ifp)) = self.ifp.get(item_id).map(|per| &per[rot_idx]) else {
            return Vec::new();
        };
        #[allow(clippy::cast_possible_truncation)]
        let clips: Vec<Vec<Ring>> = placed
            .iter()
            .filter_map(|pl| {
                let key = (
                    pl.item_id as u16,
                    pl.rot_idx as u8,
                    item_id as u16,
                    rot_idx as u8,
                );
                self.parts.pairs.get(&key).map(|nfp| {
                    nfp.iter()
                        .flatten()
                        .map(|ring| translate(ring, pl.tx, pl.ty))
                        .collect::<Vec<Ring>>()
                })
            })
            .collect();
        if clips.is_empty() {
            return ifp.clone();
        }
        difference_query(ifp, &clips)
    }

    /// Integer LBF loss offsets for `(item_id, rot_idx)`: the uninflated footprint's `(x_max, y_max)`.
    #[must_use]
    pub fn loss_offsets(&self, item_id: usize, rot_idx: usize) -> (i64, i64) {
        self.parts.bbox_max[item_id][rot_idx]
    }

    /// The quantized footprint (test/diagnostic access).
    #[must_use]
    pub fn footprint(&self, item_id: usize, rot_idx: usize) -> Option<&Ring> {
        self.parts
            .foot
            .get(item_id)
            .and_then(|per| per.get(rot_idx))
            .and_then(Option::as_ref)
    }

    /// The □E-inflated mover footprint (test/diagnostic access).
    #[must_use]
    pub fn mover(&self, item_id: usize, rot_idx: usize) -> Option<&Ring> {
        self.parts
            .foot_e
            .get(item_id)
            .and_then(|per| per.get(rot_idx))
            .and_then(Option::as_ref)
    }

    /// The pairwise table (serialization / size accounting / equality tests).
    #[must_use]
    pub fn parts(&self) -> &PartsGeometry {
        &self.parts
    }

    /// Number of stored pair entries (diagnostic; the op-count-ceiling gates read this).
    #[must_use]
    pub fn pair_count(&self) -> usize {
        self.parts.pairs.len()
    }
}

/// Default LBF horizontal weight (jagua's `X_MULTIPLIER`). Heavy columns; see [`candidates`].
pub const DEFAULT_COLUMN_WEIGHT: u32 = 10;

/// Sorted candidate poses for a region: every vertex of every ring (outer AND hole — hole vertices
/// can never win the strictly-linear loss but are harmless), as `(cost, x, y)` ascending with the
/// deterministic lexicographic tie-break (docs/03 §5.2). The caller walks in order and CDE-verifies.
///
/// `column_weight` is the LBF horizontal multiplier (`cost = w·x_max + y_max`). The historical
/// default of 10 over-forces strict left-columns and leaves vertical gaps between irregular parts;
/// measured on consumer-like sector packs, `w = 3` gains ~2–3 pp utilization (docs/04 §4c). Weight
/// `0` is pure bottom-first (allowed; not recommended as a general default).
#[must_use]
pub fn candidates(
    region: &Shapes,
    loss_offsets: (i64, i64),
    column_weight: u32,
) -> Vec<(i128, i64, i64)> {
    let (bx, by) = loss_offsets;
    // Pre-size to the exact vertex count (nested flatten's size_hint is imprecise, so `collect` would
    // otherwise re-allocate as the region grows) — byte-identical, just fewer allocations.
    let cap = region.iter().flatten().map(Vec::len).sum();
    let mut out: Vec<(i128, i64, i64)> = Vec::with_capacity(cap);
    // `i128`: a large weight times a grid coordinate does not fit `i64`.
    let w = i128::from(column_weight);
    out.extend(
        region
            .iter()
            .flatten()
            .flatten()
            .map(|p| (w * i128::from(p.x + bx) + i128::from(p.y + by), p.x, p.y)),
    );
    out.sort_unstable();
    out.dedup();
    out
}
