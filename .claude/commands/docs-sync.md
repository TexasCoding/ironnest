Audit and fix drift between the live code/CI/release and the agent contracts + docs.

Follow the **docs-sync** skill (`.claude/skills/docs-sync/SKILL.md`):

1. Run every drift grep in the skill (release == tag == AGENTS.md status; docs index; stale
   phrases; `wc -c AGENTS.md` < 20000; `head -1 CLAUDE.md` == `@AGENTS.md`; MSRV/toolchain; hooks
   wired == hook files; links; CI commands; skills/agents/commands listed).
2. Fix each confirmed drift in the right surface (facts → `AGENTS.md`; Claude-only → `CLAUDE.md` /
   `.claude/README.md`; history → `docs/0x`), verifying against the code first.
3. Never change a determinism rule, a lint/deny ban or a golden while fixing docs — report it instead.
