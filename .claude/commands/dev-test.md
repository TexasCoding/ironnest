Run the smallest correct ironnest test set for the change at hand.

Follow the **dev-test** skill (`.claude/skills/dev-test/SKILL.md`):

1. Map each changed path to its command row (crate tests, nfp/golden targets, parallel feature, wheel, `tools/tests`); take the union.
2. Always `cargo fmt --all --check` + `rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings` (exit code only).
3. Placement path touched → golden ×3 (debug, `--release`, `--features parallel --release`), byte-identical.
4. Golden failed → triage with `golden_dump` + the classifier (ULP drift = hazard; never re-bless to pass).
5. Full CI mirror when in doubt; mutation spot-check when a new test might be vacuous.

Green local tests are not cross-platform proof — only the 3-OS CI golden is.
