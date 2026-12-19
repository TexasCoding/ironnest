// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Wide byte-parity dump: strategies x efforts x restarts over over-subscribed, all-fit, holed and
//! multi-sheet jobs. Run it on two revisions and `diff` the outputs: an identity-preserving change
//! must print the same bytes. Wider (and slower) than the cross-platform golden; not a CI gate.
//! `cargo run -p ironnest-optimizer --release [--features parallel] --example parity_dump`

use ironnest_optimizer::{
    NestConfig, Placement, PlacementStrategy, Scalar, SeparationEffort, Sheet,
    nest_multi_with_config, nest_with_config, nest_with_prepared_weighted, prepare,
};

type Poly = Vec<[Scalar; 2]>;

fn rect(w: Scalar, h: Scalar) -> Poly {
    vec![[0.0, 0.0], [w, 0.0], [w, h], [0.0, h]]
}

fn line(placements: &[Placement]) {
    for p in placements {
        println!("{} {} {} {}", p.item, p.x, p.y, p.rotation_deg);
    }
}

struct Job {
    name: &'static str,
    items: Vec<Poly>,
    qty: Vec<usize>,
    container: Poly,
    holes: Vec<Poly>,
    min_sep: Scalar,
    rotations: Vec<Scalar>,
}

fn jobs() -> Vec<Job> {
    let ell = vec![
        [0.0, 0.0],
        [16.0, 0.0],
        [16.0, 5.0],
        [5.0, 5.0],
        [5.0, 14.0],
        [0.0, 14.0],
    ];
    let tri = vec![[0.0, 0.0], [12.0, 0.0], [0.0, 12.0]];
    let trap = vec![[0.0, 0.0], [14.0, 0.0], [11.0, 7.0], [3.0, 7.0]];
    let card = vec![0.0, 90.0, 180.0, 270.0];
    vec![
        Job {
            name: "oversubscribed",
            items: vec![ell.clone(), tri.clone(), trap.clone(), rect(9.0, 4.0)],
            qty: vec![4, 4, 4, 4],
            container: rect(40.0, 30.0),
            holes: vec![],
            min_sep: 0.375,
            rotations: card.clone(),
        },
        Job {
            name: "all-fit",
            items: vec![ell.clone(), tri.clone(), rect(9.0, 4.0)],
            qty: vec![2, 2, 3],
            container: rect(70.0, 30.0),
            holes: vec![],
            min_sep: 0.375,
            rotations: card.clone(),
        },
        Job {
            name: "holed",
            items: vec![ell, rect(9.0, 4.0)],
            qty: vec![4, 8],
            container: rect(45.0, 30.0),
            holes: vec![vec![[18.0, 10.0], [26.0, 10.0], [26.0, 18.0], [18.0, 18.0]]],
            min_sep: 0.25,
            rotations: card,
        },
        // Area-exhausted: every leftover provably fails the area bound (the P4 exit).
        Job {
            name: "area-exhausted",
            items: vec![rect(10.0, 10.0)],
            qty: vec![12],
            container: rect(30.01, 30.01),
            holes: vec![],
            min_sep: 0.0,
            rotations: vec![0.0, 90.0],
        },
        Job {
            name: "fine-rotations",
            items: vec![tri, trap],
            qty: vec![4, 4],
            container: rect(32.0, 26.0),
            holes: vec![],
            min_sep: 0.2,
            rotations: vec![0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0],
        },
    ]
}

fn main() {
    for job in jobs() {
        let rots = vec![job.rotations.clone(); job.items.len()];
        for strategy in [PlacementStrategy::Sampling, PlacementStrategy::Nfp] {
            let prepared = prepare(&job.items, &rots, job.min_sep, strategy).expect("in-domain");
            for separation_effort in [
                SeparationEffort::Full,
                SeparationEffort::Fast,
                SeparationEffort::Max,
            ] {
                // `Full` is the expensive tail, so it runs fewer restarts; sampling ignores the weight.
                let restart_set: &[usize] = match separation_effort {
                    SeparationEffort::Full => &[1, 2],
                    _ => &[1, 3, 8],
                };
                let weights: &[u32] = match (strategy, separation_effort) {
                    (PlacementStrategy::Nfp, SeparationEffort::Fast | SeparationEffort::Max) => {
                        &[10, 3]
                    }
                    _ => &[10],
                };
                for &restarts in restart_set {
                    for &column_weight in weights {
                        let cfg = NestConfig {
                            min_sep: job.min_sep,
                            seed: 17,
                            budget: 300,
                            restarts,
                            strategy,
                            separation_effort,
                            column_weight,
                        };
                        println!(
                            "# {} {strategy:?} {separation_effort:?} r{restarts} w{column_weight}",
                            job.name
                        );
                        let a = nest_with_config(
                            &job.items,
                            &job.qty,
                            &job.container,
                            &job.holes,
                            &rots,
                            &cfg,
                        )
                        .expect("in-domain");
                        line(&a.placements);
                        println!("unplaced {:?}", a.unplaced);
                        if separation_effort == SeparationEffort::Full {
                            continue;
                        }
                        let b = nest_with_prepared_weighted(
                            &prepared,
                            &job.qty,
                            &job.container,
                            &job.holes,
                            cfg.seed,
                            cfg.budget,
                            restarts,
                            separation_effort,
                            column_weight,
                        )
                        .expect("in-domain");
                        assert_eq!(a, b, "prepared != direct");
                    }
                }
                if separation_effort == SeparationEffort::Full {
                    continue;
                }
                let cfg = NestConfig {
                    min_sep: job.min_sep,
                    seed: 5,
                    budget: 300,
                    restarts: 2,
                    strategy,
                    separation_effort,
                    column_weight: 10,
                };
                let sheet = Sheet {
                    outline: job.container.clone(),
                    holes: job.holes.clone(),
                };
                let m = nest_multi_with_config(
                    &job.items,
                    &job.qty,
                    &[sheet.clone(), sheet],
                    &rots,
                    &cfg,
                )
                .expect("in-domain");
                println!("# {} multi {strategy:?} {separation_effort:?}", job.name);
                for s in &m.per_sheet {
                    println!("sheet");
                    line(s);
                }
                println!("unplaced {:?}", m.unplaced);
            }
        }
    }
}
