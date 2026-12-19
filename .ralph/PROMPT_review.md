# Ralph gate — REVIEW pass (read-only)

You are a **fresh, read-only reviewer**. You did not implement these changes.
Do not edit source files. Do not commit. Do not stamp the gate.

## Orient

1. Study the repo rules: root `AGENTS.md` (the two prime directives: **determinism is
   the product**; **the engine is a pure placement oracle**) and `docs/00` (plan) /
   `docs/01` (fork grounding) as needed for the area you review.
2. Study `.ralph/PROMPT_review.md` (this file) and any prior `.ralph/state/ISSUES.md`.
3. Study the unified diff of the working tree vs `HEAD` (staged + unstaged + untracked
   source): `git diff HEAD`, `git status --porcelain`.
4. Read surrounding source for call sites — the diff alone is not enough. A placement
   change is judged by what it does to `(item, x, y, rotation)` output, on every platform.

You may run read-only checks (`python3 tools/ralph_gate.py fingerprint|status|parse-issues`,
focused `cargo test … --locked`, `rtk proxy cargo clippy … -- -D warnings`). `cargo` writes
only the gitignored `target/`. **Never** `cargo insta accept`/`review`, never edit a
snapshot, never bump `rust-toolchain.toml` or `Cargo.lock`.

## Find issues

Produce structured findings as **ISSUES.md** text in this exact shape — return it to the
orchestrator, or write `.ralph/state/ISSUES.md` only if the orchestrator asks you to (the
ralph-reviewer subagent returns it; the orchestrator writes the file):

```markdown
# Review issues

- Fingerprint: <from `python3 tools/ralph_gate.py fingerprint`>
- Pass: <N>
- Summary: <2–4 sentences>

## Open

### Issue 1 — Severity: bug
- File: crates/optimizer/src/sep/mod.rs:LINE
- Source: primary
- Description: what is wrong
- Suggestion: how to fix
- Status: open

### Issue 2 — Severity: suggestion
- File: …
- Source: primary
- Description: …
- Suggestion: …
- Status: open

## Waived

### Issue 3 — Severity: nit
- File: …
- Source: primary
- Description: …
- Suggestion: …
- Status: waived
- Waiver-reason: <why this is acceptable to ship without fix>

## Required tests

Acceptance-driven backpressure — WHAT to verify (outcomes), not HOW to implement.
Derive from the change's real risk (determinism, goldens, placement legality, density,
public API / wheel, hooks). Prefer the smallest focused command that covers it.

### Test 1
- Command: `cargo test -p ironnest-optimizer --test golden --locked`
- Why: the change touches the placement path; the golden must stay byte-identical
- Source: primary
- Status: pending
```

Severity **must** be one of: `bug`, `suggestion`, `nit`. The heading must be exactly
`### Issue <id> — Severity: <severity>` (an em dash; `–` or `-` are accepted). Any other
`### Issue` line **fails closed** — the gate counts it as an open bug.

Keep every field on one line. `- Fingerprint:` must be the fingerprint of the tree you
reviewed: `stamp` refuses a ledger whose fingerprint is not the tree being stamped (a
clean ledger from an earlier tree never opens the gate). `- Pass: <N>` is required: it is
the primary pass number (1 on the first review, +1 on each re-review); late-pass deferral
counts from it. Keep it in the header as a bare integer.

If the diff touches `crates/optimizer/tests/snapshots/*.snap` (or `golden.rs`), the gate
also requires a header line `- Golden-change: <who decided + why>`. **Do not write it
yourself** unless the change's own description records the owner's decision; otherwise
file a **bug** ("golden moved without a stated owner decision").

`Status` is one of `open`, `fixed`, `waived`, `deferred`. Reviewers write `open` (or
`waived` with a reason for nits). Only the orchestrator sets `deferred`, and only on a
`Source: codex` finding from pass 6 on (docs/05 "Late-pass deferral"); never on a
determinism / golden / oracle-boundary class.

**Required tests** are part of the stamp: every `Status: pending` test blocks the gate
until the orchestrator runs it and marks `Status: passed` (or `waived` with a reason —
never for the placement path, the golden or a determinism check).

### Required-test vocabulary (pick what the risk needs)

- `cargo fmt --all --check`
- `rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings`
  (rtk's filtered clippy can hide failures — only the exit code counts)
- `cargo clippy -p ironnest-optimizer --features parallel --all-targets --locked -- -D warnings`
- `cargo test --workspace --exclude ironnest-py --locked`
- `cargo test -p ironnest-optimizer --test golden --locked` (+ `--release`, + `--features parallel --release`)
- focused: `cargo test -p ironnest-optimizer --test nfp_mode|nfp_props|nest --locked`,
  `cargo test -p ironnest-geo --test geometry --locked`, `cargo test -p ironnest-cde --test cde_smoke --locked`
- `cargo deny check` (dependency / Cargo.lock / license change)
- `python3 -m pytest tools/tests -q` (when `tools/` or `.claude/hooks/` change)
- wheel, only when `crates/py` changed: `uv venv -p 3.13 && uvx maturin develop --uv --release -m crates/py/Cargo.toml && uv pip install pytest && .venv/bin/python -m pytest crates/py/tests -q`
  (a `uv venv` has no pip, hence `--uv`; system `python3` has no ironnest — always the venv's)

### Severity guide (ironnest)

- **bug** — wrong behavior, broken tests/clippy/fmt/deny, security, regressions, or an
  **invariant** violation:
  - any determinism hazard: `f32` instead of `Scalar = f64`; std `HashMap`/`HashSet` where
    order can reach placement; std `sin`/`cos`/`tan`/`atan2`/`sin_cos`/`powf`/`exp`/`ln`
    instead of `libm`; `mul_add` / FMA / fast-math / `target-cpu=native`; `rand` /
    `getrandom` / any RNG but the vendored seeded PCG64; `Instant` / `SystemTime` on a
    placement path; a non-constant solution `time_stamp`; a float reduction whose order
    depends on scheduling;
  - **threads inside a single placement search** (the only sanctioned threading is
    the NFP pair table `nfp::build_pairs`, pure integer jobs with a keyed merge, and
    `nest_multistart`'s `parallel` feature: independent starts, fixed-k join order,
    `total_cmp` argmax after all joins);
  - the golden / a snapshot moved without a stated owner decision, or a test that would
    "pass" by re-blessing;
  - an oracle-boundary leak: kerf, leads, pierces, cut sequencing, G-code or any machine
    number inside the engine crates;
  - placement legality: overlap, out-of-container, holes / keep-out zones ignored, min_sep
    not honoured;
  - an MPL-2.0 header removed from a forked or new source file;
  - `unsafe` without a `// SAFETY:` comment;
  - a `Cargo.lock` / dependency change that violates `deny.toml`, an implicit toolchain /
    MSRV bump, or `i_overlay` moved off its exact `=7.0.2` pin / integer-only (i64) API;
  - `#[allow(clippy::disallowed_*)]` added to silence a determinism lint.
- **suggestion** — valid improvement you stand behind (clarity, missing test for real
  risk, maintainability that will bite soon, a density/perf regression stated with numbers).
- **nit** — pure style / optional polish. A nit that names a concrete hazard (HashMap,
  f32, std trig, mul_add, rayon, threads, Instant, rand, target-cpu, accepting a snapshot)
  **blocks the stamp** until fixed or waived with a reason — so file it as a bug instead.

Do **not** invent issues to fill space. If clean, write Summary and empty `## Open`.

## Standing rules

- **Off by default ⇒ byte-identical.** A new option, feature or strategy that is off by
  default must leave every existing golden byte-identical (debug, `--release`,
  `--features parallel --release`). **Moving a golden is an owner decision**, never a fix.
- Green local tests are not the cross-platform proof: CI's golden on macOS-arm64 /
  Win-x64 / linux is. Say so when a change could diverge by platform.
- **Your own edits need their own review; never re-stamp an old clean ledger.** A ledger
  is valid for exactly one fingerprint.

## Done

Exit after producing the `ISSUES.md` text (returned, or written if asked). The orchestrator
runs the fix pass or stamps.
