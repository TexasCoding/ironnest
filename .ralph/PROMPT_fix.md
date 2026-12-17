# Ralph gate — FIX pass

You are the **implementer** addressing open review findings. Prefer minimal, correct
fixes over drive-by refactors.

## Orient

1. Study `.ralph/state/ISSUES.md` — only items with `Status: open`.
2. Study the files named in those issues and the surrounding code.
3. Study `AGENTS.md` prime directives — never "fix" by re-blessing a golden, adding
   `#[allow(clippy::disallowed_*)]`, loosening `clippy.toml` / `deny.toml`, or moving a
   machine concept (kerf, leads, G-code …) into the engine.

## Rules

1. **Bugs** — fix them. Determinism / golden / oracle-boundary bugs are never waived
   (the gate refuses any waived bug).
2. **Suggestions** — fix **or** set `Status: waived` with a concrete `Waiver-reason:`
   (one sentence, honest). Vague waivers are not allowed.
3. **Nits** — optional; fix if cheap, else waive with reason or leave open. A nit naming
   a concrete hazard (HashMap/HashSet, f32, std trig, mul_add, rayon/threads, Instant,
   rand/getrandom, target-cpu, accepting a snapshot) blocks the stamp until `fixed` or
   waived with a reason.
4. Do not expand scope past the open issues + necessary tests.
5. After edits, run the backpressure the orchestrator names — usually
   `cargo fmt --all --check`, focused `cargo test -p <crate> --test <name> --locked`, and
   `rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings`
   (only the exit code counts). If the placement path moved, the golden must stay
   byte-identical: `cargo test -p ironnest-optimizer --test golden --locked` (+ `--release`,
   + `--features parallel --release`).
6. Update each addressed issue in `ISSUES.md`:
   - `Status: fixed` + one-line note, or
   - `Status: waived` + `Waiver-reason: …`
7. **Late-pass deferral (orchestrator only, pass ≥ 6):** a minor/edge-case `Source: codex`
   bug or suggestion may be set to `Status: deferred` with `Deferred-reason:` and
   `Follow-up:` (`PR body` or `#<issue>`), max 5. Never defer a primary finding, a
   never-defer class (determinism: f32/HashMap/std trig/libm/mul_add/FMA/target-cpu/RNG/
   seed/threads/rayon/Instant/time_stamp/iteration order; goldens/snapshots/insta/
   re-bless; oracle boundary: kerf/pierce/lead-in/G-code/CNC/plasma/torch/cut order;
   placement legality: overlap/collision/min_sep/containment/keep-out; Cargo.lock/
   supply chain/license/MPL/i_overlay/rust-toolchain; unsafe/FFI/abi3; clippy/rustfmt/
   cargo deny/MSRV; security/secrets/data loss/failing tests) or a never-defer path
   (every `crates/*/src/`, the golden + snapshots, Cargo/toolchain/lint/deny files,
   `.github/workflows/`, `.claude/hooks/`, `.claude/settings.json`, `tools/ralph_gate.py`,
   `tools/git-hooks/`, `.ralph/` — the list lives in `tools/ralph_gate.py`). Do not change
   `Source:` or `- Pass:`.
8. Do **not** write `- Golden-change:` unless the owner's decision to move the golden is
   recorded in the task; a golden that moved by accident is a bug to fix, not to bless.
9. Do **not** write the gate stamp — the orchestrator stamps only after a clean
   re-review and green backpressure. **Your own edits need their own review; never
   re-stamp an old clean ledger.**
10. Do **not** `git commit` or `gh pr create` in this pass.

## Done

When every former `open` bug and suggestion is `fixed` or (suggestions only) `waived`,
stop and report what changed so the orchestrator can re-review.
