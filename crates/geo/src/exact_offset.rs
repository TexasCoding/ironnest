// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! The offset of a simple polygon by its definition: the polygon plus (or minus) a band of the given
//! width along its boundary. The band is one rectangle per edge and one wedge per corner that turns
//! away from it, united by `i_overlay` on an integer grid.
//!
//! Slower than moving the edges one by one (`crate::buffer`), but right where that is not: an arc that
//! reaches past a short neighbouring edge is cut where it meets the next wall, and lost edges vanish.
//!
//! DETERMINISM(ironnest): `libm` trig and integer booleans. The grid is a power of two, so scaling is
//! exact and `round` is the only lossy step.

use std::collections::BTreeMap;

use i_overlay::core::fill_rule::FillRule;
use i_overlay::core::overlay::{Overlay, ShapeType};
use i_overlay::core::overlay_rule::OverlayRule;
use i_overlay::i_float::int::point::IntPoint;

use crate::Scalar;
use crate::buffer::{Ray, push_circumscribed_arc};
use crate::primitives::Point;
use crate::shape_modification::ShapeModifyMode;

type IntRing = Vec<IntPoint<i64>>;

/// Grids to try in turn, as bits per coordinate. The first is near the precision of `f64` itself, and
/// far inside `i_overlay`'s exact range. Where the result almost touches itself (a neck twice the
/// distance wide, doubled vertices), rounding can leave it self-crossing; a coarser grid with a margin
/// closes the neck or merges the vertices.
pub(crate) const GRID_BITS: [i32; 4] = [50, 40, 30, 24];

/// Extra distance on the coarser grids, in grid units: more than rounding and [`COLLINEAR_TOL`] can
/// take away.
const MARGIN: Scalar = 16.0;

/// Vertices within this many grid units of the line through their neighbours are dropped.
const COLLINEAR_TOL: Scalar = 8.0;

/// Offsets the counter-clockwise outline `pts` by `distance`. Returns the outer ring of the largest
/// piece and the distance it was built with, or `None` if nothing is left.
pub(crate) fn exact_offset(
    pts: &[Point],
    mode: ShapeModifyMode,
    distance: Scalar,
    grid_bits: i32,
) -> Option<(Vec<Point>, Scalar)> {
    let mut grid = Grid::around(pts, 2.0 * distance, grid_bits);
    let margin = if grid_bits == GRID_BITS[0] {
        0.0
    } else {
        MARGIN
    };
    let distance = distance + margin / grid.scale;
    // An edge shorter than the grid has no meaningful direction: keep one vertex per grid point.
    let mut pts = pts.to_vec();
    pts.dedup_by_key(|p| grid.key(*p));
    while pts.len() > 1 && grid.key(pts[0]) == grid.key(pts[pts.len() - 1]) {
        pts.pop();
    }
    if pts.len() < 2 {
        return None;
    }

    let (band, rule) = match mode {
        ShapeModifyMode::Inflate => (ShapeType::Subject, OverlayRule::Subject),
        ShapeModifyMode::Deflate => (ShapeType::Clip, OverlayRule::Difference),
    };
    let mut ov: Overlay<i64> = Overlay::new(pts.len() * 8);
    ov.add_contour(&grid.ring(&pts), ShapeType::Subject);
    for piece in band_pieces(&pts, mode, distance) {
        ov.add_contour(&grid.ring(&piece), band);
    }
    let outer = ov
        .overlay(rule, FillRule::NonZero)
        .into_iter()
        .filter_map(|shape| shape.into_iter().next())
        .max_by_key(|ring| area2(ring).abs())?;
    let ring: Vec<Point> = outer.iter().map(|p| grid.point(*p)).collect();
    let ring = strip_collinear(&ring, COLLINEAR_TOL / grid.scale);
    (!is_sliver(&ring)).then_some((ring, distance))
}

/// `((x_min, x_max), (y_min, y_max))`.
fn bounds(pts: &[Point]) -> ((Scalar, Scalar), (Scalar, Scalar)) {
    let along = |coord: fn(&Point) -> Scalar| {
        pts.iter()
            .map(coord)
            .fold((Scalar::INFINITY, Scalar::NEG_INFINITY), |(lo, hi), v| {
                (lo.min(v), hi.max(v))
            })
    };
    (along(|p| p.0), along(|p| p.1))
}

/// Area shared by two simple polygons, by an integer intersection; `0` if they only touch. Unlike a
/// test of edge against edge it cannot miss outlines that overlap along a common line.
#[must_use]
pub fn overlap_area(a: &[Point], b: &[Point]) -> Scalar {
    overlay_area(a, b, OverlayRule::Intersect)
}

/// Area of simple polygon `a` outside `b`; `0` if that is no more than rounding. See [`overlap_area`].
#[must_use]
pub fn area_outside(a: &[Point], b: &[Point]) -> Scalar {
    overlay_area(a, b, OverlayRule::Difference)
}

fn overlay_area(a: &[Point], b: &[Point], rule: OverlayRule) -> Scalar {
    let mut grid = Grid::around(&[a, b].concat(), 0.0, GRID_BITS[0]);
    let mut ov: Overlay<i64> = Overlay::new(a.len() + b.len());
    ov.add_contour(&grid.ring(a), ShapeType::Subject);
    ov.add_contour(&grid.ring(b), ShapeType::Clip);
    let twice: i128 = ov
        .overlay(rule, FillRule::NonZero)
        .iter()
        .flatten()
        .filter(|ring| !within_rounding(ring))
        .map(|ring| area2(ring))
        .sum();
    #[allow(clippy::cast_precision_loss)] // a relative error of 2^-53 is fine
    {
        twice.abs() as Scalar / 2.0 / grid.scale / grid.scale
    }
}

/// The simple polygons that `ring` consists of if it touches itself, as a clipped concave outline can.
/// Leaves out pieces no wider than rounding.
#[must_use]
pub fn simple_pieces(ring: &[Point]) -> Vec<Vec<Point>> {
    let mut grid = Grid::around(ring, 0.0, GRID_BITS[0]);
    let mut ov: Overlay<i64> = Overlay::new(ring.len());
    ov.add_contour(&grid.ring(ring), ShapeType::Subject);
    ov.overlay(OverlayRule::Subject, FillRule::NonZero)
        .into_iter()
        .filter_map(|shape| shape.into_iter().next())
        .filter(|piece| !within_rounding(piece))
        .map(|piece| piece.iter().map(|p| grid.point(*p)).collect())
        .collect()
}

/// A slightly larger outline around a sliver too thin for [`SPolygon::new`](crate::primitives::SPolygon),
/// which needs a point well inside (it looks on a raster of 1/1024 of the size). `None` if there is none.
#[must_use]
pub fn cover_sliver(ring: &[Point]) -> Option<Vec<Point>> {
    let ((x0, x1), (y0, y1)) = bounds(ring);
    let (w, h) = (x1 - x0, y1 - y0);
    let size = w.max(h);
    let farthest = x0.abs().max(x1.abs()).max(y0.abs()).max(y1.abs());
    let min = 2.0 * MIN_SIZE * farthest;
    if size < min || w.min(h) <= size / 256.0 {
        // Along an axis, or too small to have an inside at all: the bounding box is the tighter cover,
        // and its middle is easy to find. Its sides must stand out from the rounding of its coordinates.
        let (x, y) = (x0 + w / 2.0, y0 + h / 2.0);
        let (x0, x1) = (x0.min(x - min), x1.max(x + min));
        let (y0, y1) = (y0.min(y - min), y1.max(y + min));
        let corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)];
        return Some(corners.map(|(x, y)| Point(x, y)).to_vec());
    }
    let mut ccw = ring.to_vec();
    let mut grid = Grid::around(ring, 0.0, GRID_BITS[0]);
    if area2(&grid.keys(ring)) < 0 {
        ccw.reverse();
    }
    exact_offset(&ccw, ShapeModifyMode::Inflate, size / 512.0, GRID_BITS[0]).map(|(ring, _)| ring)
}

/// Whether `ring` is at most a few grid units wide: what rounding makes of two outlines in contact.
fn within_rounding(ring: &[IntPoint<i64>]) -> bool {
    let extent = |coord: fn(&IntPoint<i64>) -> i64| {
        let values = || ring.iter().map(coord);
        i128::from(values().max().unwrap_or(0) - values().min().unwrap_or(0))
    };
    area2(ring).abs() <= 2 * 8 * (extent(|p| p.x) + extent(|p| p.y))
}

/// Smallest usable size of a shape relative to its coordinates: enough for `compute_pole` to halve its
/// bounding square ten times, and the quadtree a few, before they run out of floating-point numbers.
const MIN_SIZE: Scalar = 2048.0 * Scalar::EPSILON;

/// Whether `ring` has next to no width, or is next to nothing at all: what rounding leaves of a shape
/// that an inward offset has used up.
pub(crate) fn is_sliver(ring: &[Point]) -> bool {
    let ((x0, x1), (y0, y1)) = bounds(ring);
    let size = (x1 - x0) + (y1 - y0);
    let area2: Scalar = (0..ring.len())
        .map(|i| {
            let (a, b) = (ring[i], ring[(i + 1) % ring.len()]);
            (a.0 - x0) * (b.1 - y0) - (b.0 - x0) * (a.1 - y0)
        })
        .sum();
    let farthest = x0.abs().max(x1.abs()).max(y0.abs()).max(y1.abs());
    ring.len() < 3 || size <= MIN_SIZE * farthest || area2.abs() <= 1e-9 * size * size
}

/// The rectangles and wedges within `distance` of the outline, on the outside (`Inflate`) or the
/// inside (`Deflate`).
fn band_pieces(pts: &[Point], mode: ShapeModifyMode, distance: Scalar) -> Vec<Vec<Point>> {
    let n = pts.len();
    let side = match mode {
        ShapeModifyMode::Inflate => 1.0,
        ShapeModifyMode::Deflate => -1.0,
    };
    // Unit normals into the band, one per edge `i -> i + 1`.
    let normals: Vec<Point> = (0..n)
        .map(|i| {
            let (a, b) = (pts[i], pts[(i + 1) % n]);
            let (dx, dy) = (b.0 - a.0, b.1 - a.1);
            let len = (dx * dx + dy * dy).sqrt();
            Point(side * dy / len, -side * dx / len)
        })
        .collect();
    let shifted = |p: Point, m: Point| Point(p.0 + m.0 * distance, p.1 + m.1 * distance);

    let mut pieces = Vec::with_capacity(2 * n);
    for i in 0..n {
        let (a, b, normal) = (pts[i], pts[(i + 1) % n], normals[i]);
        pieces.push(vec![a, shifted(a, normal), shifted(b, normal), b]);

        // The wedge at `b`, if the outline turns away from the band there. An edge that doubles back on
        // itself always gets one: rounding decides the sign of its turn, and where the tip is not
        // convex the wedge lies outside the band's side anyway.
        let next = normals[(i + 1) % n];
        let turn = side * (normal.0 * next.1 - normal.1 * next.0);
        let doubles_back = turn.abs() < 1e-6 && normal.0 * next.0 + normal.1 * next.1 < 0.0;
        if turn > 0.0 || doubles_back {
            let ray = |m: Point| Ray {
                origin: (b.0, b.1).into(),
                angle: (m.0, m.1).into(),
            };
            let mut arc = Vec::new();
            push_circumscribed_arc(&mut arc, &ray(normal), &ray(next), distance, side > 0.0);
            let mut wedge = vec![b, shifted(b, normal)];
            wedge.extend(arc.iter().map(|c| Point(c.0, c.1)));
            wedge.push(shifted(b, next));
            pieces.push(wedge);
        }
    }
    pieces
}

/// Float points on the integer grid. Remembers which point each grid position came from, so a vertex
/// that the union leaves alone keeps its exact coordinates.
struct Grid {
    origin: Point,
    scale: Scalar,
    seen: BTreeMap<(i64, i64), Point>,
}

impl Grid {
    /// A grid for coordinates up to `reach` outside the bounding box of `pts`. It is centred on the box,
    /// so that precision does not depend on where the shape lies.
    fn around(pts: &[Point], reach: Scalar, bits: i32) -> Self {
        let ((x0, x1), (y0, y1)) = bounds(pts);
        let origin = Point(x0 + (x1 - x0) / 2.0, y0 + (y1 - y0) / 2.0);
        // All in one point is a valid input, and any scale will do for it.
        let extent = ((x1 - x0).max(y1 - y0) / 2.0 + reach).max(1e-200);
        Grid {
            origin,
            scale: libm::scalbn(1.0, bits - 1 - libm::ilogb(extent)),
            seen: BTreeMap::new(),
        }
    }

    #[allow(clippy::cast_possible_truncation)] // |coordinate - origin| * scale < 2^50
    fn key(&self, p: Point) -> (i64, i64) {
        (
            ((p.0 - self.origin.0) * self.scale).round() as i64,
            ((p.1 - self.origin.1) * self.scale).round() as i64,
        )
    }

    /// `pts` on the grid, in their own order.
    fn keys(&mut self, pts: &[Point]) -> IntRing {
        pts.iter()
            .map(|p| {
                let (x, y) = self.key(*p);
                self.seen.entry((x, y)).or_insert(*p);
                IntPoint::new(x, y)
            })
            .collect()
    }

    /// `pts` on the grid, counter-clockwise (the union must not let windings cancel).
    fn ring(&mut self, pts: &[Point]) -> IntRing {
        let mut ring = self.keys(pts);
        if area2(&ring) < 0 {
            ring.reverse();
        }
        ring
    }

    #[allow(clippy::cast_precision_loss)] // exact: |p| < 2^53
    fn point(&self, p: IntPoint<i64>) -> Point {
        self.seen.get(&(p.x, p.y)).copied().unwrap_or(Point(
            self.origin.0 + p.x as Scalar / self.scale,
            self.origin.1 + p.y as Scalar / self.scale,
        ))
    }
}

/// Twice the signed area.
fn area2(ring: &[IntPoint<i64>]) -> i128 {
    (0..ring.len())
        .map(|i| {
            let (a, b) = (ring[i], ring[(i + 1) % ring.len()]);
            i128::from(a.x) * i128::from(b.y) - i128::from(b.x) * i128::from(a.y)
        })
        .sum()
}

/// Drops the vertices where a rectangle and a wedge meet along one straight offset edge: those within
/// `tol` of the line through their neighbours.
fn strip_collinear(ring: &[Point], tol: Scalar) -> Vec<Point> {
    // Start from an extreme vertex, which is a corner and always kept, so that every test is against
    // kept neighbours, also where the ring closes.
    let n = ring.len();
    let start = (0..n)
        .min_by(|&i, &j| {
            let (a, b) = (ring[i], ring[j]);
            a.0.total_cmp(&b.0).then(a.1.total_cmp(&b.1))
        })
        .unwrap_or(0);
    let mut kept: Vec<Point> = Vec::with_capacity(n);
    kept.push(ring[start]);
    for k in 1..n {
        let (p, next) = (ring[(start + k) % n], ring[(start + k + 1) % n]);
        let prev = kept[kept.len() - 1];
        let (dx, dy) = (next.0 - prev.0, next.1 - prev.1);
        let cross = dx * (p.1 - prev.1) - dy * (p.0 - prev.0);
        let between = (p.0 - prev.0) * (next.0 - p.0) + (p.1 - prev.1) * (next.1 - p.1) > 0.0;
        if !between || cross.abs() > tol * (dx * dx + dy * dy).sqrt() {
            kept.push(p);
        }
    }
    kept
}
