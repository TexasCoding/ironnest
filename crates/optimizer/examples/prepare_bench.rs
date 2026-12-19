// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Issue #6 P5 benchmark: cold `prepare` of ONE concave 362-vertex cone sector at 4 / 12 / 24 poses,
//! under both strategies. Instant is benchmark-only, never a placement input.
//! `cargo run -p ironnest-optimizer --release --features parallel --example prepare_bench -- [poses]`

use ironnest_geo::Transformation;
use ironnest_optimizer::{PlacementStrategy, Scalar, prepare};

/// A deeply wrapped annular sector (developed cone): `n` points on each arc, `2n` vertices.
fn sector(r0: Scalar, r1: Scalar, sweep_deg: Scalar, n: usize) -> Vec<[Scalar; 2]> {
    let at = |r: Scalar, i: usize| {
        let th = sweep_deg.to_radians() * (i as Scalar) / ((n - 1) as Scalar);
        let p = Transformation::from_rotation(th); // libm-backed: same vertices on every platform
        let m = p.matrix();
        [r * m[0][0].into_inner(), r * m[1][0].into_inner()]
    };
    let mut pts: Vec<[Scalar; 2]> = (0..n).map(|i| at(r1, i)).collect();
    pts.extend((0..n).rev().map(|i| at(r0, i)));
    pts
}

#[allow(clippy::disallowed_methods)] // wall clock is benchmark-only
fn main() {
    let only: Option<usize> = std::env::args().nth(1).and_then(|s| s.parse().ok());
    let item = sector(14.0, 24.0, 250.0, 181);
    println!("cone sector: {} vertices, min_sep 0.375", item.len());
    for poses in [4usize, 12, 24] {
        if only.is_some_and(|p| p != poses) {
            continue;
        }
        let rots: Vec<Scalar> = (0..poses)
            .map(|i| 360.0 * (i as Scalar) / (poses as Scalar))
            .collect();
        for strategy in [PlacementStrategy::Sampling, PlacementStrategy::Nfp] {
            let t = std::time::Instant::now();
            let p = prepare(
                std::slice::from_ref(&item),
                std::slice::from_ref(&rots),
                0.375,
                strategy,
            );
            assert!(p.is_ok());
            println!(
                "{poses:>2} poses {strategy:?}: {:.3} s",
                t.elapsed().as_secs_f64()
            );
        }
    }
}
