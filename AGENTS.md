# ironnest — agent working notes (canonical, agent-neutral)

This file is the single source of agent instructions for every coding agent (Claude Code reads it
through `CLAUDE.md`'s `@AGENTS.md`; Codex reads it directly). Keep it **< 20000 bytes** and factual;
Claude-only mechanics live in `CLAUDE.md` / `.claude/`.

**ironnest is a deterministic, embeddable, true-shape 2D nesting engine for irregular parts.**
Rust core + a PyO3 wheel. It is a **fork-and-extend of [jagua-rs](https://github.com/JeroenGar/jagua-rs)**
(MPL-2.0) — its collision-detection engine pushed to **f64** and made **cross-platform
byte-reproducible** — with **our own placement optimizer** on top.

**Read first** (the source of truth; this file is the short version):

- [`docs/00-ironnest-architecture-and-plan.md`](docs/00-ironnest-architecture-and-plan.md) — the plan, roadmap, risks.
- [`docs/01-jagua-source-verification.md`](docs/01-jagua-source-verification.md) — the source-verified fork grounding.
- [`docs/02-optimizer-and-separation-search.md`](docs/02-optimizer-and-separation-search.md) — optimizer + separation search, measured results, density negative results (§11).
- [`docs/03-nfp-construction-mode.md`](docs/03-nfp-construction-mode.md) — exact-NFP construction mode (`strategy="nfp"`), N0–N4 build log + acceptance (§10–11).
- [`docs/04-performance-remediation-plan.md`](docs/04-performance-remediation-plan.md) — perf work: separation-effort tiers, densification, Max densify-once (§4e), determinism checklist (§6).
- [`docs/05-ralph-review-gate.md`](docs/05-ralph-review-gate.md) — the pre-commit review gate (see "Before you commit").

## Status

**Current release: v0.7.0** (`Cargo.toml` `workspace.package.version`; latest `v*` tag). Published
on PyPI as `ironnest` (one abi3-py313 wheel per macOS-arm64 / Windows-x64 / linux-x64); the GitHub
repo `TexasCoding/ironnest` is **public**. **A release = bump the workspace version (+ `Cargo.lock`,
README Status, `CHANGELOG.md`, this Status) and push a `v*` tag** — `wheels.yml` builds and publishes through PyPI
Trusted Publishing (OIDC, no stored token).

Releases (one line each; details in `git log` and docs/02–04):

- **v0.1.0** first tagged release · **v0.1.1** README examples/quickstart · **v0.2.0** audit provenance
  attrs (`__jagua_fork_rev__`, `__commit__`) · **v0.2.1** `IRONNEST_GIT_SHA` forwarded into manylinux.
- **v0.2.2** wheel releases the GIL during `nest`/`nest_multi` · **v0.2.3** deterministic
  collision-footprint decimation for curved parts.
- **v0.3.0** per-item rotation sets (`rotations` accepts `list[list[float]]`; any finite angle).
- **v0.4.0** deterministic best-of-K multi-start + `parallel` feature · **v0.4.1** multi-sheet
  best-of-K (`nest_multi(restarts=)`).
- **v0.5.0** exact-NFP construction mode (`strategy="nfp"`, opt-in) + multi-start order
  diversification + evaluator early-terminate.
- **v0.6.0** separation-effort tiers (`"full"`/`"fast"`/`"max"`), `PreparedParts`/`prepare()`,
  remnant densification, `column_weight`; dev-profile opt-level fix (test suite ~12× faster).
- **v0.6.1** GIL released during `prepare()` · **v0.6.2** Max densify-once multi-start, Fast
  leftover/densify sep budgets under Max, pose-only layout snapshots (docs/04 §4e).
- **v0.7.0** engine control (issue #6, docs/04 §4f): `CancelToken` / progress / `max_threads`, `fixed` pins,
  `SeparationEffort::Bounded`, parallel NFP pair table, densify-in-place, `PreparedParts` persistence;
  `min_sep` offset no longer short or spiked at corners (moves `min_sep > 0` layouts, golden re-blessed).

Defaults (`strategy="sampling"`, `separation_effort="full"`, `column_weight=10`, `restarts=1`) are
the historical byte-identical path; every knob above is opt-in.

### Feature history (the facts worth keeping)

- **Phase 1** fork→f64 (`crates/geo` + `crates/cde`). **Phase 2a** constructive + compaction nester
  (92–99 % on rectangular parts). **Phase 2b** sparrow GLS separation search
  (`crates/optimizer/src/sep/`; pentagon 65→79 %, bricks 87→92 %, discovers interlocks — docs/02 §10).
- **Phase 3** determinism harness: `golden_dump` bin + `insta` golden + `ci.yml` 3-OS gate.
  **Phase 4** PyO3 wheel via the `crates/ironnest` façade + `crates/py`.
  **Phase 6** interior-void holes (container keep-out zones = "nesting inside parts") + multi-sheet.
- **Determinism-hardening** (risk #2 resolved): libm-deterministic min-sep offsetter in
  `crates/geo/src/buffer/`; `geo`/`atomic-polyfill` dropped (and `geo-types` in v0.7.0).
- **Optimizer round 3** (docs/02 §11.2): evaluator early-terminate (~13 % faster separation,
  byte-identical) + order diversification (+1 pp on diameter-misleading mixes). **Wall compression
  was measured and reverted** (insertion-driven separation subsumes it — don't re-try).
- **Density negative results** (docs/02 §11): finer rotations and compaction don't help; LBF column
  weight (`X_MULTIPLIER` 3 vs 10) is the lever, exposed as opt-in `column_weight`.
- **Feature #4 exact-NFP** (docs/03): integer substrate in `crates/optimizer/src/nfp/` (doc-hidden
  pub) — 2^20 grid, i64/i128, convex edge-merge fast path, orientation-normalized convolution
  union-fill, **quads-only face-classified IFP** (the naive frame seed leaked into concave pockets —
  docs/03 §11.2), □E=16 backoff, eager mirror-derived pair cache, domain gate; `i_overlay = "=7.0.2"`
  exact-pinned, **integer i64 API only**. Block-split policy won the A/B (94.01 vs 93.49 %).
  **ACCEPTANCE = SHIP OPT-IN**: consumer corpus K=16 paired, NFP 83.88 % vs sampling 83.27 % mean
  (+0.61 pp, floor held every seed, 1.02× clock, 84.03 % all-time best).
- **Perf** (docs/04): on over-subscribed packs ~98 % of runtime is the shared separation tail, not
  NFP construction. Open follow-ups: consumer adapter `strategy=` + `placement_mode` audit key
  (`drawing_and_gcode` #258), ESICUP tracker, rejection-counter surfacing, post-sep NFP refill.

## ⛔ Two prime directives

1. **Determinism is the product.** The same inputs MUST produce **byte-identical** placements — and
   therefore a byte-identical downstream cut program — on **every platform we ship** (macOS-arm64
   dev == Windows-x64 prod). This is what the consumer (a 260 A plasma tool) needs for its machine
   audit trail, and it is ironnest's differentiator. It is proven by a **cross-platform CI golden**,
   not assumed. Anything that can break it is a bug, not a tuning knob.

2. **The engine is a pure placement oracle.** In: polygons + an irregular container (boundary +
   holes/keepout zones) + a min-separation + an allowed-rotation set + a seed + an iteration budget.
   Out: `(item, x, y, rotation)`. **It knows NOTHING about kerf, leads, pierces, cut sequencing,
   G-code, or any machine number** — those live in the consumer, which re-validates every layout and
   refuses an illegal-but-dense one. Never put plasma/machine concepts in here.

## The determinism rules (how directive #1 is enforced)

The forked jagua core is deterministic by construction (slotmap + BTree, no library RNG, no
`rayon` — removed entirely, import is sequential — and `Instant` replaced by metadata). Keep it that
way. The verified rules:

- **`Scalar = f64`** — `pub type Scalar = f64;` everywhere; never re-introduce hard-coded `f32`.
  (f64 is for robustness; it is *not* the determinism lever.)
- **Rotations: any finite angle, per item, through `libm`.** Since v0.3.0 each item type has its own
  allowed-angle set. Rotation trig routes through the pinned pure-Rust `libm` crate (byte-identical
  across platforms) via `DTransformation::compose()` per placed item — **never std
  `sin_cos`/`sin`/`cos`/`atan2`**. The cardinal set `{0, 90, 180, 270}` is recommended where it
  suffices: the NFP substrate takes cardinal angles by exact swap/negate (no trig), and they are the
  cleanest input for a cut-realizable audit trail. The **optimizer should additionally build the
  exact cardinal matrices (entries ∈ {0, ±1}) directly** on the placement path for cardinal angles —
  for *exactness / cut-realizability* (zero trig, no sub-ULP fuzz on placed coords), independent of
  the determinism `libm` already guarantees. Not yet done on the sampling path
  (`crates/geo/src/transformation.rs` `rot_m` still runs `libm::sincos`); the NFP path already
  does exact swap/negate. Any new trig must likewise route through `libm`.
- **The min-separation offset is deterministic** (was risk #2; resolved 2026-06-21). jagua's
  `geo-buffer` arc-joins called std `sin`/`cos`; we vendored its corner arithmetic into
  `crates/geo/src/buffer/` with the trig on `libm`. `offset_shape` checks every outline and falls back
  to an integer union (`exact_offset.rs`); the straight-skeleton event search is gone (v0.7.0). Both
  paths are in the x-platform golden. **Keep the offsetter's trig on `libm`** — never revert to std.
- **No RNG except our own seeded, portable PRNG.** The optimizer **vendors a self-contained PCG64**
  (`crates/optimizer/src/prng.rs`) — no `rand` dep, so the bit-stream is version-independent and
  byte-stable forever. Explicit seed always; no `getrandom`/`rand::random()` fallback, ever.
- **No threads on any placement-deciding path.** Single canonical worker. **Two sanctioned
  exceptions:** (a) the NFP pair table (`nfp::build_pairs`, `parallel` feature): pure integer jobs merged
  into a keyed `BTreeMap`, no PRNG or float, test-locked identical for every thread count; (b) `nest_multistart`'s `parallel` feature (on in the wheel) runs the K independent
  best-of-K starts on `std::thread::scope` threads — each start is the self-contained,
  golden-stable `multistart_start` (own PRNG/`Layout`, no shared state; per-start seed +
  insertion-order policy have a single definition shared with the sequential build), results join
  in fixed k order, and the keep-best `total_cmp` argmax runs after all joins, so no float reduction
  crosses a thread. Never thread *inside* a single placement search. Proven by the golden re-run
  under `--features parallel` (CI, all 3 platforms).
- **`BTreeMap`/`BTreeSet`/`slotmap` only** where order affects placement. Never std `HashMap`/`HashSet`
  (per-process random iteration).
- **No `f64::mul_add` / no fast-math / never `-C target-cpu=native`.** Basic `+ - * / sqrt` and
  `powi` are IEEE-deterministic — safe.
- **NFP integer substrate:** i64 coordinates on the 2^20 grid with i128 intermediates — overflow is
  a correctness bug; only `i_overlay`'s integer API (never its float API, never its
  multithreading feature).
- **Run control never decides a placement** (`control.rs`): a stop is latched and surfaces only as
  `Cancelled`; progress fires at work boundaries, never on a clock; pins are skipped by every mover.
- Stamp solution metadata (`time_stamp`) to a constant for reproducible output.
- **Goldens:** `crates/optimizer/tests/golden.rs` + `tests/snapshots/golden__golden_placements_match_snapshot.snap`
  (dumped by `crates/optimizer/src/bin/golden_dump.rs`). A change that is off by default must leave
  it **byte-identical** in debug, `--release` and `--features parallel --release`. Moving the golden
  is an **owner decision**, never a reflex: bump the version and record why. Only the 3-OS CI run
  proves cross-platform identity; a green local run does not.

## The fork

- Upstream: **jagua-rs 0.7.2** (commit `43e8137`), MPL-2.0, Rust **edition 2024**. jagua's code uses
  `{int}::cast_signed/cast_unsigned` (stable 1.87) and `i_overlay` 7.x needs 1.88 → **MSRV 1.88**
  (`rust-version`); the toolchain is pinned to **1.96.0** (`rust-toolchain.toml`). All deps
  pure-Rust (no C / no `build.rs`) → clean wheels.
- **Fork ≈ 5,800 LOC** (docs/01 §B): `geometry/` (ex-SVG) + `collision_detection/` + `entities/` +
  `io/import.rs`+`ext_repr.rs`+`export.rs` + `probs/bpp/` + `util/fpa.rs`. **Skipped:** `io/svg/`,
  `probs/spp`+`mspp`, and the `lbf` binary (it owned the only RNG, which we replaced).
- **Holes** live on the *container* as quality-0 zones (`Container.quality_zones`,
  `N_QUALITIES=10`). jagua 0.7.2 **drops item holes** → interior-void is container geometry / a
  second pass, never an item hole.
- MPL-2.0 is **uniform across this repo**: keep MPL headers on forked files, publish our
  modifications; new files and crates are MPL-2.0 too.

## Architecture / crate split

```text
crates/geo        ironnest-geo: forked jagua geometry + transforms + fail-fast + shape_modification +
                  fpa, at f64, + the min-sep offset (src/buffer/, part vendored) and its integer-union fallback
                  (exact_offset.rs). The geometry LEAF.
crates/cde        ironnest-cde: forked jagua CDE + quadtree + hazards + entities + io + probs/bpp, at
                  f64. Re-exports geo as `geometry` (`pub use ironnest_geo as geometry`).
crates/optimizer  ironnest-optimizer: OUR deterministic placement search — constructive LBF,
                  sep/ (GLS separation, sparrow's math lifted, MIT — no link), nfp/ (exact-NFP),
                  prng.rs, control.rs, prepared_io.rs, multistart; tests/ (golden, control, nest, nfp_mode, nfp_props); examples/ (benches).
crates/ironnest   ironnest: the stable public Rust API (re-exports nest, nest_multi, *_with_config,
                  *_multistart, prepare/PreparedParts, NestConfig, NestError, PlacementStrategy,
                  SeparationEffort, Placement, …).
crates/py         ironnest-py → the `ironnest` wheel (abi3-py313): nest, nest_multi, prepare;
                  GIL released (`py.detach`) during solves; tests in crates/py/tests.
.github/          ci.yml (3-OS golden gate), wheels.yml (PyO3/maturin-action → PyPI on v* tags),
                  supply-chain.yml (cargo-deny + CycloneDX SBOM).
```

## Build / dev

- `cargo build --release --locked` · commit `Cargo.lock` (auditability).
- CI mirror (`ci.yml`): `cargo fmt --all --check` ·
  `cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings` ·
  `cargo test --workspace --exclude ironnest-py --locked` (debug) · same with `--release` ·
  `cargo test -p ironnest-optimizer --features parallel --release --locked`.
- Local-only extras (not in `ci.yml`): `cargo clippy -p ironnest-optimizer --features parallel
  --all-targets --locked -- -D warnings` (the workspace clippy never lints `#[cfg(feature =
  "parallel")]` code) · `cargo clippy -p ironnest-py --locked -- -D warnings` (links on macOS via
  `.cargo/config.toml`).
- `[profile.dev] opt-level = 2` (byte-identical; the golden test went ~633 s → ~51 s).
- Python dev loop (needs Python ≥ 3.13; no repo `.venv` by default): `uv venv -p 3.13 &&
  uvx maturin develop --uv --release -m crates/py/Cargo.toml`, then `uv pip install pytest &&
  .venv/bin/python -m pytest crates/py/tests -q`.
- `cargo deny check` (license allowlist, advisories, sources) + CycloneDX SBOM in CI.
- Golden snapshots are `insta` files of the **solver output** (`item,x,y,rotation`) — never hash
  the wheel/binary (cross-platform binaries are never byte-identical; only placements are the
  contract). `cargo-insta` may not be installed: a failing golden prints the diff; re-bless only on
  an owner decision.

## Before you commit (every agent)

Don't commit or push unless asked; when you do, branch off `main` first.

**Ralph review gate** ([docs/05](docs/05-ralph-review-gate.md)): before `git commit` or
`gh pr create`, run the review/fix loop with `python3 tools/ralph_gate.py …` (stdlib-only, system
python3): primary review → Codex second opinion (`tools/ralph_gate.py codex-review`) → fix →
required tests → `stamp` (state in `.ralph/state/`, gitignored). Any new edit changes the
fingerprint and invalidates the stamp — your own fixes need their own review pass; never re-stamp
an old clean ledger. Check with `python3 tools/ralph_gate.py status`.

- Claude Code enforces the stamp with hooks; other agents must run the gate manually.
  `python3 tools/ralph_gate.py install-git-hooks` installs the git `pre-commit` backstop
  (`tools/git-hooks/pre-commit`) for everyone.
- Env: `RALPH_GATE_MODE=hard|soft|off`, `RALPH_GATE_STOP=hard|soft|off`,
  `RALPH_GATE_CODEX=auto|off|required` (default `auto`), `RALPH_GATE_CODEX_MODEL`,
  `RALPH_GATE_DEFER_AFTER` (6), `RALPH_GATE_MAX_DEFERRED` (5), and
  `RALPH_GATE_BYPASS='<reason>'` (logged to `.ralph/state/bypass.log`).
- Typical required tests: the CI mirror above (the golden alone:
  `cargo test -p ironnest-optimizer --test golden --locked`, + `--release`, +
  `--features parallel --release`), `cargo deny check`, `python3 -m pytest tools/tests -q`
  when `tools/` or `.claude/hooks/` change, and the wheel tests only when `crates/py` changed.
  Only the exit code counts (filtered/summarised tool output can hide a clippy failure).
- The gate does **not** replace the cross-platform CI golden.

## Agent config map

| Agent | Reads |
|---|---|
| Claude Code | `CLAUDE.md` (`@AGENTS.md` + a Claude-only section) + `.claude/` (settings, hooks, skills, commands, agents; map in `.claude/README.md`) |
| Codex | `AGENTS.md` only — used here as the Ralph gate's second-opinion reviewer (`codex-review`), not as an implementer |

## Consumer & tracking

- Consumer: `drawing_and_gcode` (the plasma CAD/CAM app, Python). It depends on the `ironnest`
  wheel and owns all safety re-validation. Integration is tracked there by **issue #258**.
- Benchmark: the consumer's mixed corpus (`tools/nest_benchmark.py --mixed`). Historical floors:
  pure-Python engine ~75.5 %, rectpack 67.3 %. **The bar to beat now is ironnest itself: NFP
  83.88 % mean (K=16), 84.03 % best.** Any density claim needs consumer-corpus validation.

## Working style

- Determinism-first; prove byte-stability in CI before claiming it. Match upstream jagua's code
  style in forked files. Keep the oracle boundary clean. Verify a fact against the code before
  writing it into a doc.
