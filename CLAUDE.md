@AGENTS.md

# Claude Code

Everything above is shared with every agent. This section covers only Claude Code's own wiring —
how the rules above are made mechanical. The map of every layer is in
[`.claude/README.md`](.claude/README.md).

## The mechanical layer

- **`clippy.toml`** is the determinism rules as lints: it bans `HashMap`/`HashSet`,
  `Instant::now`/`SystemTime::now`, `mul_add`, and the std transcendentals (`sin_cos`/`sin`/`cos`/
  `tan`/`atan2`/`powf`/`exp`/`ln`, …). `[workspace.lints.clippy]` in `Cargo.toml` already enables
  `disallowed_types`/`disallowed_methods` for the engine crates (`[lints] workspace = true`); `-D
  warnings` makes them errors. Never weaken a ban or add `#[allow(clippy::disallowed_*)]` under
  `crates/*/src` to get green.
- **`rust-toolchain.toml`** pins rustc 1.96.0 + clippy/rustfmt/rust-analyzer/rust-src via
  **rustup** (not Homebrew rust — it can't pin). Bump deliberately and re-check the goldens.
- **Gate checks go through `rtk proxy`.** The rtk hook rewrites `cargo clippy` into a filtered form
  that can look clean while `-D warnings` fails. For any pass/fail decision run
  `rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings`
  and judge by the exit code only.

## Hooks (`.claude/settings.json`)

All hook scripts are python3 (stdlib-only). Every hook **fails open for non-gated calls** (an
internal error exits 0); the commit/PR guard deliberately **fails closed for commit/PR-looking
commands** (a broken `tools/ralph_gate.py`, or a missing `ralph_gate_guard.py`, denies those and
nothing else). Only exit 2 blocks.

| Hook | Event (matcher) | What it does |
|---|---|---|
| `ralph_gate_guard.py` | PreToolUse (`Bash\|Edit\|Write\|MultiEdit\|NotebookEdit`) | Denies `git commit` / `gh pr create` (and equivalent / indirect forms) without a valid Ralph stamp, or when the staged index differs from the reviewed tree; denies any write to `.ralph/state/{stamp.json, codex_*, CODEX_REVIEW.json, bypass.log}` (anti-forgery). `RALPH_GATE_MODE`, `RALPH_GATE_BYPASS` |
| `rust_fmt.py` | PostToolUse (`Edit\|Write\|MultiEdit`) | rustfmt on the edited `.rs` file only; never blocks |
| `placement_path_reminder.py` | PostToolUse (`Edit\|Write\|MultiEdit`) | Once per session, on an edit under `crates/{geo,cde,optimizer}/src/` or a golden snapshot: reminds to run `/rust-determinism-audit` and keep the golden byte-identical |
| `clippy_stop.py` | Stop | If Rust-relevant files changed vs HEAD, runs the CI clippy command; on failure exits 2 with the tail of the output |
| `ralph_gate_stop.py` | Stop | Blocks a "done / ready to commit" stop on a dirty, unstamped tree (`RALPH_GATE_STOP=hard\|soft\|off`) |

A blocked tool call almost always means `ralph_gate_guard.py` fired; the deny message says why.
`python3 tools/ralph_gate.py status` shows the stamp state.

## Subagents (`.claude/agents/`)

- **`determinism-auditor`** — full cross-platform hazard sweep; use after edits to geo/cde/optimizer
  and before merging.
- **`rust-reviewer`** — fork-aware quality / idiom / MPL / public-surface review.
- **`ralph-reviewer`** — read-only reviewer of the uncommitted diff for a Ralph pass; returns
  `.ralph/state/ISSUES.md` text (composes the two lenses above).

## Skills and commands

- Skills (`.claude/skills/`): **`rust-determinism-audit`** (fast inline grep + clippy sweep),
  **`ralph-gate`** (the review → Codex → fix → test → stamp loop), **`dev-test`** (changed path →
  smallest test set; CI mirror; golden triage), **`docs-sync`** (agent-contract and docs drift).
- Commands (`.claude/commands/`): `/ralph-gate`, `/dev-test`, `/docs-sync` — thin pointers to the
  skills.

## Local paths (this machine)

The consumer, `drawing_and_gcode` (integration tracked by its issue #258), is checked out at
`/Volumes/RAID-0/Code/Python/drawing_and_gcode` — read-only reference from this repo.

## One-time setup

rustup (not brew rust) → `/plugin install rust-analyzer-lsp@claude-plugins-official` (the toolchain
file installs the `rust-analyzer` binary; `settings.json` enables the plugin) →
`python3 tools/ralph_gate.py install-git-hooks`.
