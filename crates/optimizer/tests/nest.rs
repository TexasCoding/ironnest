// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! End-to-end tests for the deterministic constructive nester: feasibility, capacity, separation,
//! interior-void holes, multi-sheet, and the in-process determinism golden (same inputs →
//! byte-identical placements).

use ironnest_optimizer::{
    NestConfig, NestError, Placement, PlacementStrategy, RunControl, Scalar, SeparationEffort,
    Sheet, nest, nest_controlled, nest_multi, nest_multi_multistart,
    nest_multi_multistart_per_item, nest_multi_per_item, nest_multistart, nest_multistart_per_item,
    nest_per_item,
};

/// An axis-aligned `w × h` rectangle with its lower-left corner at the origin (CCW).
fn rect(w: Scalar, h: Scalar) -> Vec<[Scalar; 2]> {
    vec![[0.0, 0.0], [w, 0.0], [w, h], [0.0, h]]
}

/// An axis-aligned rectangle spanning `[x0,y0]`–`[x1,y1]` (CCW).
fn rect_at(x0: Scalar, y0: Scalar, x1: Scalar, y1: Scalar) -> Vec<[Scalar; 2]> {
    vec![[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
}

const CARDINAL: [Scalar; 4] = [0.0, 90.0, 180.0, 270.0];

#[test]
fn places_all_when_there_is_room() {
    // 16 × (10×10) squares into a 100×100 container = 16% fill → all must place.
    let items = vec![rect(10.0, 10.0)];
    let sol = nest(
        &items,
        &[16],
        &rect(100.0, 100.0),
        &[],
        0.0,
        &CARDINAL,
        1,
        2000,
    );
    assert!(
        sol.unplaced.is_empty(),
        "all 16 should fit: {} unplaced",
        sol.unplaced.len()
    );
    assert_eq!(sol.placements.len(), 16);
    // every placement uses an allowed rotation
    for p in &sol.placements {
        assert!(
            CARDINAL.iter().any(|&r| (p.rotation_deg - r).abs() < 1e-9),
            "rotation {} not in the allowed set",
            p.rotation_deg
        );
        assert_eq!(p.item, 0);
    }
}

#[test]
fn capacity_overflow_reports_unplaced() {
    // Two 6×6 squares cannot both fit in a 10×10 container → exactly one places, three are unplaced.
    let items = vec![rect(6.0, 6.0)];
    let sol = nest(
        &items,
        &[4],
        &rect(10.0, 10.0),
        &[],
        0.0,
        &CARDINAL,
        1,
        3000,
    );
    assert_eq!(sol.placements.len(), 1, "only one 6×6 fits in 10×10");
    assert_eq!(sol.unplaced, vec![0, 0, 0], "the other three are unplaced");
}

#[test]
fn determinism_same_seed_is_byte_identical() {
    let items = vec![rect(10.0, 10.0), rect(20.0, 5.0)];
    let qty = [8, 4];
    let container = rect(100.0, 100.0);
    let a = nest(&items, &qty, &container, &[], 1.0, &CARDINAL, 12345, 2000);
    let b = nest(&items, &qty, &container, &[], 1.0, &CARDINAL, 12345, 2000);
    assert_eq!(
        a, b,
        "same inputs + seed must produce byte-identical placements"
    );
    assert!(!a.placements.is_empty());
}

// ---------------------------------------------------------------------------
// Multi-start (best-of-K) — the deterministic density lever
// ---------------------------------------------------------------------------

#[test]
fn multistart_k1_is_byte_identical_to_single_nest() {
    // THE load-bearing invariant: n_starts == 1 runs exactly one start at seed.wrapping_add(0) ==
    // seed, so it must equal nest() bit-for-bit — this is what keeps the existing golden valid.
    let items = vec![rect(10.0, 10.0), rect(20.0, 5.0)];
    let qty = [8, 4];
    let container = rect(100.0, 100.0);
    let single = nest(&items, &qty, &container, &[], 1.0, &CARDINAL, 12345, 2000);
    let multi = nest_multistart(
        &items,
        &qty,
        &container,
        &[],
        1.0,
        &CARDINAL,
        12345,
        2000,
        1,
    );
    assert_eq!(single, multi, "n_starts=1 must be byte-identical to nest()");
    // n_starts=0 is clamped to 1 (never panics, never empty-reduces).
    let zero = nest_multistart(
        &items,
        &qty,
        &container,
        &[],
        1.0,
        &CARDINAL,
        12345,
        2000,
        0,
    );
    assert_eq!(single, zero, "n_starts=0 clamps to a single start");
}

#[test]
fn multistart_is_deterministic() {
    // A fast all-placing case over TWO part types (so the odd-k jittered-order starts actually
    // reorder something): best-of-K must be byte-identical for the same arguments. K=3 exercises
    // the seed sweep, both order policies (k=0,2 canonical / k=1 jittered), and the area-argmax
    // reduction.
    let items = vec![rect(10.0, 10.0), rect(12.0, 4.0)];
    let qty = [6, 4];
    let container = rect(40.0, 40.0);
    let a = nest_multistart(&items, &qty, &container, &[], 0.0, &CARDINAL, 7, 800, 3);
    let b = nest_multistart(&items, &qty, &container, &[], 0.0, &CARDINAL, 7, 800, 3);
    assert_eq!(a, b, "best-of-K must be byte-identical for the same args");
    // The per-item path with a broadcast set must match the uniform multistart (same invariant the
    // single-start paths hold) — guards the K-loop against per-item seed drift.
    let broadcast = vec![CARDINAL.to_vec(), CARDINAL.to_vec()];
    let per_item =
        nest_multistart_per_item(&items, &qty, &container, &[], 0.0, &broadcast, 7, 800, 3);
    assert_eq!(
        a, per_item,
        "broadcast per-item multistart must equal uniform"
    );
}

#[test]
fn multistart_never_worse_than_a_single_start() {
    // best-of-K considers k=0 (seed.wrapping_add(0) == seed) among its candidates and keeps the
    // max-area result, so it can never place LESS total area than the single start at that seed.
    let items = vec![rect(7.0, 7.0)];
    let container = rect(40.0, 40.0);
    let single = nest(&items, &[40], &container, &[], 0.0, &CARDINAL, 1, 800);
    let multi = nest_multistart(&items, &[40], &container, &[], 0.0, &CARDINAL, 1, 800, 4);
    assert!(
        multi.placements.len() >= single.placements.len(),
        "best-of-4 ({}) must place at least the single start ({})",
        multi.placements.len(),
        single.placements.len(),
    );
}

#[cfg(feature = "parallel")]
#[test]
fn parallel_multistart_equals_independent_sequential_best() {
    // Under --features parallel, nest_multistart runs the K starts on threads. It must equal an
    // INDEPENDENT sequential best-of-K computed here from `multistart_start_scored` (the doc(hidden)
    // single-start hook that returns each start's exact `NestScore` — the same per-start seed +
    // insertion-order policy the engine uses, and the same remnant-first reduction). TWO part types
    // at overflow demand ⇒ the starts genuinely differ, so the reduction is a real remnant-first
    // best-of-K (max placed area, then min used_x_max), not an everything-ties shortcut. This is the
    // local parallel==sequential byte-identity check; the cross-platform proof is the golden run
    // under --features parallel.
    use ironnest_optimizer::multistart_start_scored;
    let items = vec![rect(13.0, 7.0), rect(10.0, 10.0)];
    let qty = [12usize, 6]; // 1092 + 600 = 1692 in 40×40 = 1600 → guaranteed unplaced tail
    let container = rect(40.0, 40.0);
    let rotations = vec![CARDINAL.to_vec(), CARDINAL.to_vec()];
    let (k, budget, seed) = (4u64, 700u64, 1u64);

    // Reconstruct the engine's remnant-first best-of-K from the scored single-start hook. Each start
    // returns the exact `NestScore` tuple `(placed_area, used_x_max, used_y_max)` the engine ranks on,
    // so this mirrors `Run::best` / `NestScore::better_than` EXACTLY: strictly-more placed area
    // wins; equal area → lower used_x_max; equal → lower used_y_max; earliest k on a full tie.
    let mut manual: Option<(ironnest_optimizer::NestSolution, (f64, f64, f64))> = None;
    for ki in 0..k {
        let (sol, score) = multistart_start_scored(
            &items,
            &qty,
            &container,
            &[],
            0.0,
            &rotations,
            seed,
            budget,
            ki,
            k,
        );
        let better = manual.as_ref().is_none_or(|(_, b)| {
            use std::cmp::Ordering::{Equal, Greater, Less};
            match score.0.total_cmp(&b.0) {
                Greater => true,
                Less => false,
                Equal => match score.1.total_cmp(&b.1) {
                    Less => true,
                    Greater => false,
                    Equal => score.2.total_cmp(&b.2) == Less,
                },
            }
        });
        if better {
            manual = Some((sol, score));
        }
    }

    let parallel = nest_multistart(
        &items,
        &qty,
        &container,
        &[],
        0.0,
        &CARDINAL,
        seed,
        budget,
        k as usize,
    );
    assert_eq!(
        parallel,
        manual.expect("k >= 1").0,
        "parallel multistart must be byte-identical to the independent sequential best-of-K"
    );
}

#[test]
fn per_item_rotations_are_respected_per_type() {
    // Two part types with DIFFERENT allowed sets in one nest: a square pinned axis-aligned ({0,90})
    // and a right triangle free on a fine 45° step. Every placement's rotation must come from THAT
    // item's set — the square must never appear at 45/135/…, the triangle may.
    let square = rect(10.0, 10.0);
    let tri = vec![[0.0, 0.0], [10.0, 0.0], [0.0, 10.0]];
    let items = vec![square, tri];
    let square_set = [0.0, 90.0];
    let tri_set = [0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0];
    let rotations = vec![square_set.to_vec(), tri_set.to_vec()];

    let sol = nest_per_item(
        &items,
        &[4, 6],
        &rect(40.0, 40.0),
        &[],
        0.0,
        &rotations,
        11,
        1500,
    );

    let in_set = |deg: Scalar, set: &[Scalar]| set.iter().any(|&r| (deg - r).abs() < 1e-9);
    for p in &sol.placements {
        let set: &[Scalar] = if p.item == 0 { &square_set } else { &tri_set };
        assert!(
            in_set(p.rotation_deg, set),
            "item {} placed at {}°, not in its allowed set {:?}",
            p.item,
            p.rotation_deg,
            set
        );
    }
    // The square's set has no 45°-family angle, so no item-0 placement may use one.
    for p in sol.placements.iter().filter(|p| p.item == 0) {
        assert!(
            in_set(p.rotation_deg, &square_set),
            "axis-aligned square leaked a non-{{0,90}} rotation: {}°",
            p.rotation_deg
        );
    }
}

#[test]
fn per_item_rotations_are_deterministic() {
    let items = vec![rect(10.0, 10.0), vec![[0.0, 0.0], [10.0, 0.0], [0.0, 10.0]]];
    let rotations = vec![
        vec![0.0, 90.0],
        vec![0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0],
    ];
    let a = nest_per_item(
        &items,
        &[4, 6],
        &rect(40.0, 40.0),
        &[],
        0.0,
        &rotations,
        11,
        1500,
    );
    let b = nest_per_item(
        &items,
        &[4, 6],
        &rect(40.0, 40.0),
        &[],
        0.0,
        &rotations,
        11,
        1500,
    );
    assert_eq!(
        a, b,
        "the per-item path must be byte-identical for the same seed"
    );
    assert!(!a.placements.is_empty());
}

#[test]
fn per_item_broadcast_equals_uniform() {
    // `nest_per_item` with the SAME set repeated for every item must be byte-identical to the uniform
    // `nest` — this is the invariant that keeps the existing determinism golden valid through the
    // per-item refactor. Same for the multi-sheet pair.
    let items = vec![rect(10.0, 10.0), rect(20.0, 5.0)];
    let qty = [8, 4];
    let container = rect(100.0, 100.0);
    let broadcast = vec![CARDINAL.to_vec(), CARDINAL.to_vec()];

    let uniform = nest(&items, &qty, &container, &[], 1.0, &CARDINAL, 12345, 2000);
    let per_item = nest_per_item(&items, &qty, &container, &[], 1.0, &broadcast, 12345, 2000);
    assert_eq!(
        uniform, per_item,
        "broadcast per-item must equal the uniform nest"
    );

    let sheets = vec![Sheet {
        outline: container.clone(),
        holes: vec![],
    }];
    let m_uniform = nest_multi(&items, &qty, &sheets, 1.0, &CARDINAL, 12345, 2000);
    let m_per_item = nest_multi_per_item(&items, &qty, &sheets, 1.0, &broadcast, 12345, 2000);
    assert_eq!(
        m_uniform, m_per_item,
        "broadcast per-item must equal the uniform nest_multi"
    );
}

#[test]
#[should_panic(expected = "per-item rotations must be the same length")]
fn per_item_rotations_length_mismatch_panics() {
    // Two items but only one rotation set ⇒ a hard precondition violation (the PyO3 layer turns this
    // into a ValueError before it reaches here; the Rust API asserts).
    let items = vec![rect(10.0, 10.0), rect(5.0, 5.0)];
    let rotations = vec![CARDINAL.to_vec()];
    let _ = nest_per_item(
        &items,
        &[1, 1],
        &rect(40.0, 40.0),
        &[],
        0.0,
        &rotations,
        1,
        500,
    );
}

#[test]
fn separation_never_hands_place_item_an_out_of_bounds_pose() {
    // Regression: the GLS coordinate descent moves a part freely in x/y, so without an in-bounds
    // guard it could return a pose poking outside the quadtree root bbox — which `place_item` then
    // registers, tripping the CDE constrict assertion (qt_hazard.rs) in a debug build. This exact
    // case panicked before the `SampleEval::Invalid`-for-unplaceable guard in the evaluator.
    // Reaching the assertions below (no panic) is the test; feasibility is a sanity check.
    let items = vec![rect(10.0, 10.0)];
    let sol = nest(
        &items,
        &[12],
        &rect(25.0, 25.0),
        &[],
        0.0,
        &CARDINAL,
        0,
        1500,
    );
    assert!(
        sol.placements.len() >= 4,
        "at least the 2×2 grid of 10×10 squares must place in 25×25, got {}",
        sol.placements.len()
    );
}

#[test]
fn separation_search_is_deterministic_and_finds_interlock() {
    // Two right triangles pair into a 10×10 square; their 10×10 bboxes can't both fit in 11×11
    // side-by-side, so the only way both place is the interlocked pairing — which greedy
    // construction misses and the GLS separation search must discover. This exercises the whole
    // separation stack (seed sampler, coordinate descent, colliding-item shuffle, GLS tracker), so
    // byte-identity across two same-seed runs proves that stack is reproducible.
    let tri = vec![[0.0, 0.0], [10.0, 0.0], [0.0, 10.0]];
    let items = std::slice::from_ref(&tri);
    let container = rect(11.0, 11.0);
    let a = nest(items, &[2], &container, &[], 0.0, &CARDINAL, 42, 3000);
    let b = nest(items, &[2], &container, &[], 0.0, &CARDINAL, 42, 3000);
    assert_eq!(
        a, b,
        "the separation path must be byte-identical for the same seed"
    );
    assert_eq!(
        a.placements.len(),
        2,
        "separation should interlock both triangles into the square"
    );
}

#[test]
fn min_separation_path_still_places() {
    // Exercises the min-sep offset on the placement path.
    // Four 10×10 parts with 5.0 separation (→ ~15×15 footprint) easily fit in 100×100.
    let items = vec![rect(10.0, 10.0)];
    let sol = nest(
        &items,
        &[4],
        &rect(100.0, 100.0),
        &[],
        5.0,
        &CARDINAL,
        7,
        3000,
    );
    assert!(sol.unplaced.is_empty(), "4 separated parts should fit");
    assert_eq!(sol.placements.len(), 4);
}

#[test]
fn no_rotation_set_defaults_to_zero() {
    let items = vec![rect(10.0, 10.0)];
    let sol = nest(&items, &[4], &rect(100.0, 100.0), &[], 0.0, &[], 1, 1000);
    assert_eq!(sol.placements.len(), 4);
    for p in &sol.placements {
        assert!(
            (p.rotation_deg - 0.0).abs() < 1e-9,
            "no-rotation ⇒ 0°, got {}",
            p.rotation_deg
        );
    }
}

#[test]
fn drop_on_place_packs_densely() {
    // True bottom-left-fill (drop each part to contact) should tile slack squares near-perfectly.
    // Small case (5×5 grid) so it stays fast in debug builds; the release `density` example covers
    // the larger sheets. 25 × (10×10) into 51×51 → all 25 should fit.
    let items = vec![rect(10.0, 10.0)];
    let container = rect(51.0, 51.0);
    let sol = nest(&items, &[25], &container, &[], 0.0, &CARDINAL, 1, 800);
    assert!(
        sol.placements.len() >= 24,
        "drop-on-place should pack ≥24/25 slack squares, got {}",
        sol.placements.len()
    );
}

#[test]
fn empty_demand_places_nothing() {
    let items = vec![rect(10.0, 10.0)];
    let sol = nest(
        &items,
        &[0],
        &rect(100.0, 100.0),
        &[],
        0.0,
        &CARDINAL,
        1,
        1000,
    );
    assert!(sol.placements.is_empty());
    assert!(sol.unplaced.is_empty());
}

// ---------------------------------------------------------------------------
// Phase 6: interior-void holes
// ---------------------------------------------------------------------------

#[test]
fn parts_never_overlap_a_keep_out_hole() {
    // A 60×60 sheet with a central 20×20 keep-out hole at (20,20)–(40,40). No placed part may
    // overlap the hole: the CDE `Hole` hazard is the arbiter, so any returned pose's bbox must be
    // disjoint from the hole (a necessary condition for shape-disjointness with axis-aligned parts).
    // No rotation, so each 10×10 part's footprint is exactly (p.x, p.y)–(p.x+10, p.y+10) and the
    // bbox-overlap check below is a faithful disjointness test against the hole.
    let items = vec![rect(10.0, 10.0)];
    let hole = rect_at(20.0, 20.0, 40.0, 40.0);
    let sol = nest(&items, &[12], &rect(60.0, 60.0), &[hole], 0.0, &[], 5, 1000);
    assert!(
        !sol.placements.is_empty(),
        "parts should nest around the hole"
    );
    for p in &sol.placements {
        let (x0, y0) = (p.x, p.y);
        let (x1, y1) = (p.x + 10.0, p.y + 10.0);
        // Open-overlap with a tiny tolerance: touching the hole edge is allowed (min_sep = 0).
        let eps = 1e-6;
        let overlaps = x0 < 40.0 - eps && x1 > 20.0 + eps && y0 < 40.0 - eps && y1 > 20.0 + eps;
        assert!(
            !overlaps,
            "part at ({x0},{y0})-({x1},{y1}) overlaps the keep-out hole (20,20)-(40,40)"
        );
    }
}

#[test]
fn holes_path_is_deterministic() {
    let items = vec![rect(10.0, 10.0)];
    let holes = [rect_at(20.0, 20.0, 40.0, 40.0)];
    let a = nest(
        &items,
        &[12],
        &rect(60.0, 60.0),
        &holes,
        0.0,
        &CARDINAL,
        5,
        1000,
    );
    let b = nest(
        &items,
        &[12],
        &rect(60.0, 60.0),
        &holes,
        0.0,
        &CARDINAL,
        5,
        1000,
    );
    assert_eq!(
        a, b,
        "the holes path must be byte-identical for the same seed"
    );
}

#[test]
fn nest_inside_a_void_framed_by_keep_outs() {
    // A 60×60 sheet whose interior is walled off except a 12×12 void in the middle, modeled as four
    // keep-out rectangles. Parts may only land inside the void.
    let items = vec![rect(10.0, 10.0)];
    let walls = vec![
        rect_at(0.0, 0.0, 60.0, 24.0),   // bottom band
        rect_at(0.0, 36.0, 60.0, 60.0),  // top band
        rect_at(0.0, 24.0, 24.0, 36.0),  // left of void
        rect_at(36.0, 24.0, 60.0, 36.0), // right of void
    ];
    // No rotation: the 10×10 footprint is exactly (p.x,p.y)–(p.x+10,p.y+10).
    let sol = nest(&items, &[4], &rect(60.0, 60.0), &walls, 0.0, &[], 3, 1500);
    // Only a single 10×10 fits in the 12×12 void.
    assert_eq!(
        sol.placements.len(),
        1,
        "exactly one 10×10 fits the 12×12 void"
    );
    let p = &sol.placements[0];
    assert!(
        p.x >= 24.0 - 1e-6
            && p.x + 10.0 <= 36.0 + 1e-6
            && p.y >= 24.0 - 1e-6
            && p.y + 10.0 <= 36.0 + 1e-6,
        "the placed part must sit inside the (24,24)-(36,36) void, got ({},{})",
        p.x,
        p.y
    );
}

#[test]
fn malformed_hole_reports_all_unplaced_no_panic() {
    // A degenerate (zero-area / fewer-than-3-vertex) hole fails import; the whole container import
    // returns Err, so nest() reports everything unplaced rather than silently ignoring the keep-out.
    let items = vec![rect(10.0, 10.0)];
    let degenerate_hole = vec![[20.0, 20.0], [20.0, 20.0]]; // not a polygon
    let sol = nest(
        &items,
        &[4],
        &rect(60.0, 60.0),
        &[degenerate_hole],
        0.0,
        &CARDINAL,
        1,
        1000,
    );
    assert!(sol.placements.is_empty());
    assert_eq!(sol.unplaced, vec![0, 0, 0, 0]);
}

#[test]
fn a_hole_across_or_beside_the_sheet_edge_does_not_empty_the_sheet() {
    // Cutting these at the sheet's edge leaves a self-touching outline or a line.
    let u_shape = |x0: Scalar, spine: Scalar| {
        vec![
            [x0, 4.0],
            [6.0, 4.0],
            [6.0, 6.0],
            [spine, 6.0],
            [spine, 12.0],
            [6.0, 12.0],
            [6.0, 14.0],
            [x0, 14.0],
        ]
    };
    for min_sep in [0.0, 2.0] {
        for hole in [
            u_shape(-5.0, -3.0),
            u_shape(-9.0, -7.0),
            rect_at(20.0, 5.0, 25.0, 10.0),
            rect_at(20.0 - min_sep / 2.0, 5.0, 25.0, 10.0),
            rect_at(19.0 + 2.0 * min_sep, 5.0, 40.0, 10.0),
            rect_at(19.0 + 2.5 * min_sep, 5.0, 40.0, 10.0),
            rect_at(-1e7, 19.5, 1e7, 1e7),
            rect_at(15.0, -1e9, 1e9, 1e9),
            rect_at(15.0, -1e300, 1e300, 1e300),
            vec![
                [15.0, 5.0],
                [1e9, 5.0],
                [1e9 + 5.0, 10.0],
                [1e9 + 5.0, 15.0],
                [15.0, 15.0],
            ],
            vec![[23.0, 10.0], [25.0, 9.0], [25.0, 11.0]],
            vec![[20.0, 10.0], [25.0, 9.0], [25.0, 11.0]],
            rect_at(1e9, 1e9, 1e9 + 20.0, 1e9 + 20.0),
            rect_at(-1e300, 5.0, -1e290, 10.0),
            u_shape(-1e8, -9e7),
            u_shape(-1e8, -3.0),
        ] {
            for strategy in [PlacementStrategy::Sampling, PlacementStrategy::Nfp] {
                let item = rect(4.0, 4.0);
                let sol = nest_controlled(
                    std::slice::from_ref(&item),
                    &[4],
                    &rect(20.0, 20.0),
                    std::slice::from_ref(&hole),
                    &[vec![0.0]],
                    &NestConfig {
                        min_sep,
                        seed: 1,
                        budget: 500,
                        strategy,
                        ..NestConfig::default()
                    },
                    &[],
                    RunControl::default(),
                )
                .expect("valid job");
                assert_eq!(sol.placements.len(), 4, "{strategy:?} {min_sep} {hole:?}");
                for p in &sol.placements {
                    let gap = poly_poly_dist(&apply_pose(&item, 0.0, p.x, p.y), &hole);
                    assert!(gap >= min_sep - 1e-9, "{strategy:?} {hole:?}: gap {gap}");
                }
            }
        }
    }
}

#[test]
fn an_outline_on_one_line_is_no_obstacle_and_no_part() {
    let place = |items: &[Vec<[Scalar; 2]>], qty: &[usize], holes: &[Vec<[Scalar; 2]>]| {
        nest(items, qty, &rect(100.0, 121.8), holes, 0.0, &[], 1, 100).placements
    };
    // Touches the sheet's top edge with three vertices: cut there, only a line is left of it.
    let beside = vec![
        [10.0, 121.8],
        [30.2, 121.8],
        [90.5, 121.8],
        [90.5, 131.8],
        [10.0, 131.8],
    ];
    assert_eq!(place(&[rect(8.0, 8.0)], &[4], &[beside]).len(), 4);
    // A flat part is malformed: it is left out, the others are placed.
    let flat = vec![[10.0, 121.8], [30.2, 121.8], [90.5, 121.8]];
    let placed = place(&[flat, rect(8.0, 8.0)], &[1, 4], &[]);
    assert_eq!(placed.len(), 4);
    assert!(placed.iter().all(|p| p.item == 1));
}

#[test]
fn a_hole_cut_down_to_a_sliver_does_not_empty_the_sheet() {
    let sheet = rect(100.0, 100.0);
    let item = rect(8.0, 8.0);
    let place = |hole: Vec<[Scalar; 2]>, min_sep: Scalar| {
        nest(
            std::slice::from_ref(&item),
            &[20],
            &sheet,
            &[hole],
            min_sep,
            &[],
            1,
            200,
        )
        .placements
    };
    // Flush with an edge of the sheet but for the noise of rounded coordinates, or slightly tilted.
    for k in 1..60 {
        let tilt = 1e-9 * 1.4f64.powi(k);
        for (lo, hi) in [(tilt, -tilt), (-tilt, tilt), (tilt, 0.3 * tilt)] {
            for hole in [
                vec![[10.0, -10.0], [90.0, -10.0], [90.0, lo], [10.0, hi]],
                vec![[-10.0, 10.0], [lo, 10.0], [hi, 90.0], [-10.0, 90.0]],
                // Across a corner.
                vec![[-60.0, 60.0 + lo], [-60.0, -60.0], [60.0 + hi, -60.0]],
            ] {
                let placed = place(hole.clone(), 0.0);
                assert_eq!(placed.len(), 20, "{hole:?}");
                for p in &placed {
                    let overlap = ironnest_geo::overlap_area(
                        &to_points(&apply_pose(&item, 0.0, p.x, p.y)),
                        &to_points(&hole),
                    );
                    assert!(overlap < 1e-9, "{overlap} of {hole:?}");
                }
            }
        }
    }
    // Out of reach, but cut to a sliver 1.5 clearances outside the sheet.
    let outside = vec![[0.0, -10.0], [100.0, -10.0], [100.0, -1.49], [0.0, -1.51]];
    assert_eq!(place(outside, 1.0).len(), 20);
    // A vertex that is not a number makes the hole malformed, not smaller.
    let broken = vec![
        [40.0, 40.0],
        [Scalar::NAN, 40.0],
        [60.0, 60.0],
        [40.0, 60.0],
    ];
    assert!(place(broken, 0.0).is_empty());
}

fn to_points(outline: &[[Scalar; 2]]) -> Vec<ironnest_geo::primitives::Point> {
    outline
        .iter()
        .map(|p| ironnest_geo::primitives::Point(p[0], p[1]))
        .collect()
}

#[test]
fn a_hole_at_the_sheet_edge_keeps_its_clearance() {
    // At min_sep 2 the outer 1 of the sheet is out of use. A hole in that strip, or across the edge,
    // still claims its clearance further in.
    let sheet = rect(20.0, 20.0);
    let item = rect(2.0, 2.0);
    for hole in [
        rect_at(0.2, 5.0, 0.8, 10.0),
        rect_at(5.0, 19.1, 12.0, 19.9),
        rect_at(-3.0, 5.0, 0.5, 10.0),
        vec![[-8.0, 3.0], [1.1, 9.0], [-8.0, 15.0]],
        vec![[14.0, -5.0], [16.0, -5.0], [15.5, 0.9]],
    ] {
        for strategy in [PlacementStrategy::Sampling, PlacementStrategy::Nfp] {
            let config = NestConfig {
                min_sep: 2.0,
                seed: 1,
                budget: 500,
                strategy,
                ..NestConfig::default()
            };
            let run = |fixed: &[Placement]| {
                nest_controlled(
                    std::slice::from_ref(&item),
                    &[36],
                    &sheet,
                    std::slice::from_ref(&hole),
                    &[vec![0.0]],
                    &config,
                    fixed,
                    RunControl::default(),
                )
            };
            let sol = run(&[]).expect("valid job");
            assert!(sol.placements.len() >= 12, "{}", sol.placements.len());
            for p in &sol.placements {
                let gap = poly_poly_dist(&apply_pose(&item, 0.0, p.x, p.y), &hole);
                assert!(gap >= 2.0 - 1e-9, "{strategy:?} {hole:?}: gap {gap}");
            }
        }
    }
    // The same for a pin: 1.3 from the hole, and a tiny hole at the edge of a huge sheet.
    for (side, hole, min_sep, (x, y)) in [
        (20.0, rect_at(0.2, 5.0, 0.8, 10.0), 2.0, (2.1, 6.0)),
        (1e4, rect_at(0.001, 5.0, 0.008, 5.01), 0.01, (0.011, 5.0)),
        (1e6, rect_at(-1e6, 5.0, 0.002, 5.001), 0.01, (0.01, 4.0)),
        // Cut far from its ends: the slanted edge must stay where it is.
        (
            20.0,
            vec![[-1e8, -1e8], [10.0, 20.0], [10.0, -1e8]],
            2.0,
            (2.5, 14.5),
        ),
    ] {
        let result = nest_controlled(
            std::slice::from_ref(&item),
            &[1],
            &rect(side, side),
            &[hole],
            &[vec![0.0]],
            &NestConfig {
                min_sep,
                ..NestConfig::default()
            },
            &[Placement {
                item: 0,
                x,
                y,
                rotation_deg: 0.0,
            }],
            RunControl::default(),
        );
        assert!(
            matches!(result, Err(NestError::InvalidFixed { .. })),
            "{side}: {result:?}"
        );
    }
}

#[test]
fn nfp_refuses_a_hole_footprint_outside_its_integer_domain() {
    let part = rect_at(-5e10, -5e10, 5e10, 5e10);
    for (sheet, hole, min_sep) in [
        // Sheet and part pass the domain gate; the hole's clearance reaches past it.
        (
            rect_at(-1.65e12, -1.65e12, 1.65e12, 1.65e12),
            rect_at(1.2e12, -1e12, 2.45e12, 1e12),
            6e11,
        ),
        // So far out that the conversion to the grid saturates.
        (
            rect_at(-8.7e12, 0.0, -6.7e12, 2e12),
            rect_at(-8.84e12, 5e11, -8.4e12, 1e12),
            1e11,
        ),
    ] {
        let result = nest_controlled(
            std::slice::from_ref(&part),
            &[1],
            &sheet,
            &[hole],
            &[vec![0.0]],
            &NestConfig {
                min_sep,
                strategy: PlacementStrategy::Nfp,
                ..NestConfig::default()
            },
            &[],
            RunControl::default(),
        );
        assert!(
            matches!(result, Err(NestError::NfpInputDomain { .. })),
            "{result:?}"
        );
    }
}

#[test]
fn oversized_hole_clips_to_a_keepout_without_panicking() {
    // Regression (Phase 6 review blocker): a keep-out hole whose bbox encloses the quadtree root used
    // to trip the CDE constrict assertion at IMPORT time in a debug build. Clipping holes to the root
    // fixes it — an enclosing hole becomes a full-sheet keep-out ⇒ nothing is placeable, no panic.
    let item = rect(10.0, 10.0);
    // (a) a hole enclosing the sheet, and (b) one only a hair larger — both must clip, not panic.
    for hole in [
        rect_at(-10.0, -10.0, 70.0, 70.0),
        rect_at(-0.001, -0.001, 60.001, 60.001),
    ] {
        let sol = nest(
            std::slice::from_ref(&item),
            &[4],
            &rect(60.0, 60.0),
            &[hole],
            0.0,
            &[],
            1,
            500,
        );
        assert!(
            sol.placements.is_empty(),
            "a sheet-covering keep-out leaves nothing placeable"
        );
        assert_eq!(sol.unplaced.len(), 4);
    }
    // A hole too far out to be cut accurately is refused, not misplaced.
    for min_sep in [0.0, 2.0] {
        let far = 2f64.powi(60);
        let sol = nest(
            &[rect(1.0, 1.0)],
            &[1],
            &rect_at(10.0, 10.0, 30.0, 30.0),
            &[vec![[-far, -far], [far, far], [far, -far]]],
            min_sep,
            &[],
            1,
            500,
        );
        assert!(sol.placements.is_empty());
    }
    // With a separation the hole's clearance counts too: (c) a hole around the sheet, (d) one inside it
    // whose clearance covers all of the usable area.
    for hole in [
        rect_at(-10.0, -10.0, 70.0, 70.0),
        rect_at(0.5, 0.5, 59.5, 59.5),
        rect_at(1.5, 1.5, 58.5, 58.5),
    ] {
        let sol = nest(
            &[rect(1.0, 1.0)],
            &[4],
            &rect(60.0, 60.0),
            &[hole],
            2.0,
            &[],
            1,
            500,
        );
        assert!(sol.placements.is_empty());
        assert_eq!(sol.unplaced.len(), 4);
    }
    // A hole entirely OUTSIDE the sheet is clipped away (no constraint): all parts still place.
    let outside = rect_at(100.0, 100.0, 120.0, 120.0);
    let sol = nest(
        &[item],
        &[4],
        &rect(60.0, 60.0),
        &[outside],
        0.0,
        &[],
        1,
        500,
    );
    assert_eq!(
        sol.placements.len(),
        4,
        "an out-of-bounds hole must not block placement"
    );
}

// ---------------------------------------------------------------------------
// Phase 6: multi-sheet
// ---------------------------------------------------------------------------

#[test]
fn multi_sheet_spills_overflow_to_the_next_sheet() {
    // One 6×6 fits per 10×10 sheet; demand 3 across two sheets → 2 place, 1 unplaced.
    let items = vec![rect(6.0, 6.0)];
    let sheets = vec![
        Sheet {
            outline: rect(10.0, 10.0),
            holes: vec![],
        },
        Sheet {
            outline: rect(10.0, 10.0),
            holes: vec![],
        },
    ];
    let sol = nest_multi(&items, &[3], &sheets, 0.0, &CARDINAL, 1, 3000);
    let placed: usize = sol.per_sheet.iter().map(Vec::len).sum();
    assert_eq!(placed, 2, "one part fits on each of the two sheets");
    assert_eq!(sol.unplaced, vec![0], "the third part fits on no sheet");
}

#[test]
fn multi_sheet_is_deterministic() {
    let items = vec![rect(10.0, 10.0)];
    let sheets = vec![
        Sheet {
            outline: rect(35.0, 35.0),
            holes: vec![],
        },
        Sheet {
            outline: rect(35.0, 35.0),
            holes: vec![],
        },
    ];
    let a = nest_multi(&items, &[16], &sheets, 0.0, &CARDINAL, 9, 1200);
    let b = nest_multi(&items, &[16], &sheets, 0.0, &CARDINAL, 9, 1200);
    assert_eq!(a, b, "multi-sheet must be byte-identical for the same seed");
}

#[test]
fn multi_sheet_zero_sheets_reports_all_unplaced() {
    let items = vec![rect(10.0, 10.0)];
    let sol = nest_multi(&items, &[3], &[], 0.0, &CARDINAL, 1, 1000);
    assert!(sol.per_sheet.is_empty());
    assert_eq!(sol.unplaced, vec![0, 0, 0]);
}

#[test]
fn multi_sheet_demand_exceeding_capacity_no_underflow() {
    // Demand far exceeds total capacity; the per-item remaining count must never underflow.
    let items = vec![rect(10.0, 10.0)];
    let sheets = vec![Sheet {
        outline: rect(12.0, 12.0),
        holes: vec![],
    }];
    let sol = nest_multi(&items, &[10], &sheets, 0.0, &CARDINAL, 1, 1000);
    let placed: usize = sol.per_sheet.iter().map(Vec::len).sum();
    assert_eq!(placed, 1, "only one 10×10 fits the single 12×12 sheet");
    assert_eq!(sol.unplaced.len(), 9);
}

// ---------------------------------------------------------------------------
// Multi-sheet multi-start (best-of-K per sheet)
// ---------------------------------------------------------------------------

#[test]
fn multi_sheet_multistart_k1_is_byte_identical_to_nest_multi() {
    // restarts=1 must equal nest_multi bit-for-bit (keeps the existing multi-sheet behaviour) — the
    // same load-bearing invariant the single-sheet path holds.
    let items = vec![rect(10.0, 10.0)];
    let sheets = vec![
        Sheet {
            outline: rect(35.0, 35.0),
            holes: vec![],
        },
        Sheet {
            outline: rect(35.0, 35.0),
            holes: vec![],
        },
    ];
    let single = nest_multi(&items, &[16], &sheets, 0.0, &CARDINAL, 9, 1200);
    let multi = nest_multi_multistart(&items, &[16], &sheets, 0.0, &CARDINAL, 9, 1200, 1);
    assert_eq!(single, multi, "restarts=1 must equal nest_multi");
    // n_starts=0 clamps to 1.
    let zero = nest_multi_multistart(&items, &[16], &sheets, 0.0, &CARDINAL, 9, 1200, 0);
    assert_eq!(single, zero, "restarts=0 clamps to a single start");
}

#[test]
fn multi_sheet_multistart_is_deterministic_and_broadcast_matches() {
    let items = vec![rect(13.0, 7.0)];
    let sheets = vec![
        Sheet {
            outline: rect(50.0, 50.0),
            holes: vec![],
        },
        Sheet {
            outline: rect(50.0, 50.0),
            holes: vec![],
        },
    ];
    let a = nest_multi_multistart(&items, &[40], &sheets, 0.0, &CARDINAL, 1, 1000, 3);
    let b = nest_multi_multistart(&items, &[40], &sheets, 0.0, &CARDINAL, 1, 1000, 3);
    assert_eq!(
        a, b,
        "multi-sheet best-of-K must be byte-identical for the same args"
    );
    let broadcast = vec![CARDINAL.to_vec()];
    let per_item =
        nest_multi_multistart_per_item(&items, &[40], &sheets, 0.0, &broadcast, 1, 1000, 3);
    assert_eq!(
        a, per_item,
        "broadcast per-item multi-sheet multistart must equal uniform"
    );
}

#[test]
fn multi_sheet_multistart_never_places_fewer_than_single() {
    // Homogeneous parts ⇒ each sheet's best-of-K places ≥ the single start on the same remaining, and
    // the greedy spill carries that forward (a denser earlier sheet leaves at most that many fewer for
    // the next), so the total placed can never drop below the single-start total.
    let items = vec![rect(13.0, 7.0)];
    let sheets = vec![
        Sheet {
            outline: rect(50.0, 50.0),
            holes: vec![],
        },
        Sheet {
            outline: rect(50.0, 50.0),
            holes: vec![],
        },
    ];
    let placed = |s: &ironnest_optimizer::MultiSheetSolution| -> usize {
        s.per_sheet.iter().map(Vec::len).sum()
    };
    let single = nest_multi(&items, &[40], &sheets, 0.0, &CARDINAL, 1, 1000);
    let multi = nest_multi_multistart(&items, &[40], &sheets, 0.0, &CARDINAL, 1, 1000, 4);
    assert!(
        placed(&multi) >= placed(&single),
        "best-of-4 multi-sheet ({}) must place at least the single start ({})",
        placed(&multi),
        placed(&single),
    );
}

// ---------------------------------------------------------------------------
// Collision-footprint decimation for high-vertex curved parts
//
// The acceptance contract (mirrors the consumer's re-validation gate): for any input, the returned
// placements must keep the *original* (un-decimated) outlines at least `min_sep` apart from each
// other and from the container boundary — true geometric point-distance, to within 1e-6. The check
// below is fully independent of the engine: it reconstructs each placed original outline as
// `Rot(rot)·original + (x,y)` and measures real polygon boundary distances.
// ---------------------------------------------------------------------------

/// An `n`-vertex CCW regular polygon ("circle") of radius `r` centered at the origin.
///
/// Uses std trig: this is *test input generation* and the *independent* verifier, NOT the engine's
/// placement path, so the determinism gate's std-transcendental ban does not apply (these tests check
/// geometry on one machine, never cross-platform byte-identity — that is the Rust golden's job).
#[allow(clippy::disallowed_methods)] // std trig is fine for test-input generation (see above)
fn circle(n: usize, r: Scalar) -> Vec<[Scalar; 2]> {
    (0..n)
        .map(|i| {
            let a = std::f64::consts::TAU * (i as Scalar) / (n as Scalar);
            [r * a.cos(), r * a.sin()]
        })
        .collect()
}

/// Maps an item-local `outline` into container coordinates exactly as the consumer does:
/// `placed = Rot(rot_deg)·original + (x, y)`.
#[allow(clippy::disallowed_methods)] // std trig is fine for the independent geometric check
fn apply_pose(outline: &[[Scalar; 2]], rot_deg: Scalar, x: Scalar, y: Scalar) -> Vec<[Scalar; 2]> {
    let (s, c) = rot_deg.to_radians().sin_cos();
    outline
        .iter()
        .map(|p| [c * p[0] - s * p[1] + x, s * p[0] + c * p[1] + y])
        .collect()
}

fn dist(p: [Scalar; 2], q: [Scalar; 2]) -> Scalar {
    ((p[0] - q[0]).powi(2) + (p[1] - q[1]).powi(2)).sqrt()
}

/// Distance from point `p` to segment `a`–`b`.
fn point_seg_dist(p: [Scalar; 2], a: [Scalar; 2], b: [Scalar; 2]) -> Scalar {
    let ab = [b[0] - a[0], b[1] - a[1]];
    let len2 = ab[0] * ab[0] + ab[1] * ab[1];
    if len2 == 0.0 {
        return dist(p, a);
    }
    let t = (((p[0] - a[0]) * ab[0] + (p[1] - a[1]) * ab[1]) / len2).clamp(0.0, 1.0);
    dist(p, [a[0] + t * ab[0], a[1] + t * ab[1]])
}

fn ccw(a: [Scalar; 2], b: [Scalar; 2], cc: [Scalar; 2]) -> Scalar {
    (b[0] - a[0]) * (cc[1] - a[1]) - (b[1] - a[1]) * (cc[0] - a[0])
}

fn segments_cross(a: [Scalar; 2], b: [Scalar; 2], c: [Scalar; 2], d: [Scalar; 2]) -> bool {
    let (d1, d2, d3, d4) = (ccw(c, d, a), ccw(c, d, b), ccw(a, b, c), ccw(a, b, d));
    ((d1 > 0.0) != (d2 > 0.0)) && ((d3 > 0.0) != (d4 > 0.0))
}

/// Minimum distance between two segments (0 if they cross).
fn seg_seg_dist(a: [Scalar; 2], b: [Scalar; 2], c: [Scalar; 2], d: [Scalar; 2]) -> Scalar {
    if segments_cross(a, b, c, d) {
        return 0.0;
    }
    point_seg_dist(a, c, d)
        .min(point_seg_dist(b, c, d))
        .min(point_seg_dist(c, a, b))
        .min(point_seg_dist(d, a, b))
}

/// Minimum boundary-to-boundary distance between two closed polygons (the true geometric
/// point-distance for non-overlapping, non-nested polygons — exactly the consumer's gate metric).
fn poly_poly_dist(p: &[[Scalar; 2]], q: &[[Scalar; 2]]) -> Scalar {
    let mut best = Scalar::INFINITY;
    for i in 0..p.len() {
        let (a, b) = (p[i], p[(i + 1) % p.len()]);
        for j in 0..q.len() {
            let (c, d) = (q[j], q[(j + 1) % q.len()]);
            best = best.min(seg_seg_dist(a, b, c, d));
        }
    }
    best
}

#[test]
fn a_thin_burr_does_not_block_a_part_that_fits() {
    // 10 x 10 part with a 0.5 high burr: at min_sep 2 it needs 12 x 12.5 of a 15 x 15 sheet, however
    // thin the burr is, and nine fit a 40 x 40 sheet.
    for half in [0.5, 0.1, 0.02, 0.002] {
        let part = vec![
            [0.0, 0.0],
            [10.0, 0.0],
            [10.0, 10.0],
            [5.0 + half, 10.0],
            [5.0, 10.5],
            [5.0 - half, 10.0],
            [0.0, 10.0],
        ];
        for (side, qty) in [(15.0, 1), (40.0, 9)] {
            for strategy in [PlacementStrategy::Sampling, PlacementStrategy::Nfp] {
                let config = NestConfig {
                    min_sep: 2.0,
                    seed: 1,
                    budget: 2000,
                    strategy,
                    ..NestConfig::default()
                };
                let sol = nest_controlled(
                    std::slice::from_ref(&part),
                    &[qty],
                    &rect(side, side),
                    &[],
                    &[CARDINAL.to_vec()],
                    &config,
                    &[],
                    RunControl::default(),
                )
                .expect("valid job");
                assert_eq!(
                    sol.placements.len(),
                    qty,
                    "{strategy:?}: burr half width {half}, sheet {side}"
                );
            }
        }
    }
}

#[test]
fn true_gaps_never_fall_below_min_sep() {
    // Simple parts take the exact offset (no decimation margin), so this measures the offsetter's
    // rounded corners directly: angled parts, a hole, a slanted wall and an angled pin.
    let items = vec![
        vec![
            [0.0, 0.0],
            [16.0, 0.0],
            [16.0, 5.0],
            [5.0, 5.0],
            [5.0, 14.0],
            [0.0, 14.0],
        ],
        rect(9.0, 4.0),
        vec![[0.0, 0.0], [12.0, 0.0], [0.0, 12.0]],
    ];
    let container = vec![
        [0.0, 0.0],
        [60.0, 0.0],
        [60.0, 25.0],
        [45.0, 40.0],
        [0.0, 40.0],
    ];
    let hole = vec![[25.0, 15.0], [32.0, 18.0], [28.0, 24.0]];
    let rotations = vec![(0..24).map(|k| 15.0 * Scalar::from(k)).collect::<Vec<_>>(); 3];
    let pin = Placement {
        item: 1,
        x: 12.0,
        y: 12.0,
        rotation_deg: 30.0,
    };
    for strategy in [PlacementStrategy::Sampling, PlacementStrategy::Nfp] {
        for min_sep in [0.25, 1.0] {
            for seed in 0..2 {
                let config = NestConfig {
                    min_sep,
                    seed,
                    budget: 200,
                    strategy,
                    separation_effort: SeparationEffort::Fast,
                    ..NestConfig::default()
                };
                let sol = nest_controlled(
                    &items,
                    &[2, 5, 4],
                    &container,
                    std::slice::from_ref(&hole),
                    &rotations,
                    &config,
                    std::slice::from_ref(&pin),
                    RunControl::default(),
                )
                .expect("valid job");
                let placed: Vec<_> = sol
                    .placements
                    .iter()
                    .map(|p| apply_pose(&items[p.item], p.rotation_deg, p.x, p.y))
                    .collect();
                assert!(placed.len() > 6, "need contacts to measure");
                for (i, a) in placed.iter().enumerate() {
                    for b in placed[..i].iter().chain([&container, &hole]) {
                        let gap = poly_poly_dist(a, b);
                        assert!(
                            gap >= min_sep - 1e-9,
                            "{strategy:?} seed {seed}: gap {gap} under min_sep {min_sep}"
                        );
                    }
                }
            }
        }
    }
}

#[test]
fn decimated_parts_keep_original_outlines_at_least_min_sep_apart() {
    // The acceptance contract on a high-vertex curved part (a 200-gon — well above the decimation
    // threshold and the class that under-reserved on curves before this change). A snug container
    // forces the nester to pack adjacencies near `min_sep`, so this both verifies the contract and
    // would catch the old curve under-reservation (originals coming back a hair under `min_sep`).
    let min_sep = 0.75;
    let r = 12.0;
    let part = circle(200, r);
    let container = rect(80.0, 52.0);
    let sol = nest(
        std::slice::from_ref(&part),
        &[6],
        &container,
        &[],
        min_sep,
        &CARDINAL,
        7,
        2500,
    );

    assert!(
        sol.placements.len() >= 2,
        "need ≥2 placed parts to exercise pairwise spacing, got {}",
        sol.placements.len()
    );

    // Reconstruct every placed ORIGINAL outline in container coordinates.
    let placed: Vec<Vec<[Scalar; 2]>> = sol
        .placements
        .iter()
        .map(|p| apply_pose(&part, p.rotation_deg, p.x, p.y))
        .collect();

    let tol = 1e-6;
    let mut min_pair_gap = Scalar::INFINITY;

    // (1) Every pair of placed original outlines ≥ min_sep apart.
    for i in 0..placed.len() {
        for j in (i + 1)..placed.len() {
            let gap = poly_poly_dist(&placed[i], &placed[j]);
            min_pair_gap = min_pair_gap.min(gap);
            assert!(
                gap >= min_sep - tol,
                "parts {i} and {j} are {gap:.9} apart, under min_sep {min_sep} (tol {tol})"
            );
        }
    }

    // (2) Every placed original outline ≥ min_sep from the container boundary.
    for (i, poly) in placed.iter().enumerate() {
        let gap = poly_poly_dist(poly, &container);
        assert!(
            gap >= min_sep - tol,
            "part {i} is {gap:.9} from the boundary, under min_sep {min_sep} (tol {tol})"
        );
    }

    // Sanity: the packing is actually binding (some pair near min_sep), so this test would catch a
    // regression that under-reserves rather than passing because parts happened to be far apart.
    assert!(
        min_pair_gap <= min_sep + 0.5,
        "test not binding: closest pair is {min_pair_gap:.4} (min_sep {min_sep}); tighten the case"
    );
}

/// A `teeth`-tooth gear/cog of `samples` vertices: the radius oscillates between `r_in` and `r_out`,
/// giving a high-vertex CONCAVE curved outline (deep bays between teeth). This is the dangerous case
/// for the superset argument — DP can replace a concave chain with a chord that bows OUTSIDE the
/// original — and stands in for the consumer's developed cone/reducer shells.
#[allow(clippy::disallowed_methods)] // std trig is fine for test-input generation
fn gear(teeth: usize, r_out: Scalar, r_in: Scalar, samples: usize) -> Vec<[Scalar; 2]> {
    let mid = (r_out + r_in) / 2.0;
    let amp = (r_out - r_in) / 2.0;
    (0..samples)
        .map(|i| {
            let a = std::f64::consts::TAU * (i as Scalar) / (samples as Scalar);
            let rr = mid + amp * (teeth as Scalar * a).cos();
            [rr * a.cos(), rr * a.sin()]
        })
        .collect()
}

#[test]
fn decimated_concave_part_keeps_original_outlines_at_least_min_sep_apart() {
    // The motivating part class is CONCAVE (developed cone/reducer shells). Verify the contract holds
    // on the dangerous direction of the superset argument: a high-vertex gear nested at nonzero min_sep
    // keeps its placed ORIGINAL outlines ≥ min_sep apart — from each other and the boundary.
    let min_sep = 0.75;
    let part = gear(8, 14.0, 9.0, 240); // 240-vtx concave outline
    let container = rect(90.0, 60.0);
    let sol = nest(
        std::slice::from_ref(&part),
        &[6],
        &container,
        &[],
        min_sep,
        &CARDINAL,
        3,
        2500,
    );
    assert!(
        sol.placements.len() >= 2,
        "need ≥2 placed concave parts, got {}",
        sol.placements.len()
    );
    let placed: Vec<Vec<[Scalar; 2]>> = sol
        .placements
        .iter()
        .map(|p| apply_pose(&part, p.rotation_deg, p.x, p.y))
        .collect();
    let tol = 1e-6;
    for i in 0..placed.len() {
        for j in (i + 1)..placed.len() {
            let gap = poly_poly_dist(&placed[i], &placed[j]);
            assert!(
                gap >= min_sep - tol,
                "concave parts {i},{j} are {gap:.9} apart, under min_sep {min_sep}"
            );
        }
        let bgap = poly_poly_dist(&placed[i], &container);
        assert!(
            bgap >= min_sep - tol,
            "concave part {i} is {bgap:.9} from the boundary, under min_sep {min_sep}"
        );
    }
}

#[test]
fn decimated_curved_container_keeps_parts_min_sep_from_boundary() {
    // Container side, end-to-end: a high-vertex curved container (>32 vtx) takes the Deflate
    // decimation path (DP, then deflate by min_sep/2 + tol). Parts nested inside must stay ≥ min_sep
    // from the ORIGINAL curved boundary. (Concave-boundary correctness is pinned precisely by the geo
    // test `deflate_decimation_over_reserves_a_concave_boundary`; this exercises the path end-to-end.)
    let min_sep = 0.75;
    let container = circle(64, 40.0);
    let part = circle(48, 8.0);
    let sol = nest(
        std::slice::from_ref(&part),
        &[7],
        &container,
        &[],
        min_sep,
        &CARDINAL,
        5,
        2500,
    );
    assert!(
        sol.placements.len() >= 2,
        "need ≥2 placed in the curved container, got {}",
        sol.placements.len()
    );
    let tol = 1e-6;
    for (i, p) in sol.placements.iter().enumerate() {
        let poly = apply_pose(&part, p.rotation_deg, p.x, p.y);
        let bgap = poly_poly_dist(&poly, &container);
        assert!(
            bgap >= min_sep - tol,
            "part {i} is {bgap:.9} from the curved boundary, under min_sep {min_sep}"
        );
    }
}

#[test]
fn decimation_shrinks_high_vertex_footprint_so_it_still_places() {
    // Speed regression, proven deterministically (no wall clock — the determinism gate bans
    // `Instant`, and timing on shared CI is flaky). Per-placement collision cost scales with the
    // footprint's vertex count (the task's own statement), so the speedup IS the vertex reduction;
    // the geo unit test `simplify_dp_decimates_a_circle_within_tolerance` proves DP turns a
    // hundreds-of-vertex curve into a few dozen vertices (≈ the consumer's 362→58, ~175× faster).
    //
    // This end-to-end test pins the OTHER half: a 360-vtx curved part, far too slow to nest
    // un-decimated at a real budget, places cleanly and quickly here because the optimizer actually
    // engages decimation for it. (Reaching the assertions in well under the per-test time is itself
    // the regression signal — an un-decimated 360-vtx nest at this budget would take minutes.)
    let part = circle(360, 12.0);
    let sol = nest(
        std::slice::from_ref(&part),
        &[6],
        &rect(120.0, 80.0),
        &[],
        0.75,
        &CARDINAL,
        11,
        1500,
    );
    assert_eq!(
        sol.placements.len(),
        6,
        "all six 360-vtx curved parts should nest into the roomy sheet"
    );
}
