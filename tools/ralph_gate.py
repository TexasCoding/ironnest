#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Ralph review/fix gate — fingerprint, stamp, Codex second opinion, git hooks.

ironnest port of the drawing_and_gcode gate (stdlib-only, python3 >= 3.10, no venv).
See docs/05-ralph-review-gate.md and .ralph/README.md.

CLI:
  fingerprint          print current working-tree fingerprint
  status               human-readable gate status
  check                exit 0 if stamp valid for current tree, else 1
  stamp [flags]        write stamp after a clean loop (orchestrator only)
  clear                remove stamp (+ optional --issues)
  is-gated <command>   exit 0 if command is git-commit / gh-pr-create gated
  parse-issues [path]  print open bug/suggestion counts from ISSUES.md
  parse-tests [path]   print required-test counts from ISSUES.md
  ensure-state         create .ralph/state/ if missing
  codex-review         run Codex second-opinion review; merge into ISSUES.md
  install-git-hooks    install repo pre-commit hook that runs ``check``
  has-changes          exit 0 if working tree has reviewable changes
  writes-stamp <cmd>   exit 0 if a shell command would write protected gate state
                       (.ralph/state/{stamp.json, codex_meta.json, CODEX_REVIEW.json,
                       codex_lastmsg.txt, bypass.log}) — anti-forgery probe. The agent
                       guard exempts a probe that is the whole command; anything else
                       naming a protected write is denied, so run compound probes from a
                       terminal.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

STAMP_VERSION = 1
STATE_DIRNAME = "state"
STAMP_NAME = "stamp.json"
ISSUES_NAME = "ISSUES.md"
CODEX_RAW_NAME = "CODEX_REVIEW.json"
CODEX_PROMPT_REL = Path(".ralph") / "PROMPT_codex.md"
CODEX_SCHEMA_REL = Path(".ralph") / "codex_review_schema.json"
GIT_HOOK_SRC_REL = Path("tools") / "git-hooks" / "pre-commit"

# Default Codex second-opinion timeout (small subscription — keep bounded).
DEFAULT_CODEX_TIMEOUT_S = 600
# Late-pass deferral (see docs/05-ralph-review-gate.md "Late-pass deferral").
# From this primary pass on, a minor/edge Codex finding may be `Status: deferred`
# (with a reason and a follow-up) instead of blocking the stamp.
DEFAULT_DEFER_AFTER = 6
DEFAULT_MAX_DEFERRED = 5
# A deferral never covers these classes; the stamp refuses if the issue text names one.
# ironnest: prime directive #1 (determinism — the clippy.toml ban list (types + every
# banned method name, kept in step by a test), libm-only trig,
# the vendored PCG64, no threads inside one placement search, BTree/slotmap ordering),
# the cross-platform golden, prime directive #2 (the pure placement oracle — machine
# concepts named here only as LEAK detectors), placement legality, supply chain /
# licensing / unsafe — plus the generic security / data / broken-check classes.
# Deliberately broad: for an engine whose product is byte-reproducibility, near-zero
# deferral is the correct outcome.
_NEVER_DEFER = re.compile(
    r"("
    # generic: security, secrets, data integrity
    r"security|secret|credential|injection|privilege|bypass|"
    r"\.env\b|api[_ -]?keys?|password|private key|token leak|leak(s|ed|ing)? (the |a )?tokens?|"
    r"data loss|lost data|loses? data|corrupt|"
    # broken checks (Rust toolchain)
    r"failing tests?|tests? fail|\bclippy\b|\blint|\brustfmt\b|cargo[- ]deny|\bmsrv\b|-d warnings|"
    # determinism (prime directive #1) — mirrors clippy.toml
    r"determinis\w*|non-?deterministic|reproducib\w*|byte[- ]?(identical|stable)|"
    r"cross[- ]platform|x-platform|"
    # (`hash_?map` has no leading \b so FxHashMap / AHashMap / HashMaps still hit; the
    # transcendental alternation is the full clippy.toml method set — a test keeps them in
    # step: tools/tests/test_ralph_gate.py::test_hazard_regexes_cover_clippy_toml)
    r"hash[ _]?(map|set)s?\b|randomstate|defaulthasher|\bf32s?\b|mul_add|\bfma\b|"
    r"fast[- ]?math|target-cpu|partial_cmp|env::var|std::env\b|"
    r"\b(a?(sin|cos|tan)h?|atan2?|sin_cos|powf|exp(2|_m1)?|ln(_1p)?|log(2|10)|cbrt|hypot)\b|"
    r"\.log\s*\(|f(32|64)::log\b|\blibm\b|transcendental|"
    r"\btrig(onometr\w*)?\b|"
    r"\brayon\b|par_iter|std::thread|thread::(scope|spawn)|reduction order|"
    r"\binstant\b|system_?time|wall[- ]?clock|time_?stamp|"
    r"\brng\b|\brand\b|getrandom|\bprng\b|\bpcg\d*\b|unseeded|"
    r"iteration order|total_cmp|\bnan\b|"
    # goldens / reference output
    r"goldens?\b|known[_ ]?good|snapshots?\b|\.snap\b|\binsta\b|re-?bless\w*|golden_dump|"
    # oracle boundary (prime directive #2): machine concepts leaking into the engine
    r"\bkerf\b|pierc\w*|\blead[- ]?(in|out)s?\b|g-?code|\bcnc\b|cut[- ](order|sequenc\w*)|"
    r"\btorch\w*|plasma|"
    # placement legality (the consumer re-validates, but an illegal layout is a bug)
    r"overlap\w*|collision|penetrat\w*|min[_ -]?sep\w*|containment|"
    r"out[- ]of[- ](bounds|container)|keep-?out|"
    # supply chain / pins / license
    r"cargo\.lock|supply[- ]chain|\bsbom\b|licen[cs]e|\bmpl\b|copyright|i_overlay|"
    r"rust-toolchain|"
    # unsafe / FFI / wheel ABI
    r"\bunsafe\b|undefined behaviou?r|\bffi\b|abi3|panic\w* (across|in) (ffi|python)"
    r")",
    re.IGNORECASE,
)
# A NIT that names one of these concrete determinism / golden hazards blocks the stamp
# unless it is `Status: fixed` or waived with a Waiver-reason (a one-line `HashMap` or
# std `sin` is exactly what a reviewer downgrades to nit). Deliberately narrower than
# _NEVER_DEFER: nits about wording or style must stay non-blocking.
_NIT_HAZARD = re.compile(
    r"("
    r"hash[ _]?(map|set)s?\b|randomstate|defaulthasher|\bf32s?\b|mul_add|env::var|"
    r"\b(sin_cos|sin|cos|tan|atan2|powf|hypot)\b|\.(exp|ln)\b|\b(exp|ln)\s*\(|f(32|64)::(exp|ln)\b|"
    r"\b(a(sin|cos|tan)h?|(sin|cos|tan)h|atan|exp2|exp_m1|ln_1p|log2|log10|cbrt)\b|"
    r"\.log\s*\(|f(32|64)::log\b|"
    r"\brayon\b|par_iter|thread::(spawn|scope)|"
    r"\binstant\b|system_?time|"
    r"\brand\b|getrandom|unseeded|"
    r"target-cpu|"
    r"insta (accept|review)|"
    r"(accept|re-?bless|updat|regenerat)\w* (the |a )?(golden|snapshot)s?|"
    r"(golden|snapshot)s? (moved|changed|drift\w*|re-?bless\w*|updated|regenerated)"
    r")",
    re.IGNORECASE,
)
# A deferral's follow-up: the PR body, or an issue reference.
_FOLLOW_UP = re.compile(r"^(pr body|#\d+)$", re.IGNORECASE)
# Paths whose findings are never deferred, whatever the text says (substring match on
# the lowercased File: field, Windows separators normalized): every crate's src (the
# placement path and the public API / wheel surface), the golden + its snapshots, the
# workspace pins and lint/deny policy, CI, and the gate itself.
_NEVER_DEFER_PATHS = (
    "crates/geo/src/",
    "crates/cde/src/",
    "crates/optimizer/src/",
    "crates/ironnest/src/",
    "crates/py/src/",
    "crates/optimizer/tests/golden.rs",
    "crates/optimizer/tests/snapshots/",
    "/snapshots/",
    ".snap",
    "golden",
    "cargo.toml",
    "cargo.lock",
    "rust-toolchain.toml",
    "clippy.toml",
    "deny.toml",
    ".cargo/",
    ".github/workflows/",
    "license",
    ".claude/hooks/",
    ".claude/settings.json",
    "tools/ralph_gate.py",
    "tools/git-hooks/",
    ".ralph/",
)
# Changed paths that move the cross-platform golden: the stamp then needs a
# `- Golden-change: <owner decision>` line in ISSUES.md (re-blessing is an owner call).
_GOLDEN_PATH = re.compile(
    r"(^|/)snapshots/[^/]+\.snap(\.new)?$|\.pending-snap$|(^|/)crates/optimizer/tests/golden\.rs$",
    re.IGNORECASE,
)
_GOLDEN_CHANGE_LINE = re.compile(r"^-\s*Golden-change:[ \t]*(\S.*)$", re.IGNORECASE | re.MULTILINE)
_DEFER_META_LINE = re.compile(
    r"^-\s*(Status|Deferred-reason|Follow-up|Waiver-reason):.*$", re.IGNORECASE | re.MULTILINE
)

# Paths never included in the fingerprint (writing them must not invalidate).
# .claude/settings.local.json holds per-machine permission grants: a grant must not
# invalidate a stamp (it is ignored only via a user's global gitignore otherwise).
_FP_EXCLUDE_PREFIXES = (
    ".ralph/state/",
    ".claude/settings.local.json",
    ".git/",
)
_FP_EXCLUDE_NAMES = {
    "target",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".maturin",
}
# Gate state a tool call must never write directly (only tools/ralph_gate.py may):
# a hand-written stamp / codex meta would open the gate without a review.
PROTECTED_STATE_FILES = (
    "stamp.json",
    "codex_meta.json",
    "CODEX_REVIEW.json",
    "codex_lastmsg.txt",
    "bypass.log",
)

_SHELL_PREFIXES = frozenset(
    {
        "sudo", "command", "time", "nohup", "exec", "builtin", "env",
        # Wrappers agents use to bound or re-prioritise a long command.
        "timeout", "gtimeout", "nice", "ionice", "stdbuf", "chronic", "coproc",
        "caffeinate",
        # RTK (token-optimizing CLI proxy): a hook rewrites `git commit` → `rtk git commit`
        # and `gh pr create` → `rtk gh pr create`; `rtk proxy <cmd>` runs <cmd> raw.
        "rtk",
    }
)
# Wrappers whose first non-option argument is a value (a duration), not the command.
_PREFIX_POSITIONAL = {"timeout": 1, "gtimeout": 1}
# Commands that run another command from their arguments (xargs git commit,
# find -exec git commit {} \;): gated when a later argument is exactly ``git``/``gh``
# followed by ``commit`` / ``pr … create`` (a search pattern merely mentioning them is not).
# uv run git … (maturin dev loop), cargo run -- git …, nix develop -c git …, direnv exec . git …
_ARG_RUNNERS = frozenset(
    {"xargs", "find", "parallel", "watch", "uv", "uvx", "cargo", "nix", "direnv"}
)


def _arg_runner_gated(args: list[str]) -> bool:
    for j, tok in enumerate(args):
        base = _argv0_base(tok)
        if base in ("git-commit", "git-commit-tree"):
            return True
        if base not in ("git", "gh"):
            continue
        k = j + 1
        # Skip global options (and the values of those that take one).
        while k < len(args) and args[k].startswith("-"):
            name, eq, _v = args[k].partition("=")
            k += 2 if (not eq and name in ("-C", "-c", "--git-dir", "--work-tree",
                                           "--namespace", "-R", "--repo")) else 1
        sub = args[k].lower() if k < len(args) else ""
        if base == "git" and sub in ("commit", "commit-tree"):
            return True
        if base in ("git-commit", "git-commit-tree"):
            return True
        if base == "gh" and sub == "pr" and k + 1 < len(args) and args[k + 1].lower() == "create":
            return True
    return False
# Options that take a separate argument. Boolean flags (-E, -i, -p, …) are skipped one at a time.
_PREFIX_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "--user", "--group"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "exec": frozenset({"-a"}),
    "caffeinate": frozenset({"-w", "-t"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "gtimeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
}

_ISSUE_HEAD = re.compile(
    r"^###\s+Issue\s+(\S+)\s+[—–-]\s+Severity:\s+(bug|suggestion|nit)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
# Any issue-looking heading. One that _ISSUE_HEAD cannot parse fails CLOSED (it counts
# as an open bug): a typo in the heading must never make a finding invisible.
_ISSUE_ANY = re.compile(r"^###\s+Issue\b.*$", re.IGNORECASE | re.MULTILINE)
_STATUS_LINE = re.compile(r"^-\s*Status:\s*(\w+)\s*$", re.IGNORECASE | re.MULTILINE)
_PASS_LINE = re.compile(r"^-\s*Pass:\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE)
_TEST_HEAD = re.compile(
    r"^###\s+Test\s+(\S+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
# [ \t]* (not \s*): an empty field must not borrow the next line's text.
_TEST_COMMAND = re.compile(r"^-[ \t]*Command:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
_TEST_WHY = re.compile(r"^-[ \t]*Why:[ \t]*(.+)$", re.IGNORECASE | re.MULTILINE)
_WAIVER_REASON = re.compile(r"^-[ \t]*Waiver-reason:[ \t]*(\S.*)$", re.IGNORECASE | re.MULTILINE)


def repo_root(start: Path | None = None) -> Path:
    """Resolve git top-level, else walk parents for .git / a workspace Cargo.toml /
    AGENTS.md / CLAUDE.md."""
    cwd = (start or Path.cwd()).resolve()
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if out:
            return Path(out)
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pass
    for p in [cwd, *cwd.parents]:
        if (
            (p / ".git").exists()
            or _is_workspace_manifest(p / "Cargo.toml")
            or (p / "AGENTS.md").exists()
            or (p / "CLAUDE.md").exists()
        ):
            return p
    return cwd


def _is_workspace_manifest(path: Path) -> bool:
    try:
        return path.is_file() and "[workspace]" in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def state_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / ".ralph" / STATE_DIRNAME


def stamp_path(root: Path | None = None) -> Path:
    return state_dir(root) / STAMP_NAME


def issues_path(root: Path | None = None) -> Path:
    return state_dir(root) / ISSUES_NAME


class StateDirLinkError(OSError):
    """``.ralph`` or ``.ralph/state`` is a symlink / reparse point: gate state must never
    be created or written outside the checkout."""


def _is_link_or_reparse(path: Path) -> bool:
    """True when ``path`` itself (not its target) is a symlink, or a Windows reparse point
    (junction / mount point). A missing path is not a link."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def state_dir_link(root: Path | None = None) -> Path | None:
    """The first of ``.ralph`` / ``.ralph/state`` that is a link, else None."""
    root = root or repo_root()
    for part in (root / ".ralph", root / ".ralph" / STATE_DIRNAME):
        if _is_link_or_reparse(part):
            return part
    return None


def ensure_state(root: Path | None = None) -> Path:
    root = root or repo_root()
    # Checked BEFORE creating anything: a linked .ralph or .ralph/state would put every
    # state write (stamp, Codex meta, ISSUES.md …) outside the checkout.
    link = state_dir_link(root)
    if link is not None:
        raise StateDirLinkError(
            f"{link} is a symlink or reparse point; Ralph gate state must live in a real "
            "directory inside the checkout — remove the link and re-run"
        )
    d = state_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file in the same directory + ``os.replace``.

    Replaces the directory ENTRY: an existing symlink or hard link at ``path`` is swapped
    for a fresh regular file and its target is never truncated or modified.
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _excluded(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    if any(rel.startswith(p) for p in _FP_EXCLUDE_PREFIXES):
        return True
    parts = rel.split("/")
    if any(part in _FP_EXCLUDE_NAMES for part in parts):
        return True
    return False


def _git(root: Path, *args: str, check: bool = True) -> str:
    try:
        return subprocess.check_output(
            # Read-only gate queries never start a filesystem monitor or external diff.
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            encoding="utf-8",
            # Non-UTF-8 bytes (a Latin-1 file in a diff, an odd path) must not raise:
            # surrogateescape round-trips paths through os.fsencode losslessly.
            errors="surrogateescape",
            stderr=subprocess.DEVNULL if not check else subprocess.PIPE,
        )
    except subprocess.CalledProcessError:
        if check:
            raise
        return ""
    except FileNotFoundError:
        return ""


def _git_bytes(root: Path, *args: str) -> bytes:
    """Like ``_git(check=False)`` but raw bytes (the fingerprint hashes exact bytes)."""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return b""
    return proc.stdout if proc.returncode == 0 else b""


# --- filesystem-only checkout trust (no git runs) -------------------------------

def fs_git_common_dir(repo_dir: Path) -> Path | None:
    """Resolve the shared .git common directory for a repo or verified linked git worktree."""
    dot_git = repo_dir / ".git"
    try:
        if dot_git.is_symlink():
            return None
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            lines = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()
            if not lines:
                return None
            first_line = lines[0].strip()
            if not first_line.startswith("gitdir:"):
                return None
            raw_gitdir = first_line[len("gitdir:"):].strip()
            if not raw_gitdir:
                return None
            gitdir = Path(raw_gitdir)
            if not gitdir.is_absolute():
                gitdir = (repo_dir / gitdir).resolve()
            else:
                gitdir = gitdir.resolve()
            commondir_file = gitdir / "commondir"
            backptr_file = gitdir / "gitdir"
            if not commondir_file.is_file() or not backptr_file.is_file():
                return None
            raw_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw_common:
                return None
            common = Path(raw_common)
            if not common.is_absolute():
                common = (gitdir / common).resolve()
            else:
                common = common.resolve()
            if not common.is_dir():
                return None
            # Verify gitdir lives under <common>/worktrees and its trusted back-pointer
            # points back to this checkout's .git file (prevents one-way forgery).
            try:
                gitdir.relative_to(common / "worktrees")
            except ValueError:
                return None
            raw_backptr = backptr_file.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw_backptr:
                return None
            backptr = Path(raw_backptr)
            if not backptr.is_absolute():
                backptr = (gitdir / backptr).resolve()
            else:
                backptr = backptr.resolve()
            if backptr != dot_git.resolve():
                return None
            return common
    except OSError:
        return None
    return None


def fs_checkout(path: Path) -> Path | None:
    """Nearest ancestor holding a ``.git`` entry — found WITHOUT running git."""
    for p in [path, *path.parents]:
        if os.path.lexists(p / ".git"):
            return p
    return None


def trusted_commons(data: dict, hook_root: Path) -> set[Path]:
    """Git common dirs of the checkouts this session already runs in: the hook's own
    checkout, the payload cwd and any ``workspacePaths`` entry (inert for Claude Code;
    kept so a non-Claude adapter can pass its workspace roots). Read from disk, no git."""
    cands = [hook_root]
    if isinstance(data.get("cwd"), str) and data["cwd"]:
        cands.append(Path(data["cwd"]))
    ws = data.get("workspacePaths")
    if isinstance(ws, list):
        cands.extend(Path(w) for w in ws if isinstance(w, str) and w)
    commons: set[Path] = set()
    for c in cands:
        try:
            co = fs_checkout(c.resolve())
        except OSError:
            continue
        common = fs_git_common_dir(co) if co else None
        if common:
            commons.add(common)
    return commons


def untrusted_target(d: Path, commons: set[Path]) -> bool:
    """True when ``d`` is not inside a checkout of a repository this session runs in.
    Checked BEFORE any git runs there: a foreign checkout's config (core.fsmonitor, diff
    and filter drivers) must not execute code ahead of the command's approval."""
    try:
        co = fs_checkout(d.resolve())
    except OSError:
        return True
    common = fs_git_common_dir(co) if co else None
    if common is None:
        return True
    if common in commons:
        return False

    def _same(a: Path, b: Path) -> bool:  # case-insensitive volumes: compare identity
        try:
            return os.path.samefile(a, b)
        except OSError:
            return False

    return not any(_same(common, c) for c in commons)


_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's well-known empty tree


def _head_or_empty(root: Path) -> str:
    """``HEAD``, or the empty tree while HEAD is unborn (first commit / orphan)."""
    has_head = _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    return "HEAD" if has_head else _EMPTY_TREE


def compute_fingerprint(root: Path | None = None) -> str:
    """SHA-256 hex of working-tree delta vs HEAD (+ untracked source)."""
    root = root or repo_root()
    h = hashlib.sha256()
    h.update(b"ralph-fp-v3\n")
    # v2: the delta is relative to HEAD, so HEAD itself is part of what was reviewed —
    # the same diff on another commit is another review (a stale ledger cannot follow a
    # branch switch).
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    h.update(f"HEAD {head or 'unborn'}\n".encode())

    # Tracked: staged + unstaged vs HEAD (the empty tree while HEAD is unborn, so a
    # first commit's staged files are covered too).
    # --binary --full-index: two different binary replacements must not hash alike
    # (a plain diff says only "Binary files differ").
    # Bytes mode: a non-UTF-8 text file in the diff must hash exactly (and never raise).
    diff = _git_bytes(
        root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index",
        _head_or_empty(root),
    )
    h.update(b"DIFF_HEAD\n")
    h.update(diff)

    # Untracked (non-ignored)
    try:
        untracked = _git(
            root, "ls-files", "--others", "--exclude-standard", "-z", check=False
        )
    except Exception:
        untracked = ""
    paths = [p for p in untracked.split("\0") if p]
    for rel in sorted(paths):
        if _excluded(rel):
            continue
        path = root / rel
        h.update(b"UNTRACKED " + os.fsencode(rel) + b"\n")
        try:
            if path.is_symlink():
                # The target is the content git snapshots (without following it).
                h.update(b"SYMLINK " + os.fsencode(os.readlink(path)) + b"\n")
                continue
            if not path.is_file():
                h.update(b"SPECIAL\n")
                continue
            # Cap huge binaries so fingerprint stays cheap
            data = path.read_bytes()
            if len(data) > 2_000_000:
                h.update(f"LARGE {len(data)}\n".encode())
                h.update(hashlib.sha256(data).digest())
            else:
                h.update(data)
        except OSError:
            h.update(b"UNREADABLE\n")

    return h.hexdigest()


def _parse_name_status_z(raw: str) -> list[tuple[str, str, str | None]]:
    """Parse ``git diff --name-status -z`` into (code, path, new_path)."""
    parts = raw.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    out: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(parts):
        status = parts[i]
        if not status:
            i += 1
            continue
        code = status[0]
        if code in ("R", "C"):
            if i + 2 >= len(parts):
                break
            out.append((code, parts[i + 1], parts[i + 2]))
            i += 3
            continue
        if i + 1 >= len(parts):
            break
        out.append((code, parts[i + 1], None))
        i += 2
    return out


def _git_with_index(root: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )


class _SnapshotError(RuntimeError):
    """The reviewed snapshot could not be built completely."""


def _overlay_index_path(root: Path, env: dict[str, str], rel: str) -> None:
    """Put the worktree file into the temporary index, or remove it if gone.

    Every update is checked: a silently failed ``git add`` (e.g. a clean filter that
    exits non-zero) would leave the HEAD blob in the snapshot, and a later commit of
    other content could then match the stamp. Raises :class:`_SnapshotError`.
    """
    if not rel or _excluded(rel):
        return
    path = root / rel
    if path.is_file() or path.is_symlink():
        res = _git_with_index(root, env, "add", "--", rel)
    else:
        res = _git_with_index(root, env, "update-index", "--force-remove", "--", rel)
    if res.returncode != 0:
        raise _SnapshotError(f"cannot snapshot {rel}: {res.stderr.strip()[:200]}")


def compute_content_tree(root: Path | None = None) -> str | None:
    """Git tree id of the snapshot ``compute_fingerprint`` reviews.

    Built in a temporary index so the real index is left alone. ``None`` when
    git cannot produce a tree (no HEAD, git missing).
    """
    root = root or repo_root()
    fd, index_path = tempfile.mkstemp(prefix="ralph-index-")
    os.close(fd)
    try:
        os.unlink(index_path)
    except OSError:
        pass
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = index_path
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"  # paths with *, ?, [ … are files, not globs
    try:
        base = _head_or_empty(root)
        read = _git_with_index(root, env, "read-tree", base)
        if read.returncode != 0:
            return None
        name_status = _git(
            root, "diff", "--no-ext-diff", "--no-textconv", base, "--name-status", "-z",
            check=False,
        )
        for code, path, new_path in _parse_name_status_z(name_status):
            if code in ("R", "C"):
                if code == "R":
                    _overlay_index_path(root, env, path)
                    # A rename's old path must leave the tree. Overlay removes it
                    # when the worktree file is gone; force-remove if it is excluded
                    # from the overlay but still present at HEAD.
                    if path and not _excluded(path):
                        old = root / path
                        if old.exists():
                            res = _git_with_index(
                                root, env, "update-index", "--force-remove", "--", path
                            )
                            if res.returncode != 0:
                                raise _SnapshotError(f"cannot drop renamed {path}")
                if new_path:
                    _overlay_index_path(root, env, new_path)
                continue
            _overlay_index_path(root, env, path)
        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", check=False)
        for rel in untracked.split("\0"):
            if rel:
                _overlay_index_path(root, env, rel)
        written = _git_with_index(root, env, "write-tree")
        if written.returncode != 0:
            return None
        oid = written.stdout.strip()
        if not oid or any(c not in "0123456789abcdef" for c in oid.lower()):
            return None
        return oid
    except (OSError, FileNotFoundError, _SnapshotError):
        return None
    finally:
        for suffix in ("", ".lock"):
            try:
                os.unlink(index_path + suffix)
            except OSError:
                pass


def _committed_review_matches(root: Path, stamp: dict[str, Any]) -> bool:
    """True when a clean HEAD tree is the snapshot recorded at stamp time.

    A clean working tree always hashes to the same empty-diff fingerprint, so
    the fingerprint alone cannot tell a reviewed commit from any other commit.
    """
    recorded = stamp.get("content_tree")
    if not isinstance(recorded, str) or not recorded:
        return False
    if tree_has_changes(root):
        return False
    head_tree = _git(root, "rev-parse", "--verify", "HEAD^{tree}", check=False).strip()
    if not head_tree or head_tree != recorded:
        return False
    # The same final tree on a different history is not the reviewed change: a PR
    # from it would carry other commits / another base-relative diff. Require the
    # commit the review was made on top of to be an ancestor of HEAD. Stamps without
    # it (older format) fail closed.
    return _history_contains_review(root, stamp)


def _clean_head_tree_is_reviewed(root: Path, stamp: dict[str, Any]) -> bool:
    recorded = stamp.get("content_tree")
    if not recorded or tree_has_changes(root):
        return False
    return _git(root, "rev-parse", "--verify", "HEAD^{tree}", check=False).strip() == recorded


def _history_contains_review(root: Path, stamp: dict[str, Any]) -> bool:
    """HEAD descends from the commit the review was made on, or amends it.

    ``git commit --amend`` after stamping replaces ``base_head`` by a sibling with the
    same parents, so that is accepted too; an unrelated history is not.
    """
    base = stamp.get("base_head")
    if stamp.get("base_head", "missing") is None:
        # Stamped on an unborn HEAD: the reviewed history is a root commit.
        parents = _git(root, "rev-list", "--parents", "-n", "1", "HEAD", check=False).split()
        return len(parents) == 1
    if not isinstance(base, str) or not base:
        return False
    anc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "merge-base", "--is-ancestor", base, "HEAD"],
        cwd=str(root), capture_output=True, text=True, check=False,
    )
    if anc.returncode == 0:
        return True
    head_parents = _git(root, "rev-list", "--parents", "-n", "1", "HEAD", check=False).split()[1:]
    base_parents = _git(root, "rev-list", "--parents", "-n", "1", base, check=False).split()[1:]
    return bool(head_parents) and head_parents == base_parents


_EXCLUDED_STAGED = "excluded-staged"


def _real_index_path(root: Path) -> Path | None:
    """The index file git commits from (``$GIT_INDEX_FILE`` or ``.git/index``)."""
    src = os.environ.get("GIT_INDEX_FILE") or _git(
        root, "rev-parse", "--git-path", "index", check=False
    ).strip()
    if not src:
        return None
    src_path = Path(src)
    if not src_path.is_absolute():
        src_path = root / src_path
    return src_path


def _index_tree_for_compare(root: Path, index_file: Path | None = None) -> str | None:
    """Tree id of the index git will commit, normalized like ``compute_content_tree``.

    Paths the fingerprint excludes (``.ralph/state/`` …) take their HEAD version (or
    are dropped when HEAD lacks them), so staging gate state never fakes a mismatch.
    Works on a copy: the real index (or ``index_file``) is never modified.
    """
    src_path = index_file if index_file is not None else _real_index_path(root)
    if src_path is None:
        return None
    fd, tmp_index = tempfile.mkstemp(prefix="ralph-cmp-index-")
    os.close(fd)
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = tmp_index
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"
    try:
        if src_path.is_file():
            shutil.copyfile(src_path, tmp_index)
        else:
            os.unlink(tmp_index)  # no index yet: an empty one
        listed = _git_with_index(root, env, "ls-files", "-z")
        if listed.returncode != 0:
            return None
        in_index = {p for p in listed.stdout.split("\0") if p}
        head_files = _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=False)
        in_head = {p for p in head_files.split("\0") if p}
        excluded = sorted(p for p in (in_index | in_head) if _excluded(p))
        # A staged change at an excluded path would be committed but is not reviewed
        # (the fingerprint diff covers the worktree bytes there, not the index).
        if excluded:
            staged = _git_with_index(
                root, env, "diff", "--cached", "--name-only", "-z", _head_or_empty(root), "--", *excluded
            )
            if staged.returncode != 0 or staged.stdout.strip("\0"):
                return _EXCLUDED_STAGED
        for rel in excluded:
            entry = _git(root, "ls-tree", "-z", "HEAD", "--", rel, check=False).strip("\0")
            if entry and "\t" in entry:
                meta, _ = entry.split("\t", 1)
                mode, _kind, sha = meta.split()
                res = _git_with_index(root, env, "update-index", "--add", "--cacheinfo",
                                      f"{mode},{sha},{rel}")
            else:
                res = _git_with_index(root, env, "update-index", "--force-remove", "--", rel)
            if res.returncode != 0:
                return None
        written = _git_with_index(root, env, "write-tree")
        tree = written.stdout.strip()
        return tree if written.returncode == 0 and tree else None
    except (OSError, ValueError):
        return None
    finally:
        for suffix in ("", ".lock"):
            try:
                os.unlink(tmp_index + suffix)
            except OSError:
                pass


def index_matches_stamp(
    root: Path | None = None,
    stamp: dict[str, Any] | None = None,
    *,
    index_file: Path | None = None,
) -> tuple[bool, str]:
    """True when the index git is about to commit is the reviewed snapshot.

    The fingerprint hashes the WORKING tree; a commit takes the INDEX. Staging a
    different version and restoring the reviewed bytes in the worktree would pass a
    fingerprint-only check. ``git write-tree`` honours ``GIT_INDEX_FILE``, so this
    also covers ``git commit -a`` / ``git commit <path>`` (git's temporary index).
    ``index_file`` judges another index file (a simulated restage) instead.
    """
    root = root or repo_root()
    stamp = stamp if stamp is not None else load_stamp(root)
    recorded = (stamp or {}).get("content_tree")
    if not isinstance(recorded, str) or not recorded:
        return False, "stamp has no content_tree — re-run /ralph-gate and stamp again"
    tree = _index_tree_for_compare(root, index_file)
    if not tree:
        return False, "cannot read the index tree (unmerged entries?)"
    if tree == _EXCLUDED_STAGED:
        return False, (
            "the index stages changes under paths the review excludes (.ralph/state/, "
            ".claude/settings.local.json, target/, …) — unstage them"
        )
    if tree != recorded:
        return False, (
            "the index to be committed is not the reviewed snapshot — stage exactly the "
            "reviewed change set (git add -A; out-of-scope untracked files stashed) and re-stamp"
        )
    return True, "ok"


def restaged_index_matches_stamp(
    root: Path | None = None,
    stamp: dict[str, Any] | None = None,
    *,
    mode: str = "all",
) -> tuple[bool, str]:
    """Would the index match the reviewed snapshot after ``git add -A`` (``mode="all"``)
    or ``git add -u`` (``mode="update"``, what ``git commit -a`` stages)?

    The restage runs on a COPY of the index (the real one is never touched), so the
    guard judges ``git add -A && git commit …`` exactly before it runs instead of
    trusting that the restage makes the current index moot.
    """
    root = root or repo_root()
    src = _real_index_path(root)
    if src is None:
        return False, "cannot locate the index"
    fd, tmp_index = tempfile.mkstemp(prefix="ralph-restage-index-")
    os.close(fd)
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = tmp_index
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        if src.is_file():
            shutil.copyfile(src, tmp_index)
        else:
            os.unlink(tmp_index)  # no index yet: git starts an empty one
        res = _git_with_index(root, env, "add", "-A" if mode == "all" else "-u")
        if res.returncode != 0:
            return False, f"cannot simulate the restage: {res.stderr.strip()[:200]}"
        return index_matches_stamp(root, stamp, index_file=Path(tmp_index))
    except OSError as exc:
        return False, f"cannot simulate the restage: {type(exc).__name__}"
    finally:
        for suffix in ("", ".lock"):
            try:
                os.unlink(tmp_index + suffix)
            except OSError:
                pass


def index_equals_head(root: Path | None = None) -> bool | None:
    """True when nothing is staged (index == HEAD); ``None`` when git cannot tell."""
    root = root or repo_root()
    try:
        res = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "diff", "--cached", "--quiet",
             "--no-ext-diff", "--no-textconv", _head_or_empty(root), "--"],
            cwd=root, capture_output=True, check=False,
        )
    except OSError:
        return None
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    return None


def index_diverges_from_worktree(root: Path | None = None) -> list[str] | None:
    """Paths whose STAGED content differs from the working tree (``None``: git failed).

    The fingerprint (and so ``stamp_valid``) hashes the working tree; a commit takes the
    index. A path that is both staged (index ≠ HEAD) and modified again in the worktree
    (index ≠ worktree) can carry unreviewed bytes into the commit while the worktree shows
    the reviewed ones. Any later ``git add`` restages worktree (= reviewed) content, so an
    empty result means whatever this command commits is reviewed content. The PreToolUse
    guard runs this before ``git commit``; the pre-commit hook's ``check --index`` is the
    exact post-staging backstop.
    """
    root = root or repo_root()
    try:
        staged = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "diff", "--cached", "--name-only", "-z",
             "--no-renames", "--no-ext-diff"],
            cwd=root, capture_output=True, check=False,
        )
        unstaged = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "diff", "--name-only", "-z",
             "--no-renames", "--no-ext-diff"],
            cwd=root, capture_output=True, check=False,
        )
    except OSError:
        return None
    if staged.returncode != 0 or unstaged.returncode != 0:
        return None
    a = {os.fsdecode(x) for x in staged.stdout.split(b"\0") if x}
    b = {os.fsdecode(x) for x in unstaged.stdout.split(b"\0") if x}
    return sorted(a & b)


def tree_has_changes(root: Path | None = None) -> bool:
    """True if there is a non-empty delta vs HEAD: working tree, index (a staged-only
    change, e.g. staged then removed from the worktree, is a change too) or untracked
    source."""
    root = root or repo_root()
    base = _head_or_empty(root)
    diff = _git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
        base, check=False,
    ).strip("\0")
    if diff:
        return True
    staged = _git(
        root, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
        base, check=False,
    ).strip("\0")
    if staged:
        return True
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", check=False)
    for rel in untracked.split("\0"):
        if rel and not _excluded(rel):
            return True
    return False


# Used only when quote-aware parsing fails. A quoted ";" must not hide
# ``gh pr create`` / ``git commit``, and a broken quote must not fail open.
_PLAIN_GATED = re.compile(
    r"(?:^|&&|\|\||[;&|\n])\s*"
    r"(?:(?:sudo|command|time|nohup|exec|builtin|env|rtk(?:\s+proxy)?)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
    r"(?:"
    r"(?:[\w./+-]*/)?git(?:\.exe)?\s+"
    r"(?:(?:-(?:C|c)|--(?:git-dir|work-tree|namespace|config-env|super-prefix))"
    r"(?:=\S+|\s+\S+)\s+|-\S+\s+)*"
    r"commit(?:-tree)?(?![\w-])"
    r"|"
    r"(?:[\w./+-]*/)?git-commit(?:-tree)?(?:\.exe)?(?![\w-])"
    r"|"
    r"(?:[\w./+-]*/)?gh(?:\.exe)?\s+api\b[^\n;&|]*pulls\b"
    r"|"
    r"(?:[\w./+-]*/)?gh(?:\.exe)?\s+"
    r"(?:(?:-R|-r|--repo)(?:=\S+|\s+\S+)\s+|-\S+\s+)*"
    r"pr\s+create(?![\w-])"
    r")",
    re.IGNORECASE,
)


def _starts_comment(text: str, i: int) -> bool:
    """True when ``#`` at ``i`` begins a comment rather than part of a word.

    An escaped newline (odd run of backslashes) is not a word break: bash
    joins ``foo\\\\\\n#`` into ``foo#``. ``)``, ``{``, ``}``, and CR are not
    breaks either, so ``$(true)#`` and ``${#var}`` stay in the current word.
    """
    j = i - 1
    while j >= 0 and text[j] == "\n":
        k = j - 1
        slashes = 0
        while k >= 0 and text[k] == "\\":
            slashes += 1
            k -= 1
        if slashes % 2 == 0:
            break
        j = k
    if j < 0:
        return True
    return text[j] in " \t\n;|&(<>"


_ANSI_C_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "v": "\v",
}


def _hex_run(text: str, i: int, limit: int) -> tuple[str, int]:
    """Up to ``limit`` hex digits starting at ``i``. Returns the digits and the new index."""
    digits: list[str] = []
    n = len(text)
    while i < n and len(digits) < limit and text[i] in "0123456789abcdefABCDEF":
        digits.append(text[i])
        i += 1
    return "".join(digits), i


def _decode_ansi_c(text: str) -> str:
    """Decode the inside of a bash ``$'...'`` word.

    ``\\nnn`` is one to three octal digits (masked to 8 bits). ``\\xHH`` is
    one or two hex digits. ``\\u`` / ``\\U`` are one to four / one to eight
    hex digits, matching bash 5 and zsh. Bash 3.2 leaves ``\\u`` literal, so
    gating those words fails closed. An unknown escape keeps the backslash.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "\\" or i + 1 >= n:
            out.append(text[i])
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in ("x", "u", "U"):
            limit = {"x": 2, "u": 4, "U": 8}[nxt]
            digits, end = _hex_run(text, i + 2, limit)
            if digits:
                value = int(digits, 16)
                if nxt == "x":
                    value &= 0xFF
                if value <= 0x10FFFF:
                    out.append(chr(value))
                    i = end
                    continue
            out.append("\\")
            out.append(nxt)
            i += 2
            continue
        if nxt in "01234567":
            octdigits = [nxt]
            k = i + 2
            while k < n and len(octdigits) < 3 and text[k] in "01234567":
                octdigits.append(text[k])
                k += 1
            out.append(chr(int("".join(octdigits), 8) & 0xFF))
            i = k
            continue
        if nxt in _ANSI_C_ESCAPES:
            out.append(_ANSI_C_ESCAPES[nxt])
            i += 2
            continue
        out.append("\\")
        out.append(nxt)
        i += 2
    return "".join(out)


def _expand_dollar_quotes(text: str) -> str:
    """Normalize bash's ``$'…'`` and ``$"…"`` quoting for the parsers.

    ``$'…'`` (ANSI-C) is decoded and shlex-quoted: ``git $'commit'`` becomes
    ``git commit`` and ``$'$(git commit)'`` stays literal, as in bash. ``$"…"``
    (locale) behaves like ``"…"``: only the ``$`` is dropped, so a ``$(…)`` inside
    it stays a LIVE substitution.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        c = text[i]
        if in_single:
            out.append(c)
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == "\\" and i + 1 < n:
                out.append(c)
                out.append(text[i + 1])
                i += 2
                continue
            out.append(c)
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "'":
            in_single = True
            out.append(c)
            i += 1
            continue
        if c == '"':
            in_double = True
            out.append(c)
            i += 1
            continue
        if text.startswith('$"', i):
            # $"…" is locale quoting: it behaves like "…", so substitutions inside it
            # stay LIVE. Drop the `$` and keep the double-quoted text as written.
            i += 1
            continue
        if text.startswith("$'", i):
            quote = text[i + 1]
            j = i + 2
            raw: list[str] = []
            while j < n:
                # Keep the backslash so _decode_ansi_c sees octal, hex, and \u.
                if quote == "'" and text[j] == "\\" and j + 1 < n:
                    raw.append(text[j])
                    raw.append(text[j + 1])
                    j += 2
                    continue
                if text[j] == quote:
                    break
                raw.append(text[j])
                j += 1
            body = "".join(raw)
            if quote == "'":
                body = _decode_ansi_c(body)
            out.append(shlex.quote(body))
            i = j + 1 if j < n and text[j] == quote else j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _read_heredoc_word(line: str, j: int) -> tuple[str, bool, int] | None:
    """Quote-remove a heredoc delimiter. Returns (word, any_part_quoted, end).

    Bash treats the delimiter as quoted when any character was quoted, so
    ``<<E\"OF\"`` closes on ``EOF`` and does not expand the body.
    """
    n = len(line)
    out: list[str] = []
    quoted = False
    i = j
    while i < n and line[i] not in " \t|&;<>\r\n":
        if line.startswith("$'", i) or line.startswith('$"', i):
            quoted = True
            quote = line[i + 1]
            k = i + 2
            raw: list[str] = []
            while k < n:
                if line[k] == "\\" and k + 1 < n:
                    raw.append(line[k])
                    raw.append(line[k + 1])
                    k += 2
                    continue
                if line[k] == quote:
                    break
                raw.append(line[k])
                k += 1
            body = "".join(raw)
            if quote == "'":
                body = _decode_ansi_c(body)
            out.append(body)
            i = k + 1 if k < n and line[k] == quote else k
            continue
        if line[i] == "\\":
            quoted = True
            if i + 1 < n:
                out.append(line[i + 1])
                i += 2
            else:
                i += 1
            continue
        if line[i] == "'":
            quoted = True
            i += 1
            while i < n and line[i] != "'":
                out.append(line[i])
                i += 1
            if i < n and line[i] == "'":
                i += 1
            continue
        if line[i] == '"':
            quoted = True
            i += 1
            while i < n and line[i] != '"':
                if line[i] == "\\" and i + 1 < n and line[i + 1] in "$`\"\\":
                    out.append(line[i + 1])
                    i += 2
                    continue
                out.append(line[i])
                i += 1
            if i < n and line[i] == '"':
                i += 1
            continue
        out.append(line[i])
        i += 1
    word = "".join(out)
    if not word:
        return None
    return word, quoted, i


def _heredoc_delimiters(
    line: str,
    in_single: bool = False,
    in_double: bool = False,
) -> tuple[list[tuple[str, bool, bool]], bool, bool]:
    """Heredoc delimiters opened on this line, outside quotes.

    Quote state is carried across physical lines. Each item is
    (delimiter, strip_leading_tabs, quoted). ``<<<`` is skipped.
    ``<<`` inside a comment or ``$((`` is not a redirection.
    """
    line = line.rstrip("\r\n")
    delims: list[tuple[str, bool, bool]] = []
    i = 0
    n = len(line)
    arith = 0
    while i < n:
        c = line[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = True
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if arith == 0 and c == "#" and _starts_comment(line, i):
            break
        if c == "$" and i + 2 < n and line[i + 1 : i + 3] == "((":
            arith += 1
            i += 3
            continue
        if arith:
            if c == ")" and i + 1 < n and line[i + 1] == ")":
                arith -= 1
                i += 2
                continue
            i += 1
            continue
        if c == "<" and i + 1 < n and line[i + 1] == "<":
            if i + 2 < n and line[i + 2] == "<":
                i += 3
                continue
            j = i + 2
            strip_tabs = False
            if j < n and line[j] == "-":
                strip_tabs = True
                j += 1
            while j < n and line[j] in " \t":
                j += 1
            if j >= n:
                i = j
                continue
            parsed = _read_heredoc_word(line, j)
            if parsed is None:
                i = j + 1
                continue
            word, word_quoted, end = parsed
            delims.append((word, strip_tabs, word_quoted))
            i = end
            continue
        i += 1
    return delims, in_single, in_double


def _raw_subst_spans(line: str) -> list[str]:
    """``$(…)`` and backtick spans, with quotes treated as ordinary characters.

    Unquoted heredoc bodies expand these even when the source text is quoted.
    """
    spans: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if line[i] == "`":
            j = line.find("`", i + 1)
            if j == -1:
                break
            spans.append(line[i : j + 1])
            i = j + 1
            continue
        if line.startswith("$(", i):
            body, end = _matching_paren_body(line, i + 2)
            if body is None:
                break
            spans.append(line[i:end])
            i = end
            continue
        i += 1
    return spans


def _emit_unquoted_heredoc_expansions(out: list[str], body_lines: list[str]) -> None:
    # Join first so ``$(`` … ``)`` and backticks can span physical lines.
    for span in _raw_subst_spans("\n".join(body_lines)):
        out.append(span + "\n")


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies so their text is not parsed as shell commands.

    An unquoted body still runs command substitutions, so those spans are kept.
    A quoted delimiter, including ``<<$'EOF'``, does not expand its body.
    """
    lines = command.splitlines(keepends=True)
    out: list[str] = []
    pending: list[tuple[str, bool, bool]] = []
    body_lines: list[str] = []
    in_single = False
    in_double = False
    for line in lines:
        if pending:
            delim, strip_tabs, quoted = pending[0]
            body = line.rstrip("\r\n")
            check = body.lstrip("\t") if strip_tabs else body
            if check == delim:
                pending.pop(0)
                if not quoted:
                    _emit_unquoted_heredoc_expansions(out, body_lines)
                body_lines = []
            else:
                body_lines.append(body)
            continue
        body_lines = []
        found, in_single, in_double = _heredoc_delimiters(line, in_single, in_double)
        pending.extend(found)
        out.append(line)
    if pending and not pending[0][2]:
        _emit_unquoted_heredoc_expansions(out, body_lines)
    return "".join(out)


def _shell_segments(command: str) -> list[str]:
    """Split on ``&&``, ``||``, ``;``, ``|``, ``&``, and newlines outside quotes.

    Heredoc bodies are removed first. A ``;`` inside a quoted title stays put.
    """
    return [seg for seg, _sep in _shell_segments_seps(command)]


def _join_line_continuations(text: str) -> str:
    """Drop backslash-newline pairs outside single quotes, as bash does.

    ``git add -A && \\<newline> git commit`` is one logical line; left in, the
    continuation would become argv0 of the next segment and hide the commit.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_ansi = False  # $'…': backslash escapes apply, \' does not close it
    in_double = False
    while i < n:
        c = text[i]
        if in_ansi:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == "'":
                in_ansi = False
            i += 1
            continue
        if in_single:
            out.append(c)
            if c == "'":
                in_single = False
            i += 1
            continue
        if c == "$" and not in_double and i + 1 < n and text[i + 1] == "'":
            in_ansi = True
            out.append("$'")
            i += 2
            continue
        if c == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            out.append(c)
            out.append(text[i + 1])
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = True
        elif c == '"':
            in_double = not in_double
        out.append(c)
        i += 1
    return "".join(out)


def _shell_segments_seps(command: str) -> list[tuple[str, str]]:
    """Like :func:`_shell_segments`, with the separator that FOLLOWS each segment
    (``&&``, ``||``, ``;``, ``|``, ``&``, ``\\n`` or ``""`` at the end)."""
    # $'…' (ANSI-C) quoting is normalized first so an escaped \' cannot flip quote state.
    command = _expand_dollar_quotes(_join_line_continuations(_strip_heredoc_bodies(command)))
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False
    while i < n:
        c = command[i]
        if in_single:
            buf.append(c)
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "'":
            in_single = True
            buf.append(c)
            i += 1
            continue
        if c == '"':
            in_double = True
            buf.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            buf.append(c)
            buf.append(command[i + 1])
            i += 2
            continue
        # A comment runs to the newline. Quotes inside it must not swallow the next command.
        if c == "#" and _starts_comment(command, i):
            while i < n and command[i] != "\n":
                i += 1
            continue
        if command.startswith("&&", i) or command.startswith("||", i):
            parts.append(("".join(buf), command[i:i + 2]))
            buf = []
            i += 2
            continue
        # ``>&`` / ``&>`` / ``>|`` are redirections, not ``&`` or ``|`` separators.
        if c == "|" and buf and buf[-1] == ">":
            buf.append(c)
            i += 1
            continue
        if c == "&" and (
            (buf and buf[-1] in "><") or (i + 1 < n and command[i + 1] in "><")
        ):
            buf.append(c)
            i += 1
            continue
        if c in ";|&\n":
            parts.append(("".join(buf), c))
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    parts.append(("".join(buf), ""))
    return [(p.strip(), sep) for p, sep in parts if p and p.strip()]


_REDIR_START = re.compile(r"^(?:[0-9]*[<>]|&[<>])")
_REDIR_NEEDS_TARGET = re.compile(
    r"(?:[0-9]*[<>]{1,2}|[0-9]*[<>]&|&[<>]{1,2}|<>|>\|)$"
)
# A here-string operator with nothing glued on consumes the next word.
_HERE_STRING = re.compile(r"^[0-9]*<<<$")


def _is_redirect(token: str) -> bool:
    return _REDIR_START.match(token) is not None


def _skip_one_redirect(toks: list[str], i: int) -> int:
    """Skip one redirection. A bare operator consumes the next token as its target."""
    if i >= len(toks) or not _is_redirect(toks[i]):
        return i
    token = toks[i]
    i += 1
    if (
        _HERE_STRING.fullmatch(token) or _REDIR_NEEDS_TARGET.fullmatch(token)
    ) and i < len(toks):
        i += 1
    return i


def _tokens(segment: str) -> list[str] | None:
    """Quote-aware argv split. ``None`` when the segment is not valid shell."""
    raw = _expand_dollar_quotes(segment).replace("`", " ")
    try:
        parts = shlex.split(raw, posix=True)
    except ValueError:
        return None
    out: list[str] = []
    for t in parts:
        if t == "|":
            break
        out.append(t)
    return out


def _argv0_base(token: str) -> str:
    """Basename of argv0, strip trailing .exe (Windows)."""
    base = Path(token.replace("\\", "/")).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _tokens_loose(segment: str) -> list[str]:
    """Whitespace split that keeps an unclosed quote as one trailing token.

    Used only after :func:`shlex.split` fails, so ``git -C repo commit -m "``
    still exposes ``commit`` instead of failing open.
    """
    raw = _expand_dollar_quotes(segment).replace("`", " ")
    out: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(raw)
    quote: str | None = None
    while i < n:
        c = raw[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                buf.append(raw[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            else:
                buf.append(c)
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            buf.append(raw[i + 1])
            i += 2
            continue
        if c in " \t\n":
            if buf:
                out.append("".join(buf))
                buf = []
            i += 1
            continue
        if c == "|" and not buf:
            break
        buf.append(c)
        i += 1
    if buf:
        out.append("".join(buf))
    return out


def _after_prefix(toks: list[str], i: int, prefix: str) -> tuple[int, bool]:
    """Skip options of a shell prefix. The bool is True when a nested command is gated.

    ``env -S 'git commit'`` carries the real command in the option value, so that
    value is parsed instead of skipped.
    """
    flags = _PREFIX_VALUE_FLAGS.get(prefix, frozenset())
    while i < len(toks) and toks[i].startswith("-"):
        flag = toks[i]
        name, sep, inline = flag.partition("=")
        if prefix == "env" and name in ("-S", "--split-string"):
            payload = inline if sep else (toks[i + 1] if i + 1 < len(toks) else "")
            if payload and is_gated_command(payload):
                return i, True
            i += 1 if sep else 2
            continue
        if not sep and name in flags:
            i += 2
            continue
        i += 1
    # timeout's DURATION operand is mandatory, so the first non-option token is never
    # the command — even when it is a variable ("$T") or "inf".
    for _ in range(_PREFIX_POSITIONAL.get(prefix, 0)):
        if i < len(toks):
            i += 1
    if prefix == "rtk" and i < len(toks) and toks[i] == "proxy":
        i += 1
    return i, False


def _matching_paren_body(text: str, start: int) -> tuple[str | None, int]:
    """Body inside a paren that opened just before ``start``. ``(body, index_after)``."""
    depth = 1
    i = start
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = True
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return None, n


def _command_subst_bodies(text: str) -> list[str]:
    """Bodies of ``$(…)``, backticks, and process substitutions outside single quotes.

    Command substitutions run inside double quotes. A single-quoted
    ``$(git commit)`` does not.
    """
    bodies: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if c == "\\" and i + 1 < n and (in_double or c == "\\"):
            i += 2
            continue
        if in_double and c == '"':
            in_double = False
            i += 1
            continue
        if not in_double and c == "'":
            in_single = True
            i += 1
            continue
        if not in_double and c == '"':
            in_double = True
            i += 1
            continue
        if c == "`":
            j = i + 1
            buf: list[str] = []
            while j < n and text[j] != "`":
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                buf.append(text[j])
                j += 1
            bodies.append("".join(buf))
            i = j + 1 if j < n else j
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            body, end = _matching_paren_body(text, i + 2)
            if body is not None:
                bodies.append(body)
            i = end
            continue
        if not in_double and c in "<>" and i + 1 < n and text[i + 1] == "(":
            body, end = _matching_paren_body(text, i + 2)
            if body is not None:
                bodies.append(body)
            i = end
            continue
        i += 1
    return bodies


def _segment_has_gated_subst(segment: str) -> bool:
    for body in _command_subst_bodies(segment):
        if body and body != segment and is_gated_command(body):
            return True
    return False


def _shell_c_payload(toks: list[str]) -> str | None:
    """Script body of ``bash -c``, including ``-lc``, ``-o name -c``, and ``-c'script'``."""
    j = 1
    while j < len(toks):
        t = toks[j]
        if t in ("-o", "-O", "+o", "+O", "--rcfile", "--init-file"):
            j += 2
            continue
        if t.startswith("--rcfile=") or t.startswith("--init-file="):
            j += 1
            continue
        if t.startswith("--"):
            j += 1
            continue
        if t.startswith("-") and t != "-":
            flags = t[1:]
            if "c" in flags:
                attached = flags.split("c", 1)[1]
                if attached:
                    return attached
                return toks[j + 1] if j + 1 < len(toks) else None
            j += 1
            continue
        break
    return None


_DIR_CHANGERS = frozenset({"cd", "pushd", "popd"})
# Shell reserved words that can start a segment and precede the real command
# (`if cd x; then git commit; fi`, `! git commit`, `do git commit; done`).
_RESERVED_WORDS = frozenset({"!", "if", "then", "elif", "else", "do", "while", "until"})
# A `case` arm pattern that opens a segment: `x)`, `*)`, `a|b)`, `(x)`.
_CASE_ARM = re.compile(r"^\(?[^\s()]*\)$")


_GIT_LOCATION_ENV = ("GIT_DIR=", "GIT_WORK_TREE=", "GIT_INDEX_FILE=")
_DIR_CHANGE_TEXT = re.compile(
    r"(^|[\s;&|(`{])(cd|pushd|popd)(\s|$|[;&|)}])"
    r"|(^|\s)(-C\S*|--git-dir|--work-tree|--chdir)(\s|=|$)"
    r"|\b(GIT_DIR|GIT_WORK_TREE)="
)


def _text_changes_dir(text: str) -> bool:
    """Loose: does nested shell text change directory / point git elsewhere?"""
    return bool(_DIR_CHANGE_TEXT.search(_strip_heredoc_bodies(text)))


def _git_c_target(toks: list[str], here: Path) -> Path | None:
    """Apply ``git -C <dir>`` / ``-C<dir>`` global options. ``None`` = undeterminable."""
    j = 1
    while j < len(toks) and toks[j].startswith("-"):
        tok = toks[j]
        name, sep_eq, _val = tok.partition("=")
        if name in ("--git-dir", "--work-tree"):
            return None  # no reliable checkout mapping
        if tok == "-C" or (tok.startswith("-C") and len(tok) > 2):
            value = tok[2:] if len(tok) > 2 else (toks[j + 1] if j + 1 < len(toks) else "")
            if not value or "$" in value:
                return None
            here = (here / Path(value).expanduser()).resolve()
            j += 1 if len(tok) > 2 else 2
            continue
        if name in ("-c", "--exec-path", "--namespace") and not sep_eq:
            j += 2
            continue
        j += 1
    return here


def gated_command_dirs(command: str, cwd: Path | str) -> list[Path] | None:
    """The directory each gated part of ``command`` runs in.

    The stamp must be checked in the checkout the commit / PR actually happens in:
    ``cd ../other-worktree && gh pr create`` must not be judged by the starting
    checkout's stamp. Parsed from tokens, never from message text: literal
    ``cd``/``pushd`` targets and ``git -C <dir>`` / ``-C<dir>`` (also behind
    env/sudo/timeout/… wrappers) are followed. A directory change only counts when an
    unbroken ``&&`` chain links it to the gated command (``cd x || git commit``,
    ``cd x; git commit``, ``cd x | …`` are ambiguous). ``None`` — callers must fail
    closed — when the directory cannot be determined: a variable, ``cd -``, ``popd``,
    ``env -C``, ``GIT_DIR=``/``GIT_WORK_TREE=``, ``--git-dir``/``--work-tree``, or a
    *gated* substitution / group / ``sh -c`` payload that itself changes directory.
    Returns ``[]`` when nothing is gated.
    """
    if not is_gated_command(command):
        return []
    base = Path(cwd)
    # Gated substitutions run in the current directory unless they move themselves.
    for body in _command_subst_bodies(_strip_heredoc_bodies(command)):
        if body and is_gated_command(body) and _text_changes_dir(body):
            return None
    cur: Path | None = base
    moved = False
    depth = 0  # inside ( … ) / { … } spanning segments
    dirs: list[Path] = []
    prev_sep = ""
    for seg, sep in _shell_segments_seps(command):
        if moved and prev_sep and prev_sep != "&&":
            cur = None
        prev_sep = sep
        opened = len(seg) - len(seg.lstrip("({ "))
        if seg[:1] in "({":
            depth += 1
        inner = seg.lstrip("({ ").rstrip()
        closes = inner.endswith((")", "}")) and depth > 0
        inner = inner.rstrip(")} ") if closes else inner
        gated_here = is_gated_command(inner, include_subst=False)
        toks = _tokens(inner)
        if toks is None:
            if gated_here:
                return None
            if re.match(r"\s*(cd|pushd|popd)\b", inner):
                moved = True
                cur = None  # an unparsable directory change: where we are is unknown
            if closes:
                depth -= 1
            continue
        i = 0
        while i < len(toks):
            t = toks[i]
            if "=" in t and not t.startswith("-"):
                if t.startswith(_GIT_LOCATION_ENV) and gated_here:
                    return None
                i += 1
                continue
            if t == "case" and "in" in toks[i:]:
                i = toks.index("in", i) + 1  # `case WORD in PATTERN) cmd`
                continue
            if t in _RESERVED_WORDS or (
                _CASE_ARM.match(t) and (i == 0 or toks[i - 1] == "in")
            ):
                i += 1
                continue
            low = t.lower()
            if low in _SHELL_PREFIXES:
                if low == "env" and gated_here:
                    j = i + 1
                    while j < len(toks) and toks[j].startswith("-"):
                        opt = toks[j]
                        if opt in ("-C", "--chdir") or opt.startswith("--chdir=") or (
                            opt.startswith("-C") and len(opt) > 2
                        ):
                            return None
                        j += 1
                i, _nested = _after_prefix(toks, i + 1, low)
                continue
            break
        toks = toks[i:]
        head = _argv0_base(toks[0]) if toks else ""
        if inner.split(None, 1)[:1] and inner.split(None, 1)[0] in ("if", "while", "until", "for", "case"):
            depth += 1  # a compound command: a move inside it cannot be followed
            opened = 1
        if inner.split(None, 1)[:1] and inner.split(None, 1)[0] in ("fi", "done", "esac") and depth > 0:
            depth -= 1
        if head in _DIR_CHANGERS:
            if depth > 0 or opened:
                return None  # a move inside a group: scope cannot be followed
            args = []
            k = 1
            while k < len(toks):
                if _is_redirect(toks[k]):  # `pushd /x >/dev/null`, `cd /x 2>/dev/null`
                    k = _skip_one_redirect(toks, k)
                    continue
                if not toks[k].startswith("-"):
                    args.append(toks[k])
                k += 1
            moved = True
            if head == "popd" or len(args) != 1 or "$" in args[0] or args[0] == "-" or cur is None:
                cur = None
            else:
                cur = (cur / Path(args[0]).expanduser()).resolve()
        elif gated_here:
            if cur is None:
                return None
            here: Path | None = cur
            if head in ("bash", "sh", "zsh", "dash"):
                payload = _shell_c_payload(toks)
                if payload and _text_changes_dir(payload):
                    return None
            elif head in _ARG_RUNNERS:
                # -C / --git-dir / --work-tree, and uv's --directory, move the command.
                if re.search(r"(^|\s)(-C\S*|--git-dir|--work-tree|--directory)(\s|=|$)", inner):
                    return None
            elif head == "git":
                here = _git_c_target(toks, cur)
                if here is None:
                    return None
            dirs.append(here)
        elif head == "git" and depth > 0 and _git_c_target(toks, base) != base:
            return None
        if closes:
            depth -= 1
    if dirs:
        return dirs
    return [cur] if cur is not None else None


_GH_VALUE_FLAGS = frozenset({"-R", "--repo", "--hostname"})


def _gh_pr_create_rest(toks: list[str], k: int) -> list[str] | None:
    """Arguments after ``gh [global opts] pr create`` (``toks[k]`` is ``gh``), else None."""
    def skip_flags(j: int) -> int:
        while j < len(toks) and toks[j].startswith("-"):
            name, eq, _v = toks[j].partition("=")
            j += 2 if (name in _GH_VALUE_FLAGS and not eq) else 1
        return j

    j = skip_flags(k + 1)  # gh [-R o/r] pr …
    if j >= len(toks) or toks[j].lower() != "pr":
        return None
    j = skip_flags(j + 1)  # gh pr [-R o/r] create …
    if j < len(toks) and toks[j].lower() == "create":
        return toks[j + 1:]
    return None


def command_creates_pr(command: str) -> bool:
    """True when any segment runs ``gh pr create`` (also behind prefixes/wrappers)."""
    for seg in _shell_segments(command):
        if not is_gated_command(seg, include_subst=False):
            continue
        toks = _tokens(seg) or _tokens_loose(seg)
        for k, t in enumerate(toks):
            if _argv0_base(t.lstrip("({")) in ("bash", "sh", "zsh", "dash"):
                payload = _shell_c_payload(toks[k:])
                if payload and command_creates_pr(payload):
                    return True
            if _argv0_base(t.lstrip("({")) == "gh":
                stripped = [x.lstrip("({") for x in toks]
                if _gh_pr_create_rest(stripped, k) is not None:
                    return True
                api_rest = _gh_api_rest(stripped, k)
                if api_rest is not None and _gh_api_creates_pr(api_rest):
                    return True
    for body in _command_subst_bodies(_strip_heredoc_bodies(command)):
        if body and body != command and command_creates_pr(body):
            return True
    return False


def pr_head_problem(command: str, root: Path) -> str | None:
    """Why an explicit ``gh pr create --head/-H <branch>`` is not the reviewed checkout.

    The stamp covers the current checkout's HEAD; a PR from another branch publishes
    commits nobody reviewed. ``owner:branch`` or a variable cannot be checked here.
    """
    for body in _command_subst_bodies(_strip_heredoc_bodies(command)):
        if body and body != command:
            problem = pr_head_problem(body, root)
            if problem:
                return problem
    for seg in _shell_segments(command):
        toks = [t.lstrip("({") for t in (_tokens(seg) or [])]
        for k, t in enumerate(toks):  # bash -c 'gh pr create --head …'
            if _argv0_base(t) in ("bash", "sh", "zsh", "dash"):
                payload = _shell_c_payload(toks[k:])
                problem = pr_head_problem(payload, root) if payload else None
                if problem:
                    return problem
        try:
            k = next(i for i, t in enumerate(toks) if _argv0_base(t) == "gh")
        except StopIteration:
            continue
        api_rest = _gh_api_rest(toks, k)
        if api_rest is not None and _gh_api_creates_pr(api_rest):
            return (
                "a PR opened through `gh api` cannot be checked against the reviewed "
                "checkout — commit the reviewed snapshot and use `gh pr create`"
            )
        rest = _gh_pr_create_rest(toks, k)
        if rest is None:
            continue
        head = None
        for i, t in enumerate(rest):
            if t in ("--head", "-H") and i + 1 < len(rest):
                head = rest[i + 1]
                # An unquoted $(…) is split into words: rejoin it.
                j = i + 2
                while head.startswith("$(") and not head.endswith(")") and j < len(rest):
                    head = f"{head} {rest[j]}"
                    j += 1
            elif t.startswith("--head="):
                head = t.split("=", 1)[1]
            elif t.startswith("-H") and len(t) > 2:
                head = t[2:]
        if head is None:
            continue
        # gh -R / --repo picks a repository this checkout's remote-tracking refs say
        # nothing about: with an explicit --head (no push) its branch cannot be verified.
        if any(t in ("-R", "--repo") or t.startswith("--repo=") or (t.startswith("-R") and len(t) > 2)
               for t in toks[k:]) or any(t.startswith("GH_REPO=") for t in toks[:k]) or os.environ.get("GH_REPO"):
            return (
                f"--head {head} with -R/--repo: that repository's branch cannot be checked "
                "against the reviewed commit — omit --head (gh pushes the current branch) "
                "or open the PR from a checkout of that repository"
            )
        if head in ("$(git branch --show-current)", "$(git rev-parse --abbrev-ref HEAD)"):
            head = _git(root, "branch", "--show-current", check=False).strip()
        elif "$(" not in head:
            head = head.rstrip(")}")  # the closing paren / brace of a ( … ) / { … } group
        if not head or "$" in head or ":" in head:
            return f"cannot verify --head {head!r} against the reviewed checkout"
        tip = _git(root, "rev-parse", "--verify", "-q", f"refs/heads/{head}", check=False).strip()
        here = _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
        if not tip or tip != here:
            return f"--head {head} is not the reviewed HEAD of this checkout"
        # With an explicit --head gh does not push: GitHub publishes whatever the remote
        # branch holds. Require the (last-fetched) remote-tracking branch to BE the
        # reviewed commit, so a stale or divergent remote branch cannot be opened.
        # Every remote's branch of exactly this name must BE the reviewed commit (and at
        # least one must exist): a stale origin/<head> or a divergent fork/<head> could be
        # what gh publishes. The configured upstream is not consulted (a branch cut from
        # origin/main tracks origin/main, which says nothing about origin/<head>).
        tips = []
        for remote in _git(root, "remote", check=False).split():
            tip_r = _git(root, "rev-parse", "--verify", "-q",
                         f"refs/remotes/{remote}/{head}", check=False).strip()
            if tip_r:
                tips.append(tip_r)
        if not tips or any(t != here for t in tips):
            return (
                f"--head {head}: the pushed branch is not the reviewed commit — run "
                "`git push` as its OWN command first (the hook checks before a chained push "
                "runs), or omit --head so gh pushes the current branch"
            )
    return None


def _alias_runs_commit(value: str) -> bool:
    """``alias.<name>=<…commit…>`` given to ``git -c``."""
    name, eq, val = value.partition("=")
    return bool(eq) and name.lower().startswith("alias.") and bool(
        re.search(r"(?<![\w-])commit(-tree)?(?![\w-])", val, re.IGNORECASE)
    )


_GH_API_VALUE_FLAGS = frozenset(
    {"-H", "--header", "-q", "--jq", "-t", "--template", "--hostname", "--cache",
     "-p", "--preview", "-R", "--repo"}
)
_GH_API_BODY_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})


def _gh_api_creates_pr(args: list[str]) -> bool:
    """True when ``gh api <args>`` opens a pull request.

    REST ``POST repos/{owner}/{repo}/pulls`` (gh defaults to POST once a body field is
    given) or a GraphQL ``createPullRequest`` mutation. An endpoint or method held in a
    variable fails closed.
    """
    method: str | None = None
    has_body = False
    endpoint: str | None = None
    i = 0
    while i < len(args):
        t = args[i]
        name, eq, val = t.partition("=")
        if name in ("-X", "--method"):
            method = (val if eq else (args[i + 1] if i + 1 < len(args) else "")).upper()
            i += 1 if eq else 2
            continue
        if t.startswith("-X") and len(t) > 2:
            method = t[2:].upper()
            i += 1
            continue
        if name in _GH_API_BODY_FLAGS:
            has_body = True
            i += 1 if eq else 2
            continue
        if t[:2] in ("-f", "-F") and len(t) > 2:
            has_body = True
            i += 1
            continue
        if name in _GH_API_VALUE_FLAGS:
            i += 1 if eq else 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        if endpoint is None:
            endpoint = t
        i += 1
    if not endpoint:
        return False
    ep = endpoint.lower().split("?", 1)[0].rstrip(")/")
    if ep == "graphql":
        return any("createpullrequest" in a.lower() for a in args)
    if not (re.search(r"(^|/)pulls$", ep) or "$" in ep):
        return False
    effective = method or ("POST" if has_body else "GET")
    return effective == "POST" or "$" in effective


def _gh_api_rest(toks: list[str], k: int) -> list[str] | None:
    """Arguments after ``gh [global opts] api`` (``toks[k]`` is ``gh``), else None."""
    j = k + 1
    while j < len(toks) and toks[j].startswith("-"):
        name, eq, _v = toks[j].partition("=")
        j += 2 if (name in _GH_VALUE_FLAGS and not eq) else 1
    if j < len(toks) and toks[j].lower() == "api":
        return toks[j + 1:]
    return None


def is_gated_command(command: str, *, include_subst: bool = True) -> bool:
    """True if a shell segment runs ``git commit`` or ``gh pr create``.

    Avoids false positives like ``echo git commit`` (search-anywhere regex).
    Skips common git/gh global flags so ``git --no-pager commit`` is still gated.
    """
    if not command or not command.strip():
        return False
    parse_failed = False
    for seg in _shell_segments(command):
        if include_subst and _segment_has_gated_subst(seg):
            return True
        toks = _tokens(seg)
        if toks is None:
            # Unbalanced quotes used to fall back to str.split() and fail open
            # (a ";" inside a title hid ``gh pr create``). Walk a loose split,
            # then fail closed on the raw text if that still misses.
            parse_failed = True
            toks = _tokens_loose(seg)
        # Drop env assignments (FOO=bar) and common prefixes, including their options.
        i = 0
        while i < len(toks):
            t = toks[i]
            if "=" in t and not t.startswith("-"):
                i += 1
                continue
            if t == "case" and "in" in toks[i:]:
                i = toks.index("in", i) + 1  # `case WORD in PATTERN) cmd`
                continue
            if t in _RESERVED_WORDS or (
                _CASE_ARM.match(t) and (i == 0 or toks[i - 1] == "in")
            ):
                i += 1
                continue
            if t.lower() in _SHELL_PREFIXES:
                i, nested = _after_prefix(toks, i + 1, t.lower())
                if nested:
                    return True
                continue
            break
        toks = toks[i:]
        k = 0
        while k < len(toks) and _is_redirect(toks[k]):
            k = _skip_one_redirect(toks, k)
        toks = toks[k:]
        # Brace group `{ git commit; }` and subshell `(git commit)`.
        while toks and toks[0] == "{":
            toks = toks[1:]
        while toks and toks[0].startswith("("):
            peeled = toks[0].lstrip("(")
            if peeled:
                toks[0] = peeled
                break
            toks = toks[1:]
        if not toks:
            continue
        head = _argv0_base(toks[0])

        # git's dashed builtins: `git-commit`, `/usr/lib/git-core/git-commit`, plumbing
        # `git-commit-tree` (with `update-ref` it makes a commit the pre-commit hook never sees).
        if head in ("git-commit", "git-commit-tree"):
            return True

        # xargs / find -exec / parallel / watch run a command taken from their
        # arguments; their option grammars vary, so gate on the loose text.
        if head in _ARG_RUNNERS and _arg_runner_gated(toks[1:]):
            return True

        # bash/sh/zsh -c|-lc 'git commit …'  → recurse into the payload string
        if head in ("bash", "sh", "zsh", "dash"):
            payload = _shell_c_payload(toks)
            if payload and is_gated_command(payload):
                return True

        # git commit — skip ALL leading global options before the subcommand
        if head == "git":
            j = 1
            while j < len(toks):
                t = toks[j]
                # ``(git commit)`` tokenizes as ``commit)``.
                tl = t.lower().rstrip(")")
                if tl in ("commit", "commit-tree"):
                    return True
                # `git -c alias.c=commit c …` defines and runs a commit alias inline.
                if t == "-c" and j + 1 < len(toks) and _alias_runs_commit(toks[j + 1]):
                    return True
                if _is_redirect(t):
                    j = _skip_one_redirect(toks, j)
                    continue
                if not t.startswith("-"):
                    # First non-option is a different subcommand (status, add, …)
                    break
                # Global flags with a separate value. Preserve case for -C vs -c:
                # after split we still have original case in toks.
                if t == "-C" or t == "-c" or tl in (
                    "--git-dir",
                    "--work-tree",
                    "--namespace",
                    "--config-env",
                    "--super-prefix",
                ):
                    # --git-dir=foo form
                    if "=" in t:
                        j += 1
                    else:
                        j += 2
                    continue
                if tl.startswith("--git-dir=") or tl.startswith("--work-tree="):
                    j += 1
                    continue
                # Flag without value (--no-pager, --paginate, -p, …)
                j += 1
            continue

        # gh pr create — skip globals until pr/create
        if head == "gh":
            j = 1
            while j < len(toks):
                t = toks[j]
                tl = t.lower().rstrip(")")
                if tl == "pr":
                    # next meaningful token should be create (skip more globals between?)
                    k = j + 1
                    while k < len(toks) and toks[k].startswith("-"):
                        # gh pr [-R o/r | --repo o/r | --repo=o/r] create …
                        name, eq, _v = toks[k].partition("=")
                        if name in _GH_VALUE_FLAGS and not eq:
                            k += 2
                            continue
                        if toks[k].startswith("--") and "=" not in toks[k] and k + 1 < len(toks) and not toks[k + 1].startswith("-"):
                            # unknown long flag: assume it takes a value (fails closed:
                            # the next token is then checked as the subcommand)
                            k += 1
                        k += 1
                    if k < len(toks) and toks[k].lower().rstrip(")") == "create":
                        return True
                    break
                if tl == "api":
                    # `gh api -X POST repos/o/r/pulls …` / GraphQL createPullRequest.
                    if _gh_api_creates_pr(toks[j + 1:]):
                        return True
                    break
                if _is_redirect(t):
                    j = _skip_one_redirect(toks, j)
                    continue
                if t.startswith("-"):
                    # -R owner/repo / --repo owner/repo
                    if tl in ("-r", "--repo") or t == "-R":
                        j += 2 if "=" not in t else 1
                        continue
                    if tl.startswith("--repo="):
                        j += 1
                        continue
                    j += 1
                    continue
                break
    if parse_failed and _PLAIN_GATED.search(command):
        return True
    return False


# --- anti-forgery: tool calls that would write protected gate state ---------------

_PROTECTED_LOWER = frozenset(n.lower() for n in PROTECTED_STATE_FILES)
_PROTECTED_ALT = "|".join(re.escape(n) for n in PROTECTED_STATE_FILES)
_PROTECTED_NAME = re.compile(rf"(?<![\w-])(?:{_PROTECTED_ALT})(?![\w.-])", re.IGNORECASE)
_STATE_DIR_ANY = re.compile(r"\.ralph/+state(?:/|$)", re.IGNORECASE)
_STATE_DIR_ONLY = re.compile(r"(?:^|/)\.ralph/+state/*$", re.IGNORECASE)
_STATE_GLOB = re.compile(r"\.ralph/+state/+[^/\s]*[*?\[{]", re.IGNORECASE)
# Output redirection into a protected file (`>`, `>>`, `>|`, `&>`, `2>` …).
_REDIR_INTO_PROTECTED = re.compile(
    rf"[0-9&]?>{{1,2}}\|?\s*[^\s;&|<>]*(?<![\w-])(?:{_PROTECTED_ALT})(?![\w.-])", re.IGNORECASE
)
_COPY_TOOLS = frozenset({"cp", "mv", "install", "ln", "rsync", "ditto", "scp", "rename"})
_TOUCH_TOOLS = frozenset({"tee", "truncate", "touch", "sponge", "patch", "dd"})
_EDITORS = frozenset({"ed", "ex", "vi", "vim", "nvim", "nano", "emacs", "pico", "micro"})
_INTERPRETER = re.compile(
    r"^(python\d*(\.\d+)?|pypy\d*|node|nodejs|deno|bun|ruby|perl|php|lua|tclsh|osascript|"
    r"pwsh|powershell)$"
)
_SHELLS = ("bash", "sh", "zsh", "dash", "ksh", "fish")


_RALPH_DIR_ONLY = re.compile(r"(?:^|/)\.ralph/*(?:\.)?$", re.IGNORECASE)
# A redirect whose target is a variable / substitution (`f=.ralph/state/stamp.json;
# echo x > $f`): only consulted when the command names gate state at all.
_REDIR_TO_VAR = re.compile(r"[0-9&]?>{1,2}\|?\s*[\"']?[^\s;&|<>]*[$`]")
# Inline interpreter code that writes or shells out (python / node / ruby / perl / php …).
_CODE_WRITE = re.compile(
    r"""open\s*\([^)]*,\s*(?:mode\s*=\s*)?['"][rbt]*[wax+]"""
    r"""|\bwrite_(?:text|bytes)\b|(?<!stdout)(?<!stderr)\.write\s*\(|\bwritelines\b"""
    r"""|\bdump\s*\((?![^)]*sys\.std)|\bos\.(?:rename|replace|remove|unlink|link|symlink|open|"""
    r"""truncate|system|popen|exec\w*|spawn\w*)\b|\bshutil\.|\bsubprocess\b"""
    r"""|\.(?:rename|unlink|touch|symlink_to|hardlink_to|link_to|mkdir)\s*\("""
    r"""|\.replace\s*\([^)]*(?:\.ralph|stamp\.json|codex_|bypass\.log)|\bmkstemp\b|"""
    r"""NamedTemporaryFile|\bfs\.\w*(?:write|append|copy|rename|link|truncate|open|create)"""
    r"""|\b(?:File|IO|FileUtils|Deno|Bun)\.\w*(?:write|open|new|copy|rename|link|create|cp|mv)"""
    r"""|['"]\s*\+?>{1,2}|\bsystem\s*\(|\bexec\s*\(|`|\bfile_put_contents\b""",
    re.IGNORECASE,
)
_RALPH_DOC_MENTION = re.compile(r"\.ralph/+(?:state/+)?[\w.-]+\.(?:md|json)\b", re.IGNORECASE)


def _code_names_state(code: str) -> bool:
    """Inline code that names a protected file, the state dir, or .ralph itself (after
    dropping the agent-writable / read-only docs: ISSUES.md, PROMPT_*.md, the schema)."""
    if _mentions_protected(code):
        return True
    rest = _RALPH_DOC_MENTION.sub(
        lambda m: m.group(0) if _mentions_protected(m.group(0)) else "", _path_text(code)
    )
    return bool(re.search(r"\.ralph\b", rest, re.IGNORECASE))


def _path_text(s: str) -> str:
    """Quote-free, forward-slash form of shell text for path matching."""
    return re.sub(r"[\"']", "", s).replace("\\", "/")


def _mentions_protected(text: str) -> bool:
    t = _path_text(text)
    return bool(_PROTECTED_NAME.search(t) or _STATE_GLOB.search(t))


def is_protected_state_path(path: str | Path, root: Path | None = None) -> bool:
    """True when ``path`` (an Edit/Write target) is protected gate state.

    ``.ralph/state/stamp.json`` / ``codex_meta.json`` in ANY checkout (worktrees too);
    a relative path is resolved against ``root`` (default: cwd) and symlinks are followed,
    so a link elsewhere that points at the stamp is caught as well.
    """
    raw = str(path).replace("\\", "/")
    candidates = [raw]
    try:
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = (root or Path.cwd()) / p
        candidates.append(str(p.resolve()).replace("\\", "/"))
    except (OSError, RuntimeError, ValueError):
        pass
    for c in candidates:
        parent, _, name = c.rstrip("/").rpartition("/")
        if name.lower() in _PROTECTED_LOWER and _STATE_DIR_ONLY.search(parent or "."):
            return True
    return False


def _strip_cmd_prefixes(toks: list[str]) -> list[str]:
    i = 0
    while i < len(toks):
        t = toks[i]
        if "=" in t and not t.startswith("-"):
            i += 1
            continue
        if t in _RESERVED_WORDS or t == "{":
            i += 1
            continue
        if t.lower() in _SHELL_PREFIXES:
            i, _nested = _after_prefix(toks, i + 1, t.lower())
            continue
        break
    out = toks[i:]
    if out and out[0].startswith("("):
        out = [out[0].lstrip("(")] + out[1:] if out[0].lstrip("(") else out[1:]
    return out


def _copy_dest(args: list[str]) -> list[str]:
    """Destination operand(s) of cp/mv/install/ln/rsync: ``-t DIR`` or the last operand."""
    dests: list[str] = []
    operands: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-t", "--target-directory") and i + 1 < len(args):
            dests.append(args[i + 1])
            i += 2
            continue
        if a.startswith("--target-directory="):
            dests.append(a.split("=", 1)[1])
            i += 1
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        operands.append(a)
        i += 1
    if operands:
        dests.append(operands[-1])
    return dests


# An input redirection / heredoc / here-string in a segment (not `<(` process substitution).
_STDIN_REDIRECT = re.compile(r"(?:^|\s)[0-9]*<(?!\()")
# Interpreter flags after which no program is read from stdin.
_NO_STDIN_PROGRAM_FLAGS = frozenset({"--version", "-V", "--help", "-h", "-VV", "-m"})


_INPUT_REDIR = re.compile(r"^[0-9]*<(?![(>])")


def _drop_input_redirects(args: list[str]) -> list[str]:
    """``args`` without input redirections and their source operands (``<`` / ``0<`` /
    ``<<<`` take the next word; ``<file`` / ``<&3`` / ``<<EOF`` are one word)."""
    out: list[str] = []
    k = 0
    while k < len(args):
        m = _INPUT_REDIR.match(args[k])
        if m:
            k += 1 if args[k][m.end():].lstrip("<") else 2
            continue
        out.append(args[k])
        k += 1
    return out


def _segment_writes_stamp(
    seg: str, whole_mentions: bool, depth: int, piped: bool = False
) -> bool:
    if _REDIR_INTO_PROTECTED.search(_path_text(seg)):
        return True
    toks = _tokens(seg)
    if toks is None:
        # Unparsable but near gate state: fail closed.
        return _mentions_protected(seg) or bool(_STATE_DIR_ANY.search(_path_text(seg)))
    toks = _strip_cmd_prefixes(toks)
    if not toks:
        return False
    head = _argv0_base(toks[0])
    args = toks[1:]
    mention = any(_mentions_protected(a) for a in args)
    if head in _SHELLS:
        payload = _shell_c_payload(toks)
        if payload:
            return command_writes_stamp(payload, _depth=depth + 1)
        # `sh <<EOF … EOF` / `… | sh`: the script text is elsewhere in the command.
        return whole_mentions and ("<<" in seg or not args)
    if head in _ARG_RUNNERS:
        writer = any(
            _argv0_base(a) in _COPY_TOOLS | _TOUCH_TOOLS | _EDITORS
            or _INTERPRETER.match(_argv0_base(a))
            or _argv0_base(a) in _SHELLS
            for a in args
        )
        return writer and (mention or any(_STATE_DIR_ONLY.search(_path_text(a)) for a in args))
    if head in _COPY_TOOLS:
        dests = _copy_dest(args)
        if any(_mentions_protected(d) or _STATE_DIR_ONLY.search(_path_text(d)) for d in dests):
            return True
        # A directory copied onto .ralph/ (cp -R /tmp/fake/. .ralph/, ditto dir .ralph)
        # lands a forged state/ inside it.
        if any(_RALPH_DIR_ONLY.search(_path_text(d)) for d in dests):
            recursive = head in ("ditto", "rsync") or any(
                re.match(r"^-[A-Za-z]*[rRa]", a) or a in ("--recursive", "--archive")
                for a in args
            )
            return recursive or head in ("mv", "rename")
        return False
    if head in ("tar", "bsdtar", "gtar", "unzip", "ditto", "cpio", "pax", "7z", "7za"):
        # Archive extraction into (or naming) gate state.
        return any(
            _mentions_protected(a) or _STATE_DIR_ANY.search(_path_text(a))
            or _RALPH_DIR_ONLY.search(_path_text(a.split("=", 1)[-1]))
            for a in args
        )
    if head in ("curl", "wget", "aria2c", "http", "xh"):
        return any(
            _mentions_protected(a) or _STATE_DIR_ANY.search(_path_text(a))
            or _RALPH_DIR_ONLY.search(_path_text(a.split("=", 1)[-1]))
            for a in args
        )
    if head == "git":
        # git checkout/restore/mv/apply … writing a protected path.
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub.lower() in ("checkout", "restore", "mv", "apply", "am", "archive", "show"):
            return sub.lower() != "show" and mention
    if head == "tee":
        # tee writes its operands; an input redirect (`< f`, `<f`, `0< f`, `<<< s`) only
        # feeds stdin, so `tee out < .ralph/state/stamp.json` reads the stamp.
        return any(_mentions_protected(a) for a in _drop_input_redirects(args))
    if head in _TOUCH_TOOLS:
        return mention
    if head in ("sed", "gsed"):
        return mention and any(a.startswith(("-i", "--in-place")) or
                               (a.startswith("-") and not a.startswith("--") and "i" in a)
                               for a in args)
    if head in ("awk", "gawk"):
        return mention and any("inplace" in a for a in args)
    if head in _EDITORS:
        return mention
    if _INTERPRETER.match(head):
        inline = any(a in ("-c", "-e", "-E") or re.match(r"^-[A-Za-z]*[ce]$", a) for a in args)
        # The script operand: redirections (`< f`, `<<EOF`, `<<< s`) are not operands.
        plain: list[str] = []
        k = 0
        while k < len(args):
            if _is_redirect(args[k]):
                k = _skip_one_redirect(args, k)
                continue
            plain.append(args[k])
            k += 1
        script = next((a for a in plain if not a.startswith("-")), "")
        if not inline and script.replace("\\", "/").endswith("ralph_gate.py"):
            return False  # the gate CLI itself (stamp / codex-review write via their checks)
        if inline:
            # Read-only one-liners that merely name gate state pass; inline code that names
            # gate state (or .ralph/, e.g. after os.chdir) AND writes / shells out is refused.
            codes = [
                args[i + 1] for i, a in enumerate(args[:-1])
                if a in ("-c", "-e", "-E", "--eval", "-r") or re.match(r"^-[A-Za-z]*[ce]$", a)
            ]
            others = [a for a in args if a not in codes]
            named = any(_code_names_state(c) for c in codes) or any(
                _mentions_protected(a) or _STATE_DIR_ANY.search(_path_text(a)) for a in others
            )
            return named and any(_CODE_WRITE.search(c) for c in codes)
        if "-m" in args:
            mod_i = args.index("-m")
            if mod_i + 1 < len(args) and args[mod_i + 1] == "json.tool":
                # `python3 -m json.tool IN [OUT]`: only OUT is written.
                pos = [a for a in args[mod_i + 2:] if not a.startswith("-")]
                return len(pos) >= 2 and _mentions_protected(pos[1])
        # Inline code (-c / -e) naming the file, or a program read from a heredoc / stdin
        # (its text is elsewhere in the command) that names it. stdin is a program source
        # only when something feeds it (a pipe, `<`, a heredoc / here-string) and no
        # --version / -V / -m / script operand says otherwise: a bare `python3 --version`
        # next to `cat .ralph/state/bypass.log` writes nothing.
        stdin_fed = piped or bool(_STDIN_REDIRECT.search(seg))
        reads_stdin = (
            not inline
            and script in ("", "-")
            and stdin_fed
            and not any(a in _NO_STDIN_PROGRAM_FLAGS for a in args)
        )
        return mention or (whole_mentions and reads_stdin)
    return False


def command_writes_stamp(command: str, *, _depth: int = 0) -> bool:
    """True when a shell command would write protected gate state
    (``.ralph/state/`` + :data:`PROTECTED_STATE_FILES`: stamp.json, codex_meta.json, …) directly (redirect, tee, cp/mv/install/ln/rsync/dd, an in-place
    editor, or an interpreter whose inline / heredoc code names the file).

    The PreToolUse guard denies these: only ``tools/ralph_gate.py stamp`` / ``codex-review``
    may write gate state. Reads (``cat``, ``jq``, ``status``) and ``rm`` (which only closes
    the gate) pass. A heuristic backstop against casual forgery, not a sandbox.
    """
    if not command or not command.strip() or _depth > 8:
        return False
    text = _path_text(command)
    whole_mentions = _mentions_protected(command)
    near_state = whole_mentions or bool(_STATE_DIR_ANY.search(text))
    if not (near_state or re.search(r"\.ralph\b", text, re.IGNORECASE)):
        return False  # fast path: nothing near gate state (nor .ralph/ itself)
    if near_state and _REDIR_TO_VAR.search(_strip_heredoc_bodies(command)):
        return True  # a variable redirect target in a command that names gate state
    for body in _command_subst_bodies(_strip_heredoc_bodies(command)):
        if body and body != command and command_writes_stamp(body, _depth=_depth + 1):
            return True
    try:
        segments = _shell_segments_seps(command)
    except Exception:  # noqa: BLE001 — unparsable text near gate state fails closed
        return True
    prev_sep = ""
    for seg, sep in segments:
        if _segment_writes_stamp(seg, whole_mentions, _depth, piped=prev_sep == "|"):
            return True
        prev_sep = sep
    return False


# The name .claude/hooks/ralph_gate_guard.py looks up (its own detector misses heredoc /
# in-place awk / editor / sponge writes): keep both names bound to the one detector.
command_writes_protected_state = command_writes_stamp


@dataclass
class IssueCounts:
    open_bugs: int = 0
    open_suggestions: int = 0
    open_nits: int = 0
    fixed: int = 0
    waived: int = 0
    deferred: int = 0
    total: int = 0
    waived_items: list[dict[str, str]] = field(default_factory=list)
    deferred_items: list[dict[str, str]] = field(default_factory=list)
    # Open / deferred nits (with their scan text) for the concrete-hazard check.
    nit_items: list[dict[str, str]] = field(default_factory=list)
    # Every parsed issue (id, severity, status, description) — Codex de-duplication.
    items: list[dict[str, str]] = field(default_factory=list)
    # `### Issue` headings that do not parse; each also counts as an open bug.
    malformed: list[str] = field(default_factory=list)


def parse_issues(text: str) -> IssueCounts:
    """Parse ISSUES.md issue blocks into open severity counts."""
    counts = IssueCounts()
    if not text.strip():
        return counts

    # Split on EVERY issue-looking heading, so a malformed one never merges into (and
    # hides behind) the previous block.
    parts = re.split(r"(?=^###\s+Issue\b)", text, flags=re.IGNORECASE | re.MULTILINE)
    for block in parts:
        # A block ends at the next "## " section (e.g. ## Waived, ## Required tests).
        block = re.split(
            r"(?im)^##[ \t]+(open|waived|fixed|deferred|required tests)[ \t]*$", block, maxsplit=1
        )[0]
        first = block.split("\n", 1)[0].rstrip("\r")
        if not _ISSUE_ANY.match(first):
            continue  # preamble before the first issue
        m = _ISSUE_HEAD.match(first)
        if not m:
            counts.total += 1
            counts.open_bugs += 1
            counts.malformed.append(first.strip()[:120])
            continue
        issue_id, severity = m.group(1), m.group(2).lower()
        counts.total += 1
        sm = _STATUS_LINE.search(block)
        status = (sm.group(1).lower() if sm else "open")
        counts.items.append(
            {
                "id": issue_id,
                "severity": severity,
                "status": status,
                "description": _issue_field(block, "Description"),
                "file": _issue_field(block, "File"),
            }
        )
        if severity == "nit" and status not in ("fixed", "waived"):
            counts.nit_items.append(
                {"id": issue_id, "status": status, "scan": _DEFER_META_LINE.sub("", block)}
            )
        if status == "fixed":
            counts.fixed += 1
            continue
        if status == "waived":
            counts.waived += 1
            reason_m = re.search(
                r"^-[ \t]*Waiver-reason:[ \t]*(\S.*)$", block, re.IGNORECASE | re.MULTILINE
            )
            counts.waived_items.append(
                {
                    "id": issue_id,
                    "severity": severity,
                    "reason": (reason_m.group(1).strip() if reason_m else ""),
                }
            )
            continue
        if status == "deferred":
            counts.deferred += 1
            counts.deferred_items.append(
                {
                    "id": issue_id,
                    "severity": severity,
                    "source": _issue_field(block, "Source"),
                    "description": _issue_field(block, "Description"),
                    "reason": _issue_field(block, "Deferred-reason"),
                    "follow_up": _issue_field(block, "Follow-up"),
                    "file": _issue_field(block, "File"),
                    "scan": _DEFER_META_LINE.sub("", block),
                }
            )
            continue
        # open or unknown → open
        if severity == "bug":
            counts.open_bugs += 1
        elif severity == "suggestion":
            counts.open_suggestions += 1
        else:
            counts.open_nits += 1
    return counts


def _issue_field(block: str, name: str) -> str:
    m = re.search(
        rf"^-[ \t]*{re.escape(name)}:[ \t]*(\S.*)$", block, re.IGNORECASE | re.MULTILINE
    )
    return m.group(1).strip() if m else ""


def nit_hazard_problems(counts: "IssueCounts") -> list[str]:
    """Open / deferred nits naming a concrete determinism or golden hazard (empty = ok)."""
    problems: list[str] = []
    for item in counts.nit_items:
        hit = _NIT_HAZARD.search(item.get("scan") or "")
        if hit:
            problems.append(
                f"Issue {item['id']}: {item['status']} nit names '{hit.group(0)}', a concrete "
                "determinism/golden hazard — fix it (Status: fixed) or waive it with a "
                "Waiver-reason"
            )
    return problems


def malformed_problems(counts: "IssueCounts") -> list[str]:
    return [
        f"unparseable issue heading {h!r} (want '### Issue N — Severity: bug|suggestion|nit')"
        for h in counts.malformed
    ]


def review_pass(text: str) -> int:
    """The primary pass number recorded in ISSUES.md (`- Pass: N`), or 0."""
    m = _PASS_LINE.search(text)
    return int(m.group(1)) if m else 0


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def defer_after() -> int:
    return max(1, _env_int("RALPH_GATE_DEFER_AFTER", DEFAULT_DEFER_AFTER))


def max_deferred() -> int:
    return max(0, _env_int("RALPH_GATE_MAX_DEFERRED", DEFAULT_MAX_DEFERRED))


def deferral_problems(counts: "IssueCounts", pass_no: int) -> list[str]:
    """Why the deferred issues in ISSUES.md may not open the gate (empty = ok)."""
    items = [i for i in counts.deferred_items if i["severity"] != "nit"]
    if not items:
        return []
    problems: list[str] = []
    after = defer_after()
    if pass_no < after:
        problems.append(
            f"deferral is allowed from pass {after} on; ISSUES.md records pass {pass_no}"
        )
    cap = max_deferred()
    if len(items) > cap:
        problems.append(f"{len(items)} deferred issues (max {cap}); the change needs a human")
    for item in items:
        iid = item["id"]
        if item["source"].lower() != "codex":
            problems.append(f"Issue {iid}: only Source: codex findings may be deferred")
        if not item["reason"]:
            problems.append(f"Issue {iid}: deferred without a Deferred-reason")
        if not _FOLLOW_UP.match(item["follow_up"]):
            problems.append(
                f"Issue {iid}: Follow-up must be 'PR body' or '#<issue>' (got {item['follow_up']!r})"
            )
        path = item.get("file", "").replace("\\", "/").lower()
        if any(part in path for part in _NEVER_DEFER_PATHS):
            problems.append(f"Issue {iid}: {item['file']} is a path that is never deferred")
        hit = _NEVER_DEFER.search(item.get("scan") or item["description"])
        if hit:
            problems.append(
                f"Issue {iid}: mentions '{hit.group(0)}', a class that is never deferred"
            )
    return problems


@dataclass
class RequiredTest:
    id: str
    command: str
    why: str = ""
    status: str = "pending"  # pending | passed | waived
    waiver_reason: str = ""


@dataclass
class RequiredTestCounts:
    pending: int = 0
    passed: int = 0
    waived: int = 0
    total: int = 0
    tests: list[RequiredTest] = field(default_factory=list)
    # Test blocks that do not parse (bad heading, missing / empty Command); each also
    # counts as pending, so a malformed ledger can never reach zero pending tests.
    malformed: list[str] = field(default_factory=list)


def required_test_problems(counts: "RequiredTestCounts") -> list[str]:
    """Why the required tests may not open the gate, beyond plain pending ones."""
    problems = [f"malformed required test: {m}" for m in counts.malformed]
    problems += [
        f"Test {t.id} is waived without a Waiver-reason"
        for t in counts.tests if t.status == "waived" and not t.waiver_reason
    ]
    return problems


def parse_required_tests(text: str) -> RequiredTestCounts:
    """Parse ``## Required tests`` blocks (``### Test N``) from ISSUES.md."""
    counts = RequiredTestCounts()
    if not text.strip():
        return counts
    # Prefer content under ## Required tests if present
    section = text
    m_sec = re.search(
        r"(?is)^##\s+Required tests\s*\n(.*?)(?=^##\s+|\Z)",
        text,
        flags=re.MULTILINE,
    )
    if m_sec:
        section = m_sec.group(1)
        # Inside the section EVERY ### heading starts a block, so a misspelled heading
        # (### Tset 3, ### Test) never hides inside (and behind) the previous test.
        parts = re.split(r"(?=^###)", section, flags=re.MULTILINE)
    else:
        parts = re.split(r"(?=^###\s+Test\b)", section, flags=re.MULTILINE | re.IGNORECASE)
    for block in parts:
        first = block.split("\n", 1)[0].rstrip("\r")
        if not first.startswith("###"):
            continue  # preamble before the first block
        hm = _TEST_HEAD.match(first)
        if not hm:
            counts.malformed.append(f"unparseable test heading {first.strip()[:120]!r}")
            counts.total += 1
            counts.pending += 1
            continue
        tid = hm.group(1)
        cm = _TEST_COMMAND.search(block)
        command = cm.group(1).strip().strip("`").strip() if cm else ""
        if not command:
            counts.malformed.append(f"Test {tid} has no (or an empty) '- Command:' line")
            counts.total += 1
            counts.pending += 1
            continue
        wm = _TEST_WHY.search(block)
        sm = _STATUS_LINE.search(block)
        status = (sm.group(1).lower() if sm else "pending")
        rm = _WAIVER_REASON.search(block)
        t = RequiredTest(
            id=tid,
            command=command,
            why=(wm.group(1).strip() if wm else ""),
            status=status,
            waiver_reason=(rm.group(1).strip() if rm else ""),
        )
        counts.tests.append(t)
        counts.total += 1
        if status == "passed":
            counts.passed += 1
        elif status == "waived":
            counts.waived += 1
        else:
            counts.pending += 1
    return counts


def next_issue_id(text: str) -> int:
    """Return next numeric issue id (max existing + 1, default 1)."""
    ids = [int(m.group(1)) for m in re.finditer(r"^###\s+Issue\s+(\d+)\b", text, re.M)]
    return (max(ids) + 1) if ids else 1


def next_test_id(text: str) -> int:
    ids = [int(m.group(1)) for m in re.finditer(r"^###\s+Test\s+(\d+)\b", text, re.M)]
    return (max(ids) + 1) if ids else 1


def format_issue_block(
    issue_id: str | int,
    *,
    severity: str,
    file: str | None,
    line: int | None,
    description: str,
    suggestion: str,
    source: str = "primary",
    status: str = "open",
) -> str:
    loc = _one_line(file or "") or "(unspecified)"
    if line:
        loc = f"{loc}:{line}"
    # One line per field: a multi-line Codex description could otherwise carry its own
    # `- Status: fixed` line, which the parser would read first.
    return (
        f"### Issue {issue_id} — Severity: {severity}\n"
        f"- File: {loc}\n"
        f"- Source: {source}\n"
        f"- Description: {_one_line(description)}\n"
        f"- Suggestion: {_one_line(suggestion)}\n"
        f"- Status: {status}\n"
    )


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def format_test_block(
    test_id: str | int,
    *,
    command: str,
    why: str,
    source: str = "primary",
    status: str = "pending",
) -> str:
    return (
        f"### Test {test_id}\n"
        f"- Command: `{_one_line(command).strip('`')}`\n"
        f"- Why: {_one_line(why)}\n"
        f"- Source: {source}\n"
        f"- Status: {status}\n"
    )


def ensure_issues_skeleton(root: Path | None = None, *, fingerprint: str | None = None) -> Path:
    """Create a minimal ISSUES.md if missing."""
    root = root or repo_root()
    ensure_state(root)
    path = issues_path(root)
    if path.is_file():
        return path
    fp = fingerprint or compute_fingerprint(root)
    _atomic_write_text(
        path,
        "# Review issues\n\n"
        f"- Fingerprint: {fp}\n"
        "- Pass: 0\n"
        "- Summary: (pending)\n\n"
        "## Open\n\n"
        "## Waived\n\n"
        "## Required tests\n\n",
    )
    return path


def merge_codex_into_issues(
    root: Path | None,
    payload: dict[str, Any],
    *,
    source: str = "codex",
) -> tuple[int, int]:
    """Append Codex findings + required tests into ISSUES.md.

    Returns (issues_added, tests_added). Skips a finding whose description matches an
    issue that is still open / deferred / waived (a regression of a FIXED issue is kept),
    and a test whose command equals an existing one exactly (whitespace-normalized).
    """
    root = root or repo_root()
    path = ensure_issues_skeleton(root)
    text = path.read_text(encoding="utf-8")
    parsed = parse_issues(text)
    # key -> the matching unresolved ledger item (id, severity), for severity escalation.
    known_issues: dict[str, dict[str, str]] = {
        _dedup_key(i["description"], i.get("file")): i for i in parsed.items
        if i["status"] != "fixed" and i["description"]
    }
    known_tests = {_one_line(t.command) for t in parse_required_tests(text).tests}
    escalations: list[tuple[str, str]] = []  # (issue id, new severity)

    issues_added = 0
    tests_added = 0
    nid = next_issue_id(text)
    tid = next_test_id(text)

    new_issue_blocks: list[str] = []
    # Collapse duplicates WITHIN this payload to their highest severity first (first
    # occurrence keeps its place): a finding reported as a suggestion and again as a bug
    # must land as one bug block, matching `issue_severities` in codex_meta (pass 19).
    def _norm_sev(r: dict) -> str:
        s = str(r.get("severity") or "suggestion").lower()
        return s if s in _SEVERITY_RANK else "bug"  # unknown: fail closed, as the meta does

    collapsed: dict[str, dict] = {}
    for raw in payload.get("issues") or []:
        if not isinstance(raw, dict) or not str(raw.get("description") or "").strip():
            continue
        f = raw.get("file")
        k = _dedup_key(str(raw.get("description") or "").strip(), str(f) if f else None)
        if k not in collapsed:
            collapsed[k] = dict(raw)
        elif _SEVERITY_RANK[_norm_sev(raw)] > _SEVERITY_RANK[_norm_sev(collapsed[k])]:
            collapsed[k]["severity"] = _norm_sev(raw)
    for raw in collapsed.values():
        desc = str(raw.get("description") or "").strip()
        file_ = raw.get("file")
        key = _dedup_key(desc, str(file_) if file_ else None)
        sev = _norm_sev(raw)
        if key not in known_issues and _desc_only_key(key) in known_issues:
            key = _desc_only_key(key)  # a ledger entry without a File line
        if key in known_issues:
            # Same finding already in the ledger: never downgrade it, and escalate it when
            # Codex now reports it as more severe (a suggestion re-reported as a bug).
            have = known_issues[key]
            if _SEVERITY_RANK[sev] > _SEVERITY_RANK.get(have["severity"], 0):
                escalations.append((have["id"], sev))
                have["severity"] = sev
            continue
        line = raw.get("line")
        try:
            line_i = int(line) if line is not None else None
        except (TypeError, ValueError):
            line_i = None
        block = format_issue_block(
            nid,
            severity=sev,
            file=str(file_) if file_ else None,
            line=line_i,
            description=desc,
            suggestion=str(raw.get("suggestion") or "").strip() or "(none)",
            source=source,
        )
        new_issue_blocks.append(block)
        nid += 1
        issues_added += 1
        known_issues[key] = {"id": str(nid - 1), "severity": sev}

    new_test_blocks: list[str] = []
    for raw in payload.get("required_tests") or []:
        if not isinstance(raw, dict):
            continue
        cmd = str(raw.get("command") or "").strip()
        if not cmd:
            continue
        cmd = _one_line(cmd).strip("`").strip()
        if not cmd or cmd in known_tests:
            continue
        why = str(raw.get("why") or "").strip() or "Codex-derived backpressure"
        new_test_blocks.append(
            format_test_block(tid, command=cmd, why=why, source=source)
        )
        tid += 1
        tests_added += 1
        known_tests.add(cmd)

    for issue_id, sev in escalations:
        text = re.sub(
            rf"(?im)^(###\s+Issue\s+{re.escape(issue_id)}\s+[—–-]\s+Severity:\s+)(?:bug|suggestion|nit)[ \t]*$",
            lambda m, sv=sev: m.group(1) + sv,
            text,
            count=1,
        )
    if escalations and not new_issue_blocks and not new_test_blocks:
        _atomic_write_text(path, text if text.endswith("\n") else text + "\n")
        return 0, 0
    if not new_issue_blocks and not new_test_blocks:
        # Still record summary note under Open if useful
        summary = str(payload.get("summary") or "").strip()
        if summary and "codex second opinion" not in text.lower():
            note = f"\n<!-- codex second opinion: {summary[:240]} -->\n"
            _atomic_write_text(path, text.rstrip() + note + "\n")
        return 0, 0

    # Insert issues before ## Waived or ## Required tests if possible.
    # Use lambda replacements — Windows paths in blocks contain ``\S`` etc. that break
    # re.sub string templates (re.error: bad escape).
    insert_issues = "\n".join(new_issue_blocks) + "\n"
    if re.search(r"(?im)^##\s+Waived\s*$", text):
        text = re.sub(
            r"(?im)^##\s+Waived\s*$",
            lambda _m, blk=insert_issues: blk + "\n## Waived",
            text,
            count=1,
        )
    elif re.search(r"(?im)^##\s+Open\s*$", text):
        text = re.sub(
            r"(?im)^##\s+Open\s*$",
            lambda _m, blk=insert_issues: "## Open\n\n" + blk,
            text,
            count=1,
        )
    else:
        text = text.rstrip() + "\n\n## Open\n\n" + insert_issues

    if new_test_blocks:
        insert_tests = "\n".join(new_test_blocks) + "\n"
        if re.search(r"(?im)^##\s+Required tests\s*$", text):
            text = re.sub(
                r"(?im)^##\s+Required tests\s*$",
                lambda _m, blk=insert_tests: "## Required tests\n\n" + blk,
                text,
                count=1,
            )
        else:
            text = text.rstrip() + "\n\n## Required tests\n\n" + insert_tests

    summary = str(payload.get("summary") or "").strip()
    if summary:
        # Update top Summary line if present
        if re.search(r"(?im)^-\s*Summary:", text):
            text = re.sub(
                r"(?im)^-\s*Summary:.*$",
                lambda _m, s=summary[:300]: f"- Summary: {s}",
                text,
                count=1,
            )
        text = text.rstrip() + f"\n\n<!-- codex summary: {summary[:400]} -->\n"

    _atomic_write_text(path, text if text.endswith("\n") else text + "\n")
    return issues_added, tests_added


_SEVERITY_RANK = {"nit": 0, "suggestion": 1, "bug": 2}


def _norm_finding_file(file: str | None) -> str:
    """A finding's file as identity: one line, forward slashes, lower-case, no ``:line``
    suffix (the ledger stores ``path:line``; Codex reports them separately)."""
    f = _one_line(file or "").replace("\\", "/").lower()
    f = re.sub(r":\d+(?::\d+)?$", "", f)
    return "" if f in ("", "(unspecified)", "(none)") else f


def _dedup_key(desc: str, file: str | None = None) -> str:
    """Finding identity: the FULL whitespace-normalized description plus its file.

    (A truncated prefix merged distinct findings that shared their first words, and let
    one surviving ledger entry satisfy the stamp's presence check for both.)
    """
    return f"{_norm_finding_file(file)}\x1f{_one_line(desc).lower()}"


def _desc_only_key(key: str) -> str:
    """The same finding key with no file (matches a ledger entry that has no File line)."""
    return "\x1f" + key.split("\x1f", 1)[-1]


def _test_key(command: str) -> str:
    """Required-test identity: the normalized command (as the ledger stores it)."""
    return _one_line(command).strip("`").strip()


def codex_mode() -> str:
    """auto (default) | off | required."""
    return (os.environ.get("RALPH_GATE_CODEX") or "auto").strip().lower()


def codex_available() -> tuple[bool, str]:
    """Return (ok, reason_if_not)."""
    import shutil

    exe = os.environ.get("CODEX_CLI", "").strip() or "codex"
    if not shutil.which(exe):
        return False, f"Codex CLI not on PATH ({exe!r}); set $CODEX_CLI or install codex"
    if os.environ.get("OPENAI_API_KEY"):
        return True, ""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    home = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
    if (home / "auth.json").is_file():
        return True, ""
    return False, "Codex not logged in (run `codex login` or set OPENAI_API_KEY)"


# Used when Codex's model catalog can't be read: None = pass no -m and let the CLI use
# its configured default (a hard-coded model name rots).
CODEX_FALLBACK_MODEL: str | None = None


def resolve_codex_model(exe: str) -> str | None:
    """Codex's top-ranked listed model, so new releases are picked up automatically.

    Reads ``codex debug models`` (Codex's cached catalog; lowest ``priority`` is its
    top recommendation). The CLI's built-in default can lag behind and be rejected.
    """
    try:
        proc = subprocess.run(
            [exe, "debug", "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        models = json.loads(proc.stdout).get("models") or []
        listed = [
            m for m in models
            if isinstance(m, dict)
            and isinstance(m.get("slug"), str)
            and m["slug"]
            and m.get("visibility") == "list"
        ]

        def rank(m: dict[str, Any]) -> float:
            p = m.get("priority")
            return float(p) if isinstance(p, (int, float)) and not isinstance(p, bool) else float("inf")

        if listed:
            return min(listed, key=rank)["slug"]
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
        pass
    return CODEX_FALLBACK_MODEL


def run_codex_second_opinion(
    root: Path | None = None,
    *,
    timeout_s: float | None = None,
    model: str | None = None,
    merge: bool = True,
) -> dict[str, Any]:
    """Run ``codex exec review --uncommitted`` with structured schema; optionally merge.

    Returns a result dict (never raises). ``ok`` False on skip/error.
    """
    root = root or repo_root()
    mode = codex_mode()
    result: dict[str, Any] = {
        "ok": False,
        "skipped": False,
        "error": None,
        "model": None,
        "latency_s": 0.0,
        "issues_added": 0,
        "tests_added": 0,
        "payload": None,
        "raw_path": None,
        "fingerprint": None,
    }
    if mode in ("off", "0", "false", "no"):
        result["skipped"] = True
        result["error"] = "RALPH_GATE_CODEX=off"
        return result

    avail, why = codex_available()
    if not avail:
        result["skipped"] = True
        result["error"] = why
        if mode == "required":
            result["error"] = f"required but unavailable: {why}"
        return result

    try:
        ensure_state(root)
    except StateDirLinkError as exc:
        result["error"] = str(exc)
        return result
    prompt_path = root / CODEX_PROMPT_REL
    schema_path = root / CODEX_SCHEMA_REL
    if not prompt_path.is_file() or not schema_path.is_file():
        result["error"] = f"missing {CODEX_PROMPT_REL} or {CODEX_SCHEMA_REL}"
        return result

    prompt = prompt_path.read_text(encoding="utf-8")
    # The tree this review covers: recorded in codex_meta.json so a stamp can bind it.
    fp = compute_fingerprint(root)
    result["fingerprint"] = fp
    prompt = (
        prompt
        + "\n\n## Repo fingerprint context\n"
        + f"Fingerprint: {fp}\n"
        + "Study uncommitted changes: `git diff HEAD` and untracked source "
        "(exclude `.ralph/state/`). Study the prime directives in AGENTS.md / CLAUDE.md "
        "(determinism is the product; the engine is a pure placement oracle).\n"
        "Do NOT run cargo, rustc, maturin or any build/test — the sandbox is read-only; "
        "read the code. Never recommend `cargo insta accept`/`review` or re-blessing a "
        "golden as a fix.\n"
        "Do NOT edit files, commit, or push. Return ONLY JSON matching the schema.\n"
    )
    issues_file = issues_path(root)
    pass_no = review_pass(issues_file.read_text(encoding="utf-8")) if issues_file.is_file() else 0
    if pass_no >= defer_after():
        prompt += late_pass_codex_note(pass_no)
    # Persist the prompt for audit; also used if we re-run manually.
    _atomic_write_text(state_dir(root) / "codex_prompt.txt", prompt)

    exe = os.environ.get("CODEX_CLI", "").strip() or "codex"
    model = model or os.environ.get("RALPH_GATE_CODEX_MODEL", "").strip() or resolve_codex_model(exe)
    result["model"] = model
    lastmsg = state_dir(root) / "codex_lastmsg.txt"
    raw_path = state_dir(root) / CODEX_RAW_NAME
    t_out = float(timeout_s if timeout_s is not None else DEFAULT_CODEX_TIMEOUT_S)

    # NOTE: `codex exec review --uncommitted` is mutually exclusive with [PROMPT].
    # Use `codex exec` + read-only sandbox + our PROMPT_codex so we keep the schema and
    # the determinism / oracle-boundary instructions (no file writes, no cargo).
    # The prompt goes on STDIN (`-`): Windows caps a command line at 32K characters.
    argv = [
        exe,
        "exec",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "-C",
        str(root),
        "--output-schema",
        str(schema_path),
        "-o",
        str(lastmsg),
        "--json",
    ]
    if model:
        argv += ["-m", model]
    argv.append("-")

    # Codex only writes -o on success; a leftover file would pass off the
    # previous run's review as this one's.
    lastmsg.unlink(missing_ok=True)

    t0 = datetime.now(timezone.utc)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(root),
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=t_out,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result["error"] = f"codex review timed out after {t_out:g}s"
        result["latency_s"] = t_out
        return result
    except OSError as exc:
        result["error"] = f"could not launch codex: {exc}"
        return result

    result["latency_s"] = (datetime.now(timezone.utc) - t0).total_seconds()
    # Prefer -o last message; else scrape JSONL; never accept bare stream events.
    text = ""
    if lastmsg.is_file():
        text = lastmsg.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        text = _extract_codex_final_text(proc.stdout or "", proc.stderr or "")

    if proc.returncode != 0 and not text.strip():
        err = (proc.stderr or proc.stdout or "").strip()[:800]
        result["error"] = f"codex exited {proc.returncode}: {err}"
        _atomic_write_text(
            raw_path,
            (proc.stdout or "") + "\n---stderr---\n" + (proc.stderr or ""),
        )
        result["raw_path"] = str(raw_path)
        return result

    payload = _parse_codex_review_payload(text)
    if payload is None:
        # Also try full stdout/stderr when lastmsg was stream noise
        payload = _parse_codex_review_payload(
            (text or "") + "\n" + (proc.stdout or "") + "\n" + (proc.stderr or "")
        )
    if payload is None:
        _atomic_write_text(
            raw_path,
            (text or "")
            + "\n---stdout---\n"
            + (proc.stdout or "")
            + "\n---stderr---\n"
            + (proc.stderr or ""),
        )
        result["raw_path"] = str(raw_path)
        err_tail = (proc.stderr or "").strip()[:400]
        result["error"] = (
            "could not parse codex review JSON "
            "(need object with summary+issues+required_tests)"
            + (f"; stderr: {err_tail}" if err_tail else "")
        )
        return result

    _atomic_write_text(raw_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    result["raw_path"] = str(raw_path)
    result["payload"] = payload

    if merge:
        ia, ta = merge_codex_into_issues(root, payload, source="codex")
        result["issues_added"] = ia
        result["tests_added"] = ta

    result["ok"] = True
    return result


def late_pass_codex_note(pass_no: int) -> str:
    return (
        f"\n## Late pass ({pass_no}): severity bar\n"
        "This change has already been through many review passes. Report as **bug** only:\n"
        "a wrong result on the main path the change is for, a regression of behavior that\n"
        "worked before, a policy violation above, or a failing test / clippy -D warnings /\n"
        "fmt check. Report as **nit** (not bug or suggestion): races needing two requests\n"
        "at the same moment, states production has never produced, malformed input the\n"
        "code never receives, pre-existing behavior outside the changed lines, and narrower\n"
        "variants of an issue already listed as fixed in `.ralph/state/ISSUES.md`. Do not\n"
        "repeat fixed issues.\n"
        "Exception, overriding every rule above at any pass and however unlikely the trigger:\n"
        "security, secrets, data loss, failing tests/clippy/fmt/cargo deny, and every\n"
        "ironnest invariant — any determinism hazard (f32 instead of Scalar=f64, HashMap/\n"
        "HashSet where order reaches placement, std sin/cos/tan/atan2/sin_cos/powf/exp/ln\n"
        "instead of libm, mul_add/FMA/fast-math, target-cpu=native, rand/getrandom or any\n"
        "RNG other than the vendored seeded PCG64, Instant/SystemTime on a placement path,\n"
        "threads/rayon inside a single placement search, a float reduction whose order\n"
        "depends on scheduling), the min-sep offsetter's trig leaving libm, golden/snapshot\n"
        "drift or a re-bless without a stated owner decision, oracle-boundary leaks (kerf,\n"
        "leads, pierces, cut order, G-code or machine numbers in the engine), placement\n"
        "legality (overlap, containment, holes/keep-out zones, min_sep), unsafe without a\n"
        "SAFETY comment, MPL headers removed, MSRV/toolchain/Cargo.lock/deny.toml drift and\n"
        "the i_overlay =7.0.2 integer-only rule — always stays **bug**.\n"
    )


def _extract_codex_final_text(stdout: str, stderr: str = "") -> str:
    """Pull the final agent message from codex --json JSONL or plain text."""
    candidates: list[str] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        for key in ("last_agent_message", "message", "text", "content"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val)
        item = obj.get("item") or obj.get("msg") or {}
        if isinstance(item, dict):
            for key in ("text", "content", "message"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val)
        if obj.get("type") in (
            "agent_message",
            "message",
            "agent.message",
            "response.completed",
        ):
            val = obj.get("text") or obj.get("message")
            if isinstance(val, str) and val.strip():
                candidates.append(val)
    if candidates:
        return candidates[-1]
    return (stdout or stderr or "").strip()


def _parse_codex_review_payload(text: str) -> dict[str, Any] | None:
    """Return a dict with summary/issues/required_tests, or None."""
    if not text or not text.strip():
        return None

    def _ok(obj: Any) -> dict[str, Any] | None:
        if not isinstance(obj, dict):
            return None
        if obj.get("type") in ("thread.started", "error", "turn.started", "turn.completed"):
            return None
        if "summary" in obj and "issues" in obj and "required_tests" in obj:
            return obj
        return None

    try:
        got = _ok(json.loads(text))
        if got is not None:
            return got
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    idx = 0
    while True:
        s = text.find("{", idx)
        if s < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, s)
        except json.JSONDecodeError:
            idx = s + 1
            continue
        got = _ok(obj)
        if got is not None:
            return got
        idx = end

    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if m:
        try:
            got = _ok(json.loads(m.group(1)))
            if got is not None:
                return got
        except json.JSONDecodeError:
            pass
    return None


def install_git_hooks(root: Path | None = None, *, force: bool = False) -> Path:
    """Install tools/git-hooks/pre-commit into .git/hooks/pre-commit."""
    root = root or repo_root()
    src = root / GIT_HOOK_SRC_REL
    if not src.is_file():
        raise FileNotFoundError(f"missing hook template: {src}")
    # core.hooksPath is unsupported: the commit guard refuses every commit while it is set
    # (git would run whatever that directory holds), so installing there cannot help.
    # `--get-regexp` prints the key even for an EMPTY value (`core.hooksPath ""` is still set).
    hooks_path = _git(root, "config", "--get-regexp", r"^core\.hookspath$", check=False).strip()
    if hooks_path:
        raise FileExistsError(
            f"core.hooksPath is set ({hooks_path}); it is unsupported under the Ralph guard. "
            "Run `git config --unset core.hooksPath` (see `git config --show-origin "
            "core.hooksPath`), then re-run install-git-hooks"
        )
    # `--git-path hooks` resolves the COMMON dir of a linked worktree (git never reads
    # `.git/worktrees/<n>/hooks`).
    out = _git(root, "rev-parse", "--git-path", "hooks", check=False).strip()
    if not out:
        raise FileNotFoundError(f"not a git repo (or git missing): {root}")
    hooks_dir = Path(out)
    if not hooks_dir.is_absolute():
        hooks_dir = (root / hooks_dir).resolve()
    hooks_dir.mkdir(parents=True, exist_ok=True)
    dest = hooks_dir / "pre-commit"
    # Canonical hook bytes: the template with LF line endings — a CRLF bash hook breaks
    # under Git for Windows, so never let text-mode newline translation write it.
    canonical = (
        src.read_bytes().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    )
    # lexists, not exists: a DANGLING symlink is an existing entry too.
    if os.path.lexists(dest) and not force:
        # Ours only if it IS the template (LF-normalised) — a custom wrapper that merely
        # calls ralph_gate.py alongside other checks must never be silently overwritten.
        try:
            existing = dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
        except OSError:
            existing = None
        owned = existing is not None and (
            existing.replace(b"\r\n", b"\n").replace(b"\r", b"\n") == canonical
        )
        if not owned:
            kind = (
                "a hard link" if dest.is_file() and os.lstat(dest).st_nlink > 1 else "an entry"
            )
            what = (
                f"{dest} is a symlink (never followed or replaced without --force)"
                if dest.is_symlink()
                else f"{dest} is {kind} that is not the Ralph hook template (a custom hook or "
                "an older Ralph hook)"
            )
            raise FileExistsError(
                f"{what}; re-run with --force to replace "
                "the entry (a link target is never modified)"
            )
    # Never write THROUGH an existing entry: a symlink or hard link at `dest` may point at
    # an unrelated (shared) file. Write a temp file beside it and atomically replace the
    # directory entry, so any link target keeps its bytes and mode.
    fd, tmp = tempfile.mkstemp(dir=str(hooks_dir), prefix=".pre-commit.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(canonical)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest


def load_stamp(root: Path | None = None) -> dict[str, Any] | None:
    path = stamp_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def stamp_valid(
    root: Path | None = None,
    *,
    stamp: dict[str, Any] | None = None,
    fingerprint: str | None = None,
) -> tuple[bool, str]:
    """Return (ok, reason)."""
    root = root or repo_root()
    stamp = stamp if stamp is not None else load_stamp(root)
    if not stamp:
        return False, "no stamp — run /ralph-gate first"
    if int(stamp.get("version") or 0) != STAMP_VERSION:
        return False, f"stamp version mismatch (got {stamp.get('version')}, want {STAMP_VERSION})"
    fp = fingerprint if fingerprint is not None else compute_fingerprint(root)
    fp_match = stamp.get("fingerprint") == fp
    if not fp_match:
        # After commit the diff is empty, so every clean tree shares one
        # fingerprint. Allow gh pr create when HEAD is the reviewed snapshot.
        if _committed_review_matches(root, stamp):
            return _stamp_counts_ok(stamp, committed=True)
        if _clean_head_tree_is_reviewed(root, stamp):
            return False, (
                "HEAD has the reviewed tree but not the reviewed history "
                "(branch switch / rebase?) — re-run /ralph-gate and stamp again"
            )
        return False, "fingerprint mismatch — tree changed since last clean review"
    # Fingerprint-only acceptance is safe only while uncommitted work remains.
    # A clean tree shares the empty-diff fingerprint with every other clean
    # commit, so it must also name this HEAD tree. Missing content_tree fails closed.
    if not tree_has_changes(root):
        if not _committed_review_matches(root, stamp):
            return False, "fingerprint mismatch — tree changed since last clean review"
        return _stamp_counts_ok(stamp, committed=True)
    # The diff fingerprint is relative to HEAD: a branch switch that keeps the same local
    # diff keeps the fingerprint while the tree and history change. Bind it to the commit
    # the review was made on (stamps without base_head fail closed).
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    if (stamp.get("base_head") or "") != head:
        return False, "HEAD moved since the review (branch switch / new commit?) — re-stamp"
    return _stamp_counts_ok(stamp, committed=False)


def _stamp_counts_ok(stamp: dict[str, Any], *, committed: bool) -> tuple[bool, str]:
    if int(stamp.get("open_bugs") or 0) != 0:
        return False, f"stamp records open_bugs={stamp.get('open_bugs')}"
    if int(stamp.get("open_suggestions") or 0) != 0:
        return False, f"stamp records open_suggestions={stamp.get('open_suggestions')}"
    if committed:
        return True, "ok (committed reviewed tree)"
    return True, "ok"


_LEDGER_FP = re.compile(r"^-\s*Fingerprint:\s*([0-9a-f]{64})\s*$", re.IGNORECASE | re.MULTILINE)


def _ledger_fingerprint(text: str) -> str | None:
    m = _LEDGER_FP.search(text)
    return m.group(1).lower() if m else None


def write_stamp(
    root: Path | None = None,
    *,
    fingerprint: str | None = None,
    iterations: int = 1,
    summary: str = "",
    backpressure: Iterable[str] | None = None,
    waived: list[dict[str, str]] | None = None,
    open_nits: int = 0,
    codex: dict[str, Any] | None = None,
) -> Path:
    root = root or repo_root()
    try:
        ensure_state(root)
    except StateDirLinkError as exc:
        raise SystemExit(f"refuse stamp: {exc}") from None
    fp = fingerprint or compute_fingerprint(root)
    content_tree = compute_content_tree(root)
    in_worktree = _git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true"
    if in_worktree and not content_tree:
        raise SystemExit(
            "refuse stamp: cannot build the reviewed snapshot (a git add / update-index "
            "failed, e.g. a clean filter) — fix it and re-run the gate"
        )
    open_bugs = 0
    open_suggestions = 0
    waived_items = list(waived or [])
    pending_tests = 0
    ip = issues_path(root)
    # Always require a review artifact — bare stamp must not open the gate.
    if not ip.is_file():
        raise SystemExit(
            "refuse stamp: missing .ralph/state/ISSUES.md — run /ralph-gate review first"
        )
    body = ip.read_text(encoding="utf-8")
    # The ledger must be a completed primary review OF THIS TREE: a clean ISSUES.md left
    # from an earlier tree, or a Codex-only pass-0 skeleton, must not open the gate.
    if review_pass(body) < 1:
        raise SystemExit(
            "refuse stamp: ISSUES.md records no primary review pass (- Pass: N ≥ 1)"
        )
    reviewed_fp = _ledger_fingerprint(body)
    if reviewed_fp != fp:
        raise SystemExit(
            "refuse stamp: ISSUES.md reviews fingerprint "
            f"{(reviewed_fp or 'none')[:16]}…, the tree is {fp[:16]}… — re-run the primary review"
        )
    counts = parse_issues(body)
    open_bugs = counts.open_bugs
    open_suggestions = counts.open_suggestions
    open_nits = counts.open_nits
    if not waived_items:
        waived_items = counts.waived_items
    if counts.malformed:
        raise SystemExit("refuse stamp: " + "; ".join(malformed_problems(counts)))
    if open_bugs or open_suggestions:
        raise SystemExit(
            f"refuse stamp: still open bugs={open_bugs} suggestions={open_suggestions}"
        )
    # A bug is never waived by the gate (fix it; only the owner can bypass, logged).
    # A waived suggestion needs a reason.
    for item in counts.waived_items:
        if item.get("severity") == "bug":
            raise SystemExit(
                f"refuse stamp: Issue {item['id']} is a waived bug — bugs are fixed, never "
                "waived (owner-only emergency: RALPH_GATE_BYPASS, which is logged)"
            )
        if not item.get("reason"):
            raise SystemExit(f"refuse stamp: Issue {item['id']} is waived without a Waiver-reason")
    problems = (
        malformed_problems(counts)
        + deferral_problems(counts, review_pass(body))
        + nit_hazard_problems(counts)
    )
    if problems:
        raise SystemExit("refuse stamp: " + "; ".join(problems))
    # Moving the cross-platform golden is an owner decision: it must be stated.
    golden_paths = [rel for rel in _changed_paths(root) if _GOLDEN_PATH.search(rel)]
    golden_m = _GOLDEN_CHANGE_LINE.search(body)
    if golden_paths and not golden_m:
        raise SystemExit(
            "refuse stamp: the change touches the golden ("
            + ", ".join(golden_paths[:3])
            + ") — re-blessing is an owner decision; record it as "
            "`- Golden-change: <who decided + why>` in the ISSUES.md header"
        )
    tcounts = parse_required_tests(body)
    pending_tests = tcounts.pending
    test_problems = required_test_problems(tcounts)
    if test_problems:
        raise SystemExit("refuse stamp: " + "; ".join(test_problems))
    if pending_tests:
        raise SystemExit(
            f"refuse stamp: {pending_tests} required test(s) still pending "
            "(mark Status: passed after running, or waived with a Waiver-reason)"
        )
    # Codex provenance is bound to the tree: codex_meta.json (protected gate state, written
    # only by `codex-review`) records the fingerprint the review ran on. Freshness, and the
    # finding/test-key enforcement, are judged ONLY from that file: a caller-supplied dict
    # (--codex-ok self-attestation, or anything else) is recorded only when no current meta
    # exists, and is never fresh.
    meta = _load_codex_meta(root)
    # "Current" = the protected meta reviewed THIS tree. Decided from the meta alone:
    # caller flags (--codex-ok / --codex-skipped / --codex-error) never override a current
    # meta, may only describe a run when no current meta exists, and are never fresh.
    meta_current = bool(meta and meta.get("fingerprint") == fp)
    if meta_current or codex is None:
        codex = meta
    cx = dict(codex) if isinstance(codex, dict) else None
    # A Codex result counts only with its finding keys recorded (codex-review always
    # records them; a meta without them — older format, hand-made — is never fresh).
    fresh = bool(meta_current and meta.get("ok") and isinstance(meta.get("issue_keys"), list))
    if meta_current and (
        isinstance(meta.get("issue_keys"), list) or isinstance(meta.get("test_keys"), list)
    ):
        # Every Codex finding must be in ISSUES.md (fixed / waived / deferred are fine):
        # an unmerged (--no-merge) or deleted Codex issue is not a resolved one.
        present = {
            _dedup_key(i["description"], i.get("file"))
            for i in counts.items if i.get("description")
        }
        missing = [
            k for k in (meta.get("issue_keys") or [])
            if isinstance(k, str) and k not in present and _desc_only_key(k) not in present
        ]
        if missing:
            raise SystemExit(
                f"refuse stamp: {len(missing)} Codex finding(s) from codex-review are missing "
                "from ISSUES.md (e.g. " + repr(missing[0].split("\x1f", 1)[-1][:60]) + ") — "
                "merge them (codex-review without --no-merge), mark them fixed / waived / "
                "deferred, never delete them, and keep the Description and File text"
            )
        # Severity too: a finding Codex reports as a bug is not covered by a same-text
        # ledger entry of lower severity (e.g. an older waived suggestion) — Codex pass 18.
        best: dict[str, int] = {}
        for i in counts.items:
            if not i.get("description"):
                continue
            rank = _SEVERITY_RANK.get(str(i.get("severity") or "").lower(), 0)
            # Exact key only (a file-less entry's key IS the desc-only key), as in the
            # presence check — a same-text bug in ANOTHER file must not lift this one.
            k = _dedup_key(i["description"], i.get("file"))
            best[k] = max(best.get(k, -1), rank)
        sevs = meta.get("issue_severities")
        under = [
            k for k, s in (sevs.items() if isinstance(sevs, dict) else [])
            if isinstance(k, str) and s in _SEVERITY_RANK
            and max(best.get(k, -1), best.get(_desc_only_key(k), -1)) < _SEVERITY_RANK[s]
        ]
        if under:
            raise SystemExit(
                f"refuse stamp: {len(under)} Codex finding(s) are recorded in ISSUES.md below "
                "the severity Codex reported (e.g. "
                + repr(under[0].split("\x1f", 1)[-1][:60]) + f" reported as {sevs[under[0]]}) "
                "— raise the ledger entry's severity (merge with codex-review), then resolve it"
            )
        present_tests = {_test_key(t.command) for t in tcounts.tests}
        missing_tests = [
            k for k in (meta.get("test_keys") or []) if isinstance(k, str) and k not in present_tests
        ]
        if missing_tests:
            raise SystemExit(
                f"refuse stamp: {len(missing_tests)} Codex required test(s) are missing from "
                "ISSUES.md (e.g. " + repr(missing_tests[0][:60]) + ") — merge them and run them"
            )
    if cx is not None:
        cx["ok_reported"] = bool(cx.get("ok"))
        cx["ok"] = fresh
        cx["fresh"] = fresh
    if codex_mode() == "required" and not fresh:
        raise SystemExit(
            "refuse stamp: RALPH_GATE_CODEX=required but no successful Codex second opinion "
            "bound to this tree (codex_meta.json fingerprint must equal the current one) — "
            "run `python3 tools/ralph_gate.py codex-review` on the final tree"
        )
    codex = cx

    base_head = _git(root, "rev-parse", "--verify", "HEAD", check=False).strip() or None
    payload = {
        "version": STAMP_VERSION,
        "fingerprint": fp,
        "content_tree": content_tree,
        "base_head": base_head,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "iterations": int(iterations),
        "open_bugs": open_bugs,
        "open_suggestions": open_suggestions,
        "open_nits": open_nits,
        "waived": waived_items,
        "deferred": [
            {k: v for k, v in item.items() if k != "scan"} for item in counts.deferred_items
        ],
        "backpressure": list(backpressure or []),
        "required_tests_pending": pending_tests,
        "golden_change": (golden_m.group(1).strip() if golden_m else None),
        "golden_paths": golden_paths,
        "codex_second_opinion": codex
        or {
            "ran": False,
            "ok": False,
            "skipped_reason": "not recorded at stamp time",
        },
        "summary": summary or "",
    }
    path = stamp_path(root)
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return path


def _load_codex_meta(root: Path) -> dict[str, Any] | None:
    path = state_dir(root) / "codex_meta.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _changed_paths(root: Path) -> list[str]:
    """Tracked paths changed vs HEAD (staged + unstaged) plus untracked, non-excluded."""
    # --no-renames: a rename reports BOTH sides, so moving a protected snapshot / golden.rs
    # to an ordinary name still shows the protected source as changed (deleted). The index
    # side is included too (a staged-only change is still a change).
    base = _head_or_empty(root)
    raw = _git(
        root, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
        base, check=False,
    )
    raw += "\0" + _git(
        root, "diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv",
        "--name-only", "-z", base, check=False,
    )
    paths = {p for p in raw.split("\0") if p}
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", check=False)
    paths |= {p for p in untracked.split("\0") if p and not _excluded(p)}
    return sorted(paths)


def clear_stamp(root: Path | None = None, *, issues: bool = False) -> None:
    root = root or repo_root()
    link = state_dir_link(root)
    if link is not None:
        raise StateDirLinkError(f"{link} is a symlink or reparse point; refusing to clear through it")
    sp = stamp_path(root)
    if sp.is_file():
        sp.unlink()
    if issues:
        ip = issues_path(root)
        if ip.is_file():
            ip.unlink()


def status_text(root: Path | None = None) -> str:
    root = root or repo_root()
    fp = compute_fingerprint(root)
    stamp = load_stamp(root)
    ok, reason = stamp_valid(root, stamp=stamp, fingerprint=fp)
    lines = [
        "Ralph gate status",
        f"  root:        {root}",
        f"  fingerprint: {fp[:16]}… ({len(fp)} hex)",
        f"  changes:     {'yes' if tree_has_changes(root) else 'no'}",
        f"  mode:        {os.environ.get('RALPH_GATE_MODE', 'hard')}",
        f"  codex_mode:  {codex_mode()}",
        f"  bypass:      {'set' if os.environ.get('RALPH_GATE_BYPASS') else 'no'}",
    ]
    if stamp:
        lines.append(f"  stamp:       present ({stamp.get('created_at', '?')})")
        lines.append(f"  stamp_fp:    {str(stamp.get('fingerprint', ''))[:16]}…")
        content_tree = stamp.get("content_tree")
        if isinstance(content_tree, str) and content_tree:
            lines.append(f"  content_tree:{content_tree[:12]}…")
        lines.append(
            f"  stamp_open:  bugs={stamp.get('open_bugs')} "
            f"suggestions={stamp.get('open_suggestions')} nits={stamp.get('open_nits')}"
        )
        cx = stamp.get("codex_second_opinion") or {}
        if cx:
            lines.append(
                f"  codex:       ran={cx.get('ran', cx.get('ok'))} ok={cx.get('ok')} "
                f"err={cx.get('error') or cx.get('skipped_reason') or '-'}"
            )
    else:
        lines.append("  stamp:       missing")
    ip = issues_path(root)
    if ip.is_file():
        body = ip.read_text(encoding="utf-8")
        c = parse_issues(body)
        t = parse_required_tests(body)
        lines.append(
            f"  issues:      open bugs={c.open_bugs} suggestions={c.open_suggestions} "
            f"nits={c.open_nits} | fixed={c.fixed} waived={c.waived} deferred={c.deferred}"
        )
        lines.append(f"  pass:        {review_pass(body)} (deferral from pass {defer_after()})")
        for problem in (
            malformed_problems(c) + deferral_problems(c, review_pass(body)) + nit_hazard_problems(c)
        ):
            lines.append(f"  problem:     {problem}")
        lines.append(
            f"  req_tests:   pending={t.pending} passed={t.passed} waived={t.waived} total={t.total}"
        )
        for problem in required_test_problems(t):
            lines.append(f"  problem:     {problem}")
    else:
        lines.append("  issues:      (no ISSUES.md)")
    lines.append(f"  gate:        {'OPEN' if ok else 'CLOSED'} — {reason}")
    return "\n".join(lines) + "\n"


def gate_mode() -> str:
    return (os.environ.get("RALPH_GATE_MODE") or "hard").strip().lower()


def stop_mode() -> str:
    """``RALPH_GATE_STOP``: hard (default) | soft | off — read by the Stop hook."""
    return (os.environ.get("RALPH_GATE_STOP") or "hard").strip().lower()


def _normalize_bypass(raw: str | None) -> str | None:
    if raw is None:
        return None
    # One rule for every entry point (guard, pre-commit, audit log): trim, then
    # compare case-insensitively. tools/git-hooks/pre-commit mirrors this exactly.
    raw = raw.strip()
    low = raw.lower()
    if not raw or low in ("0", "false", "no"):
        return None
    if low in ("1", "true", "yes"):
        return "unspecified"
    return raw


def bypass_reason() -> str | None:
    """Bypass from the hook process environment.

    A shell prefix ``RALPH_GATE_BYPASS=… git commit`` does not reach this
    process. Use :func:`command_bypass_reason` for that form.
    """
    return _normalize_bypass(os.environ.get("RALPH_GATE_BYPASS"))


def _segment_bypass_reason(segment: str) -> str | None:
    """Effective bypass prefixing this segment.

    The last ``RALPH_GATE_BYPASS=`` wins. ``0``/``false``/``no`` and
    ``env -u RALPH_GATE_BYPASS`` clear an earlier reason.
    """
    toks = _tokens(segment)
    if toks is None:
        toks = _tokens_loose(segment)
    if not toks:
        return None
    reason: str | None = None
    i = 0
    while i < len(toks):
        t = toks[i]
        low = t.lower()
        if low == "env":
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                name, sep, inline = toks[i].partition("=")
                if name in ("-i", "--ignore-environment"):
                    reason = None
                    i += 1
                    continue
                if name in ("-u", "--unset"):
                    target = inline if sep else (toks[i + 1] if i + 1 < len(toks) else "")
                    if target == "RALPH_GATE_BYPASS":
                        reason = None
                    i += 1 if sep else 2
                    continue
                if name in ("-S", "--split-string"):
                    payload = inline if sep else (toks[i + 1] if i + 1 < len(toks) else "")
                    if payload and is_gated_command(payload):
                        return None
                    i += 1 if sep else 2
                    continue
                if not sep and name in ("-C", "--chdir"):
                    i += 2
                    continue
                i += 1
            continue
        if low in _SHELL_PREFIXES:
            i, nested = _after_prefix(toks, i + 1, low)
            if nested:
                return None
            continue
        if t.startswith("RALPH_GATE_BYPASS="):
            reason = _normalize_bypass(t.split("=", 1)[1])
            i += 1
            continue
        if "=" in t and not t.startswith("-"):
            i += 1
            continue
        break
    return reason


def command_bypass_reason(command: str) -> str | None:
    """``RALPH_GATE_BYPASS=<reason>`` on every gated segment of a tool command.

    This is the form an agent tool call can actually see. The PreToolUse
    hook runs before the command, so it never inherits the child's environment.
    A bypass on one segment does not cover a later ``git commit`` or
    ``gh pr create``. If any gated segment has no bypass, the result is None
    and the stamp check still applies to the whole tool call.
    """
    if not command or not command.strip():
        return None
    found: str | None = None
    for seg in _shell_segments(command):
        # A prefix assignment is not visible inside $(…) / backticks. Those
        # run first, in the parent environment. A bypass has to be inside
        # the substitution itself.
        for body in _command_subst_bodies(seg):
            if not body or body == seg or not is_gated_command(body):
                continue
            inner = command_bypass_reason(body)
            if inner is None:
                return None
            if found is None:
                found = inner
        if not is_gated_command(seg, include_subst=False):
            continue
        reason = _segment_bypass_reason(seg)
        if reason is None:
            return None
        if found is None:
            found = reason
    return found


def log_bypass(root: Path, reason: str, command: str) -> None:
    """Append one bypass line under ``.ralph/state/`` (gitignored, not fingerprinted)."""
    try:
        # Neither .ralph nor .ralph/state may be a link (checked BEFORE ensure_state
        # creates anything): audit data must never land outside the checkout.
        if state_dir_link(root) is not None:
            return
        path = ensure_state(root) / "bypass.log"
        safe_reason = reason.replace("\n", " ")[:200]
        # Never persist raw shell text (it may carry an inline token or password):
        # record only which gated operation was bypassed.
        ops = []
        if command_creates_pr(command) or "pr create" in command:
            ops.append("gh pr create")
        if re.search(r"\bcommit\b", command):
            ops.append("git commit")
        op = " + ".join(ops) or "gated command"
        if command.endswith("(pre-commit)"):  # fixed label from tools/git-hooks/pre-commit
            op += " (pre-commit)"
        line = (
            f"{datetime.now(timezone.utc).isoformat()} "
            f"reason={safe_reason!r} operation={op!r}\n"
        )
        # Never append through a link: the state dir and the log must be real, and the
        # log a regular single-link file (an ignored bypass.log pointing elsewhere must
        # not modify an unrelated file).
        if path.parent.is_symlink() or path.is_symlink():  # pre-check (Windows lacks O_NOFOLLOW)
            return
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_fingerprint(args: argparse.Namespace) -> int:
    print(compute_fingerprint(Path(args.root) if args.root else None))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else None
    sys.stdout.write(status_text(root))
    ok, _ = stamp_valid(root)
    return 0 if ok else 1


def _cmd_check(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else None
    ok, reason = stamp_valid(root)
    if ok and getattr(args, "index", False):
        ok, reason = index_matches_stamp(root)
    if ok:
        print("ok")
        return 0
    print(f"blocked: {reason}", file=sys.stderr)
    return 1


def _cmd_stamp(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else repo_root()
    bp = [s for s in (args.backpressure or []) if s]
    codex_meta = None
    if args.codex_json:
        # Only the protected sidecar codex-review writes may vouch for a Codex run: a JSON
        # file the agent wrote anywhere else would forge `fresh` (docs/05 hardening #1).
        # write_stamp reads that sidecar itself, so the flag is now only a confirmation.
        want = os.path.realpath(state_dir(root) / "codex_meta.json")
        if os.path.realpath(args.codex_json) != want:
            print(
                "bad --codex-json: only .ralph/state/codex_meta.json (written by "
                "`codex-review`) is accepted — omit the flag; stamp reads it itself",
                file=sys.stderr,
            )
            return 2
    elif args.codex_ok is not None or args.codex_skipped:
        codex_meta = {
            "ran": not bool(args.codex_skipped),
            "ok": bool(args.codex_ok),
            "skipped_reason": args.codex_skipped or None,
            "error": args.codex_error or None,
            # No fingerprint: a self-attested result is never "fresh" (see write_stamp).
            "self_attested": True,
        }
    try:
        path = write_stamp(
            root,
            iterations=args.iterations,
            summary=args.summary or "",
            backpressure=bp,
            codex=codex_meta,
        )
    except SystemExit as e:
        print(str(e), file=sys.stderr)
        return 2
    print(f"wrote {path}")
    print(status_text(root), end="")
    return 0


def _cmd_clear(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else None
    try:
        clear_stamp(root, issues=args.issues)
    except StateDirLinkError as exc:
        print(f"refuse: {exc}", file=sys.stderr)
        return 2
    print("cleared")
    return 0


def _cmd_is_gated(args: argparse.Namespace) -> int:
    cmd = args.command if args.command is not None else " ".join(args.rest)
    return 0 if is_gated_command(cmd) else 1


def _cmd_parse_issues(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else repo_root()
    path = Path(args.path) if args.path else issues_path(root)
    if not path.is_file():
        print("open_bugs=0 open_suggestions=0 open_nits=0 fixed=0 waived=0 deferred=0 total=0")
        return 0
    text = path.read_text(encoding="utf-8")
    c = parse_issues(text)
    print(
        f"open_bugs={c.open_bugs} open_suggestions={c.open_suggestions} "
        f"open_nits={c.open_nits} fixed={c.fixed} waived={c.waived} "
        f"deferred={c.deferred} total={c.total}"
    )
    problems = deferral_problems(c, review_pass(text))
    for problem in problems:
        print(f"deferral: {problem}")
    for problem in malformed_problems(c):
        print(f"malformed: {problem}")
    hazards = nit_hazard_problems(c)
    for problem in hazards:
        print(f"nit-hazard: {problem}")
    clean = c.open_bugs == 0 and c.open_suggestions == 0 and not problems and not hazards
    return 0 if clean else 1


def _cmd_ensure_state(args: argparse.Namespace) -> int:
    try:
        d = ensure_state(Path(args.root) if args.root else None)
    except OSError as exc:
        print(f"refuse: {exc}", file=sys.stderr)
        return 2
    print(d)
    return 0


def _cmd_parse_tests(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else repo_root()
    path = Path(args.path) if args.path else issues_path(root)
    if not path.is_file():
        print("pending=0 passed=0 waived=0 total=0")
        return 0
    c = parse_required_tests(path.read_text(encoding="utf-8"))
    print(
        f"pending={c.pending} passed={c.passed} waived={c.waived} total={c.total}"
    )
    return 0 if c.pending == 0 else 1


def _cmd_codex_review(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else repo_root()
    try:
        ensure_state(root)  # refuse a linked .ralph / .ralph/state before running anything
    except StateDirLinkError as exc:
        print(f"refuse codex-review: {exc}", file=sys.stderr)
        return 2
    # A new review supersedes any stamp: whatever it reports (merged or --no-merge), the next
    # commit needs a fresh stamp over the updated ledger (Codex pass 17 — a stamp survived a
    # later review that found a bug, and `check --index` still allowed the commit).
    clear_stamp(root)
    result = run_codex_second_opinion(
        root,
        timeout_s=args.timeout,
        model=args.model,
        merge=not args.no_merge,
    )
    # Always write the protected meta sidecar stamp reads (bound to the reviewed tree).
    try:
        ensure_state(root)
    except StateDirLinkError as exc:
        print(f"refuse codex-review: {exc}", file=sys.stderr)
        return 2
    meta_path = state_dir(root) / "codex_meta.json"
    meta = {
        "fingerprint": result.get("fingerprint"),
        "mode": codex_mode(),
        "ran": not result.get("skipped"),
        "ok": bool(result.get("ok")),
        "skipped_reason": result.get("error") if result.get("skipped") else None,
        "error": None if result.get("ok") else result.get("error"),
        "model": result.get("model"),
        "latency_s": result.get("latency_s"),
        "issues_added": result.get("issues_added"),
        "tests_added": result.get("tests_added"),
        "raw_path": result.get("raw_path"),
        "merged": bool(result.get("ok")) and not args.no_merge,
    }
    payload = result.get("payload")
    if result.get("ok") and isinstance(payload, dict):
        # Bind the stamp to EVERY Codex finding and required test, merged or not:
        # write_stamp refuses while one is absent from ISSUES.md, so `--no-merge` (or a
        # deleted entry) can never leave a Codex bug unrecorded behind a clean ledger.
        meta["issue_keys"] = sorted(
            {
                _dedup_key(
                    str(i.get("description") or "").strip(),
                    str(i.get("file")) if i.get("file") else None,
                )
                for i in (payload.get("issues") or [])
                if isinstance(i, dict) and str(i.get("description") or "").strip()
            }
        )
        sev_by_key: dict[str, str] = {}
        for i in payload.get("issues") or []:
            if not isinstance(i, dict) or not str(i.get("description") or "").strip():
                continue
            k = _dedup_key(str(i.get("description") or "").strip(),
                           str(i.get("file")) if i.get("file") else None)
            s = str(i.get("severity") or "suggestion").lower()
            s = s if s in _SEVERITY_RANK else "bug"  # unknown severity: fail closed
            if _SEVERITY_RANK[s] > _SEVERITY_RANK.get(sev_by_key.get(k, "nit"), 0) or k not in sev_by_key:
                sev_by_key[k] = s
        meta["issue_severities"] = dict(sorted(sev_by_key.items()))
        meta["test_keys"] = sorted(
            {
                _test_key(str(t.get("command") or ""))
                for t in (payload.get("required_tests") or [])
                if isinstance(t, dict) and _test_key(str(t.get("command") or ""))
            }
        )
    # Carry forward the finding / test keys of every earlier review of the SAME tree: a later
    # failed, skipped or narrower run must never erase a finding an earlier successful review
    # (e.g. `--no-merge`) recorded — stamp enforces the union (Codex pass 20).
    if not meta.get("fingerprint"):
        # An early skip (CLI missing, mode off) never fingerprinted: bind it to this tree
        # anyway, so it is "current" (never fresh — ok is False) and inherits the keys below.
        try:
            meta["fingerprint"] = compute_fingerprint(root)
        except Exception:
            pass
    prior = _load_codex_meta(root)
    if prior and meta.get("fingerprint") and prior.get("fingerprint") == meta.get("fingerprint"):
        for field in ("issue_keys", "test_keys"):
            old = [k for k in (prior.get(field) or []) if isinstance(k, str)]
            if old:
                meta[field] = sorted(set(meta.get(field) or []) | set(old))
        old_sev = prior.get("issue_severities")
        if isinstance(old_sev, dict) and old_sev:
            merged_sev = dict(meta.get("issue_severities") or {})
            for k, s in old_sev.items():
                if not isinstance(k, str):
                    continue
                s = str(s).lower()
                s = s if s in _SEVERITY_RANK else "bug"
                if k not in merged_sev or _SEVERITY_RANK[s] > _SEVERITY_RANK.get(merged_sev[k], 0):
                    merged_sev[k] = s
            meta["issue_severities"] = dict(sorted(merged_sev.items()))
    _atomic_write_text(meta_path, json.dumps(meta, indent=2) + "\n")
    print(json.dumps(meta, indent=2))
    if result.get("ok"):
        return 0
    if result.get("skipped") and codex_mode() != "required":
        return 0  # soft skip
    return 2


def _cmd_install_git_hooks(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else repo_root()
    try:
        dest = install_git_hooks(root, force=args.force)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"installed {dest}")
    return 0


def _cmd_writes_stamp(args: argparse.Namespace) -> int:
    cmd = args.command if args.command is not None else " ".join(args.rest)
    return 0 if command_writes_stamp(cmd) else 1


def _cmd_has_changes(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else None
    return 0 if tree_has_changes(root) else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Ralph review/fix gate CLI")
    p.add_argument("--root", default=None, help="repo root (default: auto)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fingerprint", help="print current fingerprint")
    s.set_defaults(func=_cmd_fingerprint)

    s = sub.add_parser("status", help="print gate status")
    s.set_defaults(func=_cmd_status)

    s = sub.add_parser("check", help="exit 0 if gate open")
    s.add_argument(
        "--index",
        action="store_true",
        help="also require the index (what git commits) to be the reviewed snapshot (pre-commit)",
    )
    s.set_defaults(func=_cmd_check)

    s = sub.add_parser("stamp", help="write clean stamp")
    s.add_argument("--iterations", type=int, default=1)
    s.add_argument("--summary", default="")
    s.add_argument(
        "--backpressure",
        action="append",
        default=[],
        help="command that was run (repeatable)",
    )
    s.add_argument(
        "--codex-json",
        default=None,
        help="must be .ralph/state/codex_meta.json (stamp reads it anyway; any other path is refused)",
    )
    s.add_argument("--codex-ok", type=int, choices=(0, 1), default=None)
    s.add_argument("--codex-skipped", default=None)
    s.add_argument("--codex-error", default=None)
    s.set_defaults(func=_cmd_stamp)

    s = sub.add_parser("clear", help="remove stamp")
    s.add_argument("--issues", action="store_true", help="also remove ISSUES.md")
    s.set_defaults(func=_cmd_clear)

    s = sub.add_parser("is-gated", help="exit 0 if command is gated")
    s.add_argument("command", nargs="?", default=None)
    s.add_argument("rest", nargs="*", default=[])
    s.set_defaults(func=_cmd_is_gated)

    s = sub.add_parser("parse-issues", help="count open issues")
    s.add_argument("path", nargs="?", default=None)
    s.set_defaults(func=_cmd_parse_issues)

    s = sub.add_parser("parse-tests", help="count required tests")
    s.add_argument("path", nargs="?", default=None)
    s.set_defaults(func=_cmd_parse_tests)

    s = sub.add_parser("ensure-state", help="mkdir .ralph/state")
    s.set_defaults(func=_cmd_ensure_state)

    s = sub.add_parser("codex-review", help="Codex second-opinion review (merge into ISSUES)")
    s.add_argument("--timeout", type=float, default=DEFAULT_CODEX_TIMEOUT_S)
    s.add_argument("--model", default=None)
    s.add_argument("--no-merge", action="store_true", help="do not write ISSUES.md")
    s.set_defaults(func=_cmd_codex_review)

    s = sub.add_parser(
        "install-git-hooks", help="install the pre-commit hook (git rev-parse --git-path hooks)"
    )
    s.add_argument("--force", action="store_true", help="overwrite existing pre-commit")
    s.set_defaults(func=_cmd_install_git_hooks)

    s = sub.add_parser("has-changes", help="exit 0 if tree has reviewable changes")
    s.set_defaults(func=_cmd_has_changes)

    s = sub.add_parser(
        "writes-stamp",
        help="exit 0 if a shell command would write protected gate state "
        "(.ralph/state/stamp.json, codex_*, CODEX_REVIEW.json, bypass.log)"
    )
    s.add_argument("command", nargs="?", default=None)
    s.add_argument("rest", nargs="*", default=[])
    s.set_defaults(func=_cmd_writes_stamp)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
