# Ralph review / fix gate

Local agent **review → fix → re-review** loop with a hard gate before `git commit` and
`gh pr create`.

Full design: [docs/05-ralph-review-gate.md](../docs/05-ralph-review-gate.md)
Playbook inspiration: https://claytonfarr.github.io/ralph-playbook/

## Quick use

```text
/ralph-gate
```

```bash
python3 tools/ralph_gate.py status
python3 tools/ralph_gate.py codex-review
python3 tools/ralph_gate.py install-git-hooks   # once per clone
```

The gate is stdlib-only Python (≥ 3.10): system `python3`, no venv.

## Layout

| Path | Tracked? | Purpose |
|---|---|---|
| `PROMPT_review.md` | yes | Primary reviewer orientation (+ required-test vocabulary) |
| `PROMPT_fix.md` | yes | Fix-pass orientation |
| `PROMPT_codex.md` | yes | Codex second-opinion prompt |
| `codex_review_schema.json` | yes | Structured Codex output |
| `state/` | **no** (gitignored) | ISSUES.md, stamp.json, codex_*, bypass.log |

`state/{stamp.json, codex_meta.json, CODEX_REVIEW.json, codex_lastmsg.txt, bypass.log}` are
written only by `tools/ralph_gate.py`
(`stamp` / `codex-review`); the PreToolUse guard denies any direct Edit/Write or shell
write to them.

## Modes

- `RALPH_GATE_MODE=hard|soft|off` — commit/PR guard + git pre-commit
- `RALPH_GATE_STOP=hard|soft|off` — Stop hook on "ready to commit" with a dirty, unstamped tree
- `RALPH_GATE_CODEX=auto|off|required` — Codex second opinion (default **auto**);
  `required` needs a successful review **of the final tree** (codex_meta.json is bound
  to the fingerprint)
- `RALPH_GATE_BYPASS=<reason>` — emergency allow (loud). Agent hooks read it as a
  **prefix of the gated command** (`RALPH_GATE_BYPASS='why' git commit …`); git
  pre-commit reads the environment. Every bypass is appended to `state/bypass.log`.
- `RALPH_GATE_DEFER_AFTER=6` / `RALPH_GATE_MAX_DEFERRED=5` — late-pass deferral of minor
  Codex findings (never determinism / golden / oracle-boundary classes; see docs/05)
- `RALPH_GATE_CODEX_MODEL=…` — override Codex's auto-picked top-ranked model
- `CODEX_CLI=/path`, `CODEX_HOME=…` — non-default Codex binary / config home
