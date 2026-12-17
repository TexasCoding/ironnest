#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""PostToolUse hook (Edit|Write|MultiEdit): once per session, when an edit lands on the
placement-deciding path, remind Claude what that path costs.

Fires when the edited file is under ``crates/{geo,cde,optimizer}/src/`` (or is a golden
snapshot under ``crates/optimizer/tests/snapshots/``). Emits ``additionalContext`` only;
never blocks.

Dedup: one marker per session id in a private per-user temp dir (``0700``, owner-checked,
never a symlink), created with ``O_CREAT|O_EXCL|O_NOFOLLOW`` so a planted link can never make
this hook write elsewhere. Fail-soft: any error exits 0 with no output.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_PREFIXES = (
    ("crates", "geo", "src"),
    ("crates", "cde", "src"),
    ("crates", "optimizer", "src"),
    ("crates", "optimizer", "tests", "snapshots"),
)

_MSG = (
    "PLACEMENT PATH EDITED (crates/{geo,cde,optimizer}/src or a golden snapshot): determinism "
    "is the product. Before calling this done: (1) run /rust-determinism-audit (no f32, HashMap/"
    "HashSet, std sin/cos/atan2/powf, mul_add, Instant/SystemTime, rand/getrandom, threads inside "
    "a placement search; trig only via libm); (2) the golden must stay BYTE-IDENTICAL in debug, "
    "--release and --features parallel --release: `cargo test -p ironnest-optimizer --test "
    "golden --locked` (+ `--release`, + `--features parallel --release`); (3) re-blessing "
    "crates/optimizer/tests/snapshots/*.snap is an OWNER decision, never a fix; (4) a local pass "
    "is not cross-platform proof: only the CI golden on macOS-arm64/Windows-x64/linux is. Keep "
    "the oracle boundary (no kerf/lead/pierce/G-code/machine concepts in the engine)."
)


def _on_placement_path(fp: str, cwd: str) -> bool:
    path = Path(fp)
    if not path.is_absolute():
        path = Path(cwd) / path
    for root in {_ROOT, _ROOT.resolve()}:
        for candidate in (path, path.resolve()):
            try:
                rel = candidate.relative_to(root).parts
            except ValueError:
                continue
            if any(rel[: len(pre)] == pre for pre in _PREFIXES):
                return True
    return False


def _marker_dir() -> str | None:
    d = os.path.join(tempfile.gettempdir(), f"ironnest-claude-hooks-{os.getuid()}")
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o022):
        return None  # a symlink, someone else's dir, or group/world-writable: refuse
    return d


def _first_time(session: str) -> bool:
    """True exactly once per session key (atomic create; never follows a symlink)."""
    d = _marker_dir()
    if d is None:
        return False
    key = hashlib.sha256(f"{_ROOT}\0{session}".encode()).hexdigest()[:32]
    path = os.path.join(d, f"placement-reminder-{key}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, b"1")
    finally:
        os.close(fd)
    return True


def main() -> None:
    try:
        data = json.loads(sys.stdin.read())
    except Exception:
        return
    if not isinstance(data, dict):
        return
    ti = data.get("tool_input")
    if not isinstance(ti, dict):
        return
    fp = ti.get("file_path")
    if not isinstance(fp, str) or not fp.strip():
        return
    if not _on_placement_path(fp, str(data.get("cwd") or _ROOT)):
        return
    session = str(data.get("session_id") or data.get("transcript_path") or "no-session")
    if not _first_time(session):
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": _MSG}}))


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        pass
    sys.exit(0)
