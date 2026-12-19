// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Issue #6: run control, pinned parts, the bounded tail and handle persistence. The common theme is
//! that an unused or non-binding control must not move a single bit of the output.

use ironnest_optimizer::{
    CancelToken, HandleError, NestConfig, NestError, Phase, Placement, PlacementStrategy,
    PreparedParts, Progress, RunControl, Scalar, SeparationEffort, Sheet, nest_controlled,
    nest_multi_controlled, nest_multi_with_config, nest_prepared_controlled, nest_with_config,
    nest_with_prepared, prepare, prepare_controlled,
};
use std::sync::Mutex;

type Poly = Vec<[Scalar; 2]>;

const STRATEGIES: [PlacementStrategy; 2] = [PlacementStrategy::Sampling, PlacementStrategy::Nfp];

fn rect(w: Scalar, h: Scalar) -> Poly {
    vec![[0.0, 0.0], [w, 0.0], [w, h], [0.0, h]]
}

/// A small over-subscribed job: every pipeline stage runs, including a failing leftover tail.
fn job() -> (Vec<Poly>, Vec<usize>, Poly, Vec<Vec<Scalar>>) {
    let ell = vec![
        [0.0, 0.0],
        [16.0, 0.0],
        [16.0, 5.0],
        [5.0, 5.0],
        [5.0, 14.0],
        [0.0, 14.0],
    ];
    let items = vec![ell, rect(9.0, 4.0), rect(6.0, 6.0)];
    let rots = vec![vec![0.0, 90.0, 180.0, 270.0]; items.len()];
    (items, vec![2, 3, 3], rect(27.0, 22.0), rots)
}

fn config(
    strategy: PlacementStrategy,
    separation_effort: SeparationEffort,
    restarts: usize,
) -> NestConfig {
    NestConfig {
        min_sep: 0.25,
        seed: 21,
        budget: 200,
        restarts,
        strategy,
        separation_effort,
        column_weight: 10,
    }
}

#[test]
fn controls_do_not_change_placements() {
    let (items, qty, sheet, rots) = job();
    // Without threads every cap takes the same path, so the sequential builds check one combination.
    let (restart_set, caps): (&[usize], &[Option<usize>]) = if cfg!(feature = "parallel") {
        (&[1, 3], &[None, Some(1), Some(2)])
    } else {
        (&[2], &[Some(2)])
    };
    for strategy in STRATEGIES {
        for effort in [SeparationEffort::Fast, SeparationEffort::Max] {
            for &restarts in restart_set {
                let cfg = config(strategy, effort, restarts);
                let base = nest_with_config(&items, &qty, &sheet, &[], &rots, &cfg).unwrap();
                let token = CancelToken::new();
                let sink = |_: Progress| true;
                for &max_threads in caps {
                    let control = RunControl {
                        cancel: Some(&token),
                        progress: Some(&sink),
                        max_threads,
                    };
                    let got = nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &[], control)
                        .unwrap();
                    assert_eq!(
                        got, base,
                        "{strategy:?} {effort:?} r{restarts} {max_threads:?}"
                    );

                    let p = prepare_controlled(&items, &rots, 0.25, strategy, control).unwrap();
                    let got = nest_prepared_controlled(
                        &p,
                        &qty,
                        &sheet,
                        &[],
                        cfg.seed,
                        cfg.budget,
                        restarts,
                        effort,
                        10,
                        &[],
                        control,
                    )
                    .unwrap();
                    assert_eq!(got, base, "prepared {strategy:?} {effort:?} r{restarts}");
                }
            }
            if effort == SeparationEffort::Max {
                continue; // multi-sheet reuses the same per-sheet run; one tier is enough
            }
            let cfg = config(strategy, effort, 2);
            let sheets = vec![
                Sheet {
                    outline: sheet.clone(),
                    holes: vec![],
                };
                2
            ];
            let base = nest_multi_with_config(&items, &qty, &sheets, &rots, &cfg).unwrap();
            let token = CancelToken::new();
            let control = RunControl {
                cancel: Some(&token),
                max_threads: Some(1),
                ..RunControl::default()
            };
            let got = nest_multi_controlled(&items, &qty, &sheets, &rots, &cfg, control).unwrap();
            assert_eq!(got, base);
        }
    }
}

#[test]
fn a_set_token_always_yields_cancelled() {
    let (items, qty, sheet, rots) = job();
    let token = CancelToken::new();
    token.clone().cancel();
    assert!(token.is_cancelled());
    let control = RunControl {
        cancel: Some(&token),
        ..RunControl::default()
    };
    for strategy in STRATEGIES {
        let cfg = config(strategy, SeparationEffort::Max, 2);
        // Even when there would be nothing to do: a malformed container.
        assert_eq!(
            nest_controlled(&items, &qty, &[], &[], &rots, &cfg, &[], control),
            Err(NestError::Cancelled)
        );
        assert_eq!(
            nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &[], control),
            Err(NestError::Cancelled)
        );
        // Cancelled wins over every other error: a bad pin, through both entry points.
        let bad = [Placement {
            item: 99,
            x: 0.0,
            y: 0.0,
            rotation_deg: 0.0,
        }];
        assert_eq!(
            nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &bad, control),
            Err(NestError::Cancelled)
        );
        let handle = prepare(&items, &rots, 0.25, strategy).unwrap();
        let effort = SeparationEffort::Max;
        for container in [&sheet[..], &[]] {
            assert_eq!(
                nest_prepared_controlled(
                    &handle,
                    &qty,
                    container,
                    &[],
                    1,
                    200,
                    2,
                    effort,
                    10,
                    &bad,
                    control
                ),
                Err(NestError::Cancelled)
            );
        }
        // A malformed sheet first, then a good one.
        let sheets = [
            Sheet::default(),
            Sheet {
                outline: sheet.clone(),
                holes: vec![],
            },
        ];
        assert_eq!(
            nest_multi_controlled(&items, &qty, &sheets, &rots, &cfg, control),
            Err(NestError::Cancelled)
        );
        assert_eq!(
            prepare_controlled(&items, &rots, 0.25, strategy, control).err(),
            Some(NestError::Cancelled)
        );
    }
}

/// Stopping at ANY progress event, in any phase, must surface as `Cancelled`, never as a layout.
#[test]
fn stopping_at_every_progress_event_never_returns_a_layout() {
    let (items, qty, sheet, rots) = job();
    for strategy in STRATEGIES {
        let cfg = config(strategy, SeparationEffort::Max, 2);
        let run = |stop_at: usize| {
            let seen = Mutex::new(Vec::new());
            let sink = |p: Progress| {
                let mut seen = seen.lock().unwrap();
                seen.push(p);
                seen.len() <= stop_at
            };
            let control = RunControl {
                progress: Some(&sink),
                max_threads: Some(1), // one fixed event order, so an index means one phase
                ..RunControl::default()
            };
            let r = nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &[], control);
            (r, seen.into_inner().unwrap())
        };
        let (ok, events) = run(usize::MAX);
        assert!(ok.is_ok());
        let has = |phase| events.iter().any(|e| e.phase == phase);
        assert_eq!(has(Phase::Prepare), strategy == PlacementStrategy::Nfp);
        assert!(has(Phase::Construct) && has(Phase::Separate) && has(Phase::Densify));
        assert!(
            events
                .iter()
                .any(|e| e.starts_done == 2 && e.starts_total == 2)
        );
        // First and last event of every phase.
        for phase in [
            Phase::Prepare,
            Phase::Construct,
            Phase::Separate,
            Phase::Densify,
        ] {
            let at: Vec<usize> = (0..events.len())
                .filter(|&i| events[i].phase == phase)
                .collect();
            let Some((&first, &last)) = at.first().zip(at.last()) else {
                continue;
            };
            for stop_at in [first, last] {
                let (r, seen) = run(stop_at);
                assert_eq!(r, Err(NestError::Cancelled), "{phase:?} event {stop_at}");
                assert_eq!(seen.last().map(|e| e.phase), Some(phase));
            }
        }
    }
}

#[test]
fn pins_are_echoed_exactly_and_avoided() {
    let (items, qty, sheet, rots) = job();
    let pins = [
        Placement {
            item: 1,
            x: 16.0,
            y: 10.0,
            rotation_deg: 33.0, // not in the allowed set
        },
        Placement {
            item: 2,
            x: 0.5,
            y: 0.5,
            rotation_deg: 0.0,
        },
    ];
    for strategy in STRATEGIES {
        for effort in [
            SeparationEffort::Max,
            SeparationEffort::Bounded {
                max_failed_inserts: 2,
            },
        ] {
            let cfg = config(strategy, effort, 1);
            // On an over-full sheet every densify step repeats the full leftover search, which is very
            // slow with debug assertions on; a demand that (nearly) fits still moves every free part.
            let qty = if effort == SeparationEffort::Max {
                vec![1, 2, 1]
            } else {
                qty.clone()
            };
            let none = RunControl::default();
            let sol = nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &pins, none).unwrap();
            assert_eq!(sol.placements[..2], pins, "{strategy:?} {effort:?}");
            assert!(sol.placements.len() > 2, "packs around the pins");
            assert_eq!(
                sol.placements.len() + sol.unplaced.len(),
                qty.iter().sum::<usize>(),
                "pins count toward qty"
            );
            // The whole layout must itself be a valid set of pins: an independent overlap check, and
            // the solver-output round trip.
            let cheap = config(
                strategy,
                SeparationEffort::Bounded {
                    max_failed_inserts: 0,
                },
                1,
            );
            let again = nest_controlled(
                &items,
                &qty,
                &sheet,
                &[],
                &rots,
                &cheap,
                &sol.placements,
                none,
            )
            .unwrap();
            assert_eq!(again.placements[..sol.placements.len()], sol.placements[..]);
        }
    }
}

#[test]
fn unusable_pins_are_rejected() {
    let (items, qty, sheet, rots) = job();
    let at = |item, x, y| Placement {
        item,
        x,
        y,
        rotation_deg: 0.0,
    };
    let cases: [(&str, Vec<Placement>, usize); 8] = [
        ("overlap", vec![at(2, 1.0, 1.0), at(2, 4.0, 4.0)], 1),
        ("inside min_sep", vec![at(2, 1.0, 1.0), at(2, 7.1, 1.0)], 1),
        ("straddles the edge", vec![at(2, 30.0, 1.0)], 0),
        ("far outside", vec![at(2, 900.0, 1.0)], 0),
        ("unknown item", vec![at(9, 1.0, 1.0)], 0),
        ("absurdly far", vec![at(2, 1e300, 1.0)], 0),
        ("precision-collapsing", vec![at(2, 1.0, -1e17)], 0),
        ("not finite", vec![at(2, Scalar::NAN, 1.0)], 0),
    ];
    for strategy in STRATEGIES {
        let cfg = config(strategy, SeparationEffort::Fast, 1);
        for (name, pins, bad) in &cases {
            let r = nest_controlled(
                &items,
                &qty,
                &sheet,
                &[],
                &rots,
                &cfg,
                pins,
                RunControl::default(),
            );
            assert!(
                matches!(r, Err(NestError::InvalidFixed { index, .. }) if index == *bad),
                "{name}: {r:?}"
            );
        }
    }
    // More pins than demand, all otherwise legal.
    let pins = [at(2, 1.0, 1.0), at(2, 10.0, 1.0)];
    let cfg = config(PlacementStrategy::Sampling, SeparationEffort::Fast, 1);
    let r = nest_controlled(
        &items,
        &[0, 0, 1],
        &sheet,
        &[],
        &rots,
        &cfg,
        &pins,
        RunControl::default(),
    );
    assert!(matches!(r, Err(NestError::InvalidFixed { index: 1, .. })));
}

#[test]
fn pins_overlapping_along_a_tilted_edge_are_rejected() {
    // Shifted along their own edge, equal outlines have only parallel and corner-touching edges, and
    // rounding can hide every contact from the edge test.
    let sheet = rect(120.0, 120.0);
    let cases = [
        (
            8.0,
            2.0,
            2.0,
            30.0,
            (13.0, 16.0),
            (16.464_101_615_137_755, 18.0),
        ),
        (
            8.0,
            2.0,
            2.0,
            30.0,
            (3.0, 6.0),
            (6.464_101_615_137_755, 8.0),
        ),
        (
            4.0,
            3.0,
            0.1,
            135.0,
            (12.0, 10.0),
            (11.292_893_218_813_452, 10.707_106_781_186_548),
        ),
        (
            5.0,
            5.0,
            2.0,
            30.0,
            (10.0, 7.0),
            (14.330_127_018_922_195, 9.5),
        ),
    ];
    for (w, h, min_sep, rotation_deg, a, b) in cases {
        for shift in 0..40 {
            let pin = |(x, y): (Scalar, Scalar)| Placement {
                item: 0,
                x: x + Scalar::from(shift),
                y: y + Scalar::from(shift),
                rotation_deg,
            };
            let result = nest_controlled(
                &[rect(w, h)],
                &[2],
                &sheet,
                &[],
                &[vec![0.0]],
                &NestConfig {
                    min_sep,
                    budget: 1,
                    ..NestConfig::default()
                },
                &[pin(a), pin(b)],
                RunControl::default(),
            );
            assert!(
                matches!(result, Err(NestError::InvalidFixed { .. })),
                "{w}x{h} at {rotation_deg}, shift {shift}"
            );
        }
    }
}

#[test]
fn pins_overlapping_a_hole_or_the_wall_along_a_tilted_edge_are_rejected() {
    // A hole (or the sheet itself) with the pin's own outline, shifted along the long edge.
    let (w, h) = (8.0, 2.0);
    let half = std::f64::consts::FRAC_1_SQRT_2;
    let long = 3f64.sqrt() / 2.0;
    for (rotation_deg, cos, sin) in [
        (30.0, long, 0.5),
        (45.0, half, half),
        (60.0, 0.5, long),
        (135.0, -half, half),
    ] {
        for k in 0..50 {
            let (x, y) = (
                20.0 + Scalar::from(k % 25) * 0.7,
                20.0 + Scalar::from(k / 25) * 1.3,
            );
            let along = Scalar::from(1 + k % 3);
            let posed: Poly = rect(w, h)
                .iter()
                .map(|p| [x + cos * p[0] - sin * p[1], y + sin * p[0] + cos * p[1]])
                .collect();
            let pin = Placement {
                item: 0,
                x: x + along * cos,
                y: y + along * sin,
                rotation_deg,
            };
            for (sheet, holes) in [
                (rect(80.0, 80.0), vec![posed.clone()]),
                (posed.clone(), vec![]),
            ] {
                let result = nest_controlled(
                    &[rect(w, h)],
                    &[1],
                    &sheet,
                    &holes,
                    &[vec![0.0]],
                    &NestConfig {
                        budget: 1,
                        ..NestConfig::default()
                    },
                    &[pin],
                    RunControl::default(),
                );
                assert!(
                    matches!(result, Err(NestError::InvalidFixed { .. })),
                    "{rotation_deg} at ({x}, {y}), {} holes",
                    holes.len()
                );
            }
        }
    }
}

#[test]
fn a_tiny_pin_on_a_huge_sheet_is_accepted() {
    for side in [1.0, 1e3, 1e6] {
        for (x, rotation_deg) in [(0.1, 0.0), (0.37 * side, 30.0), (0.5 * side, 90.0)] {
            let pin = Placement {
                item: 0,
                x,
                y: 0.1,
                rotation_deg,
            };
            let sol = nest_controlled(
                &[rect(0.03, 0.03)],
                &[1],
                &rect(side, side),
                &[],
                &[vec![0.0]],
                &NestConfig::default(),
                &[pin],
                RunControl::default(),
            );
            assert!(sol.is_ok(), "side {side}, x {x}: {sol:?}");
        }
    }
}

#[test]
fn a_hole_that_leaves_one_small_corner_keeps_it_usable() {
    // The hole covers the sheet except for a triangle at the origin.
    for side in [10.0, 1e3, 1e6] {
        let (lo, hi) = (0.01, side - 0.01);
        let sol = nest_controlled(
            &[rect(0.1, 0.1)],
            &[1],
            &rect(side, side),
            &[vec![[1.0, lo], [hi, lo], [hi, hi], [lo, hi], [lo, 1.0]]],
            &[vec![0.0]],
            &NestConfig {
                min_sep: 0.1,
                ..NestConfig::default()
            },
            &[Placement {
                item: 0,
                x: 0.15,
                y: 0.15,
                rotation_deg: 0.0,
            }],
            RunControl::default(),
        );
        assert!(sol.is_ok(), "side {side}: {sol:?}");
    }
}

#[test]
fn a_huge_pin_angle_means_the_same_as_its_remainder() {
    // 1e18 degrees is exactly 280 degrees, where this part sticks out below the sheet.
    for rotation_deg in [280.0, 1e18] {
        for rotations in [vec![0.0], vec![rotation_deg]] {
            let run = |y: Scalar| {
                nest_controlled(
                    &[rect(10.0, 1.0)],
                    &[1],
                    &rect(30.0, 30.0),
                    &[],
                    std::slice::from_ref(&rotations),
                    &NestConfig::default(),
                    &[Placement {
                        item: 0,
                        x: 10.0,
                        y,
                        rotation_deg,
                    }],
                    RunControl::default(),
                )
            };
            assert!(matches!(run(9.5), Err(NestError::InvalidFixed { .. })));
            assert!(run(10.0).is_ok());
        }
    }
}

#[test]
fn huge_allowed_angles_place_like_their_remainders() {
    // Every stage must see the same angle, or the refill after separation cannot find its pose.
    let items = [rect(10.0, 4.0), vec![[0.0, 0.0], [9.0, 0.0], [0.0, 7.0]]];
    for strategy in STRATEGIES {
        for separation_effort in [SeparationEffort::Fast, SeparationEffort::Max] {
            let run = |degrees: Vec<Scalar>| {
                nest_with_config(
                    &items,
                    &[9, 9],
                    &rect(30.0, 30.0),
                    &[],
                    &[degrees.clone(), degrees],
                    &NestConfig {
                        budget: 100,
                        strategy,
                        separation_effort,
                        ..NestConfig::default()
                    },
                )
                .expect("valid job")
            };
            assert_eq!(
                run(vec![1e18, 1e18 + 3600.0 * 128.0, 37.0]),
                run(vec![280.0, 280.0, 37.0])
            );
        }
    }
}

#[test]
fn a_thin_slot_in_a_decimated_sheet_still_blocks() {
    // A 0.01 wide wall of scrap reaches 5 into the sheet's right arm. The bottom edge is subdivided so
    // that the sheet takes the decimation path, which used to drop the wall.
    let mut sheet: Poly = vec![
        [30.0, 20.0],
        [35.0, 20.0],
        [35.0, 19.99],
        [10.0, 19.99],
        [10.0, 50.0],
        [0.0, 50.0],
    ];
    sheet.extend((0..40).map(|k| [Scalar::from(k), 0.0]));
    sheet.extend([[40.0, 0.0], [40.0, 50.0], [30.0, 50.0]]);
    let pin = Placement {
        item: 0,
        x: 33.0,
        y: 19.0,
        rotation_deg: 0.0,
    };
    let result = nest_controlled(
        &[rect(1.0, 2.0)],
        &[1],
        &sheet,
        &[],
        &[vec![0.0]],
        &NestConfig {
            min_sep: 1.0,
            ..NestConfig::default()
        },
        &[pin],
        RunControl::default(),
    );
    assert!(
        matches!(result, Err(NestError::InvalidFixed { .. })),
        "{result:?}"
    );
}

#[test]
fn bounded_tail_places_everything_that_simply_fits() {
    let (items, _, _, rots) = job();
    for strategy in STRATEGIES {
        for max_failed_inserts in [0, 2] {
            let cfg = config(
                strategy,
                SeparationEffort::Bounded { max_failed_inserts },
                1,
            );
            let sol =
                nest_with_config(&items, &[1, 2, 2], &rect(60.0, 40.0), &[], &rots, &cfg).unwrap();
            assert!(sol.unplaced.is_empty());
        }
    }
}

#[test]
fn handle_round_trips_and_rejects_bad_blobs() {
    let (items, qty, sheet, rots) = job();
    for strategy in STRATEGIES {
        let p = prepare(&items, &rots, 0.25, strategy).unwrap();
        let blob = p.to_bytes();
        let q = PreparedParts::from_bytes(&blob).unwrap();
        assert_eq!(q.to_bytes(), blob, "lossless, including the whole NFP map");
        let run = |h: &PreparedParts| {
            nest_with_prepared(h, &qty, &sheet, &[], 3, 200, 2, SeparationEffort::Fast).unwrap()
        };
        assert_eq!(run(&p), run(&q));
        assert!(p.nbytes() > items.iter().map(|o| o.len() * 16).sum::<usize>());

        for cut in [0, 7, 8, 20, blob.len() / 2, blob.len() - 1] {
            assert!(
                PreparedParts::from_bytes(&blob[..cut]).is_err(),
                "cut {cut}"
            );
        }
        let mut flipped = blob.clone();
        let mid = blob.len() / 2;
        flipped[mid] ^= 1;
        assert_eq!(
            PreparedParts::from_bytes(&flipped).err(),
            Some(HandleError::Corrupt)
        );
        let mut stale = blob.clone();
        stale[16] = b'9'; // first byte of the version string
        assert!(matches!(
            PreparedParts::from_bytes(&stale),
            Err(HandleError::Version { .. })
        ));
    }
}

/// The NFP table itself (not just the placements) must not depend on the worker count.
#[test]
fn nfp_table_is_identical_for_every_thread_count() {
    let (items, _, _, _) = job();
    let fine: Vec<Scalar> = (0..24u8).map(|i| 15.0 * Scalar::from(i)).collect();
    let rots = vec![fine; items.len()];
    let build = |max_threads| {
        let control = RunControl {
            max_threads,
            ..RunControl::default()
        };
        prepare_controlled(&items, &rots, 0.25, PlacementStrategy::Nfp, control)
            .unwrap()
            .to_bytes()
    };
    let one = build(Some(1));
    for n in [None, Some(2), Some(3), Some(8)] {
        assert!(build(n) == one, "thread cap {n:?} changed the table");
    }
}

/// Runs `call` to completion, then again with a cancel from another thread a tenth of the way through,
/// and requires the second run to return `Cancelled` in well under the full time. Relative to the same
/// machine's own full run, and retried, so a busy CI runner cannot fail it.
#[allow(clippy::disallowed_methods)] // wall clock measures the test, never a placement
fn assert_mid_flight_cancel<T: std::fmt::Debug + PartialEq>(
    what: &str,
    call: impl Fn(RunControl) -> Result<T, NestError>,
) {
    let mut tries = Vec::new();
    for _ in 0..4 {
        let start = std::time::Instant::now();
        assert!(call(RunControl::default()).is_ok());
        let full = start.elapsed();

        let token = CancelToken::new();
        let (result, cancelled) = std::thread::scope(|scope| {
            scope.spawn(|| {
                std::thread::sleep(full / 10);
                token.cancel();
            });
            let start = std::time::Instant::now();
            let control = RunControl {
                cancel: Some(&token),
                ..RunControl::default()
            };
            (call(control), start.elapsed())
        });
        // `Ok`: a starved canceller woke after the run had finished. That is a failed try, not a bug.
        if result.is_err() {
            assert_eq!(result, Err(NestError::Cancelled), "{what}");
        }
        if result.is_err() && cancelled * 2 < full {
            return;
        }
        tries.push((cancelled, full));
    }
    panic!("{what}: cancelled vs full run: {tries:?}");
}

/// A many-vertex convex arc over a flat base: costly to import and to slide parts around.
fn arc_sheet(n: u32) -> Poly {
    (0..n)
        .map(|i| {
            let t = Scalar::from(i) / Scalar::from(n - 1);
            [100.0 * (1.0 - t), 10.0 + 160.0 * t * (1.0 - t)]
        })
        .chain([[0.0, 0.0], [100.0, 0.0]])
        .collect()
}

/// Container set-up (the inner-fit regions) polls between poses, with no hole in sight. No demand, so
/// set-up is essentially the whole call.
#[test]
fn a_cancel_interrupts_container_set_up() {
    // One many-vertex convex part: each pose is costly to set up, while the pair table stays on the
    // cheap edge-merge path. No min_sep, so importing the sheet (which cannot be interrupted) is quick.
    let items = [arc_sheet(60)
        .iter()
        .map(|p| [p[0] * 0.1, p[1] * 0.1])
        .collect()];
    let fine: Vec<Scalar> = (0..120u8).map(|i| 3.0 * Scalar::from(i)).collect();
    let p = prepare(&items, &[fine], 0.0, PlacementStrategy::Nfp).unwrap();
    let sheet = arc_sheet(300);
    let effort = SeparationEffort::Bounded {
        max_failed_inserts: 0,
    };
    assert_mid_flight_cancel("container set-up", |control| {
        nest_prepared_controlled(&p, &[0], &sheet, &[], 1, 0, 1, effort, 10, &[], control)
    });
}

/// The multi-sheet loop polls per sheet. These sheets all have a degenerate hole, so each is imported,
/// rejected and skipped without ever reaching a nest that would notice the cancel instead.
#[test]
fn a_cancel_interrupts_a_run_of_malformed_sheets() {
    let (items, qty, _, rots) = job();
    let sheets = vec![
        Sheet {
            outline: arc_sheet(300),
            holes: vec![vec![[10.0, 5.0], [20.0, 5.0]]],
        };
        200
    ];
    let cfg = config(PlacementStrategy::Sampling, SeparationEffort::Fast, 1);
    assert_mid_flight_cancel("malformed sheets", |control| {
        let r = nest_multi_controlled(&items, &qty, &sheets, &rots, &cfg, control);
        if let Ok(sol) = &r {
            assert!(sol.per_sheet.iter().all(Vec::is_empty));
        }
        r
    });
}

/// Queued starts must not be claimed once the token is set. With this many restarts, a run that kept
/// walking its queue, or allocated per restart, would never return.
#[test]
fn queued_starts_are_skipped_after_a_cancel() {
    let (items, qty, sheet, rots) = job();
    for strategy in STRATEGIES {
        let token = CancelToken::new();
        let sink = |p: Progress| {
            assert_eq!(p.starts_done, 0, "no start may finish after the cancel");
            if p.phase == Phase::Construct {
                token.cancel();
            }
            true
        };
        let control = RunControl {
            cancel: Some(&token),
            progress: Some(&sink),
            max_threads: Some(1),
        };
        let cfg = config(strategy, SeparationEffort::Max, usize::MAX);
        let r = nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &[], control);
        assert_eq!(r, Err(NestError::Cancelled));
        // Already cancelled, and no thread cap: must not even start scheduling.
        let control = RunControl {
            cancel: Some(&token),
            ..RunControl::default()
        };
        let r = nest_controlled(&items, &qty, &sheet, &[], &rots, &cfg, &[], control);
        assert_eq!(r, Err(NestError::Cancelled));
    }
}

/// Cardinal pins are exact at every quarter turn, even for an outline far from its own origin. (Exact
/// contact counts as a collision everywhere in the engine, hence the sliver of clearance.)
#[test]
fn cardinal_pins_have_exact_footprints() {
    let item: Poly = rect(9.0, 4.0)
        .iter()
        .map(|p| [p[0] + 1000.0, p[1] - 700.0])
        .collect();
    const GAP: Scalar = 1e-10;
    // (rotation, x, y) putting the rotated outline's low corner at the origin.
    let turns = [
        (0.0, -1000.0, 700.0),
        (90.0, -696.0, -1000.0),
        (180.0, 1009.0, -696.0),
        (270.0, 700.0, 1009.0),
    ];
    for (rotation_deg, x, y) in turns {
        let quarter = rotation_deg == 90.0 || rotation_deg == 270.0;
        let (w, h) = if quarter { (4.0, 9.0) } else { (9.0, 4.0) };
        let at = |dx| Placement {
            item: 0,
            x: x + dx + GAP,
            y: y + GAP,
            rotation_deg,
        };
        let cfg = NestConfig::default();
        let run = |pins: &[Placement]| {
            nest_controlled(
                std::slice::from_ref(&item),
                &[2],
                &rect(2.0 * w + 3.0 * GAP, h + 2.0 * GAP),
                &[],
                &[vec![0.0]],
                &cfg,
                pins,
                RunControl::default(),
            )
        };
        let touching = [at(0.0), at(w + GAP)];
        let sol = run(&touching).unwrap_or_else(|e| panic!("{rotation_deg}: {e}"));
        assert_eq!(sol.placements, touching);
        let overlapping = [at(0.0), at(w - 1e-6)];
        assert!(run(&overlapping).is_err(), "{rotation_deg}");
    }
}

/// A pre-cancelled `prepare` must not import the library first (surrogates dominate `Sampling`).
#[test]
#[allow(clippy::disallowed_methods)] // wall clock measures the test, never a placement
fn a_set_token_skips_the_part_import() {
    let n = 200;
    let part: Poly = (0..n)
        .map(|i| {
            let t = Scalar::from(i) / Scalar::from(n - 1);
            [20.0 * (1.0 - t), 5.0 + 40.0 * t * (1.0 - t)]
        })
        .chain([[0.0, 0.0], [20.0, 0.0]])
        .collect();
    let items = vec![part; 40];
    let rots = vec![vec![0.0]; items.len()];
    let token = CancelToken::new();
    token.cancel();
    let control = RunControl {
        cancel: Some(&token),
        ..RunControl::default()
    };
    let run = |control| {
        let start = std::time::Instant::now();
        let r = prepare_controlled(&items, &rots, 0.25, PlacementStrategy::Sampling, control);
        (r.err(), start.elapsed())
    };
    let (full, full_time) = run(RunControl::default());
    assert_eq!(full, None);
    let (cancelled, cancel_time) = run(control);
    assert_eq!(cancelled, Some(NestError::Cancelled));
    assert!(
        cancel_time * 3 < full_time,
        "{cancel_time:?} vs {full_time:?}"
    );
}

/// A cancel inside one sheet's nest ends the whole multi-sheet run: no later sheet reports anything.
#[test]
fn a_cancel_ends_a_multi_sheet_run() {
    let (items, qty, sheet, rots) = job();
    let token = CancelToken::new();
    let events = Mutex::new(0);
    let sink = |_: Progress| {
        *events.lock().unwrap() += 1;
        token.cancel();
        true
    };
    let control = RunControl {
        cancel: Some(&token),
        progress: Some(&sink),
        max_threads: Some(1),
    };
    let good = Sheet {
        outline: sheet,
        holes: vec![],
    };
    let mut sheets = vec![Sheet::default(); 3];
    sheets.insert(1, good.clone());
    sheets.push(good);
    let cfg = config(PlacementStrategy::Sampling, SeparationEffort::Fast, 1);
    assert_eq!(
        nest_multi_controlled(&items, &qty, &sheets, &rots, &cfg, control),
        Err(NestError::Cancelled)
    );
    assert_eq!(*events.lock().unwrap(), 1, "nothing ran after the cancel");
}

/// Past 256 rotations the table's `u8` rotation keys alias; the owner must not depend on scheduling.
#[test]
fn aliased_rotation_keys_do_not_depend_on_scheduling() {
    let rots = vec![(0..264u16).map(Scalar::from).collect::<Vec<_>>()];
    let build = |max_threads| {
        let control = RunControl {
            max_threads,
            ..RunControl::default()
        };
        prepare_controlled(
            &[rect(9.0, 4.0)],
            &rots,
            0.0,
            PlacementStrategy::Nfp,
            control,
        )
        .unwrap()
        .to_bytes()
    };
    let one = build(Some(1));
    assert!(build(Some(8)) == one);
}

/// A pin flush in the sheet's corner must not stop `Max` from compacting the rest.
#[test]
fn max_still_densifies_around_a_corner_pin() {
    let items = [vec![[0.0, 0.0], [12.0, 0.0], [0.0, 12.0]], rect(6.0, 6.0)];
    let rots = vec![vec![0.0, 90.0, 180.0, 270.0]; 2];
    let pin = [Placement {
        item: 1,
        x: 0.25 + 1e-9,
        y: 0.25 + 1e-9,
        rotation_deg: 0.0,
    }];
    for holes in [
        vec![],
        // Scaled with the sheet, this one would slide onto the pin.
        vec![vec![[70.0, 1.0], [75.0, 1.0], [75.0, 6.0], [70.0, 6.0]]],
    ] {
        let far = |effort| {
            let sol = nest_controlled(
                &items,
                &[7, 4],
                &rect(90.0, 20.0),
                &holes,
                &rots,
                &config(PlacementStrategy::Nfp, effort, 1),
                &pin,
                RunControl::default(),
            )
            .unwrap();
            assert!(sol.unplaced.is_empty());
            assert_eq!(sol.placements[0], pin[0]);
            sol.placements
                .iter()
                .flat_map(|p| {
                    let (s, c) = match p.rotation_deg.round() as i32 {
                        0 => (0.0, 1.0),
                        90 => (1.0, 0.0),
                        180 => (0.0, -1.0),
                        _ => (-1.0, 0.0),
                    };
                    items[p.item].iter().map(move |v| p.x + c * v[0] - s * v[1])
                })
                .fold(0.0, Scalar::max)
        };
        let (fast, max) = (far(SeparationEffort::Fast), far(SeparationEffort::Max));
        assert!(max < fast, "densify had no effect: {max} vs {fast}");
    }
}

#[test]
fn max_copes_with_a_small_part_beyond_the_trial_sheet() {
    // Compaction shrinks a 1000 long sheet by more than this part's width at once.
    let sheet = rect(1000.0, 100.0);
    let pin = Placement {
        item: 0,
        x: 990.0,
        y: 50.0,
        rotation_deg: 0.0,
    };
    for strategy in STRATEGIES {
        for (qty, fixed) in [(1, &[pin][..]), (3, &[pin]), (3, &[])] {
            let sol = nest_controlled(
                &[rect(2.0, 2.0)],
                &[qty],
                &sheet,
                &[],
                &[vec![0.0]],
                &NestConfig {
                    budget: 100,
                    strategy,
                    separation_effort: SeparationEffort::Max,
                    ..NestConfig::default()
                },
                fixed,
                RunControl::default(),
            )
            .expect("valid job");
            assert_eq!(sol.placements.len(), qty);
            assert_eq!(sol.placements[..fixed.len()], *fixed);
        }
    }
}

/// One handle used from several threads at once is a documented guarantee.
#[test]
fn one_handle_is_safe_to_share_across_threads() {
    fn assert_send_sync<T: Send + Sync>() {}
    assert_send_sync::<PreparedParts>();
    assert_send_sync::<CancelToken>();
    let (items, qty, sheet, rots) = job();
    let p = prepare(&items, &rots, 0.25, PlacementStrategy::Nfp).unwrap();
    let run =
        |seed| nest_with_prepared(&p, &qty, &sheet, &[], seed, 200, 2, SeparationEffort::Fast);
    let serial: Vec<_> = (0..4).map(run).collect();
    let shared: Vec<_> = std::thread::scope(|s| {
        let handles: Vec<_> = (0..4).map(|seed| s.spawn(move || run(seed))).collect();
        handles.into_iter().map(|h| h.join().unwrap()).collect()
    });
    assert_eq!(serial, shared);
}
