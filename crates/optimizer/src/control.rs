// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

//! Run control for interactive callers (issue #6): a discard-only [`CancelToken`], a
//! [`Progress`] callback and a worker-thread cap, bundled in [`RunControl`].
//!
//! DETERMINISM(ironnest): nothing here may influence a placement. A stop is **latched** (once
//! observed it never clears) and every controlled entry point re-checks it before returning, so a
//! loop that broke early can only ever surface as `Err(Cancelled)`, never as a partial layout. There
//! is no clock: progress is emitted at fixed work boundaries. The thread cap changes scheduling only.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

/// A shareable, one-way cancel flag. Clones observe the same flag; it cannot be reset.
#[derive(Clone, Debug, Default)]
pub struct CancelToken(Arc<AtomicBool>);

impl CancelToken {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Requests cancellation of every run holding this token (idempotent, callable from any thread).
    pub fn cancel(&self) {
        self.0.store(true, Ordering::Relaxed);
    }

    #[must_use]
    pub fn is_cancelled(&self) -> bool {
        self.0.load(Ordering::Relaxed)
    }
}

/// Which stage of a run a [`Progress`] event describes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    /// Pairwise NFP table build (`PlacementStrategy::Nfp` only).
    Prepare,
    /// Constructive placement.
    Construct,
    /// The leftover separation tail.
    Separate,
    /// The `SeparationEffort::Max` densification pass.
    Densify,
}

impl Phase {
    /// The stable lower-case name (the Python `phase` value).
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Phase::Prepare => "prepare",
            Phase::Construct => "construct",
            Phase::Separate => "separate",
            Phase::Densify => "densify",
        }
    }
}

/// One progress event. Informational only: with parallel starts the interleaving of events is
/// scheduling-dependent (the placements are not).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Progress {
    pub phase: Phase,
    /// Completed multi-start starts of the current sheet.
    pub starts_done: usize,
    pub starts_total: usize,
    /// Instances placed so far by the reporting start (`0` during [`Phase::Prepare`]).
    pub placed: usize,
    /// Instances requested from the reporting start (`0` during [`Phase::Prepare`]).
    pub demand: usize,
}

/// A progress sink: return `false` to stop the run (it then reports `Cancelled`). May be called from
/// the engine's worker threads.
pub type ProgressFn<'a> = dyn Fn(Progress) -> bool + Sync + 'a;

/// Optional controls for one run. `RunControl::default()` controls nothing.
#[derive(Clone, Copy, Default)]
pub struct RunControl<'a> {
    pub cancel: Option<&'a CancelToken>,
    pub progress: Option<&'a ProgressFn<'a>>,
    /// Upper bound on concurrently running worker threads (clamped to >= 1). `None` keeps one thread
    /// per start, and the host's available parallelism for the NFP table. Never changes results.
    pub max_threads: Option<usize>,
}

/// The engine-side state of one controlled run: the caller's [`RunControl`] plus the latch a
/// refusing progress sink sets and the completed-start counters.
pub(crate) struct Ctl<'a> {
    user: RunControl<'a>,
    stopped: AtomicBool,
    starts_done: AtomicUsize,
    starts_total: AtomicUsize,
}

impl<'a> Ctl<'a> {
    pub fn new(user: RunControl<'a>) -> Self {
        Self {
            user,
            stopped: AtomicBool::new(false),
            starts_done: AtomicUsize::new(0),
            starts_total: AtomicUsize::new(0),
        }
    }

    /// The no-op control behind the historical, infallible entry points.
    pub fn none() -> Ctl<'static> {
        Ctl::new(RunControl::default())
    }

    /// Whether the run must stop. Cheap enough for per-move / per-sample-batch polling.
    pub fn stopped(&self) -> bool {
        self.stopped.load(Ordering::Relaxed)
            || self.user.cancel.is_some_and(CancelToken::is_cancelled)
    }

    pub fn begin_starts(&self, total: usize) {
        self.starts_done.store(0, Ordering::Relaxed);
        self.starts_total.store(total, Ordering::Relaxed);
    }

    pub fn finish_start(&self) {
        self.starts_done.fetch_add(1, Ordering::Relaxed);
    }

    pub fn report(&self, phase: Phase, placed: usize, demand: usize) {
        let Some(sink) = self.user.progress else {
            return;
        };
        if self.stopped() {
            return;
        }
        let keep_going = sink(Progress {
            phase,
            starts_done: self.starts_done.load(Ordering::Relaxed),
            starts_total: self.starts_total.load(Ordering::Relaxed),
            placed,
            demand,
        });
        if !keep_going {
            self.stopped.store(true, Ordering::Relaxed);
        }
    }

    /// Worker count for `jobs` independent jobs: `default`, lowered (never raised) by `max_threads`.
    pub fn workers(&self, jobs: usize, default: usize) -> usize {
        self.user
            .max_threads
            .map_or(default, |cap| cap.min(default))
            .clamp(1, jobs.max(1))
    }
}

/// Runs `job(0..jobs)` and returns the results in index order. With the `parallel` feature up to
/// `workers` scoped threads claim indices in ascending order; all of them are joined before this
/// returns, so a caller's reduction runs after every join, in index order. Each job must be a pure
/// function of its index, so which thread ran it cannot matter.
///
/// A job returning `None` means the run was stopped: no further index is claimed and the whole call
/// returns `None`. Nothing is allocated per job up front, so a stop is prompt for any `jobs`.
pub(crate) fn run_indexed<T: Send>(
    jobs: usize,
    workers: usize,
    job: impl Fn(usize) -> Option<T> + Sync,
) -> Option<Vec<T>> {
    #[cfg(feature = "parallel")]
    if workers > 1 && jobs > 1 {
        let next = AtomicUsize::new(0);
        let halted = AtomicBool::new(false);
        let mut done: Vec<(usize, T)> = std::thread::scope(|scope| {
            let mut handles = Vec::new();
            for _ in 0..workers.min(jobs) {
                if halted.load(Ordering::Relaxed) {
                    break;
                }
                handles.push(scope.spawn(|| {
                    let mut mine = Vec::new();
                    while !halted.load(Ordering::Relaxed) {
                        let i = next.fetch_add(1, Ordering::Relaxed);
                        if i >= jobs {
                            break;
                        }
                        if let Some(value) = job(i) {
                            mine.push((i, value));
                        } else {
                            halted.store(true, Ordering::Relaxed);
                        }
                    }
                    mine
                }));
            }
            handles
                .into_iter()
                .flat_map(|h| h.join().expect("an engine worker thread panicked"))
                .collect()
        });
        if halted.load(Ordering::Relaxed) {
            return None;
        }
        done.sort_unstable_by_key(|&(i, _)| i);
        return Some(done.into_iter().map(|(_, value)| value).collect());
    }
    let _ = workers;
    let mut done = Vec::new();
    for i in 0..jobs {
        done.push(job(i)?);
    }
    Some(done)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn results_come_back_in_index_order() {
        for workers in [1, 2, 7] {
            // Early indices are the slowest, so parallel jobs finish out of order.
            let job = |i: usize| {
                let spin = (0..(40 - i) * 20_000).fold(0usize, |a, b| a ^ std::hint::black_box(b));
                Some((i, spin).0)
            };
            assert_eq!(run_indexed(40, workers, job), Some((0..40).collect()));
        }
    }

    /// With this many jobs the test only ever finishes if claiming really stops.
    #[test]
    fn a_stopped_job_ends_the_claiming() {
        for workers in [1, 4] {
            let calls = AtomicUsize::new(0);
            let job = |i: usize| {
                calls.fetch_add(1, Ordering::Relaxed);
                (i < 3).then_some(i)
            };
            assert_eq!(run_indexed(usize::MAX / 2, workers, job), None);
            assert!(calls.load(Ordering::Relaxed) <= 4 + workers);
        }
    }

    #[cfg(feature = "parallel")]
    #[test]
    fn max_threads_only_ever_lowers_the_worker_count() {
        let workers = |max_threads| {
            Ctl::new(RunControl {
                max_threads,
                ..RunControl::default()
            })
            .workers(1000, 8)
        };
        assert_eq!(workers(None), 8);
        assert_eq!(workers(Some(0)), 1);
        assert_eq!(workers(Some(3)), 3);
        assert_eq!(workers(Some(1_000_000)), 8);
        assert_eq!(Ctl::none().workers(2, 8), 2);
    }
}
