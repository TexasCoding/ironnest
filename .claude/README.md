# `.claude/` — how this repo keeps agents deterministic and honest

Every layer here serves the two prime directives in [`../AGENTS.md`](../AGENTS.md): **byte-identical
placements on every platform**, and **a pure placement oracle** (no machine concepts in the engine).
All of it is committed so every session gets the same behaviour.

## Layers

| File | Layer | Loads | Does |
|---|---|---|---|
| `../AGENTS.md` | Always-on facts + rules (canonical, agent-neutral, < 20 KB) | Every session, every agent | Identity, status, prime directives, determinism rules, fork, crate split, build/dev, Ralph gate summary, agent config map |
| `../CLAUDE.md` | Claude-only wiring | Every Claude Code session | `@AGENTS.md` + a `# Claude Code` section (mechanical layer, hooks, subagents, skills). Never a copy of shared rules. No `.claude/CLAUDE.md` |
| `../clippy.toml` + `[workspace.lints]` | Mechanical determinism layer | Every `cargo clippy` | The determinism rules as banned types/methods; `-D warnings` makes them errors |
| `../rust-toolchain.toml` | Pinned compiler | Every cargo command (rustup) | rustc 1.96.0 + components |
| `settings.json` | Permissions, env, hooks, plugins | Every session | cargo/git/rg allowlist, `CARGO_TERM_COLOR=never`, the hooks below, `rust-analyzer-lsp` |
| `settings.local.json` | Per-user overrides | Every session | Gitignored; never commit |
| `skills/rust-determinism-audit/` | On-demand procedure | `/rust-determinism-audit` or auto | Fast hazard grep + clippy gate |
| `skills/ralph-gate/` | On-demand procedure | `/ralph-gate` or auto before commit/PR | Review → Codex second opinion → fix → required tests → stamp ([docs/05](../docs/05-ralph-review-gate.md)) |
| `skills/dev-test/` | On-demand procedure | `/dev-test` | Changed path → smallest test set; CI mirror; golden triage |
| `skills/docs-sync/` | On-demand procedure | `/docs-sync` | Agent-contract and docs drift checklist |
| `commands/*.md` | Slash entry points | `/ralph-gate`, `/dev-test`, `/docs-sync` | Thin pointers to the matching skill |
| `agents/determinism-auditor.md` | Read-only subagent | After geo/cde/optimizer edits; before merge | Full cross-platform hazard sweep |
| `agents/rust-reviewer.md` | Read-only subagent | Code review | Fork-aware quality, idiom, MPL, public surface |
| `agents/ralph-reviewer.md` | Read-only subagent | Ralph passes | Reviews the uncommitted diff; returns `.ralph/state/ISSUES.md` text |
| `hooks/*.py` | Deterministic guardrails | See below | Gate enforcement + reminders |

Outside `.claude/`: `../tools/ralph_gate.py` (gate CLI + library), `../tools/git-hooks/pre-commit`
(installed by `python3 tools/ralph_gate.py install-git-hooks`), `../tools/tests/` (gate tests:
`python3 -m pytest tools/tests -q`), `../.ralph/` (review prompts + Codex schema; runtime state in
`.ralph/state/`, gitignored).

## Hooks

| Hook | Event (matcher) | Blocks? | Switch |
|---|---|---|---|
| `hooks/ralph_gate_guard.py` | PreToolUse (`Bash\|Edit\|Write\|MultiEdit\|NotebookEdit`) | **Yes** — `git commit` / `gh pr create` (and equivalent / indirect forms: `eval`, `… \| sh`, here-strings, `$var` commands, interpreter code) without a valid stamp, or when the index is not exactly the reviewed snapshot; any write to `.ralph/state/{stamp.json, codex_meta.json, CODEX_REVIEW.json, codex_lastmsg.txt, bypass.log}` | `RALPH_GATE_MODE=hard\|soft\|off`; one-off `RALPH_GATE_BYPASS='<reason>'` command prefix (logged to `.ralph/state/bypass.log`) |
| `hooks/rust_fmt.py` | PostToolUse (`Edit\|Write\|MultiEdit`) | No — rustfmt on the edited `.rs` file only (piped through stdin, so child modules are never touched) | — |
| `hooks/placement_path_reminder.py` | PostToolUse (`Edit\|Write\|MultiEdit`) | No — once-per-session advisory on `crates/{geo,cde,optimizer}/src/` or golden-snapshot edits | — |
| `hooks/clippy_stop.py` | Stop | **Yes** (exit 2) when Rust-relevant files changed vs HEAD and clippy `-D warnings` fails | — (skips when nothing Rust-relevant changed, or on `stop_hook_active`) |
| `hooks/ralph_gate_stop.py` | Stop | **Yes** on a "done / ready to commit" stop with a dirty, unstamped tree | `RALPH_GATE_STOP=hard\|soft\|off` |

Every hook fails open for non-gated calls (internal error → exit 0); the commit/PR guard fails
closed for commit/PR-looking commands (a broken `tools/ralph_gate.py` denies those, and nothing
else). Only exit 2 blocks. Both Stop hooks may fire on the same stop; their messages are
independent.

**The guard file itself is load-bearing — never delete or rename `hooks/ralph_gate_guard.py`.**
`settings.json` wraps it: when the file is missing, the wrapper denies only Bash payloads that look
like a commit / PR (fail-closed) and lets everything else through, so Write/Edit can restore it.

## Why was my call blocked?

1. Read the deny / stderr message — each blocking hook says which rule fired.
2. Commit / PR denied → `python3 tools/ralph_gate.py status` (missing or stale stamp; any edit after
   stamping changes the fingerprint). Run `/ralph-gate`. A genuine emergency:
   `RALPH_GATE_BYPASS='<reason>' git commit …` — the reason is logged.
   Commit denied with "the index to be committed is not the reviewed snapshot" → the staged set is
   not exactly the reviewed one; `git add -A` as its own command, then a plain `git commit -m …`.
   "changes the index … before it commits" → stage in its own command first.
   Denied with "steps the guard does not allow next to a commit" → compound commits are
   ALLOWLISTED: besides ONE plain `git commit …`, only a literal `cd <dir> &&` / `pushd <dir> &&`,
   a pathspec-less `git add -A &&` directly before the commit and `true` may share the command.
   Everything else (`git status` / `diff` / `log` / `show`, `bash -c`, `eval`, aliases,
   functions, `{ …; }`, subshells, if/for/while, pipes, xargs, source,
   `cargo fmt --all && git commit …`) is refused, backstop or not: run each step as its own
   command (a lone `git commit -n` is fine).
   Denied with "must be a plain `git commit`" → no git global option between `git` and `commit`
   (`-c`, `-C`, `--git-dir`, `--exec-path`, `--config-env`, `-p`, …) and no `VAR=` / `env`
   prefix except `RALPH_GATE_BYPASS=`; use `cd /abs/repo && git commit …`.
   Denied with "the effective git config … sets" or "is not the Ralph pre-commit template" →
   the runtime check (every commit, lone or compound): git would run a program during the
   commit (`core.hooksPath` — unsupported, `git config --unset core.hooksPath` — a
   program-path `core.fsmonitor`, `diff.external`, diff textconv /
   command or filter drivers — the stock git-lfs driver is accepted — or, unless `-n`, a
   non-template `hooks/pre-commit`). Remove it, or run
   `python3 tools/ralph_gate.py install-git-hooks --force`.
   Denied with "pre-commit backstop" → an allowed compound form (`git add -A && git commit …`)
   also needs the installed hook, byte-identical to `tools/git-hooks/pre-commit`
   (`python3 tools/ralph_gate.py install-git-hooks`), and may not skip it (`-n` /
   `--no-verify` / `core.hooksPath`) — or run `git add -A` as its own command.
   Denied with "cannot read exactly" → every commit / PR command must be literal words around
   its message data. Message values (`-m "$(cat <<'EOF' … EOF)"`, `--title`, `--body`) are data
   — but a `$(cat <<…)` message containing `'` `"` `\` `` ` `` `$` `(` `)` is refused
   outright (bash 3.2 may re-pair quotes around it), as is any other `$(…)` / backtick /
   `<(…)` / `${…}` / `$'…'`, and any `$` / glob / brace / quote splice (`core.hooks''Path`) in
   a git / gh word: drop those characters or use `git commit -F <file>` /
   `gh pr create --body-file <file>` with a file outside the worktree.
   Interpreter code whose text mentions commits is treated as a commit — create such files with
   Write.
   Residual limits (by design — it stops careless or accidental agent commits of unreviewed
   bytes, not a determined adversary who rewrites git's environment, the gate module or the
   hooks in separate tool calls; the human bypass is logged): a persistent `git config alias.X 'commit -n'` set in its own call, and an edit of
   the gate module, guard or hook in its own tool call (docs/05 "Residual limits").
   Denied as an indirect form (`eval`, `… | sh`, `$g commit`, `python3 -c '…git commit…'`) →
   write the plain `git commit …` / `gh pr create …` instead.
3. Edit/Write denied on `.ralph/state/stamp.json` (or another protected state file) → by design;
   only `tools/ralph_gate.py stamp` / `codex-review` write them. The anti-forgery check is
   heuristic and fails closed, so it has false positives: a heredoc / `python3 -c` whose text
   names `stamp.json` and looks like a write, or `cp … $VAR/.ralph/`. Read gate state with
   `cat` / `jq` / `python3 tools/ralph_gate.py status`, and create files whose text mentions
   `stamp.json` with Write/Edit rather than a shell heredoc.
4. Stop blocked with clippy output → fix the lint (run
   `rtk proxy cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings`).
5. Git `pre-commit` refused outside Claude → same stamp check, from `tools/git-hooks/pre-commit`.

## What goes where (when extending)

- **A fact** every agent should know → `../AGENTS.md` only (Claude gets it via `@AGENTS.md`). Keep it
  under 20 KB (`wc -c AGENTS.md`).
- **Claude-Code-specific behaviour** (hooks, subagents, skills, commands, plugin, `rtk proxy`) → the
  `# Claude Code` section of `../CLAUDE.md`, and this README's tables.
- **A multi-step procedure / checklist** → a skill under `skills/<name>/SKILL.md`, plus an optional
  thin `commands/<name>.md` pointer.
- **A determinism rule that can be mechanical** → `../clippy.toml` (or `deny.toml` for a dependency
  ban) first; prose in AGENTS.md second.
- **A guardrail** → a hook in `settings.json`. Prefer non-blocking reminders; hard-block only the
  gated actions (commit, PR, stamp forgery). Hooks must be fail-open, stdlib-only python3, and
  smoke-tested (`python3 -m py_compile` + a synthetic stdin call) before they go live — a broken
  hook locks out every session.
- **Never** put plasma/machine concepts (kerf, leads, pierces, G-code) in engine code or its docs;
  they belong to the consumer.
