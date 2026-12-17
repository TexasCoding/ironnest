---
name: ralph-gate
description: >
  Ralph review/fix loop for ironnest with a Codex second opinion: fingerprint → fresh read-only
  primary review (ralph-reviewer subagent) → codex-review → fix open bugs/valid suggestions →
  required tests → re-review on the new fingerprint → stamp. Required before git commit or
  gh pr create (hooks enforce it). Use for "/ralph-gate", "ralph review", "gate before commit",
  "pre-commit review loop", or before committing / opening a PR.
disable-model-invocation: false
---

# /ralph-gate — review → Codex → fix → stamp (ironnest)

You are the **orchestrator**. Findings come from:

1. A **fresh read-only primary reviewer** — the `ralph-reviewer` subagent, never you and never the
   agent that implemented the change (no implementer bias).
2. A **Codex second opinion** via `python3 tools/ralph_gate.py codex-review` (read-only sandbox).

You apply fixes, run the required tests, and stamp only when the ledger for **this exact tree** is
clean.

Design: `docs/05-ralph-review-gate.md` · Prompts: `.ralph/PROMPT_review.md`, `.ralph/PROMPT_fix.md`,
`.ralph/PROMPT_codex.md` · CLI: `python3 tools/ralph_gate.py [--root DIR] <cmd>` (system python3,
stdlib only; `--root` goes **before** the subcommand) · State: `.ralph/state/` (gitignored).

## Invocation

```
/ralph-gate
/ralph-gate --max-iter 5
/ralph-gate --tests "cargo test -p ironnest-optimizer --test golden --locked"
/ralph-gate --skip-codex          # only if the user asks, or RALPH_GATE_CODEX=off
```

Defaults: `--max-iter 5`; Codex **on** (`RALPH_GATE_CODEX=auto`).

## Loop

```
0. ensure-state + status + fingerprint            (stage the full change set first)
1. PRIMARY review, pass N (ralph-reviewer subagent) → .ralph/state/ISSUES.md
2. CODEX second opinion → merges Source: codex issues + required tests into ISSUES.md
3. Clean? (open bugs = open suggestions = 0, no pending tests) → stamp → status → GATE OPEN
4. Else FIX (bugs: fix; suggestions: fix | waive+reason; never waive a bug)
5. Run each pending Required test exactly; mark passed (or add a bug on failure)
6. Tree changed → re-stage → PRIMARY pass N+1 on the NEW fingerprint (+ Codex again if the
   change was substantial) → back to 3.   Max-iter reached → no stamp, report leftovers.
```

## Step 0 — Setup

```bash
git add <every path in the change set>   # stage it ALL now: staging a new file changes the fingerprint
python3 tools/ralph_gate.py ensure-state
python3 tools/ralph_gate.py status
python3 tools/ralph_gate.py fingerprint
python3 tools/ralph_gate.py install-git-hooks      # idempotent; run it every gate — the pre-commit
                                                   # backstop is missing until this has run once
```

Stage only files that belong in the commit (`git add -A` only when the whole tree does). Unrelated
changes must be set aside by the user first: untracked files are fingerprinted, and `check --index`
compares the index to the reviewed snapshot. Read `.ralph/PROMPT_review.md`, `.ralph/PROMPT_fix.md` and the prime directives in
`AGENTS.md`.

## Step 1 — PRIMARY REVIEW (fresh subagent)

Spawn the `ralph-reviewer` agent (read-only), description `[reviewer] ralph-gate primary pass N`.
Its prompt contains:

- the full text of `.ralph/PROMPT_review.md`
- the fingerprint from Step 0 and the pass number N (1 first, +1 each re-review)
- the changed paths: `git diff --name-only HEAD` plus `git ls-files --others --exclude-standard`
- the scope (issue / handoff / user goal), and the previous ISSUES.md items already fixed
- "Return the ISSUES.md text" (or "write only `.ralph/state/ISSUES.md`")

Write its output to `.ralph/state/ISSUES.md` if it returned text, then:

```bash
python3 tools/ralph_gate.py parse-issues      # exit 1 while anything is open / a deferral problem exists
python3 tools/ralph_gate.py parse-tests       # exit 1 while any required test is pending
```

Check the ledger header yourself: `- Fingerprint:` equals the current fingerprint and `- Pass: N` is a
bare integer ≥ 1. A reviewer that "found nothing" without reading the diff is not a review — re-run.

## Step 2 — CODEX SECOND OPINION (default on)

Unless `--skip-codex` or `RALPH_GATE_CODEX=off`:

```bash
python3 tools/ralph_gate.py codex-review          # [--timeout 600] [--model M] [--no-merge]
python3 tools/ralph_gate.py parse-issues
python3 tools/ralph_gate.py parse-tests
```

- `codex exec` runs read-only and ephemeral with `.ralph/PROMPT_codex.md` +
  `.ralph/codex_review_schema.json`; it cannot run cargo (read-only sandbox), so it reads code only.
  Writes `.ralph/state/codex_meta.json` + `CODEX_REVIEW.json`; merges `Source: codex` items.
- Model: auto-picked from `codex debug models`; `RALPH_GATE_CODEX_MODEL` overrides.
- Unavailable (CLI missing / not logged in) → soft skip with a warning, unless
  `RALPH_GATE_CODEX=required` (then exit 2 and no stamp).
- From pass 6 the Codex prompt carries a late-pass severity bar (edge cases → nit); determinism,
  golden, oracle-boundary and legality classes stay **bug**.
- Report to the user: issues_added, tests_added, latency, any error.
- Codex is advisory: judge each finding on the code. A wrong finding is answered with evidence in
  the ledger (waive a suggestion with a reason); a right one is fixed. Never waive a bug.

## Step 3 — Clean check and stamp

Clean = open bugs 0, open suggestions 0, `parse-tests` exit 0.

**The stamp needs a review OF THIS TREE.** `stamp` refuses unless ISSUES.md has `- Pass: N` (N ≥ 1 —
a Codex-only pass-0 skeleton doesn't count) and its `- Fingerprint:` equals the current fingerprint.
After any fix — including your own edits, a `cargo fmt`, a hook-made change — the fingerprint moves:
run a fresh primary pass on the new tree. **Never re-stamp an old clean ledger**, and never hand-edit
the ledger's Fingerprint/Pass lines to match.

Before stamping: everything is staged (`git status` shows nothing unstaged/untracked that matters),
and `python3 tools/ralph_gate.py fingerprint` equals the ledger's. Then:

```bash
python3 tools/ralph_gate.py stamp \
  --iterations N \
  --summary "<one line: what changed and what proved it>" \
  --backpressure "cargo fmt --all --check" \
  --backpressure "rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings" \
  --backpressure "cargo test -p ironnest-optimizer --test golden --locked"
python3 tools/ralph_gate.py status
python3 tools/ralph_gate.py check --index     # what the pre-commit hook will run
```

List every backpressure command you actually ran (repeat `--backpressure`); never list one you
didn't. `stamp` reads the Codex result from `.ralph/state/codex_meta.json` itself (`--codex-json`
accepts only that path; any other file is refused). A skipped `codex-review` (CLI missing, not
logged in) still writes a current, not-fresh meta, which the stamp records. Only when you never ran
`codex-review` at all (`--skip-codex`, `RALPH_GATE_CODEX=off`) pass
`--codex-ok 0 --codex-skipped "<reason>"`.

`stamp` also refuses (fix the cause, don't work around it):

- a malformed ledger (e.g. an `### Issue` heading it can't parse — use `### Issue N — Severity: …`);
- an open or deferred **nit** that hits a never-defer class/path (a "HashMap" or "sin" finding is
  never a nit — fix it);
- a changed golden path (`crates/optimizer/tests/snapshots/*.snap[.new]`, `*.pending-snap`,
  `crates/optimizer/tests/golden.rs`) without a `- Golden-change: <who decided + why>` header line in
  ISSUES.md. Add that line **only** when the owner (the user) explicitly decided the re-bless —
  never on your own judgment, and never to make the stamp pass.

Running `codex-review` clears any existing stamp (a new review may report a new blocker), so
always stamp AFTER the last Codex run. Codex provenance is bound to the tree: `codex_meta.json` records the fingerprint Codex reviewed, and
a result for another tree (or a self-attested `--codex-ok 1`) is recorded as **not fresh**; with
`RALPH_GATE_CODEX=required` the stamp then refuses — re-run `codex-review` on the final tree.
`codex_meta.json` also lists Codex's findings and required tests (also with `--no-merge`): a stamp
refuses if one of them is missing from ISSUES.md — merge it, resolve it (fixed / waived / deferred),
never delete it, keep its Description and File. When the meta is current (same fingerprint) this
check ALWAYS runs: `--codex-ok` / `--codex-skipped` / `--codex-error` cannot override it (they only
describe a run when no current meta exists). The gate refuses to work through a `.ralph` or
`.ralph/state` that is a symlink / reparse point, and writes its state files atomically. A waived required test needs a `Waiver-reason:`;
a malformed test block (bad heading, no `Command:`) blocks the stamp.

`.ralph/state/{stamp.json, codex_meta.json, CODEX_REVIEW.json, codex_lastmsg.txt, bypass.log}`
are written **only** by `tools/ralph_gate.py` — editing them, or writing them via a shell redirect/`cp`/`mv`/`tee`, is
forgery and the guard hook denies it.

Report **GATE OPEN**. Then the commit and PR. The guard also refuses a commit whose index is not
exactly the reviewed snapshot (stage the reviewed set — `git add -A` — as its own command, then a
plain `git commit -m …`; `git add <path> && git commit`, `git add -A; git commit` or
`GIT_INDEX_FILE=…` in the commit command are refused), and refuses indirect forms (`eval`,
`… | sh`, `$g commit`, interpreter code): write the plain `git commit …` / `gh pr create …`.
**Compound commits are allowlisted, not denylisted.** Every commit / PR command must be plain
literal words around its message data (any `$(…)` / backtick / `<(…)` / `${…}` / `$'…'` /
heredoc other than the plain `-m "$(cat <<'EOF' … EOF)"` message, or a `$` / glob / brace /
quote splice like `core.hooks''Path` in a git / gh word, is refused outright). A committing
command may hold ONE plain `git commit …` and, besides it, ONLY: a literal `cd <dir> &&` /
`pushd <dir> &&`, a pathspec-less `git add -A &&` directly before the commit, and `true`.
Anything else (`git status` / `diff` / `log` / `show`, `bash -c`, `eval`, aliases, functions,
`{ …; }`, subshells, if/for/while, pipes, xargs, source, `cargo fmt --all && git commit`) is
refused, backstop or not — run each step as its own command. The commit (and the `git add -A`)
must be plain: no git global option between `git` and `commit` (`-c`, `-C`, `--git-dir`,
`--exec-path`, `--config-env`, `-p`, …) and no `VAR=` / `env` prefix except
`RALPH_GATE_BYPASS=` (`rtk` / `rtk proxy` are fine). Every committing command, lone or compound,
also passes a runtime check: the effective git config may not set `core.hooksPath`,
`core.fsmonitor` as a program path (booleans are fine), `diff.external`, `diff.<x>.textconv` / `.command` or
`filter.<x>.clean` / `.smudge` / `.process` (the stock git-lfs driver is accepted), and unless
the commit passes `-n` an existing `hooks/pre-commit` must be the template — "remove it, or run
`python3 tools/ralph_gate.py install-git-hooks --force`" (the installer swaps the hook entry
atomically, LF-only, and never writes through a symlink / hard link; without `--force` it
replaces only a regular file that already is the exact template — a custom wrapper, an older
Ralph hook or any symlink needs `--force`) (for `core.hooksPath`: `git config
--unset core.hooksPath`, then `install-git-hooks`). A lone commit (a lone `git commit -n`
is fine) is then judged by that runtime check plus the exact index check; an allowed compound
form (`git add -A && git commit …`) also needs the installed hook — byte-identical to
`tools/git-hooks/pre-commit` (`python3 tools/ralph_gate.py install-git-hooks`) — and may not
skip it (`-n` / `--no-verify`, `core.hooksPath`, `GIT_CONFIG_*`, `RALPH_GATE_MODE`). Message
values (`-m`, `-F`, `--title`, `--body`, incl. `-m "$(cat <<'EOF' … EOF)"`) are data, never
scanned as commands. Residual limits (by design; it stops careless or accidental agent commits
of unreviewed bytes, not a determined adversary who rewrites git's environment, the gate module
or the hooks in separate tool calls; the human bypass is logged): a persistent
`git config alias.X 'commit -n'` set in its own call, and an edit of the gate module, guard or
hook in its own tool call (docs/05 "Residual limits"):

- `git commit …` — the git pre-commit hook runs `check --index`: the index must be the reviewed
  snapshot (`content_tree`).
- `gh pr create …` as its **own** command — allowed only as `ok (committed reviewed tree)`: HEAD's
  tree equals the stamped `content_tree` and the stamp's `base_head` is an ancestor of HEAD. Any edit
  after the commit closes the gate again. `--head` must equal HEAD. A heredoc message/body is
  treated as plain data only if it contains none of `'` `"` `\` `` ` `` `$` `(` `)`; otherwise the
  commit / PR is refused outright (bash 3.2 may re-pair quotes around it), and so is any other
  `$(…)` / backtick / `<(…)` in a commit / PR command (write branch names etc. literally). Drop
  those characters, or write the message with the Write tool to a file outside the worktree
  and use `git commit -F <file>` / `gh pr create --body-file <file>` — the usual PR body
  (markdown links, backticks, the attribution footer) always needs `--body-file`.
- The guard follows `cd` / `pushd` / `git -C` to judge the stamp where the command runs; an
  undeterminable directory is denied.

## Step 4 — FIX

- **Bugs** (any source): fix them. Never waive a bug in this skill — the only escape is the human
  `RALPH_GATE_BYPASS`.
- **Suggestions**: fix, or `Status: waived` + `Waiver-reason:` (an honest one).
- **Nits**: optional.
- Set fixed items to `Status: fixed`. Do **not** commit or open a PR in this step.
- Fix the code, never the check: no golden re-bless, no `#[allow(clippy::disallowed_*)]`, no
  `clippy.toml`/`deny.toml`/`rust-toolchain.toml` loosening, no dropped `--locked`, no machine
  concept moved into the engine. Run `cargo fmt --all` after Rust edits, then re-stage.

**Late-pass deferral** (from pass `RALPH_GATE_DEFER_AFTER`=6): a minor / edge-case **Codex** bug or
suggestion may become `Status: deferred` + `Deferred-reason:` + `Follow-up: PR body` (or `#<issue>`),
at most `RALPH_GATE_MAX_DEFERRED`=5. Never for a primary finding. Never for a never-defer class:
determinism (f32, HashMap/HashSet, std transcendentals, `mul_add`/FMA/fast-math, RNG/seed/PCG,
threads/rayon/reduction order, `Instant`/`SystemTime`, `target-cpu`, iteration order/NaN/`total_cmp`),
goldens/snapshots/byte-identity/re-bless, the min-sep offsetter/`libm`, the oracle boundary (kerf,
lead, pierce, G-code, cut order in the engine), placement legality (overlap, collision, containment,
min_sep), `Cargo.lock`/MSRV/toolchain/`i_overlay` pin/supply chain, MPL/license, `unsafe`/FFI/abi3,
failing tests/clippy/fmt/cargo-deny, security/secrets/data loss. Never for a never-defer path:
`crates/*/src/`, the golden test/snapshots/`golden_dump`, `Cargo.toml`/`Cargo.lock`,
`rust-toolchain.toml`, `clippy.toml`, `deny.toml`, `.cargo/`, `.github/workflows/`, `.claude/hooks/`,
`.claude/settings.json`, `tools/ralph_gate.py`, `tools/git-hooks/`, `.ralph/` (the authoritative list
is `_NEVER_DEFER` / `_NEVER_DEFER_PATHS` in `tools/ralph_gate.py`; `stamp` enforces it as a
backstop — your triage is the rule). Leave `Source:` and `- Pass:` untouched; list every deferral in
the PR body.

## Step 5 — Required tests

For each `### Test N` with `Status: pending`:

1. Run the exact `Command:` (commands come from the `dev-test` skill).
2. Pass → `Status: passed`.
3. Fail → add a **bug** issue with the failure excerpt; keep the test pending.
4. Waive only with an honest reason — never a golden, clippy, fmt or determinism check.

Also run any `--tests` the user passed. Clippy goes through `rtk proxy` and only the exit code
counts (the rtk filter can hide a failure):
`rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings; echo "exit=$?"`.

Typical ironnest backpressure (pick per the dev-test table): `cargo fmt --all --check`; the clippy
line above; `cargo test --workspace --exclude ironnest-py --locked`; the golden ×3
(`cargo test -p ironnest-optimizer --test golden --locked`, same `--release`,
`cargo test -p ironnest-optimizer --features parallel --release --locked`);
`rtk proxy cargo clippy -p ironnest-optimizer --features parallel --all-targets --locked -- -D warnings`;
`cargo deny check`; `python3 -m pytest tools/tests -q` when `tools/` or `.claude/hooks/` changed; the
wheel tests only when `crates/py` changed.

## Step 6 — Max iterations

Still open after max-iter → **no stamp**. Report the leftovers. The user alone may use the emergency
bypass: `RALPH_GATE_BYPASS='reason' git commit …` (the agent hook reads that prefix from the command
text and covers only the gated segment it prefixes; the git pre-commit hook reads the environment).
Every bypass is logged to `.ralph/state/bypass.log`. Never suggest or use a bypass on your own.

## Standing rules

- **Off by default ⇒ byte-identical.** A new option, when off, leaves every golden case unchanged.
- **Moving a golden is an owner decision**, recorded in the commit/PR — never a fix for a failing test.
- **Your own edits need their own review.** After the orchestrator edits anything, the next stamp
  needs a fresh primary pass on the new fingerprint.
- **Never re-stamp an old ledger**, never edit `.ralph/state/stamp.json`, never fake a test status.
- **Green local ≠ cross-platform proof.** Only the 3-OS CI golden proves byte-identity.
- **Codex is advisory**; it does not replace the primary review, the determinism-auditor, or human
  merge review.

## Severity / policy

| Kind | Blocks stamp while open? | Waive? |
|---|---|---|
| bug (determinism / golden / oracle boundary / legality) | yes | never |
| bug (other) | yes | only the human bypass, not this skill |
| suggestion (primary or codex) | yes | yes + reason |
| nit | no | yes |
| codex bug/suggestion, pass ≥ 6, minor/edge, not never-defer | yes (unless deferred) | deferral only, max 5 |
| required test pending | yes | yes + reason (rare; never golden/clippy/fmt) |

## Env knobs

| Env | Meaning |
|---|---|
| `RALPH_GATE_MODE=hard\|soft\|off` | PreToolUse guard + git pre-commit policy (default hard) |
| `RALPH_GATE_STOP=hard\|soft\|off` | Stop hook when a turn claims "done / ready to commit" on a dirty unstamped tree |
| `RALPH_GATE_CODEX=auto\|off\|required` | Codex second opinion (default auto) |
| `RALPH_GATE_CODEX_MODEL=…` | override the auto-picked Codex model |
| `RALPH_GATE_BYPASS='<reason>'` | human emergency allow (command prefix for agent hooks; env for git pre-commit); logged |
| `RALPH_GATE_DEFER_AFTER=6` | first primary pass at which a Codex finding may be deferred |
| `RALPH_GATE_MAX_DEFERRED=5` | most deferred issues a stamp accepts |
| `CODEX_CLI=/path/to/codex` | non-PATH Codex install |

## Hooks (registered in `.claude/settings.json`)

- PreToolUse `ralph_gate_guard.py` (Bash|Edit|Write|MultiEdit|NotebookEdit): denies `git commit` /
  `gh pr create` without a valid stamp (quote/heredoc-aware, follows `rtk` prefixes, fails closed
  on shell indirection) or with an index that is not exactly the reviewed snapshot, and denies any
  write to `.ralph/state/{stamp.json, codex_*, CODEX_REVIEW.json, bypass.log}`.
  `python3 tools/ralph_gate.py writes-stamp '<cmd>'` shows whether a shell command would be treated
  as a forgery; through the Bash tool it works only as the WHOLE command (the guard exempts exactly
  that probe and `is-gated`) — a compound probe is judged like any other command, so run those
  from a terminal.
- Stop `ralph_gate_stop.py`: blocks a "done / ready to commit" stop on a dirty unstamped tree.
- Git: `python3 tools/ralph_gate.py install-git-hooks` → `.git/hooks/pre-commit` (`check --index`;
  covers any agent or terminal, but not `gh pr create`).

## Final report

```
Ralph gate — pass N / max M
Fingerprint: <short>
Primary open: bugs=X suggestions=Y
Codex: ok|skipped|failed (issues_added=A tests_added=B)
Required tests: pending=P passed=Q
Backpressure: <cmds actually run>
Deferred: <n, listed for the PR body>
Gate: OPEN|CLOSED
Stamp: <path or none>
```
