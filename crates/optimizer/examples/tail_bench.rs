// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Issue #6 P3 benchmark: the over-subscribed 13-type, 122-instance, 120x60 pack at 1 start, one
//! strategy/effort per process so instructions can be read from the OS. Reports utilisation too.
//! `/usr/bin/time -l target/release/examples/tail_bench nfp bounded 2` (macOS) or `perf stat` (Linux)

use ironnest_geo::Transformation;
use ironnest_optimizer::{
    NestConfig, PlacementStrategy, Scalar, SeparationEffort, nest_with_config,
};

fn rect(w: Scalar, h: Scalar) -> Vec<[Scalar; 2]> {
    vec![[0.0, 0.0], [w, 0.0], [w, h], [0.0, h]]
}

fn ngon(n: usize, size: Scalar) -> Vec<[Scalar; 2]> {
    let r = size / 2.0;
    (0..n)
        .map(|i| {
            let th = 2.0 * std::f64::consts::PI * (i as Scalar) / (n as Scalar);
            let t = Transformation::from_rotation(th); // libm-backed: same vertices everywhere
            let m = t.matrix();
            [r + r * m[0][0].into_inner(), r + r * m[1][0].into_inner()]
        })
        .collect()
}

fn area(p: &[[Scalar; 2]]) -> Scalar {
    let n = p.len();
    let twice: Scalar = (0..n)
        .map(|i| p[i][0] * p[(i + 1) % n][1] - p[(i + 1) % n][0] * p[i][1])
        .sum();
    (twice / 2.0).abs()
}

fn main() {
    // The consumer acceptance corpus (verbatim from nfp_spike.rs): 13 heterogeneous plate shapes,
    // qty = base x 2 = 122 instances, 120x60 sheet, min_sep = 0.375-in part gap.
    let mixed_items: Vec<Vec<[Scalar; 2]>> = vec![
        rect(24.0, 8.0),
        rect(30.0, 3.0),
        rect(12.0, 12.0),
        vec![
            [0.0, 0.0],
            [16.0, 0.0],
            [16.0, 5.0],
            [5.0, 5.0],
            [5.0, 14.0],
            [0.0, 14.0],
        ],
        vec![
            [0.0, 0.0],
            [10.0, 0.0],
            [10.0, 3.0],
            [3.0, 3.0],
            [3.0, 9.0],
            [0.0, 9.0],
        ],
        vec![[0.0, 0.0], [12.0, 0.0], [0.0, 12.0]],
        vec![[0.0, 0.0], [8.0, 0.0], [0.0, 8.0]],
        ngon(48, 14.0),
        ngon(48, 8.0),
        rect(18.0, 6.0),
        ngon(6, 10.0),
        vec![[0.0, 0.0], [14.0, 0.0], [11.0, 7.0], [3.0, 7.0]],
        rect(36.0, 2.0),
    ];
    let mixed_qty: Vec<usize> = [4usize, 5, 4, 4, 5, 5, 6, 4, 6, 4, 5, 4, 5]
        .iter()
        .map(|q| q * 2)
        .collect();
    let container = rect(120.0, 60.0);
    let rots: Vec<Vec<Scalar>> = mixed_items
        .iter()
        .map(|_| vec![0.0, 90.0, 180.0, 270.0])
        .collect();
    let total: usize = mixed_qty.iter().sum();

    let args: Vec<String> = std::env::args().skip(1).collect();
    let arg = |i: usize| args.get(i).map(String::as_str);
    let strategy = match arg(0) {
        Some("sampling") => PlacementStrategy::Sampling,
        _ => PlacementStrategy::Nfp,
    };
    let separation_effort = match arg(1) {
        Some("full") => SeparationEffort::Full,
        Some("fast") => SeparationEffort::Fast,
        Some("max") => SeparationEffort::Max,
        _ => SeparationEffort::Bounded {
            max_failed_inserts: arg(2).map_or(2, |n| n.parse().expect("a count")),
        },
    };
    let cfg = NestConfig {
        min_sep: 0.375,
        seed: arg(3).map_or(1, |n| n.parse().expect("a seed")),
        budget: 400,
        restarts: 1,
        strategy,
        separation_effort,
        column_weight: 10,
    };
    let sol = nest_with_config(&mixed_items, &mixed_qty, &container, &[], &rots, &cfg)
        .expect("in-domain");
    let used: Scalar = sol
        .placements
        .iter()
        .map(|p| area(&mixed_items[p.item]))
        .sum();
    println!(
        "{strategy:?} {separation_effort:?}: placed {}/{total}, utilisation {:.2} %",
        sol.placements.len(),
        100.0 * used / area(&container)
    );
}
