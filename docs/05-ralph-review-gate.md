# 05 – Ralph review / fix gate (pre-commit + pre-PR)

**Status:** 🟢 ported (dev tooling, 2026-12) from the consumer's gate
(`drawing_and_gcode` docs/105, Wave-3) with ironnest policy and the hardening listed at
the end of this doc. **Scope:** agent-driven review → **Codex second opinion** → fix →
required tests → re-review, with hard gates before `git commit` / `gh pr create` (agent
PreToolUse guard, Stop cue, git pre-commit). It is **not** the determinism proof — the
cross-platform CI golden is (see "What this is NOT").

## Why

Opening a GitHub PR just to get review feedback is slow and noisy. We want **local**
agent reviewers that force issues to be fixed *before* a commit or PR exists — adapted
from the [Ralph playbook](https://claytonfarr.github.io/ralph-playbook/) (Geoff Huntley /
Clayton Farr):

| Ralph idea | Our adaptation |
|---|---|
| Fresh context each iteration | Fresh **read-only reviewer** subagent every pass (no implementer bias) |
| File-based shared state | `.ralph/state/` (fingerprint, issues, stamp) |
| Backpressure | cargo fmt / clippy / tests / golden / deny (`dev-test` skill) + issue clearance |
| Inner loop until pass | `/ralph-gate` skill: review → fix → re-review ≤ N |
| Outer dumb loop | Agent skill orchestrator (not a YOLO bash loop that auto-commits) |
| Human sits **on** the loop | Owner can waive non-invariant suggestions with reasons; invariants never waive |
| Escape hatch | `RALPH_GATE_BYPASS=<reason>` (loud, logged); `RALPH_GATE_MODE=off\|soft\|hard` |

We intentionally **do not** adopt Ralph's auto-`git commit` / auto-push /
`--dangerously-skip-permissions` loop. Commits stay human/agent-gated; the gate only
**blocks** them until the loop is clean.

## Components

| Path | Role |
|---|---|
| `tools/ralph_gate.py` | Fingerprint · status · stamp · **codex-review** · install-git-hooks · parsers · gating + anti-forgery helpers (stdlib-only, system `python3` ≥ 3.10) |
| `.claude/hooks/ralph_gate_guard.py` | PreToolUse (`Bash\|Edit\|Write\|MultiEdit\|NotebookEdit`): deny `git commit` / `gh pr create` without a valid stamp; deny direct writes to gate state |
| `.claude/hooks/ralph_gate_stop.py` | Stop: block a "ready to commit / all done" turn on a dirty, unstamped tree |
| `tools/git-hooks/pre-commit` | Native git pre-commit (`check --index`), installed by the CLI |
| `.claude/skills/ralph-gate/SKILL.md` | Agent orchestrator (the loop); `.claude/commands/ralph-gate.md` is the `/ralph-gate` pointer |
| `.claude/agents/ralph-reviewer.md` | The read-only primary reviewer |
| `.ralph/PROMPT_review.md` | Primary reviewer orientation (+ required-test vocabulary) |
| `.ralph/PROMPT_fix.md` | Fix-pass orientation |
| `.ralph/PROMPT_codex.md` | Codex second-opinion prompt |
| `.ralph/codex_review_schema.json` | Structured Codex output schema |
| `.ralph/state/*` | Runtime only (gitignored): `ISSUES.md`, `stamp.json`, `codex_*`, `bypass.log` |
| `tools/tests/test_ralph_gate.py` | Gate test suite (`python3 -m pytest tools/tests -q`) |

## Codex second opinion (default on)

Uses the local **Codex CLI** subscription:

```bash
python3 tools/ralph_gate.py codex-review
# → codex exec --skip-git-repo-check --sandbox read-only --ephemeral -C <root>
#     --output-schema .ralph/codex_review_schema.json -o .ralph/state/codex_lastmsg.txt
#     --json [-m <model>] -        (prompt = PROMPT_codex.md + context, on stdin)
```

- Read-only sandbox: Codex **cannot run cargo** (a build writes `target/`), so the prompt
  tells it to read the code only, and never to recommend `cargo insta accept`/`review`.
- Merges findings into `.ralph/state/ISSUES.md` with `Source: codex`, and
  `required_tests` into `## Required tests`.
- Writes `.ralph/state/codex_meta.json` **including the fingerprint it reviewed**; the
  stamp records the Codex result as `fresh` only when that fingerprint is the stamped tree.
- Soft-skips if the CLI / auth is missing (`RALPH_GATE_CODEX=auto`; auth =
  `$OPENAI_API_KEY` or `$CODEX_HOME/auth.json`, default `~/.codex`).
- Deletes any leftover `codex_lastmsg.txt` before running, so a failed run never passes
  off the previous review as `ok`.
- **Model auto-pick:** unless overridden, reads `codex debug models` and passes the
  top-ranked listed model (lowest `priority`); if the catalog can't be read, passes no
  `-m` (the CLI's configured default) rather than a hard-coded name that rots.
- From primary pass 6 on, appends a **late-pass severity bar** (improbable edge cases →
  nit) while every ironnest invariant class stays **bug**.

| Env | Effect |
|---|---|
| `RALPH_GATE_CODEX=auto` | Run when available (default) |
| `RALPH_GATE_CODEX=off` | Skip |
| `RALPH_GATE_CODEX=required` | Stamp refused without a successful Codex run **of this exact tree** (re-run `codex-review` after the last fix) |
| `RALPH_GATE_CODEX_MODEL=…` | Override the auto-picked model |
| `CODEX_CLI=/path`, `CODEX_HOME=…` | Non-PATH binary / non-default config home |
| `RALPH_GATE_DEFER_AFTER=6` | First primary pass at which a Codex finding may be deferred |
| `RALPH_GATE_MAX_DEFERRED=5` | Most deferred issues a stamp accepts |

Codex is **advisory**: it never edits, never stamps, and its findings still need
fix / waive by the orchestrator.

## Acceptance-driven required tests

`ISSUES.md` includes:

```markdown
## Required tests
### Test 1
- Command: `cargo test -p ironnest-optimizer --test golden --locked`
- Why: the change touches the placement path
- Status: pending|passed|waived
- Waiver-reason: <one honest sentence, required when waived>
```

`stamp` refuses while any required test is `pending`, while a waived test has no
`Waiver-reason`, and on a malformed test block (a `###` heading in the section that is not
`### Test <id>`, or a missing / empty `Command:`) — each malformed block counts as pending
(fail closed). The vocabulary (the `ci.yml` checks plus local-only extras):
`cargo fmt --all --check`;
`rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings`
(rtk's filter can hide clippy failures — gate checks use `rtk proxy` and only the exit
code counts); `cargo clippy -p ironnest-optimizer --features parallel --all-targets --locked -- -D warnings`;
`cargo test --workspace --exclude ironnest-py --locked`;
`cargo test -p ironnest-optimizer --test golden --locked` (+ `--release`, +
`--features parallel --release`); `cargo deny check`; `python3 -m pytest tools/tests -q`
when `tools/` or `.claude/hooks/` change; the wheel tests only when `crates/py` changed
(`uv venv -p 3.13 && uvx maturin develop --uv --release -m crates/py/Cargo.toml`, then
`uv pip install pytest && .venv/bin/python -m pytest crates/py/tests -q`).

## Fingerprint

A SHA-256 (`ralph-fp-v3`) of **HEAD plus the working-tree delta vs HEAD**:

0. the HEAD commit id (the same diff on another commit is another review);
1. `git diff --no-ext-diff --no-textconv --binary --full-index HEAD`, hashed as **raw
   bytes** (staged + unstaged tracked; the empty tree while HEAD is unborn);
2. untracked, non-ignored files (content; a symlink by its target), excluding
   `.ralph/state/**`, `.claude/settings.local.json` (per-machine permission grants),
   `.git/`, and any path component in `target`, `__pycache__`,
   `.pytest_cache`, `.ruff_cache`, `.venv`, `.maturin`.

Pending insta files (`*.snap.new`, `*.pending-snap`) are **not** excluded: unaccepted
golden drift must invalidate a stamp. Changing any source after a clean stamp invalidates
the gate; writing the stamp itself does not (state dir excluded).

**Stage everything before the final pass.** Staging moves a file from the untracked part
into `git diff HEAD`, which changes the fingerprint. `git add` the full change set
*before* the final review/stamp, then confirm `python3 tools/ralph_gate.py status`.

### Committed-tree acceptance (`content_tree`)

The stamp records `content_tree`: the git tree id of the reviewed snapshot, built through
a temporary `GIT_INDEX_FILE` (the real index is never touched; every update is checked,
literal pathspecs). After you commit exactly that snapshot the worktree is clean and
`HEAD^{tree}` equals `content_tree`, so the follow-up `gh pr create` stays allowed
(`status` → `ok (committed reviewed tree)`). The stamp also records `base_head`; the
committed path requires `base_head` to be an ancestor of HEAD (or HEAD an amend of it).
A clean tree with no `content_tree` fails closed.

**The index is the commit.** `check --index` (what the pre-commit hook runs) also requires
the index tree — normalized like `content_tree`, gate-state paths ignored,
`GIT_INDEX_FILE` honoured so `git commit -a` / `git commit <path>` are covered — to equal
`content_tree`. Staged changes under an excluded path block. `tree_has_changes` counts the
index too (a change staged and then removed from the worktree is a change), so such a tree is
never mistaken for the committed reviewed tree.

## Stamp

`.ralph/state/stamp.json` (schema v1; written only by `tools/ralph_gate.py stamp`):

```json
{
  "version": 1,
  "fingerprint": "<64 hex>",
  "content_tree": "<git tree id of the reviewed snapshot>",
  "base_head": "<HEAD at stamp time, or null if unborn>",
  "created_at": "2026-12-16T12:00:00+00:00",
  "iterations": 2,
  "open_bugs": 0, "open_suggestions": 0, "open_nits": 1,
  "waived": [{"id": "3", "severity": "nit", "reason": "style-only"}],
  "deferred": [{"id": "4", "severity": "suggestion", "reason": "…", "follow_up": "PR body"}],
  "backpressure": ["cargo test -p ironnest-optimizer --test golden --locked"],
  "required_tests_pending": 0,
  "golden_change": null, "golden_paths": [],
  "codex_second_opinion": {"fingerprint": "<64 hex>", "ok": true, "fresh": true, "ok_reported": true, "model": "…"},
  "summary": "Clean after fixing X"
}
```

A stamp is **valid** only when the fingerprint matches while uncommitted work remains
(and `base_head == HEAD`), **or** the worktree is clean and `content_tree == HEAD^{tree}`
with the reviewed history; and `open_bugs == 0 && open_suggestions == 0`.

**Stamp preconditions** (`stamp` exits 2 otherwise):

- `ISSUES.md` exists, records `- Pass: N` (N ≥ 1), and its `- Fingerprint:` is the current tree;
- every `### Issue` heading parses (an unparseable one is an open bug — fail closed);
- no open bug or suggestion; no waived **bug**; every waiver has a `Waiver-reason`;
- every deferral meets the late-pass rules below;
- no open / deferred **nit** names a concrete determinism / golden hazard (`_NIT_HAZARD`:
  HashMap/HashSet, f32, mul_add, std sin/cos/tan/atan2/sin_cos/powf/hypot/exp/ln,
  rayon/par_iter, thread::spawn/scope, Instant/SystemTime, rand/getrandom/unseeded,
  target-cpu, insta accept / accepting or re-blessing a golden/snapshot) unless it is
  `fixed` or waived with a reason;
- **golden change:** if the change touches `**/snapshots/*.snap(.new)`, `*.pending-snap`
  or `crates/optimizer/tests/golden.rs`, the ISSUES.md header needs
  `- Golden-change: <who decided + why>` (moving a golden is an owner decision); the
  changed-path query runs with `--no-renames` (worktree and index), so renaming a protected
  snapshot / `golden.rs` to an ordinary name still reports the protected source;
- no required test pending, waived without a reason, or malformed; the reviewed snapshot
  could be built;
- `RALPH_GATE_CODEX=required` ⇒ a fresh Codex result (meta fingerprint == tree, and the meta
  records Codex's finding keys). `--codex-ok 1` is self-attested and is never fresh.
- a fresh Codex result's findings (keyed by full normalized description + file) and required
  tests are all present in ISSUES.md — `codex-review --no-merge` records them too, so an
  unmerged Codex bug blocks the stamp until it is merged and resolved.

## Severity policy

| Severity | Must address before stamp? | May waive? |
|---|---|---|
| **bug** (invariant / gate bypass / test fail / regression) | **Yes — fix** | **Never** (the gate refuses a waived bug; the owner's only path is the logged `RALPH_GATE_BYPASS`) |
| **suggestion** | Yes — fix **or** waive with reason | Yes, with reason in `ISSUES.md` + stamp `waived` |
| **nit** | No — unless it names a concrete hazard (above) | Yes (with a reason when it names a hazard) |
| **bug/suggestion, Codex, pass ≥ 6** | Fix, or `deferred` (rules below) | Deferral only, capped at 5 |

**Invariants (always bug):** any determinism hazard (f32 vs `Scalar = f64`; std
HashMap/HashSet where order reaches placement; std transcendentals instead of `libm`;
mul_add/FMA/fast-math/`target-cpu=native`; any RNG but the vendored seeded PCG64;
`Instant`/`SystemTime` on a placement path; non-constant `time_stamp`; threads inside a
single placement search — the sole exception is `nest_multistart`'s `parallel` feature);
a golden moved without a stated owner decision; an oracle-boundary leak (kerf, leads,
pierces, cut sequencing, G-code or machine numbers in the engine); placement legality
(overlap, containment, holes/keep-out, min_sep); an MPL header removed; `unsafe` without
a `SAFETY` comment; a `Cargo.lock`/dependency change violating `deny.toml`, an implicit
toolchain/MSRV bump, or `i_overlay` off its `=7.0.2` pin / integer-only API.

**Standing rules.** *Off by default ⇒ byte-identical; moving a golden is an owner
decision.* *Your own edits need their own review; never re-stamp an old clean ledger.*

### Late-pass deferral

From primary pass 6 on (`RALPH_GATE_DEFER_AFTER`), an open **Codex** bug or suggestion
that is minor or an edge case may be `Status: deferred`, with `Deferred-reason:` and
`Follow-up:` (exactly `PR body` or `#<issue>`). The stamp (and `parse-issues`, exit 1)
refuses a deferral when: the pass is < 6; the source is not Codex; the reason is missing
or the follow-up malformed; more than 5 are deferred; the `File:` is a **never-defer
path**; or the block (minus Status/Deferred-reason/Follow-up/Waiver-reason lines) names a
**never-defer class**:

- generic: security, secrets/credentials/API keys/passwords/`.env`, injection, privilege,
  bypass, token leaks, data loss/corruption, failing tests, clippy/lint/rustfmt/cargo
  deny/MSRV/`-D warnings`;
- determinism: determinism/reproducibility/byte-identical/cross-platform, HashMap/HashSet,
  f32, mul_add, FMA, fast-math, target-cpu, sin/cos/tan/atan2/sin_cos/powf/exp/ln/hypot,
  libm, transcendental, trig/trigonometry, rayon, par_iter, std::thread, thread::scope/
  spawn, reduction order, Instant, SystemTime, wall-clock, time_stamp, RNG/rand/getrandom/
  PRNG/PCG, unseeded, iteration order, total_cmp, NaN;
- goldens: golden, known-good, snapshot, `.snap`, insta, re-bless, golden_dump;
- oracle boundary (leak detectors only): kerf, pierce, lead-in/out, G-code, CNC, cut
  order/sequence, torch, plasma;
- placement legality: overlap, collision, penetration, min_sep, containment, out of
  bounds/container, keep-out;
- supply chain: Cargo.lock, supply chain, SBOM, license, MPL, copyright, i_overlay,
  rust-toolchain; unsafe, undefined behaviour, FFI, abi3, panics across FFI/Python.

Never-defer paths (substring of the lowercased `File:`; `\` normalized): `crates/geo/src/`,
`crates/cde/src/`, `crates/optimizer/src/`, `crates/ironnest/src/`, `crates/py/src/`,
`crates/optimizer/tests/golden.rs`, `crates/optimizer/tests/snapshots/`, `/snapshots/`,
`.snap`, `golden`, `cargo.toml`, `cargo.lock`, `rust-toolchain.toml`, `clippy.toml`,
`deny.toml`, `.cargo/`, `.github/workflows/`, `license`, `.claude/hooks/`,
`.claude/settings.json`, `tools/ralph_gate.py`, `tools/git-hooks/`, `.ralph/`. In
practice only docs, examples, non-golden tests, the wheel's Python tests, README and
`.claude/agents|skills` stay deferrable — near-zero deferral is intended for an engine
whose product is determinism.

The keyword guard is a **backstop, not a classifier**: the orchestrator's triage is the
primary rule. The lists live in `tools/ralph_gate.py` (`_NEVER_DEFER`, `_NIT_HAZARD`,
`_NEVER_DEFER_PATHS`, `late_pass_codex_note`).

## Loop (skill)

```
/ralph-gate [--max-iter N] [--tests CMD] [--skip-codex]

1. status / fingerprint (stage the whole change set first)
2. PRIMARY review — fresh read-only subagent → ISSUES.md (+ Required tests)
3. CODEX second opinion — python3 tools/ralph_gate.py codex-review (merge)
4. If open bugs/suggestions == 0 and required tests all passed → stamp → done
5. FIX pass — address open items; run pending required tests
6. Loop to 2 on the NEW fingerprint until clean or max-iter
7. On max-iter with remaining issues → FAIL (no stamp); report leftovers
```

## Hook behavior

### PreToolUse guard

**Gated commands** (`python3 tools/ralph_gate.py is-gated '<cmd>'`): `git commit` (any
form, incl. `git-commit` / `/usr/lib/git-core/git-commit`, `git commit-tree`, and an
inline `git -c alias.X=commit X`), `gh pr create …`, and `gh api` opening a PR
(`POST repos/{o}/{r}/pulls`, implicit POST via `-f/-F`, GraphQL `createPullRequest`).
Detection is quote-, heredoc- and comment-aware; real invocations hidden in `$(…)`,
backticks, groups, `$'…'`, `bash -c`, wrappers (`sudo`/`env`/`time`/`timeout`/`nice`/…),
`rtk` / `rtk proxy`, reserved words, or arg runners (`xargs`, `find -exec`, `parallel`,
`watch`, `uv`/`uvx`, `cargo`, `nix`, `direnv`) are gated. An unparsable command falls back
to a fail-closed regex. A config alias (`git ci`) is not visible to the parser — the git
pre-commit hook backstops it (but not `commit-tree` or `--no-verify`); an inline alias
next to a commit is refused by the allowlist below. Before any commit
the guard also checks the INDEX exactly: its tree must equal the stamp's `content_tree`
(`index_matches_stamp`), and with the reviewed tree already committed nothing may be staged
(`index_equals_head`), so a `--no-verify` commit of a swapped or extra-staged index is refused
by the guard itself. A pathspec-less `git add -A` / `--all` / `:/` joined by `&&` directly
before the commit (or `git commit -a`) is judged by restaging a COPY of the index
(`restaged_index_matches_stamp`); any other index change in the same command before or
between commits (`git add <path>`, `git update-index`, `git add -A; git commit`, …) and any
`GIT_INDEX_FILE` / `GIT_DIR` / `.git/index` mention is refused — stage in its own command.

**Compound commits are ALLOWLISTED, not denylisted.** The guard can only judge the index
*before* the command runs; an earlier segment (`sed -i … && git commit -a`, `git config
include.path …`, `cat … >> .git/config`, a write to `.git/$h/pre-commit`) or a nested shell /
`eval` / alias / function changes what is committed — or switches the hook off — after the
guard looked. Nine review passes showed that a list of "bad" shell text never converges (shell
expansion builds `-n` / `core.hooksPath` out of `$f`, `${f:-n}`, `-{n,n}`, `$'n'` or
`core.hooks''Path`), so the rule is now stated positively:

- **Every gated command must be maskable.** The masker (`_mask_message_data`) replaces message
  values (below) and requires everything else to be literal words. A `$(…)`, backtick, `<(…)`,
  `${…}`, `$'…'` or heredoc anywhere (except the plain `-m "$(cat <<'EOF' … EOF)"` message
  form), or a `$`, glob, brace or mid-word quote splice (`core.hooks''Path`, `-""n`, `-\n`)
  inside a git / gh word, makes the whole command **refused outright** — commit or PR,
  backstop or not. (A whole quoted word, or an unquoted `key=` / `--opt=` followed by one
  whole quoted value, is not a splice.)
- **One plain `git commit`, plus only these steps.** A committing command may contain exactly
  ONE top-level `git commit …` and, besides it, ONLY:
  - a literal `cd <dir>` / `pushd <dir>` joined by `&&` (no `$`, no glob, no redirect);
  - `git add -A`, `git add --all` or `git add :/` with no pathspec, joined by `&&` directly
    before the commit;
  - `true`.

  Any other step, before or after the commit, is refused with "run each step as its own
  command" — even with the backstop installed. So `git status` / `git diff` / `git log` /
  `git show` (since pass 10: they run `core.fsmonitor`, `diff.external`, textconv and filter
  programs before the commit), `bash -c`, `eval`, aliases (inline or config), functions,
  `{ …; }`, subshells, `if` / `for` / `while`, pipes, `&`, `xargs`, `source`, `git config`,
  `commit-tree`, `cargo fmt --all && git commit …` and every other program are always refused
  when the command commits. Joining steps by `;` / `||` / `&&` is allowed between the listed
  steps; `|`, `&`, `(`, `)` are not.
- **The commit (and the `git add -A`) must be plain.** `git commit …` with NO git global
  option between `git` and `commit` (`-c`, `--config-env`, `--exec-path`, `--git-dir`,
  `--work-tree`, `--namespace`, `-C`, `--bare`, `-p` / `--paginate`, `--no-replace-objects`,
  anything else) and NO environment prefix — no `VAR=…` except `RALPH_GATE_BYPASS=…`, no
  `env`. Only `rtk` / `rtk proxy` may precede `git`. `git -c core.hooksPath=<dir> commit`,
  `git -c core.fsmonitor=<prog> commit` and `GIT_EDITOR=<prog> git commit -e` would each run
  a program the guard never saw. To commit elsewhere use `cd /abs/repo && git commit …`.
- **Runtime check (every committing command, lone or compound).** git runs programs during a
  commit that an *earlier* tool call may have planted (`cp evil .git/hooks/pre-commit`,
  `git config core.hooksPath …`, `git config core.fsmonitor …`). So in each target checkout,
  before any other git runs there, the guard reads — with `git -c core.fsmonitor=false`
  `config --get-regexp` and `rev-parse --git-path hooks/pre-commit` only, never a status or
  diff that could start a driver — and refuses when:
  - the effective config (all scopes, includes followed) sets `core.hooksPath`,
    `core.fsmonitor` set to a program path (a boolean — false, or true / yes / on / 1 for git's
    built-in daemon, which runs no user program — is fine), `diff.external`, any `diff.<x>.textconv`
    / `diff.<x>.command`, or any `filter.<x>.clean` / `.smudge` / `.process` — except the
    stock `git lfs install` driver (`git-lfs clean -- %f`, `git-lfs smudge -- %f`,
    `git-lfs filter-process`), which a global config commonly carries. This applies even to a
    lone `git commit -n` (fsmonitor and filters still run without the hook);
  - unless the commit passes `-n` / `--no-verify`, `hooks/pre-commit` exists but is not the
    executable Ralph template, byte for byte (the commit would run it).

  The deny names the key or file and says "remove it, or run `python3 tools/ralph_gate.py
  install-git-hooks --force`" (for `core.hooksPath`: `git config --unset core.hooksPath`, then
  `install-git-hooks`).
- **A lone commit** — the plain `git commit …`, optionally after literal `cd <dir> &&` steps
  — is judged by the runtime check plus the exact index checks above; it needs no backstop.
  A lone `git commit -n -m …` is fine: nothing in the command can change the index first, and
  the runtime check has ruled out config that runs programs during the commit.
- **Any other allowed form** (`git add -A && git commit -m …`, `true && git commit …`)
  additionally needs (i) the Ralph pre-commit installed where
  git runs it — `git rev-parse --git-path hooks/pre-commit` is executable and its bytes
  **equal** this checkout's `tools/git-hooks/pre-commit` (verbatim, or exactly as
  `install-git-hooks` writes it); a hook that merely contains the `check --index` line is not
  the backstop — and (ii) no visible skip in the masked command or its dequoted words (`-n` /
  `--no-verify`, `core.hooksPath`, `GIT_CONFIG_*`, `--config-env`, `RALPH_GATE_MODE`, the hook
  or gate module), a second layer behind the allowlist. The commit's own redirects must be
  inert (`/dev/null` or an fd). The exact index checks still run on top.
- So `git add -A && git commit -m …` works only with the backstop installed and without `-n`.
  The documented flow needs neither: run `git add -A` as its own command, then a plain
  `git commit -m …` (or `-m "$(cat <<'EOF' … EOF)"`, or `-F <file>`); or install the backstop
  with `python3 tools/ralph_gate.py install-git-hooks`.
- **Message values are data.** The values of `git commit` message options (`-m`/`--message`,
  `-F`/`--file`, `-C`, `-c`, `--fixup`, `--squash`, `--trailer`, `--author`) and of
  `gh pr create` `--title`/`-t`, `--body`/`-b`, `--body-file`/`-F` are never scanned as
  commands, and `-m "$(cat <<'EOF' … EOF)"` (a quoted-delimiter heredoc fed only to `cat`, as
  the option's whole value) counts as literal message data — such a commit is still a simple
  commit. The heredoc must end at its only terminator line: bash stops at the FIRST line equal to
  the delimiter (tab-indented too, for `<<-`), so a body containing such a line is not data — the
  lines after it would run as commands — and masking gives up (fail-closed). The body must also
  contain none of `'` `"` `\` `` ` `` `$` `(` `)`: bash (unlike zsh/dash) can end the `$(` or the
  heredoc early on them — bash 3.2's comsub pre-scan honours quotes, `\`-newline and parens, and
  bash 5 ends at a line like `EOF)`. Because bash 3.2 can then re-pair the quotes of the whole
  rest of the command, no reading of the raw text is trustworthy, so a `$(cat <<…)` message or
  body that cannot be masked (one of these characters, or an early terminator line) is
  **refused outright**, commit or PR, backstop or not. Write it without them, or put it in a
  file outside the worktree (Write tool) and use `git commit -F <file>` /
  `gh pr create --body-file <file>`. The same refusal applies to **any other** `$(…)`, backtick
  or `<(…)` / `>(…)` in a commit / PR command (e.g. `--head "$(git branch --show-current)"`):
  its body runs as commands, where a nested `git commit -n` would hide from the guard's lexer —
  name things literally instead. An unquoted `$var` / glob / brace in a git / gh word, or an
  abbreviated value option, makes the command unmaskable and it is refused (fail-closed). A lone
  `gh pr create …` never needs the backstop; a `gh pr create` in a command that also commits is
  not on the allowlist and is refused. Interpreter
  code (`python3 - <<'EOF'`) whose text mentions commits is still treated as a commit
  (deliberately): create such files with the Write tool.

**Residual limits (by design).** Threat model, plainly: the gate stops **careless or
accidental** agent commits of unreviewed bytes. It does **not** stop a determined adversary
who rewrites git's environment (a PATH-shadowing `git`, `~/.gitconfig`, a system config, an
`includeIf` target, hooks other than pre-commit), the gate module, the guard or the hooks in
separate tool calls before a later commit — anything with shell access can do that. The human
bypass (`RALPH_GATE_BYPASS='reason'`) is always logged to `.ralph/state/bypass.log`. Known
gaps within that model: a persistent `git config alias.X 'commit -n'` (set in its own tool
call) is invisible to the guard's parser, so `git X` commits with no check at all; and an edit
of the gate module or guard in its own tool call changes the checks themselves (a rewritten
or copied-over hook no longer matches the template, so the runtime check refuses commits that
would run it). The fresh review of the next diff (which includes any such edit) is the
backstop for these.

**Anti-forgery.** The guard also denies a direct Edit/Write to protected gate state
(`is_protected_state_path`: `.ralph/state/{stamp.json, codex_meta.json, CODEX_REVIEW.json,
codex_lastmsg.txt, bypass.log}`) and shell commands that write it
(`command_writes_stamp` / `writes-stamp` CLI: redirects, `tee`, `cp`/`mv`/`install`/`ln`/
`rsync`/`dd`, in-place `sed`/`awk`/editors, interpreter `-c`/heredoc code naming the file).
`ISSUES.md` stays editable. Reads and `rm` pass. It is a backstop against casual forgery,
not a sandbox, and it fails closed — a heredoc or `python3 -c` whose text names
`stamp.json` and looks like a write is denied even when harmless (create such files with
Write/Edit). The `writes-stamp '<cmd>'` / `is-gated '<cmd>'` probes pass through the agent
Bash tool only as the whole command; run compound probes from a terminal.

**PRs need the committed snapshot.** `gh pr create` is allowed only on the committed path
(`ok (committed reviewed tree)`). An explicit `--head` must name this checkout's HEAD
branch and every remote's branch of that name must already be the reviewed commit; a PR
via `gh api` is always denied (its head cannot be verified) — use `gh pr create`.

**Where the stamp is checked.** Each gated segment is judged in the checkout it runs in
(literal `cd`/`pushd` over unbroken `&&`, `git -C <dir>`); an undeterminable directory
denies. A target that is not a checkout of a repository the session runs in is denied
**before any git runs there** (no foreign `core.fsmonitor` / filter execution). Gate
queries pass `-c core.fsmonitor=false`; diffs use `--no-ext-diff --no-textconv`.

**Fail-closed on internal errors**: a broken / mid-edit `tools/ralph_gate.py` makes the
guard deny anything that loosely looks like a commit / PR, and pass everything else.

**The guard never auto-approves**: non-deny answers carry only `additionalContext` (no
`permissionDecision: "allow"`), so the normal permission flow still decides.

### Stop (done cues)

`ralph_gate_stop.py`: on a dirty tree with an invalid stamp and ship language in the last
message ("ready to commit", "all done", …) the stop is blocked (`RALPH_GATE_STOP=hard`,
default), nudged (`soft`) or ignored (`off`); a stop that already follows a block (`stop_hook_active`) is always silent, so the hook cannot loop.

### Git pre-commit

```bash
python3 tools/ralph_gate.py install-git-hooks   # --force replaces anything but the exact template
```

Installs into `git rev-parse --git-path hooks` (linked worktrees' common dir), so terminal
commits hit the same `check --index`. `core.hooksPath` is **unsupported**: the guard refuses
every commit while it is set, and `install-git-hooks` refuses to install with it set
(`git config --unset core.hooksPath`, then re-run).

| `RALPH_GATE_MODE` | Behavior |
|---|---|
| `hard` (default) | Deny gated command / pre-commit if stamp invalid |
| `soft` | Allow + loud warning |
| `off` | All Ralph gates no-op |

| Bypass | Behavior |
|---|---|
| `RALPH_GATE_BYPASS=<reason> git commit …` (command prefix) | The guard reads the prefix from the command text; it covers only the gated segment it prefixes. Last assignment wins; `=0/false/no`, `env -u`, `env -i` clear it |
| `RALPH_GATE_BYPASS=<reason>` in the environment | Git pre-commit and the hook's own env |

Every bypass appends one line (time, reason, operation — never the raw command) to
`.ralph/state/bypass.log`. A logging failure never turns a bypass into a block; the log
is never written through a symlinked `.ralph` / `.ralph/state`.

## What this is NOT

- Not the determinism proof: the **cross-platform CI golden** (macOS-arm64 / Win-x64 /
  linux, incl. `--features parallel`) is. Green local tests ≠ x-platform proof.
- Not a substitute for the `determinism-auditor` agent / `/rust-determinism-audit` on
  placement-path changes, nor for human merge review.
- Not an autonomous "Ralph build the product" loop; it never commits or pushes.

## Operator quick start

```bash
python3 tools/ralph_gate.py install-git-hooks     # once per clone
# After finishing a change (Claude Code):  /ralph-gate
python3 tools/ralph_gate.py status
python3 tools/ralph_gate.py codex-review          # Codex only
RALPH_GATE_BYPASS="owner: hotfix typo" git commit -m "…"   # emergency, logged
RALPH_GATE_MODE=off                               # disable for a session
```

## Tests

`tools/tests/test_ralph_gate.py` — fingerprint, gated-command parsing, bypass + log,
stamp + committed-tree acceptance, Codex merge, deferral / nit-hazard / malformed-heading
rules, anti-forgery, hook registration.

```bash
python3 -m pytest tools/tests -q
```

## Hardening vs the consumer original

Each item is a fix to `drawing_and_gcode/tools/ralph_gate.py` (Wave-3) worth upstreaming.
Numbers refer to the port survey's bug list.

1. **Codex result bound to the tree.** `codex_meta.json` records the reviewed
   `fingerprint`; `write_stamp` reads it **only from the protected state file** (`--codex-json`
   accepts no other path; a caller-supplied dict is never fresh) and marks
   the result `fresh` only when it equals the stamped tree (`ok` is rewritten to `fresh`,
   the claim kept as `ok_reported`). `RALPH_GATE_CODEX=required` refuses without a fresh
   result; `--codex-ok 1` is self-attested and never fresh. (Original: a stale meta from
   any earlier tree satisfied `required`.) The meta also records Codex's issue keys; a
   stamp refuses when one of them was deleted from ISSUES.md instead of resolved.
2. **Hazard nits block.** Open / deferred nits are scanned with the narrow `_NIT_HAZARD`
   regex and block the stamp unless fixed or waived with a reason. (Original: nits were
   never scanned, so the never-defer exception depended on Codex not downgrading.)
3. **Issue headings fail closed.** `—`, `–` and `-` are accepted; any other `### Issue`
   line counts as an open bug and is reported (`malformed:`); blocks split on every
   `### Issue` line so a malformed heading cannot hide inside the previous block.
   (Original: `### Issue 1 - Severity: bug` parsed to zero issues and stamped.)
4. **`install-git-hooks` uses `git rev-parse --git-path hooks`** — writes linked
   worktrees' hook into the common dir (original wrote `.git/worktrees/<n>/hooks`, which git
   never reads). `core.hooksPath` is refused (unsupported under the guard).
5. **Gating holes closed:** `git-commit` / `git-commit-tree` argv0 (e.g.
   `/usr/lib/git-core/git-commit`), `git commit-tree`, inline `git -c alias.X=…commit…`,
   `gh api` PR creation (explicit or implicit POST to `…/pulls`, GraphQL
   `createPullRequest`; also counted by `command_creates_pr` and always denied by
   `pr_head_problem`), and `cargo` / `nix` / `direnv` as arg runners. Config aliases
   (`git ci`) remain parser-invisible; the pre-commit hook backstops them. The guard also
   fails closed on shell indirection (`eval`, `… | sh`, here-strings / heredocs fed to a
   shell or interpreter, `$g commit` / `git $c`, `GIT_CONFIG_*` / `--config-env` aliases,
   interpreter code that runs `git commit`, argv runners such as `script` / `busybox` /
   `watch`), and before a commit requires the index tree to equal the stamp's
   `content_tree` (`index_matches_stamp`; `index_equals_head` once committed; a simulated
   restage for an exact `git add -A && git commit` / `git commit -a`), so `--no-verify`
   cannot commit a swapped or extra-staged index. Compound commits are allowlisted (one
   plain `git commit` — no git global option, no env prefix but `RALPH_GATE_BYPASS=` — plus
   a literal `cd`, `git add -A &&`, `true`); every committing command passes a runtime check
   (no `core.hooksPath` / program-path `core.fsmonitor` / `diff.external` / diff textconv or
   command / filter drivers in the effective config, and a pre-commit that would run must be
   the template); allowed compound forms additionally need the installed, byte-identical
   pre-commit backstop and may not skip it (`-n`, `core.hooksPath`, …); indirect commits are
   refused. A bypass is logged in the checkout that takes the commit, and refused for a
   checkout of a repository the session does not run in.
6. **Anti-forgery helpers** `command_writes_stamp`, `is_protected_state_path`,
   `PROTECTED_STATE_FILES` (+ `writes-stamp` CLI) for the guard's Bash and Edit/Write
   denials. (Original: nothing protected `stamp.json` from a direct write.) Also covers
   directory copies onto `.ralph/`, archive extraction, `curl -o` / `wget -O`,
   `git checkout|restore -- <state>`, variable redirect targets, and inline interpreter
   code that names `.ralph` and writes; read-only one-liners (`json.load`, `-m json.tool`)
   pass. Still a heuristic backstop, not a sandbox.
7. **Fingerprint diff in bytes mode**; `_git` decodes with `surrogateescape`. (Original
   raised `UnicodeDecodeError` on a non-UTF-8 text file in the diff — reproduced.)
8. **Codex de-dup** only against issues that are not `fixed` (a regression of a fixed
   issue is kept), by the FULL whitespace-normalized description plus the finding's file
   (a re-reported finding is escalated, never downgraded, when Codex now rates it more
   severe); required tests by exact (normalized) command equality. (Original: substring of the whole ledger, so
   `cargo test` swallowed `cargo test -p …`.) Merged fields are forced to one line, so a
   multi-line Codex description cannot inject its own `- Status: fixed`.
10. **git hardening applied consistently**: `-c core.fsmonitor=false` on the temp-index
    helper and `merge-base`; `--no-ext-diff --no-textconv` on `tree_has_changes` (now
    `--name-only -z`), the snapshot's name-status diff and `_changed_paths`.
11. **`$CODEX_HOME`** honoured for `auth.json`.
12. **No hard-coded fallback model**: an unreadable catalog passes no `-m`.
13. **Prompt via stdin** (`codex exec … -`; documented in `codex exec --help`): no 32K
    Windows command-line limit.
16. `codex-review` creates the state dir before computing its paths.
17. **`install-git-hooks` never writes through a link.** The template goes to a temp file in
    the hooks dir (chmod 0755), then `os.replace` swaps the `pre-commit` directory ENTRY, so
    a symlink or hard-link target keeps its bytes and mode. Without `--force`, only a
    regular (non-symlink) file whose bytes equal the template (LF-normalised) is replaced;
    anything else needs `--force` — a custom wrapper that also calls `ralph_gate.py`, an older
    Ralph hook, or any symlink (dangling or not). The hook is always written with LF line
    endings (a CRLF bash hook breaks under Git for Windows), and the guard accepts that
    rendering as the template. (Codex pass 13: `--force` overwrote and chmodded a shared link
    target, and a dangling symlink slipped past `exists()`. Codex pass 14: a substring
    ownership test silently overwrote custom wrapper hooks; text-mode writes made CRLF hooks.)
18. **No state outside the checkout.** `ensure_state` refuses a `.ralph` or `.ralph/state`
    that is a symlink or a Windows reparse point (`state_dir_link`, shared with
    `log_bypass`), so `ensure-state`, `stamp`, `codex-review` and `clear` exit 2 before
    writing. Every generated state file (`stamp.json`, `codex_meta.json`, `CODEX_REVIEW.json`,
    `codex_prompt.txt`, and ISSUES.md when the gate writes it: the skeleton and the Codex
    merge) is written atomically (temp file in the state dir + `os.replace`), so an existing
    symlink or hard link there is replaced, never truncated through. `codex_lastmsg.txt` is
    unlinked before Codex runs (the link itself goes, never its target); `bypass.log` keeps
    its append-only, link-refusing open. (Codex pass 13.)
19. **Caller flags never override a current Codex meta.** Whether the protected
    `codex_meta.json` is current (its fingerprint equals the tree's) is decided from that
    file alone; when it is, its `issue_keys` / `test_keys` are ALWAYS enforced against
    ISSUES.md and it is what the stamp records, whatever `--codex-ok` / `--codex-skipped` /
    `--codex-error` say. Those flags only describe a run when no current meta exists, and
    are never fresh. (Codex pass 13: in auto mode `codex-review --no-merge` followed by
    `stamp --codex-ok 0 --codex-skipped x` stamped past an outstanding Codex bug.)
20. **A new review clears the stamp.** `codex-review` removes any existing `stamp.json`
    before it runs (merged or `--no-merge`), so the next commit needs a fresh stamp over the
    updated ledger. (Codex pass 17: a stamp survived a later review of the same tree that
    reported a bug, and `check --index` still allowed the commit.)
21. **Codex severity is bound too.** `codex_meta.json` records each finding's reported
    severity (`issue_severities`); `stamp` refuses while the matching ledger entry is of
    lower severity. (Codex pass 18: with `--no-merge`, an older waived suggestion with the
    same text stood in for the same finding re-reported as a bug.) Matching is by the exact
    finding key (description + file), never a same-text entry in another file; duplicates
    within one Codex payload are merged at their highest severity, and an unknown severity
    counts as a bug in both the ledger merge and the meta (pass 19).

New policy (ironnest-specific, also upstreamable in spirit): the **`- Golden-change:`**
requirement when a snapshot / golden test changes; `.claude/settings.local.json`,
`target`, `.maturin` excluded from the fingerprint (the consumer's `.claude/.last_*`
exclusion is dropped — nothing here writes it, so it is reviewed like any file); `repo_root` falls back to a
`[workspace]` `Cargo.toml` / `AGENTS.md` / `CLAUDE.md`; `stop_mode()` helper.

Not changed (documented residual risk): #9 (the fingerprint's tracked diff is not filtered
by the exclusion list while the snapshot is — the index check blocks staged excluded
paths, so impact is low); #14 (the never-defer path check reads only the single `File:`
field — the text regex backstops it); #15 (the bypass-log operation label is cosmetic).
Dropped: the Antigravity / Grok adapters (ironnest is Claude Code + Codex only;
`trusted_commons` still reads an inert `workspacePaths`).
