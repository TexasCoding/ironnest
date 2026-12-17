#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Stop hook: block a "done / ready to commit" stop while the Ralph gate is still closed.

Fires on genuine end-of-turn stops (Claude Code only). It blocks ONLY when all hold:
the working tree differs from HEAD, there is no valid stamp for it, and the assistant's last
message reads like "ready to commit / all done / open a PR" (cue-gated, so mid-work turns
stay quiet).

Env:
  RALPH_GATE_STOP=hard   block the stop once (default); a re-fire in the same turn
                         (stop_hook_active) stays silent, so it can never loop
  RALPH_GATE_STOP=soft   allow the stop, inject additionalContext
  RALPH_GATE_STOP=off    disable
  RALPH_GATE_MODE=off    also disables
  RALPH_GATE_BYPASS=...  skip (emergency)

Fail-OPEN: a missing / broken tools/ralph_gate.py, an unreadable payload, or any internal
error allows the stop (exit 0, no output). The commit itself is still gated by the
PreToolUse guard and the git pre-commit hook.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# The repo this hook file lives in; never CLAUDE_PROJECT_DIR for importing the gate module.
_ROOT = Path(__file__).resolve().parents[2]

# Phrases that mean the agent thinks the turn is finished / shippable.
_DONE_CUES = re.compile(
    r"(?is)\b("
    r"ready\s+to\s+commit|commit\s+when\s+ready|gate\s+open|"
    r"pr\s+is\s+ready|open\s+(a\s+)?pr|create\s+(a\s+)?pr|"
    r"all\s+done|we're\s+done|we\s+are\s+done|nothing\s+else\s+to\s+do|"
    r"ship\s+it|ready\s+for\s+review|you\s+can\s+commit|ready\s+to\s+merge"
    r")\b"
)


def _import_gate():
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    try:
        from tools import ralph_gate as rg  # type: ignore
    except ImportError:
        tools = str(_ROOT / "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        import ralph_gate as rg  # type: ignore
    for name in ("bypass_reason", "compute_fingerprint", "gate_mode", "stamp_valid", "tree_has_changes"):
        if not callable(getattr(rg, name, None)):
            raise ImportError(f"tools/ralph_gate.py lacks {name}")
    return rg


def _stop_mode() -> str:
    raw = (os.environ.get("RALPH_GATE_STOP") or "hard").strip().lower()
    if raw in ("0", "false", "no"):
        return "off"
    return raw


def _run(data: dict) -> None:
    reason = data.get("reason") or ""
    if reason and reason != "end_turn":
        sys.exit(0)  # session-end / cancel fires are never gated

    if _stop_mode() == "off":
        sys.exit(0)
    if (os.environ.get("RALPH_GATE_MODE") or "").strip().lower() in ("off", "0", "false", "no"):
        sys.exit(0)

    try:
        rg = _import_gate()
    except BaseException:
        sys.exit(0)  # fail open: the PreToolUse guard still fails closed on commits

    if str(rg.gate_mode()).strip().lower() in ("off", "0", "false", "no"):
        sys.exit(0)
    if rg.bypass_reason() is not None:
        sys.exit(0)

    stop_active = bool(data.get("stop_hook_active"))

    # The checkout the session works in, if it carries the gate; else the hook's own repo.
    root = _ROOT
    cwd = data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        start = Path(cwd)
        for p in [start, *start.parents]:
            if (p / "tools" / "ralph_gate.py").is_file():
                root = p
                break

    if not rg.tree_has_changes(root):
        sys.exit(0)
    ok, why = rg.stamp_valid(root)
    if ok:
        sys.exit(0)

    last = str(data.get("last_assistant_message") or "")
    if not _DONE_CUES.search(last):
        sys.exit(0)  # mid-work turn without ship cues: stay quiet
    if stop_active:
        # This stop already follows one block: the message was delivered. Stay silent, or
        # a Stop-event additionalContext re-wakes the model on every turn (an endless loop).
        sys.exit(0)

    try:
        fp = str(rg.compute_fingerprint(root))[:16]
    except Exception:
        fp = "(unavailable)"
    msg = (
        "RALPH GATE still CLOSED: do not treat this turn as commit-ready.\n"
        f"Reason: {why}\n"
        f"Fingerprint: {fp}...\n"
        "Run `/ralph-gate` (review + Codex second opinion + fix loop + stamp) before "
        "claiming done; RALPH_GATE_BYPASS='reason' is for emergencies only (logged)."
    )

    if _stop_mode() == "soft":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": msg}}))
        sys.exit(0)

    # hard + first block of this turn
    print(msg, file=sys.stderr)
    print(json.dumps({"decision": "block", "reason": msg}))
    sys.exit(2)


def main() -> None:
    try:
        data = json.loads(sys.stdin.read())
    except Exception:
        sys.exit(0)
    if not isinstance(data, dict):
        sys.exit(0)
    try:
        _run(data)
    except SystemExit:
        raise
    except BaseException:
        sys.exit(0)
    sys.exit(0)


if __name__ == "__main__":
    main()
