// VENDORED in part — geo-buffer 0.2.0 (https://crates.io/crates/geo-buffer), Apache-2.0,
// © Teneleven Corp / Inseop Youn. See buffer/NOTICE for the license and the list of changes.
//
// What is left of upstream's straight-skeleton offsetter is its corner arithmetic (`util/` and
// `offset_corners`), kept so that offsets of ordinary outlines match upstream's up to rounding. Its event
// search is gone: it could return wrong outlines or grow without end on near-degenerate input. An offset that
// would need it is built by `crate::exact_offset` instead.
//
// DETERMINISM(ironnest): trig runs on the pure-Rust `libm` crate (upstream used std `sin`/`cos`, which
// differ in the last ULPs across platforms). The lint allows below exempt the vendored style from our
// pedantic gate and keep the determinism lints active.
#![allow(
    clippy::pedantic,
    clippy::nursery,
    clippy::complexity,
    clippy::style,
    clippy::perf,
    clippy::correctness,
    clippy::suspicious,
    unused
)]

//! Offsets a polygon corner by corner (from `geo-buffer`).

pub mod util;

pub use util::{Coordinate, Ray};

/// A vertex of the offset ring before rounding.
struct RingCorner {
    /// Where the two offset edges meet.
    miter: Coordinate,
    /// How much of each adjacent offset edge the arc replaces (0 if not rounded).
    setback: f64,
    /// Unit normals of the two edges, for a convex corner.
    arc: Option<(Ray, Ray)>,
}

/// Largest angle (radians) one straight segment of a rounded corner may span.
const MAX_ARC_STEP: f64 = 0.1;

/// How far out a vertex of a rounded corner can lie, relative to the radius: just over
/// `1 / cos(MAX_ARC_STEP / 2)`.
pub const MAX_ARC_OVERSHOOT: f64 = 1.001_26;

/// Pushes the rounded corner from `left` to `right` (unit normals sharing one origin) as a polyline
/// AROUND the arc of the given `radius`.
///
/// MODIFIED(ironnest): upstream put the vertices ON the arc, so every chord cut inside it and the
/// offset came out up to `1 - cos(0.05)` (0.125 %) of `radius` too small. The segments here are
/// tangent to the arc instead, so the offset is never smaller than `radius` (and at most
/// `1 / cos(0.05) - 1`, 0.125 %, larger, at a vertex). The first and last segments lie on the offset
/// edges themselves, and their vertices are built from those edges' normals, so an axis-aligned
/// edge keeps its exact offset coordinate.
pub(crate) fn push_circumscribed_arc(
    crdv: &mut Vec<Coordinate>,
    left: &Ray,
    right: &Ray,
    radius: f64,
    orient: bool,
) {
    let dir = if orient { 1. } else { -1. };
    let mut sweep = dir
        * libm::atan2(
            left.angle.outer_product(&right.angle),
            left.angle.inner_product(&right.angle),
        );
    if sweep < -std::f64::consts::FRAC_PI_2 {
        // A half turn (an edge doubling back on itself) that rounding gave the wrong sign.
        sweep += std::f64::consts::TAU;
    }
    if sweep <= 0. {
        // No arc to go around (collinear edges).
        crdv.push(left.point_by_ratio(radius));
        crdv.push(right.point_by_ratio(radius));
        return;
    }
    let n = f64::max(f64::ceil(sweep / MAX_ARC_STEP), 1.) as usize;
    let step = sweep / n as f64;
    let half_tan = libm::tan(step / 2.);
    // The point where the tangents at `normal` and at `normal` turned by `side * step` meet.
    let corner = |normal: Coordinate, side: f64| -> Coordinate {
        let tangent: Coordinate = (-normal.1, normal.0).into();
        left.origin + (normal + tangent * (side * half_tan)) * radius
    };
    crdv.push(corner(left.angle, dir));
    for k in 1..n.saturating_sub(1) {
        crdv.push(corner(left.rotate_by(dir * step * k as f64).angle, dir));
    }
    if n > 1 {
        crdv.push(corner(right.angle, -dir));
    }
}

/// Offsets the counter-clockwise ring `pts` by `distance`, outwards (`inflate`) or inwards, by moving
/// every edge and joining neighbours with a mitre or a rounded corner.
///
/// `None` if an edge is too short for the corners at its ends: the true outline then lacks that edge or
/// cuts an arc short. Edges far apart on the ring can still run into each other, so the caller must
/// check the result.
pub fn offset_corners(pts: &[Coordinate], distance: f64, inflate: bool) -> Option<Vec<Coordinate>> {
    let n = pts.len();
    let corners: Vec<RingCorner> = (0..n)
        .map(|i| {
            ring_corner(
                pts[(i + n - 1) % n],
                pts[i],
                pts[(i + 1) % n],
                distance,
                inflate,
            )
        })
        .collect();
    for i in 0..n {
        let j = (i + 1) % n;
        let edge = pts[j] - pts[i];
        // Signed: an edge that the offset turned round has a negative length.
        let len = (corners[j].miter - corners[i].miter).inner_product(&edge) / edge.norm();
        if !(corners[i].setback + corners[j].setback <= len + 1e-9 * (1. + len.abs())) {
            return None;
        }
    }
    let mut ring = Vec::new();
    for c in &corners {
        match &c.arc {
            Some((left, right)) => {
                push_circumscribed_arc(&mut ring, left, right, distance, inflate);
            }
            None => ring.push(c.miter),
        }
    }
    Some(ring)
}

/// The corner of the offset ring at `cur`, between its neighbours `prev` and `next`.
fn ring_corner(
    prev: Coordinate,
    cur: Coordinate,
    next: Coordinate,
    distance: f64,
    inflate: bool,
) -> RingCorner {
    let lray = Ray::new(cur, prev);
    let rray = Ray::new(cur, next);
    let mut cray = lray.bisector(&rray, cur, !inflate);
    // Relative to the corner. Upstream added its position and subtracted it again, which loses precision
    // far from the origin.
    let reach = f64::abs(cray.angle.outer_product(&rray.angle)) / rray.angle.norm();
    cray.angle = cray.angle / reach;
    let miter = cray.point_by_ratio(distance);
    if (lray.angle + cray.angle).norm() > (lray.angle - cray.angle).norm() {
        return RingCorner {
            miter,
            setback: 0.,
            arc: None,
        };
    }
    let side = if inflate { 1. } else { -1. };
    let mut left = Ray {
        origin: cur,
        angle: (-lray.angle.1 * side, lray.angle.0 * side).into(),
    };
    let mut right = Ray {
        origin: cur,
        angle: (rray.angle.1 * side, -rray.angle.0 * side).into(),
    };
    left.normalize();
    right.normalize();
    RingCorner {
        miter,
        setback: (left.point_by_ratio(distance) - miter).norm(),
        arc: Some((left, right)),
    }
}
