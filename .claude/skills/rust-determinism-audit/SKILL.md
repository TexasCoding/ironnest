---
name: rust-determinism-audit
description: Fast inline determinism sweep for ironnest Rust — the clippy gates via rtk proxy (exit code only), scoped code-only greps for cross-platform hazards (f32, HashMap, transcendentals, FMA, RNG, threads, wall-clock, env), the sanctioned-threads and allow(disallowed) checks, the i_overlay integer-API/feature/pin checks, cargo-deny bans, and a non-Rust target-cpu/RUSTFLAGS check. Use before committing placement-path changes and inside a Ralph-gate pass.
---

# Rust determinism audit (inline)

Determinism is ironnest's product: byte-identical placements on macOS-arm64 == Windows-x64 ==
linux-x64. Run this quick sweep before committing changes to `crates/{geo,cde,optimizer}/src` or any
placement-deciding code. For a deeper, delegated review use the `determinism-auditor` agent. Every
command below was run on the current tree; the **expect** line is today's clean result — anything
extra is a finding to triage (§6).

Run from the repo root. Gate checks go through **`rtk proxy`**: the rtk output filter can make a
failing clippy look clean, so **only the exit code counts**.

## 1. The clippy gates (mechanical — `clippy.toml` encodes the rules)

```bash
rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings; echo "exit=$?"
rtk proxy cargo clippy -p ironnest-optimizer --features parallel --all-targets --locked -- -D warnings; echo "exit=$?"
```

**Expect:** `exit=0` twice. The second one matters: the workspace clippy has no `--features`, so
the `#[cfg(feature = "parallel")]` code is linted only by this command (CI does not run it, so
this is the only place it gets linted).

Policy for `#[allow(clippy::disallowed_*)]`: **zero** under `crates/*/src`. `tests/` and
`examples/` may allow with a comment
(wall-clock timing etc.), never on a placement-deciding path. Never fix a hit by allowing it.

## 2. Code-only greps over `crates/*/src` (what clippy can't see, or sees only once compiled)

`$CODE` strips comment/doc-comment lines so doc prose about hazards doesn't drown real hits.

```bash
CODE='^\S+:\d+:\s*(//|\*|/\*)'

# 2a hazards — expect: empty
rtk proxy rg -n crates/*/src \
  -e '\bf32\b' -e 'NotNan<f32>' \
  -e '\bHashMap\b' -e '\bHashSet\b' -e 'RandomState' \
  -e '\.(sin|cos|tan|sin_cos|atan2|atan|asin|acos|sinh|cosh|tanh|asinh|acosh|atanh|powf|exp|exp2|exp_m1|ln|ln_1p|log|log2|log10|cbrt|hypot)\(' \
  -e 'mul_add|_algebraic' \
  -e 'rand::|thread_rng|StdRng|SmallRng|OsRng|getrandom|fastrand' \
  -e 'rayon|par_iter|par_sort|par_bridge' \
  -e 'Instant::now|SystemTime::now' \
  | rtk proxy rg -v "$CODE"

# 2b allow(disallowed) under src — expect: empty
rtk proxy rg -n 'allow\(clippy::disallowed' crates/*/src

# 2c threads / sync primitives — expect: exactly the `std::thread::scope(` and `scope.spawn(`
#     lines inside `run_starts_with` (crates/optimizer/src/lib.rs). `Arc` (immutable sharing) is fine.
rtk proxy rg -n crates/*/src -e 'std::thread|thread::scope|thread::spawn|\.spawn\(' \
  -e '\bMutex\b|\bRwLock\b|\bAtomic[A-Z]\w*|mpsc' | rtk proxy rg -v "$CODE"

# 2d i_overlay float API (integer API only) — expect: empty
rtk proxy rg -n crates/*/src -e 'i_overlay::float|i_float::float|\bfloat::(overlay|single|clip|slice)' \
  -e 'Float(Overlay|Point|Shape|Contour)|SingleFloatOverlay' | rtk proxy rg -v "$CODE"

# 2e environment reads — expect: only crates/py/src/lib.rs `env!("CARGO_PKG_VERSION")` and
#     `option_env!("IRONNEST_GIT_SHA")` (wheel metadata, never placement)
rtk proxy rg -n crates/*/src -e 'env::var|option_env!|env!\(' | rtk proxy rg -v "$CODE"
```

Note: `rust-version`/doc text mentioning `sin`/`HashMap` etc. is filtered by `$CODE`; a hit inside a
string literal or a `#[doc = …]` is a false positive — confirm by reading the line.

## 3. Dependency graph

```bash
# 3a i_overlay must not enable allow_multithreading (pulls rayon) — expect: empty
rtk proxy cargo tree -e features -i i_overlay --locked | rtk proxy rg -n 'allow_multithreading'

# 3b exact pin — expect: crates/optimizer/Cargo.toml: i_overlay = "=7.0.2"
rtk proxy rg -n 'i_overlay\s*=' crates/*/Cargo.toml Cargo.toml

# 3c no library RNG / rayon in the graph (deny.toml has no [bans] list for them — check by hand)
#     expect: only getrandom/fastrand, and only under insta → tempfile (dev-dependency snapshot I/O)
rtk proxy cargo tree --locked -e normal,dev -i rand 2>&1 | head -3
rtk proxy cargo tree --locked -e normal,dev -i rayon 2>&1 | head -3
rtk proxy cargo tree --locked -e normal,dev -i getrandom 2>&1 | head -20
```

## 4. Build flags (non-Rust files — `--type rust` can never see these)

```bash
# expect: empty (comment lines are stripped; today only comments mention target-cpu)
rtk proxy rg -n -e 'target-cpu|target-feature|RUSTFLAGS|fast-math|ffast' \
  .cargo Cargo.toml crates/*/Cargo.toml .github rust-toolchain.toml crates/py/pyproject.toml \
  | rtk proxy rg -v '^\S+:\d+:\s*#'
```

## 5. Tests / examples (low priority)

```bash
rtk proxy rg -n crates/*/tests crates/*/examples \
  -e '\bHashMap\b|\bHashSet\b|\.(sin|cos|atan2|powf|hypot)\(|mul_add|Instant::now|thread::' \
  | rtk proxy rg -v "$CODE"
```

Expect a couple dozen hits (benchmark timing, test-only helpers). They're fine **unless** the value
feeds a golden input or an assertion about placements — golden inputs must be built from literals
and `+ − × ÷ sqrt` only (see `circle_64` in `crates/optimizer/src/bin/golden_dump.rs`).

## 6. Triage each hit against the rule it touches

| Hit | Rule | Allowed? |
|---|---|---|
| `f32` on a Scalar path | width = `Scalar` (f64) | ❌ (test / FFI edge only) |
| `HashMap`/`HashSet`/`RandomState` | BTree/slotmap only | ❌ anywhere order can reach placement |
| std `sin`/`cos`/`atan2`/`powf`/`exp`/`ln`/`hypot`/… | platform libm, non-portable | ❌ — exact {0,±1} matrices or pinned `libm` |
| `mul_add` / `_algebraic` / fast-math | FMA fuses per platform | ❌ — `a * b + c` |
| any RNG but `crates/optimizer/src/prng.rs` PCG64 | explicit seed, vendored PRNG | ❌ — no `rand`/`getrandom`, ever |
| `std::thread`/`spawn`/`Mutex`/`Atomic*` | single sanctioned site | ✅ only `run_starts_with` (`parallel`): self-contained starts, fixed-k join, keep-best after all joins |
| `rayon`/`par_*` | removed from the fork | ❌ |
| `Instant`/`SystemTime`/`env::var` feeding output | metadata only | ❌ — constant `time_stamp` |
| `i_overlay` float API or `allow_multithreading` | integer API, `=7.0.2`, default features | ❌ |
| new i64/i128 arithmetic in `nfp/` | 2^20 grid, i128 products, domain gate | review for overflow + rounding |
| `crates/geo/src/buffer/` trig | vendored offsetter on `libm` | ✅ only via `libm` |
| `target-cpu`/`RUSTFLAGS` in config | never set | ❌ |
| `+ - * / sqrt powi`, `total_cmp` | IEEE-deterministic | ✅ |

## 7. Then prove it

A clean sweep is necessary, not sufficient. For any placement-path change run the golden in all
three profiles (debug, `--release`, `--features parallel --release` — see the `dev-test` skill) and
expect byte-identical output. A golden diff is triaged with the dev-test "golden failed" recipe;
**re-blessing is an owner decision**, never a fix. Local green ≠ cross-platform proof: only the
3-OS CI golden (`.github/workflows/ci.yml`) proves macOS-arm64 == Windows-x64 == linux-x64.
