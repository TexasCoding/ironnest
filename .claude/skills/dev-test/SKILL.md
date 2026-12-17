---
name: dev-test
description: >
  Pick and run the smallest correct test set for an ironnest change — changed path → cargo command
  table (crate package names and test targets verified), the full local CI mirror (ci.yml), the
  wheel tests (uv + maturin), golden-failure triage (golden_dump + diff + classifier: ULP drift vs
  emit order vs real placement change), and a mutation spot-check. Feeds the Ralph gate's
  "Required tests". Green local runs are not cross-platform proof.
when_to_use: >
  "run tests", "which tests", "check CI locally", "golden failed", "snapshot mismatch", "is this
  test real", before claiming a change is done, and when writing Required tests for a Ralph pass.
allowed-tools: Bash Read Grep
---

# Dev test (ironnest)

Run from the repo root. Always `--locked` (`Cargo.lock` is the audit record). Gate checks use
**`rtk proxy`** — the rtk output filter can hide a clippy failure; only the exit code counts.
`[profile.dev]` is `opt-level = 2`, so debug tests are fast enough to run routinely.

Package names: `ironnest-geo`, `ironnest-cde`, `ironnest-optimizer`, `ironnest` (public façade, no
tests of its own — 0 unit/doc tests today), `ironnest-py` (the PyO3 cdylib; excluded from the
workspace cargo test/clippy, tested through the wheel).

Test targets that exist today:

| Crate | `--test` targets | other |
|---|---|---|
| ironnest-geo | `geometry` | — |
| ironnest-cde | `cde_smoke` | — |
| ironnest-optimizer | `golden`, `nest`, `nfp_mode`, `nfp_props` | `--lib` unit tests (28); bin `golden_dump`; 11 `--example`s (bench, density, density_ab, density_probe, density_remnant, nfp_policy_ab, nfp_spike, orderdiv, perf_diag, prepared_bench, seedsweep) |
| ironnest-py | — | `crates/py/tests/test_ironnest.py` (pytest, needs the wheel) |
| tools | — | `tools/tests/test_ralph_gate.py` (pytest, system python3) |

Re-list with `ls crates/*/tests crates/*/examples crates/*/src/bin` if this table looks stale.

## 1. Changed path → smallest command set

Every Rust change also needs the two cheap gates:

```bash
cargo fmt --all --check
rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings; echo "exit=$?"
```

**GOLDEN×3** below means the golden in all three CI profiles — it must stay byte-identical in each:

```bash
cargo test -p ironnest-optimizer --test golden --locked                    # debug, assertions on
cargo test -p ironnest-optimizer --test golden --release --locked          # shipped profile
cargo test -p ironnest-optimizer --features parallel --release --locked    # parallel == sequential (all optimizer tests, as CI)
```

Warm-cache wall times on the dev Mac (2026-12): golden debug ≈ 55 s, release ≈ 16 s, parallel
release ≈ 17 s; `nfp_mode`+`nfp_props` debug ≈ 65 s; geo/cde ≈ 1 s.

| Changed path | Add |
|---|---|
| `crates/geo/src/**` (incl. `buffer/` offsetter, transforms, fpa) | `cargo test -p ironnest-geo --locked` + GOLDEN×3 (geo feeds every placement; `buffer/` → the `separated-squares` / `nfp-min-sep` cases) |
| `crates/cde/src/**` | `cargo test -p ironnest-cde --locked` + GOLDEN×3 |
| `crates/optimizer/src/nfp/**` | `cargo test -p ironnest-optimizer --test nfp_mode --test nfp_props --locked` + GOLDEN×3 |
| `crates/optimizer/src/{lib.rs,sep/**,prng.rs,…}` (any placement path) | `cargo test -p ironnest-optimizer --lib --test nest --locked` + GOLDEN×3 |
| `nest_multistart` / `run_starts_with` / anything `#[cfg(feature = "parallel")]` | the parallel GOLDEN line + `rtk proxy cargo clippy -p ironnest-optimizer --features parallel --all-targets --locked -- -D warnings; echo "exit=$?"` (the workspace clippy has no `--features` and CI does not lint the parallel feature — this local run is the only check) |
| `crates/optimizer/tests/golden.rs`, `src/bin/golden_dump.rs`, `tests/snapshots/*.snap` | GOLDEN×3 — and stop: a golden move is an **owner decision** (§4) |
| `crates/optimizer/examples/**` | covered by clippy `--all-targets`; run the example you changed: `cargo run -p ironnest-optimizer --release --example <name> --locked` |
| `crates/ironnest/src/**` (public re-exports) | `cargo test -p ironnest --locked` (compile check) + the wheel tests (§3) |
| `crates/py/**` | the wheel tests (§3) + `rtk proxy cargo clippy -p ironnest-py --locked -- -D warnings; echo "exit=$?"` (local-only, not in CI; links on macOS via `.cargo/config.toml`) |
| `Cargo.toml`, `Cargo.lock`, `deny.toml` | `cargo deny check` + the full CI mirror (§2) |
| `clippy.toml`, `rust-toolchain.toml`, `.cargo/**`, `[profile.*]` | the full CI mirror (§2); a toolchain or profile change needs an owner decision and GOLDEN×3 |
| `tools/**`, `.claude/hooks/**` | `python3 -m pytest tools/tests -q` (+ `python3 -m py_compile .claude/hooks/*.py`) |
| docs / `.claude/{agents,skills,commands}` / `*.md` only | no cargo run needed; use the `docs-sync` skill |

When several rows apply, take the union. When in doubt, run the full mirror.

## 2. Full local CI mirror (`.github/workflows/ci.yml`, one OS) + local extras

```bash
cargo fmt --all --check &&
rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings &&
rtk proxy cargo clippy -p ironnest-optimizer --features parallel --all-targets --locked -- -D warnings &&  # local extra
rtk proxy cargo clippy -p ironnest-py --locked -- -D warnings &&   # local extra (macOS links)
cargo test --workspace --exclude ironnest-py --locked &&
cargo test --workspace --exclude ironnest-py --release --locked &&
cargo test -p ironnest-optimizer --features parallel --release --locked &&
python3 -m pytest tools/tests -q &&                                 # local extra (gate tests)
echo "CI MIRROR GREEN"
```

`cargo deny check` runs in `.github/workflows/supply-chain.yml` (with the SBOM), not ci.yml — run it
locally whenever `Cargo.toml` / `Cargo.lock` / `deny.toml` changed.

The wheel workflow (`.github/workflows/wheels.yml`) builds and tests the wheel on all three
platforms on pushes to main (and manual dispatch), and publishes only on `v*` tags. PRs get **no**
wheel CI, so run §3 locally whenever `crates/py` or `crates/ironnest` changed.

## 3. Wheel tests (`crates/py`)

maturin is not installed globally and there is no repo `.venv`; `pyproject.toml` needs Python ≥ 3.13
(system python3 is 3.12). Use a throwaway venv:

```bash
V="$(mktemp -d)/venv313" &&
uv venv -q -p 3.13 "$V" &&
VIRTUAL_ENV="$V" uvx maturin develop --uv --release -m crates/py/Cargo.toml &&
uv pip install -q --python "$V/bin/python" pytest &&
"$V/bin/python" -m pytest crates/py/tests -q
```

`__commit__` reads `"unknown"` locally (CI stamps `IRONNEST_GIT_SHA`); that is expected.

## 4. Golden failed: triage

The golden (`crates/optimizer/tests/golden.rs`) snapshots `golden_dump`'s output
(`crates/optimizer/tests/snapshots/golden__golden_placements_match_snapshot.snap`): one `# case`
header per case, then `item x y rot` lines (or `unplaced`) in `nest`'s emit order. Coordinates
print with f64 `Display` (shortest round-trip, injective), so a text diff is a byte-identity check.

```bash
T="$(mktemp -d)" &&
tail -n +5 crates/optimizer/tests/snapshots/golden__golden_placements_match_snapshot.snap > "$T/snap.txt" &&
cargo run -q -p ironnest-optimizer --bin golden_dump --release --locked > "$T/now.txt" &&
{ diff "$T/snap.txt" "$T/now.txt" > "$T/golden.diff" && echo IDENTICAL || { echo DIFF; head -40 "$T/golden.diff"; }; }
# reproduce the failing profile: drop --release for debug, or add --features parallel
```

(`tail -n +5` drops the 4-line insta header. Release dump ≈ 40 s incl. build.) Then classify per case:

```bash
python3 - "$T/snap.txt" "$T/now.txt" <<'EOF'
import sys
def cases(p):
    out, name = {}, "(preamble)"
    for ln in open(p):
        ln = ln.rstrip("\n")
        if ln.startswith("#"): name = ln; out[name] = []
        elif ln.strip(): out.setdefault(name, []).append(ln.split())
    return out
pose = lambda r: len(r) == 4
a, b = cases(sys.argv[1]), cases(sys.argv[2])
for name in sorted(set(a) | set(b)):
    x, y = a.get(name), b.get(name)
    if x == y: continue
    if x is None or y is None: print(f"{name}: CASE ADDED/REMOVED"); continue
    if sorted(map(tuple, x)) == sorted(map(tuple, y)): print(f"{name}: ORDER ONLY (same lines, emit order moved)"); continue
    if len(x) == len(y) and all(pose(p) == pose(q) and (p == q or (pose(p) and p[0] == q[0] and p[3] == q[3])) for p, q in zip(x, y)):
        d = max((abs(float(p[i]) - float(q[i])) for p, q in zip(x, y) if pose(p) for i in (1, 2)), default=0.0)
        if d < 1e-6: print(f"{name}: ULP-SCALE DRIFT (max |dx|,|dy| = {d:.3g}) -> determinism hazard"); continue
    print(f"{name}: REAL PLACEMENT CHANGE ({len(x)} -> {len(y)} lines)")
EOF
```

No output = identical. Reading the verdict:

- **ULP-SCALE DRIFT** (same items/rotations, coordinates differ in the last digits) — a float
  hazard: an FMA, a std transcendental, a reordered sum, a changed profile/toolchain. If it shows
  only in one profile (debug vs release) or only under `--features parallel`, that is the hazard's
  location. Run the `rust-determinism-audit` skill. **Never re-bless this.**
- **ORDER ONLY** — slot/emit order changed (insertion order, removal pattern, BTree key). Still a
  contract change: the emit order is part of the golden.
- **REAL PLACEMENT CHANGE** — the algorithm decides differently. Expected only for a deliberate,
  scoped algorithm change; a default-path move from an "opt-in" feature is a bug (off by default ⇒
  byte-identical).
- **CASE ADDED/REMOVED** — the corpus itself changed (`golden_dump.rs`).

Re-blessing is an **owner decision**, never a fix: state why the output moved, re-run GOLDEN×3 on
the new snapshot, and record it in the commit/PR. cargo-insta is not installed; a deliberate
re-bless is `INSTA_UPDATE=always cargo test -p ironnest-optimizer --test golden --locked` (or install
`cargo-insta`), then review the `.snap` diff line by line. A `.snap.new` lying around invalidates the
Ralph stamp on purpose.

## 5. Mutation spot-check (is the new test real?)

A byte-identity golden passes vacuously when the change is off its path. To prove a new test pins
the fix, revert the one line and watch it fail. The script writes the file directly (no editor
hooks fire) and always restores it:

```bash
python3 - crates/optimizer/src/<file>.rs '<exact new code>' '<exact old code>' \
  cargo test -p ironnest-optimizer --test <focused> --locked <<'EOF'
import pathlib, subprocess, sys
path, old, new, *cmd = sys.argv[1:]
p = pathlib.Path(path); orig = p.read_bytes(); src = orig.decode()
if src.count(old) != 1: sys.exit(f"mutation anchor must occur exactly once (found {src.count(old)})")
try:
    p.write_text(src.replace(old, new, 1))
    rc = subprocess.run(cmd).returncode
finally:
    p.write_bytes(orig)
print(f"mutant exit={rc} ->", "KILLED (test catches the revert)" if rc != 0 else "SURVIVED (test does not pin this line)")
EOF
git diff --stat   # confirm the file is restored
```

KILLED = good. SURVIVED = the test doesn't cover the change; strengthen it. A **compile error**
(`error[E…]` in the output, also exit 101) is inconclusive, not a kill — pick a mutation that
compiles. Keep it short: other agents' hooks see the transient edit; run it only when no one else
is building.

## Rules

- Green local tests are **not** cross-platform proof. Only the 3-OS CI golden
  (`.github/workflows/ci.yml`: macos-14 arm64, windows-latest x64, ubuntu-latest x64) proves
  macOS-arm64 == Windows-x64 == linux-x64. Say "locally green; CI is the x-platform proof".
- Never "fix" a failing check by re-blessing a golden, adding `#[allow(clippy::disallowed_*)]`,
  dropping `--locked`, or editing `clippy.toml`/`deny.toml`/`rust-toolchain.toml`.
- Never build with `-C target-cpu=native` / custom `RUSTFLAGS`.
