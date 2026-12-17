---
name: docs-sync
description: >
  Checklist to keep AGENTS.md, CLAUDE.md, .claude/ (README, skills, agents, hooks), README.md and
  docs/0x aligned with the live code, Cargo.toml, CI and the release tags. Runs mechanical drift
  greps and fixes stale facts — never changes a determinism rule.
when_to_use: >
  "sync docs", "docs drift", "update AGENTS/CLAUDE", "status line is stale", after a release
  (v* tag) or a feature/perf round ships, after adding a skill/hook/agent, or when an audit reports
  staleness.
allowed-tools: Read Grep Glob Bash Edit
---

# Docs & agent-contract sync checklist

Goal: every agent-facing surface states what the code and CI actually do **today**. Verify each fact
against the source before writing it; derive numbers and lists from the repo, never from memory.

## Always-on contracts (must match)

| Surface | Must say / stay true to |
|---|---|
| `AGENTS.md` (canonical, agent-neutral, **< 20000 bytes**) | Status = the last shipped release (`Cargo.toml` `workspace.package.version` == latest `v*` tag) + one line per release; "Read first" indexes every `docs/0*.md` on disk; determinism rules; CI mirror == `ci.yml` `run: cargo …` lines; Ralph gate summary (commands, env vars) == `tools/ralph_gate.py` |
| `CLAUDE.md` | Line 1 is `@AGENTS.md`; then only a `# Claude Code` section (mechanical layer, hooks, subagents, skills, commands). Never a copy of shared rules |
| `.claude/README.md` | Layer table lists every file in `skills/`, `agents/`, `commands/`, `hooks/`; hooks table == hooks wired in `settings.json` (event, matcher, blocks?, env switch) |
| `.claude/agents/determinism-auditor.md`, `skills/rust-determinism-audit/` | Hazard lists match the AGENTS.md determinism rules: vendored PCG64 (no `rand`), vendored offsetter on `libm`, the single `parallel`-feature `std::thread::scope` exception, NFP integer-only `i_overlay` |
| `clippy.toml` | Bans match the rules list; comments not stale |
| MSRV / toolchain | AGENTS.md == `Cargo.toml` `rust-version` == `rust-toolchain.toml` `channel` |
| `README.md` Status / Install / Building | Same release facts as AGENTS.md; build commands actually run |

## Quick drift greps (run all; each states its expected result)

```bash
# 1. Release: these three must agree.
grep -m1 '^version' Cargo.toml
git tag --sort=-v:refname | head -1
rg -n 'Current release: v' AGENTS.md

# 2. Read-first index: no output == every docs/0*.md is linked and every link exists.
diff <(ls docs/0*.md) <(rg -o 'docs/0[0-9]-[a-z0-9-]+\.md' AGENTS.md | sort -u)

# 3. Known-stale phrases: expect no hits (excluding this skill + its command).
#    (determinism-auditor.md names rand_pcg as a BANNED crate on purpose — excluded.)
rg -n --glob '!.claude/skills/docs-sync/**' --glob '!.claude/commands/docs-sync.md' \
  --glob '!.claude/agents/determinism-auditor.md' \
  'rand_pcg|ChaCha|residual cross-platform|cibuildwheel|import-only-then-resorted|no-op until|Uncomment the .?rand|Status \(20[0-9]{2}|Inert until' \
  AGENTS.md CLAUDE.md README.md .claude clippy.toml rust-toolchain.toml

# 4. Size + shape.
wc -c < AGENTS.md            # must be < 20000
head -1 CLAUDE.md            # must be @AGENTS.md

# 5. MSRV / toolchain agree.
rg -n '^rust-version|^channel' Cargo.toml rust-toolchain.toml
rg -no 'MSRV 1\.[0-9]+|1\.9[0-9]\.[0-9]' AGENTS.md CLAUDE.md

# 6. Hooks wired == hook files on disk (no output == ok).
diff <(jq -r '.. | .command? // empty' .claude/settings.json | rg -o 'hooks/[a-z_]+\.py' | sort -u) \
     <(cd .claude && ls hooks/*.py | sort)

# 7. Relative links resolve (prints MISSING lines only).
for f in AGENTS.md CLAUDE.md .claude/README.md; do d=$(dirname "$f")
  rg -o '\]\(([^)#]+)' -r '$1' "$f" | sort -u | while read -r p; do
    case $p in http*) ;; *) [ -e "$d/$p" ] || echo "MISSING $f -> $p";; esac; done; done

# 8. CI commands — compare with AGENTS.md "Build / dev" and the dev-test skill.
rg -n 'run: cargo' .github/workflows/ci.yml

# 9. Skills/agents/commands on disk — compare with CLAUDE.md + .claude/README.md.
ls .claude/skills .claude/agents .claude/commands
```

Run commands through `rtk proxy …` if the rtk hook filters their output. A grep hit is a lead, not
a verdict: read the context, then fix the doc (or, if the doc is right, the grep).

## docs/0x hot spots (after a feature ships)

| Doc | Update |
|---|---|
| `docs/00` | §10 roadmap / §11 risks when a phase lands or a risk resolves |
| `docs/02` | §10–11 for optimizer rounds and density results (incl. negative results — record them so they aren't re-tried) |
| `docs/03` | Status header + §11 for NFP N-phases and acceptance numbers |
| `docs/04` | Status + the §4x section for perf work; §6 determinism checklist |
| `docs/05` | Gate behaviour, env vars, never-defer classes when `tools/ralph_gate.py` changes |
| AGENTS.md | Status line + one Releases line per `v*` tag; Feature history for facts worth keeping |
| README.md | Status bullets + Install/Quickstart when the public API changes |

A consumer-facing API change (new kwarg, new default, new pyfunction) also needs a follow-up note for
`drawing_and_gcode` #258 — mention it to the owner; never edit the consumer repo from here.

## Do not

- **Never change a determinism rule** (or a `clippy.toml` ban, `deny.toml` ban, golden) while
  "fixing docs". If a rule looks wrong, report it — rule changes are a separate, reviewed change.
- Never hard-code counts (goldens, tests, LOC) you didn't just derive from the repo.
- Never copy shared rules into `CLAUDE.md`; facts go in `AGENTS.md` only.
- Never add plasma/machine concepts to engine docs (the oracle boundary).
- Don't let `AGENTS.md` grow past 20000 bytes: move history into docs/0x and keep a pointer.
