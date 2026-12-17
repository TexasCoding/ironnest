#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Stop hook: the CI clippy gate (``-D warnings``) before a turn may end.

Runs ``cargo clippy --workspace --exclude ironnest-py --all-targets --locked -- -D warnings``
(the CI invocation) only when something Rust-relevant differs from HEAD (tracked diff or
untracked: ``*.rs``, ``Cargo.toml``, ``Cargo.lock``, ``clippy.toml``, ``.cargo/``,
``rust-toolchain.toml``, ``deny.toml``). Calls cargo directly, never through the rtk filter (which can hide
clippy failures); only the exit code counts.

Exit 2 (the only exit code that blocks a Stop) with the last ~80 lines of output on stderr
when clippy fails. Everything else exits 0: a re-fire in the same turn
(``stop_hook_active``), a non-end_turn stop, no relevant change, no cargo/git, a timeout, or
any internal error. ``CLIPPY_STOP=off`` disables it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_TIMEOUT_S = 280  # the settings.json hook timeout is 300 s
_TAIL_LINES = 80

_RELEVANT_NAMES = {"cargo.toml", "cargo.lock", "clippy.toml", ".clippy.toml", "rust-toolchain.toml", "rust-toolchain", "deny.toml"}


def _relevant(path: str) -> bool:
    p = path.strip().strip('"').replace("\\", "/")
    if not p:
        return False
    low = p.lower()
    name = low.rsplit("/", 1)[-1]
    return low.endswith(".rs") or name in _RELEVANT_NAMES or low.startswith(".cargo/") or "/.cargo/" in low


def _git_lines(args: list[str]) -> list[str] | None:
    try:
        out = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(_ROOT), *args],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", errors="replace").splitlines()


def _rust_changed() -> bool:
    tracked = _git_lines(["diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "HEAD", "--"])
    if tracked is None:
        # No HEAD yet (fresh repo) or git trouble: compare the index/worktree instead.
        tracked = _git_lines(["diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv"]) or []
    untracked = _git_lines(["ls-files", "--others", "--exclude-standard"]) or []
    return any(_relevant(p) for p in [*tracked, *untracked])


def main() -> None:
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if data.get("stop_hook_active"):
        sys.exit(0)
    reason = data.get("reason") or ""
    if reason and reason != "end_turn":
        sys.exit(0)
    if (os.environ.get("CLIPPY_STOP") or "").strip().lower() in ("off", "0", "false", "no"):
        sys.exit(0)
    if not (_ROOT / "Cargo.toml").is_file() or shutil.which("cargo") is None:
        sys.exit(0)
    if not _rust_changed():
        sys.exit(0)

    env = dict(os.environ, CARGO_TERM_COLOR="never")
    cmd = [
        "cargo", "clippy", "--workspace", "--exclude", "ironnest-py",
        "--all-targets", "--locked", "--", "-D", "warnings",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"clippy_stop: cargo clippy exceeded {_TIMEOUT_S}s; not blocking (run it manually).", file=sys.stderr)
        sys.exit(0)
    except Exception:
        sys.exit(0)
    if proc.returncode == 0:
        sys.exit(0)

    text = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    tail = "\n".join(text.rstrip().splitlines()[-_TAIL_LINES:])
    print(
        "CLIPPY GATE FAILED (`cargo clippy --workspace --exclude ironnest-py --all-targets "
        "--locked -- -D warnings`, the CI invocation). Fix the warnings before finishing; "
        "never silence a clippy.toml disallowed_* lint with #[allow]. Last lines:\n" + tail,
        file=sys.stderr,
    )
    sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        sys.exit(0)
