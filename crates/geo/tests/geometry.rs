// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Fork-locking tests for `ironnest-geo`: confirm the f32→f64 (`Scalar`) flip preserves jagua's
//! geometry, and that the `libm`-based transform path is deterministic.

use ironnest_geo::Scalar;
use ironnest_geo::Transformation;
use ironnest_geo::geo_traits::{CollidesWith, DistanceTo, Transformable};
use ironnest_geo::primitives::{Point, Rect, SPolygon};
use ironnest_geo::shape_modification::{ShapeModifyMode, offset_shape, simplify_dp};

const TOL: Scalar = 1e-9;

/// A 2×2 axis-aligned square with its lower-left corner at the origin.
fn unit_square(side: Scalar) -> SPolygon {
    SPolygon::new(vec![
        Point(0.0, 0.0),
        Point(side, 0.0),
        Point(side, side),
        Point(0.0, side),
    ])
    .expect("valid square")
}

#[test]
fn point_distance_is_exact() {
    // 3-4-5 triangle: sqrt is IEEE correctly-rounded, so this is exact across platforms.
    let d = Point(0.0, 0.0).distance_to(&Point(3.0, 4.0));
    assert_eq!(d, 5.0);
}

#[test]
fn square_area_centroid_bbox() {
    let sq = unit_square(2.0);
    assert!((sq.area - 4.0).abs() < TOL, "area = {}", sq.area);
    let c = sq.centroid();
    assert!(
        (c.0 - 1.0).abs() < TOL && (c.1 - 1.0).abs() < TOL,
        "centroid = {c:?}"
    );
    let bb = sq.bbox;
    assert_eq!(
        (bb.x_min, bb.y_min, bb.x_max, bb.y_max),
        (0.0, 0.0, 2.0, 2.0)
    );
}

#[test]
fn rect_to_spolygon_roundtrips() {
    let r = Rect::try_new(-1.0, -2.0, 3.0, 4.0).expect("valid rect");
    let sp = SPolygon::from(r);
    assert!((sp.area - r.area()).abs() < TOL);
}

#[test]
fn quarter_turn_rotation_maps_x_axis_to_y_axis() {
    // 90° CCW about the origin sends (1,0) -> (0,1). The general (radian) path goes through `libm`;
    // exactness to {0,±1} is an optimizer concern (cardinal matrices), so we assert within tol.
    let t = Transformation::from_rotation(std::f64::consts::FRAC_PI_2);
    let mut p = Point(1.0, 0.0);
    p.transform(&t);
    assert!(
        p.0.abs() < 1e-12 && (p.1 - 1.0).abs() < 1e-12,
        "rotated = {p:?}"
    );
}

#[test]
fn transform_is_bit_deterministic() {
    // Same input must produce byte-identical output (the determinism contract, in-process slice).
    let t = Transformation::from_rotation(0.3).translate((1.25, -2.5));
    let run = || {
        let mut p = Point(0.7, 1.1);
        p.transform(&t);
        (p.0.to_bits(), p.1.to_bits())
    };
    assert_eq!(run(), run());
}

#[test]
fn offset_inflate_grows_deflate_shrinks() {
    let sq = unit_square(10.0);
    let bigger = offset_shape(&sq, ShapeModifyMode::Inflate, 1.0).expect("inflate ok");
    let smaller = offset_shape(&sq, ShapeModifyMode::Deflate, 1.0).expect("deflate ok");
    assert!(
        bigger.area > sq.area,
        "inflate grew: {} > {}",
        bigger.area,
        sq.area
    );
    assert!(
        smaller.area < sq.area,
        "deflate shrank: {} < {}",
        smaller.area,
        sq.area
    );
}

/// Locks the offset's output bit for bit within one process. That it is the same on every platform is
/// the cross-platform golden's job.
#[test]
fn offset_output_is_bit_stable_in_process() {
    let sq = unit_square(10.0);
    let bits = || {
        offset_shape(&sq, ShapeModifyMode::Inflate, 1.0)
            .expect("inflate ok")
            .vertices
            .iter()
            .map(|p| (p.0.to_bits(), p.1.to_bits()))
            .collect::<Vec<_>>()
    };
    assert_eq!(bits(), bits());
}

/// An `n`-vertex CCW regular polygon ("circle") of radius `r`. Test-only input generation — std trig
/// is fine here (this is not the deterministic placement path the gate targets).
#[allow(clippy::disallowed_methods)]
fn circle_spolygon(n: usize, r: Scalar) -> SPolygon {
    let pts = (0..n)
        .map(|i| {
            let a = std::f64::consts::TAU * (i as Scalar) / (n as Scalar);
            Point(r * a.cos(), r * a.sin())
        })
        .collect();
    SPolygon::new(pts).expect("valid circle")
}

/// Distance from point `p` to segment `a`–`b` (pure arithmetic; independent of the engine).
fn point_seg_dist(p: Point, a: Point, b: Point) -> Scalar {
    let (abx, aby) = (b.0 - a.0, b.1 - a.1);
    let len2 = abx * abx + aby * aby;
    if len2 == 0.0 {
        return ((p.0 - a.0).powi(2) + (p.1 - a.1).powi(2)).sqrt();
    }
    let t = (((p.0 - a.0) * abx + (p.1 - a.1) * aby) / len2).clamp(0.0, 1.0);
    let (px, py) = (a.0 + t * abx, a.1 + t * aby);
    ((p.0 - px).powi(2) + (p.1 - py).powi(2)).sqrt()
}

/// A `teeth`-tooth gear of `samples` vertices (radius oscillates between `r_in` and `r_out`) — a
/// high-vertex CONCAVE closed polygon. Test-only input generation (std trig is fine here).
#[allow(clippy::disallowed_methods)]
fn gear_spolygon(teeth: usize, r_out: Scalar, r_in: Scalar, samples: usize) -> SPolygon {
    let mid = (r_out + r_in) / 2.0;
    let amp = (r_out - r_in) / 2.0;
    let pts = (0..samples)
        .map(|i| {
            let a = std::f64::consts::TAU * (i as Scalar) / (samples as Scalar);
            let rr = mid + amp * (teeth as Scalar * a).cos();
            Point(rr * a.cos(), rr * a.sin())
        })
        .collect();
    SPolygon::new(pts).expect("valid gear")
}

/// Min distance from every vertex of `boundary` to polygon `region`'s edges.
fn min_vertex_clearance(boundary: &SPolygon, region: &SPolygon) -> Scalar {
    let n = region.n_vertices();
    boundary
        .vertices
        .iter()
        .map(|v| {
            (0..n)
                .map(|i| point_seg_dist(*v, region.vertices[i], region.vertices[(i + 1) % n]))
                .fold(Scalar::INFINITY, Scalar::min)
        })
        .fold(Scalar::INFINITY, Scalar::min)
}

/// Smallest distance between two outlines that do not cross (vertex to segment, both ways).
fn outline_distance(a: &SPolygon, b: &SPolygon) -> Scalar {
    min_vertex_clearance(a, b).min(min_vertex_clearance(b, a))
}

/// Star-shaped outline with `n` vertices at pseudo-random radii (a fixed integer sequence, the
/// same on every platform): a mix of sharp, blunt and reflex corners.
fn jagged_spolygon(n: usize, seed: u64, r_in: Scalar, r_out: Scalar) -> SPolygon {
    let mut state = seed;
    let pts = (0..n)
        .map(|i| {
            state = state
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1_442_695_040_888_963_407);
            let u = (state >> 40) as Scalar / (1u64 << 24) as Scalar;
            let r = r_in + (r_out - r_in) * u;
            let a = std::f64::consts::TAU * (i as Scalar) / (n as Scalar);
            Point(r * libm::cos(a), r * libm::sin(a))
        })
        .collect();
    SPolygon::new(pts).expect("valid outline")
}

/// Largest distance of a vertex of `region` from `boundary`.
fn max_vertex_reach(boundary: &SPolygon, region: &SPolygon) -> Scalar {
    region
        .vertices
        .iter()
        .map(|v| {
            (0..boundary.n_vertices())
                .map(|i| point_seg_dist(*v, boundary.edge(i).start, boundary.edge(i).end))
                .fold(Scalar::INFINITY, Scalar::min)
        })
        .fold(0.0, Scalar::max)
}

/// 10 x 10 square whose top edge has `detail` (right to left) at its middle.
fn square_with_top(detail: &[(Scalar, Scalar)]) -> SPolygon {
    let mut pts = vec![(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)];
    pts.extend_from_slice(detail);
    pts.push((0.0, 10.0));
    SPolygon::new(pts.into_iter().map(|(x, y)| Point(x, y)).collect()).expect("valid outline")
}

#[test]
fn offset_is_never_short_and_never_spikes() {
    // The min-separation guarantee rests on this: every point of the offset outline is at least
    // `distance` from the original, rounded corners included, measured on whole segments.
    let mut shapes = vec![
        ("square", unit_square(10.0)),
        ("circle", circle_spolygon(60, 5.0)),
        ("gear", gear_spolygon(8, 30.0, 22.0, 240)),
    ];
    for seed in 0..400 {
        let n = 3 + (seed as usize % 12);
        shapes.push(("jagged", jagged_spolygon(n, seed, 3.0, 12.0)));
    }
    // Narrow notches: an offset wall all but vanishes next to a rounded corner.
    shapes.push((
        "notched",
        SPolygon::new(
            [
                (0.0, 0.0),
                (12.0, 0.0),
                (11.2, 5.5),
                (8.5, 8.7),
                (8.1, 1.5),
                (7.4, 9.4),
                (5.0, 9.6),
                (4.0, 1.9),
                (3.6, 6.9),
                (1.0, 6.8),
            ]
            .map(|(x, y)| Point(x, y))
            .to_vec(),
        )
        .expect("valid outline"),
    ));
    for seed in 0..600 {
        let n = 8 + (seed as usize % 15);
        shapes.push(("deeply jagged", jagged_spolygon(n, seed, 0.5, 12.0)));
    }
    // Details small against the distance: an arc reaches past the edges next to it, and mitres there
    // would run far out.
    for half in [0.5, 0.1, 0.02, 0.002, 1e-6, 1e-11] {
        for h in [0.005, 0.05, 0.5] {
            let (l, r) = (5.0 - half, 5.0 + half);
            for (name, detail) in [
                ("burr", vec![(r, 10.0), (5.0, 10.0 + h), (l, 10.0)]),
                ("nick", vec![(r, 10.0), (5.0, 10.0 - h), (l, 10.0)]),
                (
                    "bump",
                    vec![(r, 10.0), (r, 10.0 + h), (l, 10.0 + h), (l, 10.0)],
                ),
                (
                    "two tips",
                    vec![
                        (6.0, 10.0),
                        (5.5, 10.0 + h),
                        (r, 10.0),
                        (l, 10.0 + 1.1 * h),
                        (4.0, 10.0),
                    ],
                ),
            ] {
                shapes.push((name, square_with_top(&detail)));
            }
        }
    }
    let mut worst = (Scalar::INFINITY, String::new());
    let mut farthest = (0.0, String::new());
    for (i, (name, sp)) in shapes.iter().enumerate() {
        for mode in [ShapeModifyMode::Inflate, ShapeModifyMode::Deflate] {
            for d in [0.005, 0.125, 0.1875, 0.5, 1.0, 2.5] {
                let Ok(off) = offset_shape(sp, mode, d) else {
                    continue; // deflated away
                };
                let ratio = outline_distance(sp, &off) / d;
                if ratio < worst.0 {
                    worst = (ratio, format!("{name} #{i} {mode:?} {d}"));
                }
                let reach = max_vertex_reach(sp, &off) / d;
                if reach > farthest.0 {
                    farthest = (reach, format!("{name} #{i} {mode:?} {d}"));
                }
            }
        }
    }
    assert!(
        worst.0 >= 1.0 - 1e-9,
        "offset is only {} of the requested distance: {}",
        worst.0,
        worst.1
    );
    assert!(
        farthest.0 <= 1.001_26,
        "offset reaches {} times the requested distance: {}",
        farthest.0,
        farthest.1
    );
}

#[test]
fn a_burr_does_not_enlarge_the_offset_beyond_its_height() {
    // A 0.5 high burr offset by 1 tops out at 11.5, however thin it is, and straight edges stay exact.
    for half in [0.5, 0.1, 0.02, 0.002, 1e-6] {
        let part = square_with_top(&[(5.0 + half, 10.0), (5.0, 10.5), (5.0 - half, 10.0)]);
        let bb = offset_shape(&part, ShapeModifyMode::Inflate, 1.0)
            .expect("inflate ok")
            .bbox;
        assert_eq!((bb.x_min, bb.y_min, bb.x_max), (-1.0, -1.0, 11.0));
        assert!((11.5 - 1e-9..11.5013).contains(&bb.y_max), "{half}: {bb:?}");
    }
}

#[test]
#[allow(clippy::too_many_lines)]
fn near_degenerate_outlines_get_a_true_offset() {
    // Doubled vertices, edges that double back, necks twice the distance wide: each of these once gave
    // an offset that was short, spiked, missing a corner or refused.
    type Case = (ShapeModifyMode, Scalar, Vec<(Scalar, Scalar)>);
    use ShapeModifyMode::{Deflate, Inflate};
    let d45 = std::f64::consts::FRAC_1_SQRT_2;
    let cases: Vec<Case> = vec![
        (
            Deflate,
            0.5,
            vec![
                (0.500_000_000_000_4, 1.500_000_000_000_5),
                (2.0, 1.5),
                (2.0, 0.5),
                (1.0, 0.5),
                (0.0, 0.0),
                (1e-12, 1.5),
            ],
        ),
        (
            Deflate,
            0.0254,
            vec![
                (25400.0, 25400.1016),
                (25_400.000_000_000_204, 25400.0762),
                (25400.0, 25400.0),
                (25400.05, 25400.051),
                (25400.1, 25400.0),
                (25400.08, 25400.1016),
            ],
        ),
        (
            Inflate,
            0.0005,
            vec![
                (1.0, 1.0),
                (1.0, 1.003),
                (1.001, 1.003),
                (1.001, 1.002),
                (1.002, 1.002),
                (1.002, 1.003),
                (1.002_000_000_000_001, 1.003),
                (1.003, 1.003),
                (1.003, 1.0),
            ],
        ),
        (
            Inflate,
            0.0127,
            vec![
                (0.086, 0.21),
                (0.091_509_188_508_27, 0.225_182_453_6),
                (0.091_509_190_62, 0.225_182_452_137_644_35),
                (0.1, 0.0),
            ],
        ),
        (
            Inflate,
            0.001 * d45,
            vec![
                (0.005, 0.0),
                (0.01, 0.007_000_004),
                (0.004_999_994_5, 0.006_999_996_693_902_144),
                (0.004_999_996, 0.006_999_995_49),
                (0.000_500_004, 0.007_999_99),
            ],
        ),
        (
            Inflate,
            0.017_960_512_242_138_307,
            vec![
                (8.8e-13, 7.7e-13),
                (-8e-13, 1.016e-8),
                (0.0, 0.1),
                (0.051, 0.0),
            ],
        ),
        (
            Deflate,
            1.213_409_720_193_142_4,
            vec![
                (7.0, 5.5),
                (7.5, 6.0),
                (9.0, 7.5),
                (4.0, 10.0),
                (0.0, 6.0),
                (0.0, 5.5),
            ],
        ),
        (
            Deflate,
            0.5,
            vec![
                (0.0, 4e-15),
                (1e-14, 3.0),
                (2.0, 1.0),
                (1.000_000_000_000_006, 1.0),
                (1.000_000_000_000_01, 0.0),
            ],
        ),
        (
            Inflate,
            1.0,
            vec![
                (1001.0, 1_001.000_000_000_000_3),
                (1002.0, 1_000.999_999_999_999_8),
                (1_002.000_000_000_001, 1004.0),
                (1_001.000_000_000_001, 1_003.999_999_999_999),
                (1005.0, 1006.0),
                (1006.0, 1005.0),
                (1006.0, 1006.0),
                (1007.0, 1000.0),
            ],
        ),
        // A half turn that rounding gives the wrong sign.
        (
            Inflate,
            0.01,
            vec![
                (6.195_694_208_145_142e-17, 3.721_019_625_663_757_6e-16),
                (-3.666_369_915_008_545_4e-16, -3.456_407_189_369_202e-16),
                (3.0, -2.820_248_007_774_353e-16),
                (1.999_999_999_999_999_6, 2.999_999_999_999_999_6),
                (2.000_000_000_000_000_4, 1.999_999_999_999_999_8),
                (1.000_000_000_000_000_4, 8.977_609_872_817_994e-17),
            ],
        ),
        // A zero-width spur: the outline doubles back from its tip.
        (
            Inflate,
            17.96,
            vec![
                (76.199_999_999_999_99, 0.0),
                (25.4, 101.6),
                (50.8, 25.4),
                (25.4, 50.8),
            ],
        ),
    ];
    for (k, (mode, d, pts)) in cases.into_iter().enumerate() {
        let sp = SPolygon::new(pts.into_iter().map(|(x, y)| Point(x, y)).collect()).expect("valid");
        let off = offset_shape(&sp, mode, d).unwrap_or_else(|e| panic!("case {k}: {e}"));
        let (near, far) = (
            outline_distance(&sp, &off) / d,
            max_vertex_reach(&sp, &off) / d,
        );
        assert!(near >= 1.0 - 1e-6, "case {k}: only {near} of the distance");
        assert!(far <= 1.001_3, "case {k}: reaches {far} times the distance");
        let (outer, inner) = match mode {
            Inflate => (&off, &sp),
            Deflate => (&sp, &off),
        };
        assert!(outer.area > inner.area, "case {k}");
        assert!(
            inner.vertices.iter().all(|v| outer.collides_with(v)),
            "case {k}"
        );
    }
}

#[test]
fn an_offset_is_as_exact_far_from_the_origin() {
    // `y` is a billion units out, `x` is not: the clearance in `x` must not suffer.
    let y = Scalar::from(1u32 << 30);
    let sheet = [
        (0.0, 0.0),
        (0.2, 0.0),
        (100.0, 0.0),
        (100.0, 1.0),
        (0.0, 1.0),
    ];
    let burr = [
        (0.0, 0.0),
        (10.0, 0.0),
        (10.0, 10.0),
        (5.0, 10.5),
        (4.875, 10.0),
        (0.0, 10.0),
    ];
    for pts in [&sheet[..], &burr] {
        let sp = SPolygon::new(pts.iter().map(|p| Point(p.0, p.1 + y)).collect()).expect("valid");
        for mode in [ShapeModifyMode::Inflate, ShapeModifyMode::Deflate] {
            let b = offset_shape(&sp, mode, 0.125).expect("offset ok").bbox;
            let out = if mode == ShapeModifyMode::Inflate {
                0.125
            } else {
                -0.125
            };
            let width = pts.iter().fold(0.0, |m: Scalar, p| m.max(p.0));
            assert!((b.x_min + out).abs() <= 1e-12, "{mode:?} {}", b.x_min);
            assert!(
                (b.x_max - width - out).abs() <= 1e-12,
                "{mode:?} {}",
                b.x_max
            );
        }
    }
}

#[test]
fn a_united_offset_is_as_exact_far_from_the_origin() {
    // Deflating by more than the burr's height takes the integer union, whose cut vertices come from
    // its grid. `x` must match the same outline at the origin.
    let deflated = |y: Scalar| {
        let burr = [
            (0.0, 0.0),
            (10.0, 0.0),
            (10.0, 10.0),
            (5.0, 10.5),
            (4.875, 10.0),
            (0.0, 10.0),
        ];
        let sp = SPolygon::new(burr.map(|p| Point(p.0, p.1 + y)).to_vec()).expect("valid");
        offset_shape(&sp, ShapeModifyMode::Deflate, 0.6).expect("offset ok")
    };
    let y = Scalar::from(1u32 << 30);
    let (near, far) = (deflated(0.0), deflated(y));
    assert!(near.n_vertices() > 4, "the burr must leave a cut vertex");
    for v in &far.vertices {
        let error = near
            .vertices
            .iter()
            .filter(|u| (u.1 + y - v.1).abs() < 1e-5)
            .map(|u| (u.0 - v.0).abs())
            .fold(Scalar::INFINITY, Scalar::min);
        assert!(error < 1e-7, "{v:?} is {error} off in x");
    }
}

#[test]
fn a_small_shape_very_far_out_is_still_offset() {
    let x = (1u64 << 40) as Scalar;
    let square = [(x, 0.0), (x + 0.5, 0.0), (x + 0.5, 0.5), (x, 0.5)];
    let sp = SPolygon::new(square.map(|(x, y)| Point(x, y)).to_vec()).expect("valid");
    let b = offset_shape(&sp, ShapeModifyMode::Deflate, 0.0625)
        .expect("offset ok")
        .bbox;
    assert_eq!((b.x_min, b.x_max), (x + 0.0625, x + 0.4375));
}

#[test]
fn a_nearly_used_up_shape_does_not_panic() {
    let outline = [
        (1_000.999_999_999_856_8, 1_000.000_000_000_232_3),
        (1_005.000_000_000_060_5, 1_002.999_999_999_606_5),
        (1_002.000_000_000_090_4, 1_002.999_999_999_967_8),
        (1_000.999_999_999_818_7, 1_003.000_000_000_312_3),
    ];
    let sp = SPolygon::new(outline.map(|(x, y)| Point(x, y)).to_vec()).expect("valid");
    let _ = offset_shape(&sp, ShapeModifyMode::Deflate, 1.0);
    // An outline a few rounding steps wide: an error or a shape, but no panic.
    for k in 1..60 {
        let d = Scalar::from(k) * Scalar::EPSILON;
        let tiny = [(1.0, 1.0), (1.0 + 4.0 * d, 1.0), (1.0 + d, 1.0 + 3.0 * d)];
        let _ = SPolygon::new(tiny.map(|(x, y)| Point(x, y)).to_vec());
    }
}

#[test]
fn a_sliver_gets_a_valid_cover_that_contains_it() {
    use ironnest_geo::{area_outside, cover_sliver};
    for k in 0..90 {
        let size = 80.0 * 0.7f64.powi(k);
        for thin in [0.5, 1e-2, 4e-3, 1e-4, 1e-8] {
            for (dx, dy) in [
                (1.0, 0.0),
                (0.0, 1.0),
                (0.8, 0.6),
                (0.6, -0.8),
                (1.0, 0.003),
            ] {
                let at = |u: Scalar, v: Scalar| {
                    Point(
                        60.0 + size * (u * dx - v * dy),
                        40.0 + size * (u * dy + v * dx),
                    )
                };
                for ring in [
                    vec![at(0.0, 0.0), at(1.0, 0.0), at(1.0, thin)],
                    vec![at(0.0, 0.0), at(0.7, thin), at(1.0, 0.0)],
                ] {
                    let cover = cover_sliver(&ring).expect("a cover");
                    assert!(area_outside(&ring, &cover) <= 0.0, "{size} {thin} {ring:?}");
                    let shape = SPolygon::new(cover).expect("valid outline");
                    assert!(shape.diameter <= 1.5 * size + 1e-9, "{size} {thin}");
                }
            }
        }
    }
}

#[test]
fn a_flat_or_non_finite_outline_is_an_error_not_a_panic() {
    // The shoelace sum of these is not exactly zero.
    for v in [121.8, 0.1, 37.3, -5.7, 1e6 + 0.1] {
        for (a, b, c) in [(10.0, 30.2, 90.5), (0.1, 0.7, 12.3), (90.5, 10.0, 30.2)] {
            for outline in [
                vec![Point(a, v), Point(b, v), Point(c, v)],
                vec![Point(v, a), Point(v, b), Point(v, c)],
            ] {
                assert!(SPolygon::new(outline).is_err());
            }
        }
    }
    for bad in [Scalar::NAN, Scalar::INFINITY, Scalar::NEG_INFINITY] {
        for outline in [
            vec![Point(0.0, 0.0), Point(8.0, bad), Point(8.0, 8.0)],
            vec![Point(0.0, 0.0), Point(8.0, 0.0), Point(bad, 8.0)],
        ] {
            assert!(SPolygon::new(outline).is_err());
        }
    }
}

#[test]
fn extreme_outlines_do_not_panic_or_lose_their_centroid() {
    // Lengths whose squares overflow are refused.
    let huge = vec![Point(1e15, -1e9), Point(21.8, 100.0), Point(1e300, 0.0)];
    assert!(SPolygon::new(huge).is_err());
    // Tiny next to its coordinates: the centroid formula alone gives a point far away.
    let (x, y, d) = (61.098_941_457_050_856, 10.123_776_600_960_53, 1e-12);
    let speck = vec![
        Point(x, y),
        Point(x + d, y),
        Point(x + d, y + d),
        Point(x, y + d),
    ];
    let speck = SPolygon::new(speck).expect("valid outline");
    let (c, b) = (speck.centroid(), speck.bbox);
    assert!(c.0 >= b.x_min && c.0 <= b.x_max && c.1 >= b.y_min && c.1 <= b.y_max);
}

#[test]
fn overlay_areas_and_pieces_ignore_mere_contact() {
    use ironnest_geo::{area_outside, overlap_area, simple_pieces};
    let rect = |x0: Scalar, y0: Scalar, x1: Scalar, y1: Scalar| {
        [Point(x0, y0), Point(x1, y0), Point(x1, y1), Point(x0, y1)]
    };
    let (a, b) = (rect(0.0, 0.0, 4.0, 2.0), rect(3.0, -1.0, 9.0, 5.0));
    assert!((overlap_area(&a, &b) - 2.0).abs() < 1e-12);
    assert!((area_outside(&a, &b) - 6.0).abs() < 1e-12);
    assert_eq!(overlap_area(&a, &rect(4.0, 0.0, 5.0, 2.0)), 0.0);
    assert_eq!(area_outside(&a, &rect(0.0, 0.0, 4.0, 9.0)), 0.0);

    // Two arms joined by a zero-width bridge along x = 0.
    let arms = [
        (0.0, 4.0),
        (6.0, 4.0),
        (6.0, 6.0),
        (0.0, 6.0),
        (0.0, 12.0),
        (6.0, 12.0),
        (6.0, 14.0),
        (0.0, 14.0),
    ];
    assert_eq!(simple_pieces(&arms.map(|(x, y)| Point(x, y))).len(), 2);
    // A single point, and a line.
    assert!(simple_pieces(&[Point(23.0, 10.0); 3]).is_empty());
    assert!(simple_pieces(&[Point(1.0, 1.0), Point(1.0, 5.0), Point(1.0, 3.0)]).is_empty());
}

#[test]
fn a_used_up_shape_is_an_error_not_a_panic() {
    for (w, h) in [
        (10.0, 2.0),
        (10.0, 2.0 + 1e-15),
        (2.0, 2.0 + 1e-12),
        (10.0, 1.0),
    ] {
        let sp = SPolygon::new(
            [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)]
                .map(|(x, y)| Point(x, y))
                .to_vec(),
        )
        .expect("valid");
        assert!(offset_shape(&sp, ShapeModifyMode::Deflate, 1.0).is_err());
    }
}

#[test]
fn deflating_through_a_neck_keeps_the_larger_room() {
    // Two 8 high rooms joined by a 1 wide corridor; the larger one is on the right, then on the left.
    for (a, b) in [((0.0, 4.0), (6.0, 16.0)), ((0.0, 10.0), (12.0, 16.0))] {
        let pts = [
            (a.0, 0.0),
            (a.1, 0.0),
            (a.1, 3.5),
            (b.0, 3.5),
            (b.0, 0.0),
            (b.1, 0.0),
            (b.1, 8.0),
            (b.0, 8.0),
            (b.0, 4.5),
            (a.1, 4.5),
            (a.1, 8.0),
            (a.0, 8.0),
        ];
        let sheet = SPolygon::new(pts.map(|(x, y)| Point(x, y)).to_vec()).expect("valid outline");
        let left = offset_shape(&sheet, ShapeModifyMode::Deflate, 1.0).expect("deflate ok");
        // 10 x 8 room less 1 all round, plus the cusp it keeps at the corridor mouth.
        assert!((48.0..48.1).contains(&left.area), "area {}", left.area);
    }
}

#[test]
fn offset_of_an_axis_aligned_square_is_exact_and_tight() {
    // Straight edges land exactly on the requested distance (grid packs depend on it), and no corner
    // vertex is more than 1/cos(0.05) of the distance away.
    let sq = unit_square(10.0);
    let off = offset_shape(&sq, ShapeModifyMode::Inflate, 0.125).expect("inflate ok");
    let bb = off.bbox;
    assert_eq!(
        (bb.x_min, bb.y_min, bb.x_max, bb.y_max),
        (-0.125, -0.125, 10.125, 10.125)
    );
    for v in &off.vertices {
        let d = (0..4)
            .map(|i| point_seg_dist(*v, sq.vertices[i], sq.vertices[(i + 1) % 4]))
            .fold(Scalar::INFINITY, Scalar::min);
        assert!(
            (0.125 - 1e-12..=0.125 * 1.001_26).contains(&d),
            "{v:?}: {d}"
        );
    }
}

#[test]
fn deflate_decimation_over_reserves_a_concave_boundary() {
    // Container side of the fix. A high-vertex CONCAVE boundary deflated on the decimation path (DP,
    // then Deflate by min_sep/2 + tol) must keep the deflated wall AT LEAST min_sep/2 inside the
    // ORIGINAL wall everywhere — so a part footprint touching the deflated wall stays ≥ min_sep/2 from
    // the original boundary (and thus, with the part's own min_sep/2 reserve, ≥ min_sep). The +tol margin
    // covers what the decimation may cut off.
    let cont = gear_spolygon(8, 30.0, 22.0, 240);
    let min_sep = 0.75;
    let half = min_sep / 2.0;
    let tol = min_sep / 16.0;

    let decimated = offset_shape(
        &simplify_dp(&cont, tol),
        ShapeModifyMode::Deflate,
        half + tol,
    )
    .expect("deflate ok");
    let clearance = min_vertex_clearance(&cont, &decimated);
    assert!(
        clearance >= half - 1e-9,
        "decimated deflate reserves only {clearance} from the original wall, under min_sep/2 {half}"
    );

    // The exact deflate (no decimation) holds `half` on its own, since rounded corners go around the
    // arc; the margin above only has to pay for the decimation.
    let exact = offset_shape(&cont, ShapeModifyMode::Deflate, half).expect("deflate ok");
    let exact_clearance = min_vertex_clearance(&cont, &exact);
    assert!(
        exact_clearance >= half - 1e-9,
        "exact deflate reserves only {exact_clearance}, under min_sep/2 {half}"
    );
}

#[test]
fn simplify_dp_decimates_a_circle_within_tolerance() {
    // The mechanism behind the curved-part fix. Douglas–Peucker turns a hundreds-of-vertex curve
    // into a few dozen vertices — collision cost scales with vertex count, so this IS the speedup
    // (≈ the consumer's 362→58, ~175× faster) — while keeping every original vertex within `tol` of
    // the simplified boundary. That bounded deviation is exactly what lets the optimizer offset the
    // result by `+tol` to recover a superset of the original (the min-separation guarantee).
    let circle = circle_spolygon(360, 12.0);
    let tol = 0.0625; // = min_sep/16 at a consumer-scale min_sep ≈ 1.0

    let simplified = simplify_dp(&circle, tol);

    // Heavy vertex reduction (the speedup): well under a quarter of the original.
    assert!(
        simplified.n_vertices() >= 3 && simplified.n_vertices() < circle.n_vertices() / 4,
        "expected heavy decimation, got {} of {} vertices",
        simplified.n_vertices(),
        circle.n_vertices()
    );

    // Bounded deviation (the correctness precondition): every ORIGINAL vertex lies within `tol` of
    // the simplified boundary, checked independently against every simplified edge (incl. the closing
    // edge).
    let n = simplified.n_vertices();
    for v in &circle.vertices {
        let d = (0..n)
            .map(|i| point_seg_dist(*v, simplified.vertices[i], simplified.vertices[(i + 1) % n]))
            .fold(Scalar::INFINITY, Scalar::min);
        assert!(
            d <= tol + 1e-9,
            "original vertex {v:?} is {d} from the simplified boundary (tol {tol})"
        );
    }

    // Deterministic: same input ⇒ byte-identical vertices (in-process slice of the contract).
    let bits = |sp: &SPolygon| {
        sp.vertices
            .iter()
            .map(|p| (p.0.to_bits(), p.1.to_bits()))
            .collect::<Vec<_>>()
    };
    assert_eq!(bits(&simplify_dp(&circle, tol)), bits(&simplified));
}

#[test]
fn simplify_dp_keeps_a_thin_slot_that_doubles_back() {
    // Every original vertex must stay within `tol` of the simplified outline: the offset's `+tol` only
    // covers that much. The slot along y = 20 runs 5 past the corner it starts from.
    let slot = [
        (30.0, 20.0),
        (35.0, 20.0),
        (35.0, 19.99),
        (10.0, 19.99),
        (10.0, 50.0),
        (0.0, 50.0),
        (0.0, 0.0),
        (40.0, 0.0),
        (40.0, 50.0),
        (30.0, 50.0),
    ];
    let mut shapes =
        vec![SPolygon::new(slot.map(|(x, y)| Point(x, y)).to_vec()).expect("valid outline")];
    for seed in 0..300 {
        shapes.push(jagged_spolygon(8 + (seed as usize % 40), seed, 0.5, 12.0));
    }
    for (k, shape) in shapes.iter().enumerate() {
        for tol in [0.0625, 0.5, 2.0] {
            let reach = max_vertex_reach(&simplify_dp(shape, tol), shape);
            assert!(reach <= tol * (1.0 + 1e-9), "shape {k}: {reach} over {tol}");
        }
    }
}

#[test]
fn cardinal_degrees_give_exact_matrices() {
    for (deg, sin, cos) in [
        (0.0, 0.0, 1.0),
        (90.0, 1.0, 0.0),
        (180.0, 0.0, -1.0),
        (270.0, -1.0, 0.0),
        (-90.0, -1.0, 0.0),
        (450.0, 1.0, 0.0),
    ] {
        let t = ironnest_geo::Transformation::from_cardinal_degrees(deg).expect("cardinal");
        let m = t.matrix().map(|row| row.map(|v| v.into_inner()));
        assert_eq!(m, [[cos, -sin, 0.0], [sin, cos, 0.0], [0.0, 0.0, 1.0]]);
    }
    for deg in [
        -360.0, -270.0, -180.0, -90.0, 90.0, 180.0, 270.0, 360.0, 450.0_f64,
    ] {
        for near in [deg.next_up(), deg.next_down()] {
            let t = ironnest_geo::Transformation::from_cardinal_degrees(near);
            assert!(t.is_none(), "{near} is not cardinal");
        }
    }
}
