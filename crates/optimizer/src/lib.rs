// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! ironnest-optimizer — OUR deterministic placement search (new code; the brain).
//!
//! Milestone 2a (this module) is a **deterministic constructive nester**: order items by descending
//! size, then for each item sample candidate poses over the container, fail-fast via the CDE
//! surrogate, keep the lowest-[`loss`](crate::loss) feasible pose (a Left-Bottom-Fill preference),
//! and place it. Driven by a **fixed sample budget, never a wall clock**; all randomness comes from
//! the self-contained portable [`Prng`](crate::prng::Prng). Rotations are a caller-supplied discrete
//! set (default `{0,90,180,270}`, configurable per call). Built on [`ironnest_cde`].
//!
//! Milestone 2b (next) adds a sparrow-style separation / overlap-minimization local search on top.
#![warn(
    clippy::pedantic,
    clippy::correctness,
    clippy::suspicious,
    clippy::complexity,
    clippy::perf,
    clippy::style,
    clippy::disallowed_types,
    clippy::disallowed_methods
)]
#![allow(clippy::missing_panics_doc, clippy::missing_errors_doc)]

mod improve;
mod loss;
/// The exact-NFP construction substrate (feature #4, docs/03). Doc-hidden pub: exposed only so
/// `tests/nfp_props.rs` can drive it directly; NOT a stable API (the `multistart_start` precedent).
#[doc(hidden)]
pub mod nfp;
mod prng;
mod search;
mod sep;

pub use ironnest_geo::Scalar;
pub use prng::Prng;

/// Number of improvement rounds run after the constructive fill (each round compacts every placed
/// item, then tries to place any still-unplaced items in the freed space). Fixed — never a wall clock.
const IMPROVE_ROUNDS: u32 = 3;

/// Douglas–Peucker tolerance for collision-footprint decimation, as a fraction of `min_sep`. Every
/// hazard's footprint (items inflate, container/holes deflate/inflate) is offset by `min_sep/2 + tol`
/// instead of `min_sep/2` on the high-vertex curved path (the per-shape vertex gate lives in
/// `ironnest_cde::geometry`'s `DECIMATION_MIN_VERTICES`). So `tol` is the over-reservation margin
/// that (a) compensates DP's bounded inward deviation and (b) comfortably exceeds the offsetter's
/// sub-mil polygonal curve deficit (`tol` is ~100× it) — keeping the placed *original* outlines ≥
/// `min_sep` apart from each other AND from a curved container boundary. `min_sep/16` ≈ 0.023 at the
/// consumer-validated 0.375-in `min_sep` (their validated 0.02-in tol), a negligible density cost
/// relative to the curved-part speedup.
const DECIMATION_TOL_FRACTION: Scalar = 1.0 / 16.0;

use std::cmp::Ordering;

use ironnest_cde::collision_detection::CDEConfig;
use ironnest_cde::entities::{Container, Item, Layout};
use ironnest_cde::geometry::fail_fast::SPSurrogateConfig;
use ironnest_cde::geometry::primitives::Rect;
use ironnest_cde::io::ext_repr::{ExtContainer, ExtItem, ExtQualityZone, ExtSPolygon, ExtShape};
use ironnest_cde::io::import::Importer;

/// A single resolved placement — the only thing the oracle emits.
///
/// The pose maps the item's *original* (caller-supplied) outline into container coordinates:
/// `placed_point = Rot(rotation_deg)·original_point + (x, y)`. No anchor knowledge is required by
/// the consumer.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Placement {
    /// Index into the caller's `items` slice.
    pub item: usize,
    /// Placement origin X, in the container's coordinate space.
    pub x: Scalar,
    /// Placement origin Y, in the container's coordinate space.
    pub y: Scalar,
    /// Rotation in degrees; always a member of the caller's allowed set.
    pub rotation_deg: Scalar,
}

/// The result of a nest: every placed instance, plus the item-type index of every instance that did
/// not fit (one entry per unplaced instance).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct NestSolution {
    pub placements: Vec<Placement>,
    pub unplaced: Vec<usize>,
}

/// One sheet for a multi-sheet nest: a boundary outline plus optional keep-out holes.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Sheet {
    /// The sheet boundary outline.
    pub outline: Vec<[Scalar; 2]>,
    /// Keep-out polygons inside the sheet that no part may overlap (see [`nest`]'s `holes`).
    pub holes: Vec<Vec<[Scalar; 2]>>,
}

/// The result of a multi-sheet nest: the placements on each sheet (parallel to the input `sheets`),
/// plus the item-type index of every instance that fit on no sheet.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct MultiSheetSolution {
    /// `per_sheet[i]` are the placements on `sheets[i]`.
    pub per_sheet: Vec<Vec<Placement>>,
    pub unplaced: Vec<usize>,
}

/// The collision-detection configuration. Mirrors `lbf`'s reference defaults; internal for 2a.
fn default_cde_config() -> CDEConfig {
    CDEConfig {
        quadtree_depth: 5,
        cd_threshold: 16,
        item_surrogate_config: SPSurrogateConfig {
            n_pole_limits: [(100, 0.0), (20, 0.75), (10, 0.90)],
            n_ff_poles: 2,
            n_ff_piers: 0,
        },
    }
}

fn ext_spolygon(outline: &[[Scalar; 2]]) -> ExtSPolygon {
    ExtSPolygon(outline.iter().map(|p| (p[0], p[1])).collect())
}

/// Clips polygon `poly` to the axis-aligned rectangle `r` (Sutherland–Hodgman against the four
/// half-planes). Returns `None` if the result has fewer than 3 vertices (the polygon lay outside
/// `r`). Deterministic — only `+ − × ÷` and comparisons; division is reached only on a segment that
/// straddles an edge (non-parallel), so it never divides by zero. A polygon already inside `r` is
/// returned vertex-for-vertex unchanged.
fn clip_polygon_to_rect(poly: &[[Scalar; 2]], r: Rect) -> Option<Vec<[Scalar; 2]>> {
    // 0=left (x≥x_min), 1=right (x≤x_max), 2=bottom (y≥y_min), 3=top (y≤y_max).
    let inside = |p: [Scalar; 2], edge: u8| -> bool {
        match edge {
            0 => p[0] >= r.x_min,
            1 => p[0] <= r.x_max,
            2 => p[1] >= r.y_min,
            _ => p[1] <= r.y_max,
        }
    };
    let intersect = |a: [Scalar; 2], b: [Scalar; 2], edge: u8| -> [Scalar; 2] {
        match edge {
            0 => {
                let t = (r.x_min - a[0]) / (b[0] - a[0]);
                [r.x_min, a[1] + t * (b[1] - a[1])]
            }
            1 => {
                let t = (r.x_max - a[0]) / (b[0] - a[0]);
                [r.x_max, a[1] + t * (b[1] - a[1])]
            }
            2 => {
                let t = (r.y_min - a[1]) / (b[1] - a[1]);
                [a[0] + t * (b[0] - a[0]), r.y_min]
            }
            _ => {
                let t = (r.y_max - a[1]) / (b[1] - a[1]);
                [a[0] + t * (b[0] - a[0]), r.y_max]
            }
        }
    };

    let mut out = poly.to_vec();
    for edge in 0..4u8 {
        if out.len() < 3 {
            return None;
        }
        let input = std::mem::take(&mut out);
        let n = input.len();
        for i in 0..n {
            let cur = input[i];
            let prev = input[(i + n - 1) % n];
            let (cur_in, prev_in) = (inside(cur, edge), inside(prev, edge));
            if cur_in {
                if !prev_in {
                    out.push(intersect(prev, cur, edge));
                }
                out.push(cur);
            } else if prev_in {
                out.push(intersect(prev, cur, edge));
            }
        }
    }
    (out.len() >= 3).then_some(out)
}

/// Imports the container with `holes` as quality-0 keep-out zones, **clipping each hole to the
/// quadtree root** so an out-of-bounds hole cannot trip the CDE's constrict invariant. Returns `None`
/// if the container — or any in-bounds hole — is malformed (⇒ the caller places nothing). In-bounds
/// holes pass through unchanged (so the determinism golden is untouched); an enclosing hole clips to
/// a full-sheet keep-out (⇒ nothing fits); an entirely-outside hole is dropped (unreachable space).
fn import_container_with_holes(
    importer: &Importer,
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
) -> Option<Container> {
    let bare_ext = ExtContainer {
        id: 0,
        shape: ExtShape::SimplePolygon(ext_spolygon(container)),
        zones: vec![],
    };
    let bare = importer.import_container(&bare_ext).ok()?;
    if holes.is_empty() {
        return Some(bare);
    }

    let root = bare.base_cde.bbox();
    let zones: Vec<ExtQualityZone> = holes
        .iter()
        .filter_map(|hole| {
            let in_bounds = hole.iter().all(|p| {
                p[0] >= root.x_min && p[0] <= root.x_max && p[1] >= root.y_min && p[1] <= root.y_max
            });
            let shape = if in_bounds {
                ext_spolygon(hole)
            } else {
                ext_spolygon(&clip_polygon_to_rect(hole, root)?)
            };
            Some(ExtQualityZone {
                quality: 0,
                shape: ExtShape::SimplePolygon(shape),
            })
        })
        .collect();

    let ext = ExtContainer {
        id: 0,
        shape: ExtShape::SimplePolygon(ext_spolygon(container)),
        zones,
    };
    importer.import_container(&ext).ok()
}

/// Nests `items` (each with a demand `qty`) into a single irregular `container` with optional
/// `holes` (keep-out zones the parts must avoid), applying **one** allowed-rotation set to every item.
///
/// * `items` — one outline per item *type*, in item-local coordinates.
/// * `qty` — demand per item type (`qty.len() == items.len()`).
/// * `container` — the container boundary outline.
/// * `holes` — keep-out polygons inside the container that no part may overlap (interior voids,
///   sheet defects, or — to "nest inside a part" — the solid region of an already-placed part,
///   leaving its void nestable). Empty ⇒ no holes. Imported as quality-0 zones.
/// * `min_sep` — minimum separation between any two parts (and part↔boundary↔hole); `0.0` to disable.
/// * `rotations_deg` — allowed discrete orientations in degrees (e.g. `[0.0, 90.0, 180.0, 270.0]`),
///   applied to **every** item; empty ⇒ no rotation. For a distinct set per item type use
///   [`nest_per_item`].
/// * `seed` — explicit PRNG seed (no implicit/entropy fallback, ever).
/// * `budget` — samples per item placement (fixed; never a wall clock).
///
/// Determinism: the same arguments always produce a byte-identical [`NestSolution`].
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Scalar],
    seed: u64,
    budget: u64,
) -> NestSolution {
    // Broadcast the single rotation set to every item, then run the per-item path. Broadcasting is
    // byte-for-byte identical to threading one global set through the search — every item sees the
    // same orientations and so consumes the same PRNG draws — which is what keeps the existing
    // determinism golden valid through this refactor.
    let rotations_per_item = vec![rotations_deg.to_vec(); items.len()];
    nest_per_item(
        items,
        qty,
        container,
        holes,
        min_sep,
        &rotations_per_item,
        seed,
        budget,
    )
}

/// Like [`nest`], but with a **distinct allowed-rotation set per item type**: `rotations_deg[k]` is
/// the orientation set (degrees) for `items[k]`, so `rotations_deg.len() == items.len()`. An empty
/// inner set ⇒ that part is not rotated (the same `{0}` normalization [`nest`] applies, now per item).
/// Lets different shapes use different orientations in one nest — e.g. rectangles pinned axis-aligned
/// (`[0.0, 90.0]`), triangles free to interlock (`[0, 45, …, 315]`). Same determinism contract as
/// [`nest`]; arbitrary (non-cardinal) angles route through the same `libm` trig and stay byte-stable.
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_per_item(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
    seed: u64,
    budget: u64,
) -> NestSolution {
    nest_core(
        items,
        qty,
        container,
        holes,
        min_sep,
        rotations_deg,
        seed,
        budget,
        InsertionOrder::Canonical,
    )
}

/// How a nest run orders item types for insertion. Construction, refill, and the separation
/// insertion driver all follow this one order.
#[derive(Clone, Copy, Debug)]
enum InsertionOrder {
    /// Largest-first (descending CD-shape diameter; stable on ties) — the single-start canonical
    /// order. [`nest`] / [`nest_per_item`] always use this, as does multi-start's start `k = 0`.
    Canonical,
    /// Largest-first under seeded multiplicative noise on the sort keys — the multi-start
    /// **order-diversification** lever (the trailing start block). A single greedy order explores only one
    /// basin per PRNG stream; jittering the order lets different starts try genuinely different
    /// insertion sequences (the dimension Deepnest's GA searches). One factor in
    /// `[1 − ORDER_JITTER, 1 + ORDER_JITTER)` is drawn per successfully-imported item type from the
    /// start's own seeded PRNG (ascending-id draw order — fixed; import success is itself a pure
    /// function of the input), so the order is a pure function of `(seed, inputs)`.
    Jittered,
}

/// Multiplicative half-width of the [`InsertionOrder::Jittered`] sort-key noise. `0.3` lets a part
/// up to ~2× smaller in diameter occasionally insert first, which is enough to reorder heterogeneous
/// mixes without degenerating into a random shuffle (largest-first remains the strong prior).
const ORDER_JITTER: Scalar = 0.3;

/// The insertion-order policy for multi-start start `k` of `starts`: the K starts are **split
/// between the two diversity axes in contiguous blocks** — the first `⌈K/2⌉` starts (including the
/// canonical `k = 0`, so `n_starts == 1` ≡ [`nest`]) keep the largest-first order and diversify
/// through sampling noise alone; the remaining starts additionally jitter the insertion order. A
/// union of both axes measurably beats spending every start on either one (jittering all `k > 0`
/// regressed the mixed-corpus probe — order noise *replaced* the proven sampling-noise breadth
/// instead of adding to it). Pure function of `(k, starts)` — deterministic.
///
/// **Why contiguous blocks, not `k`-parity interleaving:** the canonical half must occupy the seed
/// streams `seed..seed+⌈K/2⌉` *consecutively*, so `nest_multistart(seed, 2K)`'s canonical block
/// covers exactly the stream range `nest_multistart(seed, K)` covered in an all-canonical build —
/// making the old result a **guaranteed floor** when K is doubled. Parity interleaving (tried
/// first) aliased "canonical" with every-other absolute stream, so for a fixed base seed half the
/// canonical streams became permanently unreachable at any K — measured on the consumer corpus as
/// a floor drop (82.76 % → 81.9 %) that raising K could not repair.
///
/// Cross-platform byte-stability of the jittered path is proven by the `multistart-overflow`
/// golden case (`bin/golden_dump.rs`), whose winning start is a jittered one.
fn start_order_policy(k: u64, starts: u64) -> InsertionOrder {
    if k < starts.div_ceil(2) {
        InsertionOrder::Canonical
    } else {
        InsertionOrder::Jittered
    }
}

/// One multi-start start, exactly as [`nest_multistart_per_item`] runs it: seed
/// `seed.wrapping_add(k)` plus the per-`(k, starts)` insertion-order policy
/// ([`start_order_policy`]). The single source of truth for the start wiring — both `run_starts`
/// builds call this, which is what makes the sequential and parallel builds byte-identical by
/// construction.
///
/// Hidden from docs: public only so the integration tests can reconstruct the engine's exact
/// per-start behaviour; NOT a stable API.
#[doc(hidden)]
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn multistart_start(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
    seed: u64,
    budget: u64,
    k: u64,
    starts: u64,
) -> NestSolution {
    let Some(problem) = import_problem(items, container, holes, min_sep, rotations_deg) else {
        return NestSolution {
            placements: vec![],
            unplaced: all_unplaced(qty),
        };
    };
    multistart_start_imported(
        &problem,
        qty,
        seed,
        budget,
        k,
        starts,
        PlacementStrategy::Sampling,
        None,
    )
}

/// [`multistart_start`] over an already-imported [`Problem`] — the form `run_starts` uses so the K
/// starts share ONE import (the N1a hoist). Import is a pure function, so this is byte-identical
/// to `multistart_start`'s own import for the same raw inputs; the per-start seed and order-policy
/// wiring still has exactly one definition (here).
#[allow(clippy::too_many_arguments)]
fn multistart_start_imported(
    problem: &Problem,
    qty: &[usize],
    seed: u64,
    budget: u64,
    k: u64,
    starts: u64,
    strategy: PlacementStrategy,
    nfp_cache: Option<&nfp::NfpCache>,
) -> NestSolution {
    nest_core_imported(
        problem,
        qty,
        seed.wrapping_add(k),
        budget,
        start_order_policy(k, starts),
        strategy,
        nfp_cache,
    )
}

/// Which constructive placement engine a nest run uses (feature #4, docs/03).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum PlacementStrategy {
    /// The shipped sampling pipeline (uniform sampling + bottom-left slide + improvement rounds).
    /// The default — byte-identical to every pre-NFP release.
    #[default]
    Sampling,
    /// Exact-NFP constructive placement (docs/03): feasible region = IFP ∖ ⋃NFP in scaled integer
    /// arithmetic, candidates at region vertices, the CDE as the verification arbiter, sampling
    /// fallback per part. The separation tail runs unchanged.
    Nfp,
}

/// Configuration for [`nest_with_config`] — the consolidation point for run knobs (docs/03 §7).
/// All fields carry their [`nest`] / [`nest_multistart`] meanings.
#[derive(Clone, Debug)]
pub struct NestConfig {
    pub min_sep: Scalar,
    pub seed: u64,
    pub budget: u64,
    /// Best-of-K multi-start count (clamped to ≥ 1; `1` = a single canonical start).
    pub restarts: usize,
    pub strategy: PlacementStrategy,
}

/// Errors from the strategy-bearing entry points. The sampling paths are infallible (malformed
/// input degrades to an all-unplaced solution, unchanged); NFP mode HARD-ERRORS on out-of-domain
/// coordinates instead of silently degrading (docs/03 §3.1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NestError {
    /// The NFP integer domain gate: worst-case scaled boolean-op coordinate too large.
    NfpInputDomain { worst_case_grid: i64 },
}

impl std::fmt::Display for NestError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            NestError::NfpInputDomain { worst_case_grid } => write!(
                f,
                "NFP input domain exceeded (worst-case scaled coordinate {worst_case_grid}); \
                 shrink the problem coordinates or use PlacementStrategy::Sampling"
            ),
        }
    }
}

impl std::error::Error for NestError {}

impl From<nfp::NfpError> for NestError {
    fn from(e: nfp::NfpError) -> Self {
        match e {
            nfp::NfpError::InputDomain { worst_case_grid } => {
                NestError::NfpInputDomain { worst_case_grid }
            }
        }
    }
}

/// Nests with an explicit [`NestConfig`] — the strategy-bearing entry point (per-item rotation
/// semantics, best-of-K multi-start). With `strategy: Sampling` this is exactly
/// [`nest_multistart_per_item`] (byte-identical; locked by test). With `strategy: Nfp` the
/// constructive phase is the exact-NFP placer over ONE cache built per call and shared read-only
/// by all K starts (docs/03 §6); everything else — the separation tail, the multi-start block
/// policy, the keep-best reduction — is unchanged.
///
/// # Errors
/// [`NestError::NfpInputDomain`] iff `strategy == Nfp` and the scaled coordinates exceed the
/// integer domain gate.
#[allow(clippy::too_many_arguments)]
pub fn nest_with_config(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    rotations_deg: &[Vec<Scalar>],
    config: &NestConfig,
) -> Result<NestSolution, NestError> {
    assert_eq!(
        items.len(),
        qty.len(),
        "items and qty must be the same length"
    );
    assert_eq!(
        items.len(),
        rotations_deg.len(),
        "items and per-item rotations must be the same length"
    );
    let starts = config.restarts.max(1);
    let areas: Vec<Scalar> = items.iter().map(|o| polygon_area(o)).collect();

    let Some(problem) = import_problem(items, container, holes, config.min_sep, rotations_deg)
    else {
        return Ok(NestSolution {
            placements: vec![],
            unplaced: all_unplaced(qty),
        });
    };
    // The NFP cache: built ONCE per call, before the starts fork; shared read-only (docs/03 §6).
    let cache = match config.strategy {
        PlacementStrategy::Sampling => None,
        PlacementStrategy::Nfp => Some(nfp::NfpCache::build(
            &problem.entities,
            &problem.rotations_deg,
            &problem.rotations_rad,
            &problem.container,
        )?),
    };

    let runs = run_starts_with(
        &problem,
        qty,
        config.seed,
        config.budget,
        starts,
        &areas,
        config.strategy,
        cache.as_ref(),
    );
    let mut best: Option<(NestSolution, Scalar)> = None;
    for (sol, area) in runs {
        let better = best
            .as_ref()
            .is_none_or(|(_, best_area)| area.total_cmp(best_area) == Ordering::Greater);
        if better {
            best = Some((sol, area));
        }
    }
    Ok(best
        .expect("restarts is clamped to >= 1, so at least one solution is produced")
        .0)
}

/// Multi-sheet nest with an explicit [`NestConfig`] (the [`nest_multi_multistart_per_item`]
/// semantics: sheets fill in order, leftovers spill forward, per-sheet best-of-K). With
/// `strategy: Sampling` this is exactly [`nest_multi_multistart_per_item`] (byte-identical;
/// test-locked). With `strategy: Nfp` the container-independent [`nfp::PartsGeometry`] —
/// footprints and the pairwise NFP table — is built **once** and shared across every sheet
/// (docs/03 §6); only the per-sheet IFPs are assembled per container.
///
/// # Errors
/// [`NestError::NfpInputDomain`] iff `strategy == Nfp` and any sheet (or the parts) exceeds the
/// integer domain gate.
#[allow(clippy::too_many_arguments)]
pub fn nest_multi_with_config(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    sheets: &[Sheet],
    rotations_deg: &[Vec<Scalar>],
    config: &NestConfig,
) -> Result<MultiSheetSolution, NestError> {
    assert_eq!(
        items.len(),
        qty.len(),
        "items and qty must be the same length"
    );
    assert_eq!(
        items.len(),
        rotations_deg.len(),
        "items and per-item rotations must be the same length"
    );
    let starts = config.restarts.max(1);
    let areas: Vec<Scalar> = items.iter().map(|o| polygon_area(o)).collect();

    let mut parts: Option<std::sync::Arc<nfp::PartsGeometry>> = None;
    let mut remaining = qty.to_vec();
    let mut per_sheet = Vec::with_capacity(sheets.len());

    for (i, sheet) in sheets.iter().enumerate() {
        // Same per-sheet seed derivation as `nest_multi_multistart_per_item`.
        let sheet_seed = config.seed.wrapping_add(i as u64);
        let Some(problem) = import_problem(
            items,
            &sheet.outline,
            &sheet.holes,
            config.min_sep,
            rotations_deg,
        ) else {
            // Malformed sheet: nothing places on it; demand spills forward (the existing multi
            // semantics — a malformed container yields an all-unplaced sheet).
            per_sheet.push(Vec::new());
            continue;
        };
        let cache = match config.strategy {
            PlacementStrategy::Sampling => None,
            PlacementStrategy::Nfp => {
                // Parts built once (items are identical on every sheet — import is a pure
                // function, so sheet 0's footprints are bit-identical to any sheet's).
                let p = if let Some(p) = &parts {
                    p.clone()
                } else {
                    let built = std::sync::Arc::new(nfp::PartsGeometry::build(
                        &problem.entities,
                        &problem.rotations_deg,
                        &problem.rotations_rad,
                    )?);
                    parts = Some(built.clone());
                    built
                };
                Some(nfp::NfpCache::assemble(p, &problem.container)?)
            }
        };

        let runs = run_starts_with(
            &problem,
            &remaining,
            sheet_seed,
            config.budget,
            starts,
            &areas,
            config.strategy,
            cache.as_ref(),
        );
        let mut best: Option<(NestSolution, Scalar)> = None;
        for (sol, area) in runs {
            let better = best
                .as_ref()
                .is_none_or(|(_, best_area)| area.total_cmp(best_area) == Ordering::Greater);
            if better {
                best = Some((sol, area));
            }
        }
        let sol = best
            .expect("restarts is clamped to >= 1, so at least one solution is produced")
            .0;

        for p in &sol.placements {
            remaining[p.item] -= 1;
        }
        per_sheet.push(sol.placements);
        if remaining.iter().all(|&r| r == 0) {
            break;
        }
    }

    per_sheet.resize_with(sheets.len(), Vec::new);
    let unplaced = remaining
        .iter()
        .enumerate()
        .flat_map(|(i, &n)| std::iter::repeat_n(i, n))
        .collect();
    Ok(MultiSheetSolution {
        per_sheet,
        unplaced,
    })
}

/// The imported, placement-ready problem (the N1a import hoist — docs/03 §6): items, container,
/// and normalized rotation sets, built ONCE per public call by [`import_problem`] and shared
/// read-only by every multi-start start (and, later, the NFP cache precompute). Import is a pure
/// function of its inputs — no PRNG, no ambient state — so "import once, reuse per start" is
/// byte-identical to the previous "import inside every start"; the untouched goldens are the
/// proof. No interior mutability anywhere inside, so a `&Problem` crossing the sanctioned
/// multi-start threads is shared IMMUTABLE state (the parallel-exception argument is unchanged);
/// each start clones the container into its own `Layout`.
struct Problem {
    entities: Vec<Option<Item>>,
    container: Container,
    rotations_deg: Vec<Vec<Scalar>>,
    rotations_rad: Vec<Vec<Scalar>>,
}

/// Imports items + container (with holes) into a [`Problem`]. Returns `None` iff the container (or
/// an in-bounds hole) is malformed — the caller then places nothing (conservative — never silently
/// place into an intended keep-out).
fn import_problem(
    items: &[Vec<[Scalar; 2]>],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
) -> Option<Problem> {
    let cde_config = default_cde_config();
    let min_item_separation = (min_sep > 0.0).then_some(min_sep);
    let mut importer = Importer::new(cde_config, None, min_item_separation, None);
    // Auto collision-footprint decimation: enabled whenever a separation is requested (`min_sep == 0`
    // needs no offset and so no superset margin). Applied symmetrically to every imported hazard —
    // items (Inflate), the container boundary and holes (Deflate/Inflate) — but only takes effect on
    // HIGH-VERTEX shapes; `convert_to_internal` gates per-shape on `DECIMATION_MIN_VERTICES`, so simple
    // parts and axis-aligned sheets keep the exact offset path (and the determinism golden) unchanged.
    importer.shape_modify_config.collision_decimation =
        (min_sep > 0.0).then_some(min_sep * DECIMATION_TOL_FRACTION);

    // Per-item rotations: degrees for the importer's metadata, radians for our sampler. An empty set
    // for an item ⇒ `{0}` (no rotation) — the same normalization the single-set path applies, now
    // applied independently per item type.
    let rotations_deg_per_item: Vec<Vec<Scalar>> = rotations_deg
        .iter()
        .map(|r| if r.is_empty() { vec![0.0] } else { r.clone() })
        .collect();
    let rotations_rad: Vec<Vec<Scalar>> = rotations_deg_per_item
        .iter()
        .map(|r| r.iter().map(|d| d.to_radians()).collect())
        .collect();

    let container = import_container_with_holes(&importer, container, holes)?;

    // Import items. A malformed item ⇒ that whole type is unplaced. High-vertex curved parts get
    // their collision footprint decimated by the importer's `collision_decimation` (gated per-shape in
    // `convert_to_internal`); `shape_orig` — which drives the reported placement frame — is always the
    // untouched original outline. Each item carries its own `allowed_orientations`, so the separation
    // search (which reads `item.allowed_rotation`) honours the per-item set automatically.
    let mut entities: Vec<Option<Item>> = Vec::with_capacity(items.len());
    for (i, outline) in items.iter().enumerate() {
        let ext_item = ExtItem {
            id: i as u64,
            allowed_orientations: Some(rotations_deg_per_item[i].clone()),
            shape: ExtShape::SimplePolygon(ext_spolygon(outline)),
            min_quality: None,
        };
        entities.push(importer.import_item(&ext_item).ok());
    }

    Some(Problem {
        entities,
        container,
        rotations_deg: rotations_deg_per_item,
        rotations_rad,
    })
}

/// The full nest pipeline behind [`nest`] / [`nest_per_item`] / the multi-start drivers.
#[must_use]
#[allow(clippy::too_many_arguments)]
fn nest_core(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
    seed: u64,
    budget: u64,
    insertion_order: InsertionOrder,
) -> NestSolution {
    assert_eq!(
        items.len(),
        qty.len(),
        "items and qty must be the same length"
    );
    assert_eq!(
        items.len(),
        rotations_deg.len(),
        "items and per-item rotations must be the same length"
    );

    let Some(problem) = import_problem(items, container, holes, min_sep, rotations_deg) else {
        return NestSolution {
            placements: vec![],
            unplaced: all_unplaced(qty),
        };
    };
    nest_core_imported(
        &problem,
        qty,
        seed,
        budget,
        insertion_order,
        PlacementStrategy::Sampling,
        None,
    )
}

/// The placement pipeline over an already-imported [`Problem`] — one multi-start start's worth of
/// work. Byte-identical to the pre-hoist `nest_core` for the same inputs (Sampling strategy).
/// Under [`PlacementStrategy::Nfp`] the constructive phase is the NFP placer (docs/03 §5) over the
/// shared prebuilt `nfp_cache`; the separation tail runs unchanged in both modes.
#[allow(clippy::too_many_arguments)]
fn nest_core_imported(
    problem: &Problem,
    qty: &[usize],
    seed: u64,
    budget: u64,
    insertion_order: InsertionOrder,
    strategy: PlacementStrategy,
    nfp_cache: Option<&nfp::NfpCache>,
) -> NestSolution {
    let Problem {
        entities,
        container,
        rotations_deg: _,
        rotations_rad: rotations_rad_per_item,
    } = problem;
    let items_len = entities.len();

    let mut layout = Layout::new(container.clone());
    let mut prng = Prng::seed_from_u64(seed);

    // Placement order: largest items first (descending CD-shape diameter); stable on ties. Under
    // `Jittered` the diameters are first scaled by seeded per-type noise factors — drawn here,
    // BEFORE any placement sampling, in ascending-id order (a fixed draw order is part of the
    // determinism contract). `Canonical` draws nothing, so the single-start PRNG stream (and the
    // existing goldens) are untouched.
    let sort_keys: Vec<Scalar> = entities
        .iter()
        .map(|e| {
            e.as_ref().map_or(0.0, |item| {
                let d = item.shape_cd.diameter;
                match insertion_order {
                    InsertionOrder::Canonical => d,
                    InsertionOrder::Jittered => {
                        d * prng.range(1.0 - ORDER_JITTER, 1.0 + ORDER_JITTER)
                    }
                }
            })
        })
        .collect();
    let mut order: Vec<usize> = (0..items_len).filter(|&i| entities[i].is_some()).collect();
    // Descending; `total_cmp` is a deterministic total order (keys are finite for valid polygons)
    // and the stable sort keeps ascending-id order on exact ties.
    order.sort_by(|&a, &b| sort_keys[b].total_cmp(&sort_keys[a]));

    let mut placed_per_type = vec![0usize; items_len];
    match strategy {
        PlacementStrategy::Sampling => {
            constructive_fill(
                &mut layout,
                entities,
                &order,
                qty,
                rotations_rad_per_item,
                &mut prng,
                budget,
                &mut placed_per_type,
            );

            // Improvement: compact placed items toward the bottom-left, then fill freed space.
            // Fixed number of rounds (no wall clock); deterministic via the same seeded PRNG stream.
            improve::improve(
                &mut layout,
                entities,
                &order,
                qty,
                rotations_rad_per_item,
                &mut prng,
                budget,
                IMPROVE_ROUNDS,
                &mut placed_per_type,
            );
        }
        PlacementStrategy::Nfp => {
            let cache = nfp_cache.expect("NFP strategy requires a prebuilt cache");
            let mut placed_obs: Vec<nfp::PlacedObstacle> = Vec::new();
            let mut stats = nfp::place::NfpPlaceStats::default();
            // Construction + exactly ONE refill pass (docs/03 §5.3): the slide compaction is
            // skipped (it would smear the □E backoff), so a second identical pass — which can
            // exploit space opened by later types' fallback placements — is all a refill can do.
            for _ in 0..2 {
                nfp::place::place_pass(
                    &mut layout,
                    entities,
                    &order,
                    qty,
                    rotations_rad_per_item,
                    cache,
                    &mut prng,
                    budget,
                    &mut placed_obs,
                    &mut placed_per_type,
                    &mut stats,
                );
            }
            // Belt-and-braces (docs/03 §9.2): an NFP construction can never leave an infeasible
            // layout — every pose passed the CDE arbiter.
            debug_assert!(
                layout.is_feasible(),
                "NFP construction left an infeasible layout"
            );
        }
    }

    // Separation search (Phase 2b): for any still-unplaced part, allow overlap then shove neighbours
    // apart (sparrow GLS) to discover interlocking arrangements greedy construction cannot reach. A
    // no-op when everything already placed, so the dense rectangular cases pay nothing.
    sep::run_separation(
        &mut layout,
        entities,
        &order,
        qty,
        &mut prng,
        &mut placed_per_type,
    );

    // NOTE(2026-07-09): a compression phase (sparrow's compress loop as a stepping virtual-wall
    // keep-out + re-separate + refill) was implemented here, measured, and REVERTED: zero density
    // change on every probe (rect/brick/pentagon/mixed/L-sheet, all seeds) at 2–3.5× the runtime.
    // Mechanism: in a fixed bin, `sep::try_insert` already seeds each unplaced part at its
    // lowest-overlap pose and lets the GLS move every neighbour — a part-sized, perfectly-targeted
    // squeeze — so an untargeted global wall squeeze is subsumed. See docs/02 §11.2.

    let placements = extract_placements(&layout, entities);

    let mut unplaced = vec![];
    for (i, (&want, &got)) in qty.iter().zip(&placed_per_type).enumerate() {
        for _ in got..want {
            unplaced.push(i);
        }
    }

    NestSolution {
        placements,
        unplaced,
    }
}

/// Runs the nest from `n_starts` decorrelated seeds and returns the **densest** result — the
/// deterministic best-of-K "multi-start". A single greedy construction lands in a *seed-dependent
/// basin*; sweeping several seeds and keeping the best lifts packing on heterogeneous parts (measured:
/// 13×7 bricks 91.9 % → 95.5 % at K=16) at no determinism cost. Applies **one** rotation set to every
/// item; for a per-item set use [`nest_multistart_per_item`].
///
/// * `n_starts` — number of independent constructions (clamped to ≥ 1). **`n_starts == 1` is
///   byte-identical to [`nest`]** with the same seed, so the existing determinism golden is untouched.
/// * every other argument carries its [`nest`] meaning. Start *k* uses `seed.wrapping_add(k)`; the
///   PRNG's `SplitMix64` expansion decorrelates adjacent seeds into well-separated streams.
///
/// The K starts are split between two diversity axes in contiguous blocks (v0.5, a
/// placement-changing change for `n_starts > 1` vs v0.4): the **first `⌈K/2⌉` starts** keep the
/// canonical largest-first insertion order and diversify through sampling noise alone; the
/// **remaining starts** additionally re-sort the insertion order under seeded multiplicative key
/// noise — breadth over the order dimension, which pays on mixes where largest-diameter-first is
/// misleading (e.g. long skinny parts; measured +1.0 pp mean on a strips+squares corpus at K=8,
/// ~no cost on similar-diameter mixes — `examples/orderdiv.rs`). Because the canonical block is
/// contiguous from `seed`, doubling `n_starts` keeps every canonical stream the smaller run
/// explored — the old best-of-K is a floor for the new best-of-2K at the same seed.
///
/// Determinism: each start is a byte-stable pipeline whose insertion order is a pure function of
/// `(seed, k, inputs)`; the keep-best reduction maximises the total placed **area** (a
/// deterministic, fixed-order float sum compared via `total_cmp`) and keeps the earliest *k* on a
/// tie — the chosen layout is byte-identical for the same arguments.
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_multistart(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Scalar],
    seed: u64,
    budget: u64,
    n_starts: usize,
) -> NestSolution {
    let rotations_per_item = vec![rotations_deg.to_vec(); items.len()];
    nest_multistart_per_item(
        items,
        qty,
        container,
        holes,
        min_sep,
        &rotations_per_item,
        seed,
        budget,
        n_starts,
    )
}

/// [`nest_multistart`] with a **distinct allowed-rotation set per item type** (the [`nest_per_item`]
/// semantics): `rotations_deg[k]` applies to `items[k]`. Same best-of-K determinism contract.
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_multistart_per_item(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    container: &[[Scalar; 2]],
    holes: &[Vec<[Scalar; 2]>],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
    seed: u64,
    budget: u64,
    n_starts: usize,
) -> NestSolution {
    assert_eq!(
        items.len(),
        qty.len(),
        "items and qty must be the same length"
    );
    assert_eq!(
        items.len(),
        rotations_deg.len(),
        "items and per-item rotations must be the same length"
    );
    let starts = n_starts.max(1);
    let areas: Vec<Scalar> = items.iter().map(|o| polygon_area(o)).collect();

    // Import ONCE (the N1a hoist); all K starts share the immutable `Problem` read-only.
    let Some(problem) = import_problem(items, container, holes, min_sep, rotations_deg) else {
        return NestSolution {
            placements: vec![],
            unplaced: all_unplaced(qty),
        };
    };

    // Run the K independent starts (sequentially by default; on threads under the `parallel` feature —
    // byte-identical either way). Returned as `(solution, placed_area)` in k = 0..starts order.
    let runs = run_starts(&problem, qty, seed, budget, starts, &areas);

    // Keep-best reduction in canonical k order: strictly-greater placed area wins, an exact tie keeps
    // the earliest k (lowest seed offset). A single `total_cmp` per step on each solution's own
    // canonical area sum — no cross-solution/cross-thread float reduction — so the chosen layout is
    // byte-identical for the same arguments, sequential or parallel.
    let mut best: Option<(NestSolution, Scalar)> = None;
    for (sol, area) in runs {
        let better = best
            .as_ref()
            .is_none_or(|(_, best_area)| area.total_cmp(best_area) == Ordering::Greater);
        if better {
            best = Some((sol, area));
        }
    }
    best.expect("n_starts is clamped to >= 1, so at least one solution is produced")
        .0
}

/// Runs `starts` independent constructions over one shared imported [`Problem`], start *k* at
/// `seed.wrapping_add(k)`, returning `(solution, placed_area)` in `0..starts` order.
/// **Sequential** build: a plain loop.
#[cfg(not(feature = "parallel"))]
#[allow(clippy::too_many_arguments)]
fn run_starts_with(
    problem: &Problem,
    qty: &[usize],
    seed: u64,
    budget: u64,
    starts: usize,
    areas: &[Scalar],
    strategy: PlacementStrategy,
    nfp_cache: Option<&nfp::NfpCache>,
) -> Vec<(NestSolution, Scalar)> {
    (0..starts as u64)
        .map(|k| {
            let sol = multistart_start_imported(
                problem,
                qty,
                seed,
                budget,
                k,
                starts as u64,
                strategy,
                nfp_cache,
            );
            let area = placed_area(&sol, areas);
            (sol, area)
        })
        .collect()
}

/// The Sampling-mode shim (the pre-NFP `run_starts` semantics, byte-frozen).
fn run_starts(
    problem: &Problem,
    qty: &[usize],
    seed: u64,
    budget: u64,
    starts: usize,
    areas: &[Scalar],
) -> Vec<(NestSolution, Scalar)> {
    run_starts_with(
        problem,
        qty,
        seed,
        budget,
        starts,
        areas,
        PlacementStrategy::Sampling,
        None,
    )
}

/// Runs `starts` independent constructions concurrently on scoped threads (one per start), returning
/// `(solution, placed_area)` in `0..starts` order — **byte-identical** to the sequential build: each
/// start is the self-contained [`multistart_start_imported`] (own PRNG, own `Layout`; the shared
/// [`Problem`] is IMMUTABLE — no interior mutability — so no shared *mutable* state crosses threads;
/// the identical per-start seed + order policy as the sequential build), the results are collected
/// in `k` order via ordered join handles, and the caller's keep-best reduction runs afterwards in
/// that same fixed order, so completion order is irrelevant and no float sum ever crosses a thread.
/// This is the one sanctioned use of threads (the multi-start meta-loop only — never inside a
/// placement search); the cross-platform golden run under `--features parallel` is the standing
/// proof it matches the sequential snapshot.
#[cfg(feature = "parallel")]
#[allow(clippy::too_many_arguments)]
fn run_starts_with(
    problem: &Problem,
    qty: &[usize],
    seed: u64,
    budget: u64,
    starts: usize,
    areas: &[Scalar],
    strategy: PlacementStrategy,
    nfp_cache: Option<&nfp::NfpCache>,
) -> Vec<(NestSolution, Scalar)> {
    std::thread::scope(|scope| {
        let handles: Vec<_> = (0..starts as u64)
            .map(|k| {
                scope.spawn(move || {
                    // The same `multistart_start_imported` as the sequential build — the per-start
                    // seed and order policy have a single definition, so the two builds cannot
                    // drift. The `Problem` and the optional `NfpCache` cross the threads as
                    // immutable references (no interior mutability — the sanctioned-exception
                    // argument, docs/03 §6/§8 rule 9).
                    let sol = multistart_start_imported(
                        problem,
                        qty,
                        seed,
                        budget,
                        k,
                        starts as u64,
                        strategy,
                        nfp_cache,
                    );
                    let area = placed_area(&sol, areas);
                    (sol, area)
                })
            })
            .collect();
        // Join in spawn (k) order — the returned Vec is ordered by k regardless of finish order.
        handles
            .into_iter()
            .map(|h| h.join().expect("a multi-start nest thread panicked"))
            .collect()
    })
}

/// Nests `items` (demand `qty`) across several `sheets` in order: each sheet is filled with whatever
/// demand remains, then the rest spills to the next. Returns the placements per sheet plus the global
/// unplaced. Applies **one** allowed-rotation set to every item; for a distinct set per item type use
/// [`nest_multi_per_item`].
///
/// Determinism: each sheet is nested with a seed derived deterministically from `seed` and the sheet
/// index, so the whole result is byte-identical for the same arguments. `min_sep`, `rotations_deg`,
/// and `budget` carry the same meaning as in [`nest`].
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_multi(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    sheets: &[Sheet],
    min_sep: Scalar,
    rotations_deg: &[Scalar],
    seed: u64,
    budget: u64,
) -> MultiSheetSolution {
    nest_multi_multistart(items, qty, sheets, min_sep, rotations_deg, seed, budget, 1)
}

/// Like [`nest_multi`], but with a **distinct allowed-rotation set per item type** — `rotations_deg[k]`
/// applies to `items[k]` (`rotations_deg.len() == items.len()`). Carries the per-item semantics of
/// [`nest_per_item`] across the multi-sheet spill. Same determinism contract as [`nest_multi`].
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_multi_per_item(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    sheets: &[Sheet],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
    seed: u64,
    budget: u64,
) -> MultiSheetSolution {
    nest_multi_multistart_per_item(items, qty, sheets, min_sep, rotations_deg, seed, budget, 1)
}

/// [`nest_multi`] with **deterministic best-of-K multi-start applied to every sheet**: each sheet is
/// packed with the densest of `n_starts` decorrelated-seed runs *before* the leftover demand spills to
/// the next. Maximising each sheet's fill directly reduces what spills forward, so fewer sheets / less
/// material are used on a mixed-parts job. Applies **one** rotation set to every item; for a per-item
/// set use [`nest_multi_multistart_per_item`].
///
/// `n_starts` is clamped to ≥ 1; **`n_starts == 1` is byte-identical to [`nest_multi`]**, so existing
/// behaviour is unchanged. Same determinism contract — the per-sheet best-of-K is byte-deterministic
/// (see [`nest_multistart`]); under the `parallel` feature each sheet's K starts run on threads.
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_multi_multistart(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    sheets: &[Sheet],
    min_sep: Scalar,
    rotations_deg: &[Scalar],
    seed: u64,
    budget: u64,
    n_starts: usize,
) -> MultiSheetSolution {
    let rotations_per_item = vec![rotations_deg.to_vec(); items.len()];
    nest_multi_multistart_per_item(
        items,
        qty,
        sheets,
        min_sep,
        &rotations_per_item,
        seed,
        budget,
        n_starts,
    )
}

/// [`nest_multi_multistart`] with a **distinct allowed-rotation set per item type** (the
/// [`nest_per_item`] semantics). Each sheet runs a best-of-`n_starts` pack against the remaining
/// demand; `n_starts == 1` reduces to [`nest_multi_per_item`] byte-for-byte.
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn nest_multi_multistart_per_item(
    items: &[Vec<[Scalar; 2]>],
    qty: &[usize],
    sheets: &[Sheet],
    min_sep: Scalar,
    rotations_deg: &[Vec<Scalar>],
    seed: u64,
    budget: u64,
    n_starts: usize,
) -> MultiSheetSolution {
    assert_eq!(
        items.len(),
        qty.len(),
        "items and qty must be the same length"
    );
    assert_eq!(
        items.len(),
        rotations_deg.len(),
        "items and per-item rotations must be the same length"
    );

    let mut remaining = qty.to_vec();
    let mut per_sheet = Vec::with_capacity(sheets.len());

    for (i, sheet) in sheets.iter().enumerate() {
        // A distinct, deterministic per-sheet seed (SplitMix64 in the PRNG de-correlates adjacent
        // seeds, so `seed + i` gives well-separated streams). Each sheet's K best-of-K runs then
        // derive from that seed (`sheet_seed + k`); the K runs of a given sheet are decorrelated from
        // each other — the property best-of-K relies on — independent of the cross-sheet stride.
        let sheet_seed = seed.wrapping_add(i as u64);
        let sol = nest_multistart_per_item(
            items,
            &remaining,
            &sheet.outline,
            &sheet.holes,
            min_sep,
            rotations_deg,
            sheet_seed,
            budget,
            n_starts,
        );

        for p in &sol.placements {
            remaining[p.item] -= 1;
        }
        per_sheet.push(sol.placements);

        if remaining.iter().all(|&r| r == 0) {
            break; // everything placed — no need to touch the remaining sheets
        }
    }

    // Keep `per_sheet` index-parallel with `sheets`: any trailing sheets we broke out of (because
    // demand ran out) get an empty placement list, so `per_sheet[i]` is always valid for every sheet.
    per_sheet.resize_with(sheets.len(), Vec::new);

    let unplaced = remaining
        .iter()
        .enumerate()
        .flat_map(|(i, &n)| std::iter::repeat_n(i, n))
        .collect();

    MultiSheetSolution {
        per_sheet,
        unplaced,
    }
}

/// Greedily places every requested instance (largest-first) at its lowest-loss feasible pose.
/// `rotations_rad` is indexed by item id, so each type samples from its own orientation set.
#[allow(clippy::too_many_arguments)]
fn constructive_fill(
    layout: &mut Layout,
    entities: &[Option<Item>],
    order: &[usize],
    qty: &[usize],
    rotations_rad: &[Vec<Scalar>],
    prng: &mut Prng,
    budget: u64,
    placed_per_type: &mut [usize],
) {
    for &item_id in order {
        let item = entities[item_id].as_ref().unwrap();
        while placed_per_type[item_id] < qty[item_id] {
            match search::search(layout.cde(), item, &rotations_rad[item_id], prng, budget) {
                Some(d_transf) => {
                    improve::place_dropped(layout, item, d_transf);
                    placed_per_type[item_id] += 1;
                }
                None => break, // no remaining instance of this type fits anywhere
            }
        }
    }
}

/// Converts the layout's placed items into anchor-free [`Placement`]s.
fn extract_placements(layout: &Layout, entities: &[Option<Item>]) -> Vec<Placement> {
    layout
        .placed_items
        .values()
        .map(|pi| {
            let item = entities[pi.item_id].as_ref().unwrap();
            // The original outline's centroid = -(centering pre-transform translation).
            let (px, py) = item.shape_orig.pre_transform.translation();
            let centroid = (-px, -py);
            let (x, y, rotation_deg) = search::original_to_placed(&pi.d_transf, centroid);
            Placement {
                item: pi.item_id,
                x,
                y,
                rotation_deg,
            }
        })
        .collect()
}

/// Absolute polygon area (shoelace) of an item-local `outline`. Pure `+ − ×` ⇒ deterministic and
/// byte-identical cross-platform; used only to rank multi-start results by total placed area.
fn polygon_area(outline: &[[Scalar; 2]]) -> Scalar {
    let n = outline.len();
    if n < 3 {
        return 0.0;
    }
    let mut acc: Scalar = 0.0;
    for i in 0..n {
        let j = (i + 1) % n;
        acc += outline[i][0] * outline[j][1] - outline[j][0] * outline[i][1];
    }
    (0.5 * acc).abs()
}

/// Total placed area of a solution = Σ area(item) over its placements, summed in the solution's own
/// (deterministic) placement order. The multi-start objective — higher = denser packing / utilization.
fn placed_area(sol: &NestSolution, areas: &[Scalar]) -> Scalar {
    sol.placements.iter().map(|p| areas[p.item]).sum()
}

/// Every requested instance, marked unplaced (used when the container itself fails to import).
fn all_unplaced(qty: &[usize]) -> Vec<usize> {
    qty.iter()
        .enumerate()
        .flat_map(|(i, &n)| std::iter::repeat_n(i, n))
        .collect()
}

/// Re-export for callers that want to drive the per-item search directly.
pub use search::search;
