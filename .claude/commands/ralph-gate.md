Run the **Ralph review / Codex second opinion / fix / stamp** loop before `git commit` or `gh pr create`.

Follow the **ralph-gate** skill (`.claude/skills/ralph-gate/SKILL.md`):

1. Stage the whole change set; `python3 tools/ralph_gate.py ensure-state`, `status`, `fingerprint`.
2. Fresh read-only `ralph-reviewer` subagent (pass N) → `.ralph/state/ISSUES.md` (issues + **Required tests**).
3. **Codex second opinion**: `python3 tools/ralph_gate.py codex-review` (default on).
4. Fix open bugs (never waive one); fix or waive suggestions; run required tests (`dev-test`) → mark passed.
5. Any edit moves the fingerprint → re-stage → fresh primary pass N+1. Never re-stamp an old ledger.
6. Clean → `python3 tools/ralph_gate.py stamp --iterations N --summary "…" --backpressure "<cmd>"… --codex-json .ralph/state/codex_meta.json`.
7. Only then `git commit`, then `gh pr create` as its own command (guard + git pre-commit hook enforce).

Gate checks via `rtk proxy` (exit code only). Moving a golden is an owner decision. Design: `docs/05-ralph-review-gate.md`.
Human-only emergency bypass: `RALPH_GATE_BYPASS='reason'` (logged). Skip Codex: `RALPH_GATE_CODEX=off`.
