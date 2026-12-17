#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""PostToolUse hook (Edit|Write|MultiEdit): rustfmt the one edited ``.rs`` file — and only it.

Only fires when ``tool_input.file_path`` ends in ``.rs`` and resolves inside this repo
(excluding ``target/``). ``rustfmt <file>`` would also format every out-of-line child module
(``mod foo;``) it reaches, turning one edit into unrelated working-tree changes (and a stale
review fingerprint). So the file's bytes are piped through ``rustfmt --edition 2024 --emit
stdout`` (stdin input never resolves child modules; stable rustfmt, no unstable
``skip_children``), run from the file's directory so the pinned toolchain
(rust-toolchain.toml) and the nearest rustfmt.toml apply, and the result is written back to
that one file only when rustfmt succeeded and the text changed. Never blocks: always exits 0
(a syntax error in a half-written file just leaves it unformatted; clippy/CI catch the rest).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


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
    if not isinstance(fp, str) or not fp.lower().endswith(".rs"):
        return
    path = Path(fp)
    if not path.is_absolute():
        path = Path(str(data.get("cwd") or _ROOT)) / path
    if path.is_symlink():
        return
    try:
        real = path.resolve(strict=True)
        root = _ROOT.resolve()
        rel = real.relative_to(root)
    except Exception:
        return  # missing, or outside the repo
    if rel.parts and rel.parts[0] == "target":
        return
    if not real.is_file():
        return
    exe = shutil.which("rustfmt")
    if exe is None:
        return
    try:
        original = real.read_bytes()
        proc = subprocess.run(
            [exe, "--edition", "2024", "--emit", "stdout"],
            cwd=str(real.parent),
            env=dict(os.environ, CARGO_TERM_COLOR="never"),
            input=original,
            capture_output=True,
            timeout=50,
            check=False,
        )
    except Exception:
        return
    formatted = proc.stdout
    if proc.returncode != 0 or not formatted.strip() or formatted == original:
        return
    _atomic_replace(real, original, formatted)


def _atomic_replace(real: Path, original: bytes, formatted: bytes) -> None:
    """Write ``formatted`` to a sibling temp file, then rename it over ``real`` — only if
    ``real`` still holds ``original`` (never clobber a concurrent edit). A failed write (disk
    full, …) leaves the source untouched: it is never truncated in place."""
    import tempfile

    tmp = None
    try:
        mode = real.stat().st_mode & 0o7777
        fd, tmp = tempfile.mkstemp(prefix=f".{real.name}.", suffix=".fmt", dir=str(real.parent))
        with os.fdopen(fd, "wb") as fh:
            fh.write(formatted)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        if real.read_bytes() != original:
            return
        os.replace(tmp, real)
        tmp = None
    except Exception:
        return
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        pass
    sys.exit(0)
