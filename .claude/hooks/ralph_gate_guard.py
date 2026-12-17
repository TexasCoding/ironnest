#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""PreToolUse guard: require a valid Ralph review stamp before git commit / gh pr create,
and refuse hand-written gate state (stamp forgery).

Registered for ``Bash|Edit|Write|MultiEdit|NotebookEdit`` (Claude Code only).

1. **Commit/PR gate (Bash).** A gated command (``git commit``, ``git-commit``, ``git
   commit-tree``, a ``-c alias.X=commit`` alias, ``gh pr create``, ``gh api`` POST to
   ``.../pulls``) is denied unless ``tools/ralph_gate.py stamp_valid`` passes for the
   checkout it runs in. ``gh pr create`` additionally needs the committed reviewed tree;
   a commit additionally needs the INDEX to be exactly the reviewed snapshot (its tree
   must equal the stamp's ``content_tree``; with the reviewed tree already committed,
   nothing may be staged), so ``--no-verify`` cannot commit a swapped or extra-staged
   index. A pathspec-less ``git add -A`` / ``--all`` / ``:/`` joined by ``&&`` directly
   before the commit (or ``git commit -a``) is judged by restaging a COPY of the index
   first; any other index change earlier in the same command (``git add <path>``,
   ``update-index``, ``GIT_INDEX_FILE=…``, …) is refused.
   **Every gated command must be maskable** (``_mask_message_data``): message VALUES are
   replaced by a placeholder and everything else must be literal words — any ``$(…)``,
   backtick, ``<(…)``, ``${``, ``$'…'`` or heredoc (except the plain ``-m "$(cat <<'EOF' …
   EOF)"`` message form), and any ``$`` / glob / brace / mid-word quote splice inside a
   git / gh word, is refused outright, backstop or not.
   **Compound commits are ALLOWLISTED, never denylisted.** A committing command may hold
   exactly ONE plain ``git commit`` and, besides it, only: a literal ``cd <dir> &&`` /
   ``pushd <dir> &&``; a pathspec-less ``git add -A`` / ``--all`` / ``:/`` joined by ``&&``
   directly before the commit; ``true``. Anything else (``git status`` / ``diff`` / ``log``
   / ``show``, ``bash -c``, ``eval``, aliases, functions, ``{ …; }``, subshells,
   if/for/while, xargs, source, a pipe, ``commit-tree``, any other program) is refused.
   **The commit (and the ``git add -A``) must be plain:** ``git commit …`` with NO git
   global option between ``git`` and ``commit`` (``-c``, ``-C``, ``--config-env``,
   ``--exec-path``, ``--git-dir``, ``--work-tree``, ``-p``, …) and NO environment prefix
   (``VAR=…`` / ``env``) except ``RALPH_GATE_BYPASS=…``; only ``rtk`` / ``rtk proxy`` may
   precede ``git``. A compound form also needs the installed pre-commit hook (``git
   rev-parse --git-path hooks/pre-commit``, byte-identical to this checkout's
   ``tools/git-hooks/pre-commit``, executable) and no visible skip in its dequoted words
   (``-n`` / ``--no-verify``, ``core.hooksPath``, ``GIT_CONFIG_*`` / ``--config-env``,
   ``RALPH_GATE_MODE``, the hook / gate module).
   **Runtime check (every committing command, lone or compound).** git itself runs
   programs during a commit that an EARLIER tool call may have planted, so before anything
   else runs git in the target checkout the guard reads (``git -c core.fsmonitor=false
   config --get-regexp`` / ``rev-parse --git-path``; never a status / diff that could run a
   driver) and refuses: an effective config that sets ``core.hooksPath``,
   ``core.fsmonitor`` (unless false / 0 / no / off), ``diff.external``,
   ``diff.<x>.textconv`` / ``.command`` or ``filter.<x>.clean`` / ``.smudge`` /
   ``.process`` (only the stock ``git lfs install`` driver values are accepted); and —
   unless the commit passes ``-n`` / ``--no-verify`` — a ``hooks/pre-commit`` that is
   present but not the executable, byte-identical Ralph template. A lone commit (after
   literal ``cd`` steps) is then judged exactly by the index check, so ``git commit -n``
   needs no backstop.
   Shell indirection the parser cannot see through (``eval``, ``echo … | sh``, here-strings
   / heredocs fed to a shell or interpreter, ``$g commit`` / ``git $c``, ``GIT_CONFIG_*``
   or ``--config-env`` aliases, interpreter code running ``git commit``, argv runners such
   as ``script`` / ``busybox`` / ``watch``) is treated as gated (fail-closed).
   ``python3 tools/ralph_gate.py writes-stamp|is-gated '<cmd>'`` as the whole command is a
   read-only probe and passes.
2. **Anti-forgery (all matched tools).** ``.ralph/state/{stamp.json, codex_meta.json,
   CODEX_REVIEW.json, codex_lastmsg.txt, bypass.log}`` are written only by
   ``tools/ralph_gate.py``. Edit/Write/MultiEdit/NotebookEdit on them, and Bash redirects /
   tee / cp / mv / ln / install / rsync / dd / sed -i / inline-interpreter writes into them
   are denied. ``.ralph/state/ISSUES.md`` stays agent-writable (the reviewer ledger).

Modes (env ``RALPH_GATE_MODE``): ``hard`` (default) deny; ``soft`` allow + loud context;
``off`` no-op. Bypass (commit gate only, never the anti-forgery rule):
``RALPH_GATE_BYPASS='<reason>' <command>`` as a command prefix (a shell prefix never reaches
this process, so the hook reads it from the command text) or in the environment. Logged to
``.ralph/state/bypass.log``.

Fail policy: this hook is live for every Bash/Edit/Write call. Anything that is not a gated
command or a protected-state write exits 0 with no output, including on internal errors. If
``tools/ralph_gate.py`` cannot be imported (missing / mid-edit / crashing), gated commands
are denied (fail-CLOSED) and everything else passes (fail-open).

Deny convention (same as the consumer gate and its test-suite): reason on stderr + a
``hookSpecificOutput`` ``permissionDecision: "deny"`` JSON on stdout + exit 2. The guard
never emits ``permissionDecision: "allow"``: an allow would skip the permission system for
the whole (possibly compound) command.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import sys
from pathlib import Path

# The repo this hook file lives in (<root>/.claude/hooks/ralph_gate_guard.py). Never
# CLAUDE_PROJECT_DIR: the gate module must come from the hook's own checkout.
_ROOT = Path(__file__).resolve().parents[2]

_REQUIRED_API = (
    "bypass_reason",
    "command_bypass_reason",
    "gate_mode",
    "command_creates_pr",
    "gated_command_dirs",
    "pr_head_problem",
    "is_gated_command",
    "log_bypass",
    "stamp_valid",
    "status_text",
    "fs_checkout",
    "trusted_commons",
    "untrusted_target",
)

rg = None  # the tools/ralph_gate module, when importable
_IMPORT_ERROR: str | None = None
try:
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    try:
        from tools import ralph_gate as rg  # type: ignore[no-redef]
    except ImportError:
        _tools = str(_ROOT / "tools")
        if _tools not in sys.path:
            sys.path.insert(0, _tools)
        import ralph_gate as rg  # type: ignore[no-redef]
    _missing = [n for n in _REQUIRED_API if not callable(getattr(rg, n, None))]
    if _missing:
        _IMPORT_ERROR = f"tools/ralph_gate.py lacks {', '.join(_missing)}"
        rg = None
except BaseException as exc:  # broken / mid-edit gate module must not ungate commits
    rg = None
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

# Last-resort detector when the payload itself is unreadable.
_LOOSE_GATED = re.compile(r"\bgit\b.*\bcommit\b|\bgh\b.*\bpr\b.*\bcreate\b|\bgh\b.*\bapi\b.*\bpulls\b", re.DOTALL)

_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

# Files under .ralph/state/ that only tools/ralph_gate.py may write (lower-case: macOS and
# Windows file systems are case-insensitive). ISSUES.md is deliberately absent.
_PROTECTED_NAMES = frozenset(
    {"stamp.json", "codex_meta.json", "codex_review.json", "codex_lastmsg.txt", "bypass.log"}
)
_PROTECTED_HINT = re.compile(
    r"stamp\.json|codex_meta|codex_review|codex_lastmsg|bypass\.log|\.ralph", re.IGNORECASE
)
_GLOB_CHARS = set("*?[")
_WRAPPERS = {"command", "builtin", "env", "sudo", "nohup", "time", "exec", "nice", "stdbuf", "timeout", "caffeinate"}
_INTERPRETERS = re.compile(r"^(python[0-9.]*|pypy[0-9.]*|node|nodejs|deno|bun|ruby|perl|php|lua|osascript)$")
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
# Inline interpreter code that writes or shells out. Anchored to an open() write mode or a
# write call, not a bare `dump`/`write` token (json.dump(d, sys.stdout) only reads).
_INLINE_WRITE = re.compile(
    r"""open\s*\([^)]*,\s*(?:mode\s*=\s*)?['"][rbt]*[wax+]|\bwrite_(?:text|bytes)\b"""
    r"""|(?<!stdout)(?<!stderr)\.write\s*\(|\bwritelines\b|\bdump\s*\((?![^)]*sys\.std)"""
    r"""|\bos\.(?:rename|replace|remove|unlink|link|symlink|open|truncate|system|popen)\b"""
    r"""|\bshutil\.|\bsubprocess\b|\.(?:rename|unlink|touch|symlink_to|hardlink_to)\s*\("""
    r"""|\bmkstemp\b|\bfs\.\w*(?:write|append|copy|rename|link|truncate|open)"""
    r"""|\b(?:File|IO|FileUtils|Deno|Bun)\.\w*(?:write|open|new|copy|rename|link)"""
    r"""|['"]\s*\+?>{1,2}|\bsystem\s*\(|\bexec\s*\(""",
    re.IGNORECASE,
)
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


# --------------------------------------------------------------------------- output


def _emit(reason: str, *, deny: bool) -> None:
    specific: dict[str, str] = {"hookEventName": "PreToolUse", "additionalContext": reason}
    if deny:
        specific["permissionDecision"] = "deny"
        specific["permissionDecisionReason"] = reason
    print(json.dumps({"hookSpecificOutput": specific}))


def _deny(reason: str) -> None:
    print(reason, file=sys.stderr)
    _emit(reason, deny=True)
    sys.exit(2)


def _mode() -> str:
    try:
        if rg is not None:
            return str(rg.gate_mode()).strip().lower()
    except Exception:
        pass
    return (os.environ.get("RALPH_GATE_MODE") or "hard").strip().lower()


def _mode_off(mode: str) -> bool:
    return mode in ("off", "0", "false", "no")


# --------------------------------------------------------------------------- shell lexing


def _strip_heredocs(text: str) -> str:
    """Drop heredoc bodies (data, not commands); keep the introducing line."""
    out: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        delims = [m.group(2) for m in _HEREDOC.finditer(line)]
        i += 1
        for delim in delims:
            while i < len(lines) and lines[i].strip() != delim:
                i += 1
            i += 1  # the delimiter line itself
    return "\n".join(out)


def _tokens(text: str) -> list[str] | None:
    """Quote-aware tokens; shell punctuation (; & | ( ) < >) as separate tokens. None on a
    lexing error (unbalanced quotes)."""
    try:
        lx = shlex.shlex(_strip_heredocs(text).replace("\n", " ; "), posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        lx.commenters = ""
        return list(lx)
    except ValueError:
        return None


def _is_punct(tok: str) -> bool:
    return bool(tok) and all(c in "();<>|&" for c in tok)


def _is_procsub(tok: str) -> bool:
    """``<(`` / ``>(`` (process substitution): opens a subshell whose words are their own
    command, not a redirect target (``diff <(sed … a) <(sed … b)``)."""
    return "<(" in tok or ">(" in tok


def _segments(toks: list[str]) -> list[list[str]]:
    """Simple commands: words between separators, with redirections removed."""
    segs: list[list[str]] = []
    cur: list[str] = []
    skip_next = False
    for tok in toks:
        if skip_next:
            skip_next = False
            continue
        if _is_punct(tok):
            if _is_procsub(tok):
                if cur:
                    segs.append(cur)
                cur = []
                continue
            if "<" in tok or ">" in tok:
                skip_next = True  # the redirect target / source
                if cur and cur[-1].isdigit():
                    cur.pop()  # an fd number like the 2 in 2>
                continue
            if cur:
                segs.append(cur)
            cur = []
            continue
        cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


def _redirect_targets(toks: list[str]) -> list[str]:
    out = []
    for i, tok in enumerate(toks):
        if (
            _is_punct(tok) and ">" in tok and not _is_procsub(tok)
            and i + 1 < len(toks) and not _is_punct(toks[i + 1])
        ):
            out.append(toks[i + 1])
    return out


def _unwrap(words: list[str]) -> list[str]:
    """Drop leading VAR=value assignments and transparent wrappers (rtk, env, sudo, ...)."""
    w = list(words)
    while w:
        head = w[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", head):
            w = w[1:]
            continue
        base = os.path.basename(head)
        if base == "rtk":
            w = w[1:]
            if w and w[0] == "proxy":
                w = w[1:]
            continue
        if base in _WRAPPERS:
            w = w[1:]
            while w and (w[0].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w[0]) or w[0].isdigit()):
                w = w[1:]
            continue
        break
    return w


# --------------------------------------------------------------------------- gated-command supplement


_GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--exec-path"}


def _git_gated(args: list[str], full: bool) -> bool:
    aliases: set[str] = set()
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-c" and i + 1 < len(args):
            # Any inline alias whose body mentions commit (`!git commit`, `!f(){ git commit; }; f`).
            m = re.match(r"^alias\.([^=]+)=(.*)$", args[i + 1], re.IGNORECASE | re.DOTALL)
            if m and re.search(r"\bcommit(-tree)?\b", m.group(2), re.IGNORECASE):
                aliases.add(m.group(1).lower())
            i += 2
            continue
        if a.startswith("--config-env"):
            # `--config-env=alias.ci=VAR`: the alias body lives in an env var we cannot see.
            val = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if val.lower().startswith("alias."):
                return True
            i += 1 if "=" in a else 2
            continue
        if a in _GIT_OPTS_WITH_ARG:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        if "$" in a or "`" in a:
            return True  # a variable / substitution as the subcommand (git $c, git $(…))
        sub = a.lower()
        if sub == "commit-tree" or sub in aliases:
            return True
        return full and sub == "commit"
    return False


def _gh_gated(args: list[str], full: bool) -> bool:
    pos = [a for a in args if not a.startswith("-")]
    if full and len(pos) >= 2 and "pr" in pos and pos.index("pr") + 1 < len(pos) and pos[pos.index("pr") + 1] == "create":
        return True
    if "api" not in args:
        return False
    rest = args[args.index("api") + 1 :]
    if not any(re.search(r"(^|/)pulls/?(\?|$)", a) for a in rest if not a.startswith("-")):
        return False
    joined = " ".join(rest)
    if re.search(r"(-X|--method)[ =]?\s*POST\b", joined, re.IGNORECASE):
        return True
    has_fields = any(re.match(r"^(-f|-F|--field|--raw-field|--input)(=|$)|^-[fF].", a) for a in rest)
    explicit_get = re.search(r"(-X|--method)[ =]?\s*GET\b", joined, re.IGNORECASE)
    return has_fields and not explicit_get


# Indirection the gate module's parser cannot see through (fail-closed when the command
# mentions a gated word anywhere): env-var git config, stdin-fed shells, interpreters.
_GATED_WORD = re.compile(r"\bcommit(-tree)?\b|\bpr\b|\bpulls\b|createpullrequest", re.IGNORECASE)
_GIT_CFG_ENV = re.compile(r"\bGIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+|PARAMETERS)\s*=", re.IGNORECASE)
# Commands that print / search text: a `git commit` among their words is data, not a run.
_TEXT_TOOLS = {
    "echo", "printf", "rg", "grep", "egrep", "fgrep", "ag", "ack", "cat", "man", "tldr",
    "which", "type", "whatis", "apropos", "less", "more", "head", "tail", "wc", "jq",
}
# Commands that run another command taken from their arguments.
_ARGV_RUNNERS = {
    "busybox", "toybox", "script", "watch", "parallel", "flock", "unbuffer", "chronic",
    "setsid", "doas", "su", "runuser", "ssh", "firejail", "sandbox-exec", "arch", "taskset",
    "chrt", "ionice", "cgexec", "xcrun", "uv", "uvx", "cargo", "npx", "pipx", "poetry", "pdm",
    "hatch", "find", "fd", "xargs", "nix", "direnv", "entr", "tmux", "screen", "expect",
    "systemd-run", "at", "batch",
}
_AWKS = {"awk", "gawk", "mawk", "nawk"}
_CODE_FLAGS = {"-c", "-e", "-E", "--eval", "-r", "-p"}


def _segments_meta(toks: list[str]) -> list[tuple[list[str], bool, bool]]:
    """Like _segments, plus (piped_in, stdin_redirect) per simple command: whether it reads a
    pipe, or a heredoc / here-string / ``<`` file."""
    segs: list[tuple[list[str], bool, bool]] = []
    cur: list[str] = []
    piped = False
    redir_in = False
    skip_next = False
    for tok in toks:
        if skip_next:
            skip_next = False
            continue
        if _is_punct(tok):
            if _is_procsub(tok):
                if cur:
                    segs.append((cur, piped, redir_in))
                cur = []
                piped = False
                redir_in = False
                continue
            if "<" in tok or ">" in tok:
                if "<" in tok:
                    redir_in = True
                skip_next = True
                if cur and cur[-1].isdigit():
                    cur.pop()
                continue
            if cur:
                segs.append((cur, piped, redir_in))
            cur = []
            piped = tok in ("|", "|&")
            redir_in = False
            continue
        cur.append(tok)
    if cur:
        segs.append((cur, piped, redir_in))
    return segs


def _reads_stdin(base: str, args: list[str]) -> bool:
    """A shell / interpreter whose program comes from stdin (no -c code, no script file)."""
    if any(a in _CODE_FLAGS for a in args):
        return False
    if "-s" in args or "-" in args:
        return True
    return not any(not a.startswith("-") for a in args)


def _local_gated(command: str, *, full: bool, depth: int = 0) -> bool:
    """Local gated-command detector. ``full=False``: the forms the gate module's parser
    misses (``git-commit``, ``commit-tree``, inline / env-var aliases, ``gh api`` POST pulls,
    and every shell indirection: eval, ``sh -c``, stdin-fed shells and interpreters,
    ``$var`` as argv0 or as git's subcommand, interpreter code, argv runners). ``full=True``
    (gate module unavailable, or inside an indirection): every gated form. Nested commands
    are always judged with ``full=True``."""
    if depth > 4:
        return bool(_LOOSE_GATED.search(command)) or full
    toks = _tokens(command)
    if toks is None:
        return bool(_LOOSE_GATED.search(command)) and (full or depth > 0 or _GATED_WORD.search(command) is not None)
    gated_word = bool(_GATED_WORD.search(command))
    loose = bool(_LOOSE_GATED.search(command))
    segs = _segments_meta(toks)
    if gated_word and _GIT_CFG_ENV.search(command) and any(
        _unwrap(s) and os.path.basename(_unwrap(s)[0]).lower() == "git" for s, _p, _r in segs
    ):
        return True  # GIT_CONFIG_COUNT/KEY_n/VALUE_n can define a commit alias
    for seg, piped, redir_in in segs:
        w = _unwrap(seg)
        if not w:
            continue
        head = w[0]
        base = os.path.basename(head).lower()
        args = w[1:]
        if ("$" in head or "`" in head) and gated_word:
            return True  # `$g commit`, `$(echo git) commit`
        if base in ("git-commit", "git-commit-tree"):
            return True
        if base == "git" and _git_gated(args, full):
            return True
        if base == "gh" and _gh_gated(args, full):
            return True
        if base in _SHELLS:
            if "-c" in args:
                idx = args.index("-c")
                if idx + 1 < len(args) and _local_gated(args[idx + 1], full=True, depth=depth + 1):
                    return True
            elif (piped or redir_in) and _reads_stdin(base, args) and loose:
                return True  # `echo 'git commit' | sh`, `bash <<< 'git commit'`, heredoc
        if base == "eval" and _local_gated(" ".join(args), full=True, depth=depth + 1):
            return True
        interp = bool(_INTERPRETERS.match(base))
        if interp or base in _AWKS:
            if base in _AWKS:
                codes = [a for a in args if not a.startswith("-")][:1]
            else:
                codes = [args[i + 1] for i, a in enumerate(args[:-1]) if a in _CODE_FLAGS]
            if any(_LOOSE_GATED.search(c) for c in codes):
                return True  # os.system("git commit"), awk system("git commit")
            if interp and (piped or redir_in) and _reads_stdin(base, args) and loose:
                return True  # a program on stdin that runs git commit
        if base in ("busybox", "toybox") and args:
            if _local_gated(shlex.join(args), full=True, depth=depth + 1):
                return True
        if base in _ARGV_RUNNERS or base not in _TEXT_TOOLS:
            for j, a in enumerate(args):
                ab = os.path.basename(a).lower()
                if ab in ("git-commit", "git-commit-tree"):
                    return True
                if ab == "git" and _git_gated(args[j + 1:], True):
                    return True  # script -q /dev/null git commit, uv run git commit
                if ab == "gh" and _gh_gated(args[j + 1:], True):
                    return True
                if base in _ARGV_RUNNERS and (" " in a or ab in _SHELLS or ab == "eval"):
                    # `watch 'git commit'`, `script -c 'git commit'`, `xargs sh -c …`
                    piece = a if " " in a else shlex.join(args[j:])
                    if _local_gated(piece, full=True, depth=depth + 1):
                        return True
    return False


# --------------------------------------------------------------------------- anti-forgery


def _norm_lower(p: str) -> str:
    return p.replace("\\", "/").lower()


def _protected_parts(path: str) -> str | None:
    """'file' / 'dir' when the normalized path is a protected state file / the state dir."""
    parts = [x for x in _norm_lower(path).split("/") if x]
    if len(parts) >= 3 and parts[-3:-1] == [".ralph", "state"] and parts[-1] in _PROTECTED_NAMES:
        return "file"
    if (len(parts) >= 2 and parts[-2:] == [".ralph", "state"]) or (parts and parts[-1] == ".ralph"):
        return "dir"
    return None


def _classify(tok: str, cwd: str) -> str | None:
    """'file' / 'dir' / None for a shell word naming a path, resolved against cwd. Words with
    variables, command substitution or globs are judged conservatively by basename."""
    if not tok:
        return None
    low = _norm_lower(tok)
    if "$" in tok or "`" in tok or any(c in _GLOB_CHARS for c in tok):
        base = low.rstrip("/").rsplit("/", 1)[-1]
        if any(fnmatch.fnmatchcase(name, base) for name in _PROTECTED_NAMES):
            return "file"
        if any(name in base for name in _PROTECTED_NAMES):
            return "file"
        if re.search(r"\.ralph(/state)?/?$", low.rstrip("*")) or low.endswith(".ralph/state/*"):
            return "dir"
        return None
    try:
        p = os.path.expanduser(tok)
        if not os.path.isabs(p):
            p = os.path.join(cwd, p)
        p = os.path.normpath(p)
        hit = _protected_parts(p)
        if hit:
            return hit
        # A symlink (or a symlinked parent) pointing at the state dir.
        real = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
        hit = _protected_parts(real)
        if hit:
            return hit
        if os.path.islink(p):
            return _protected_parts(os.path.realpath(p))
    except Exception:
        return None
    return None


def _protected_file_target(tok: str, cwd: str) -> bool:
    return _classify(tok, cwd) == "file"


def _sources_protected(srcs: list[str], cwd: str) -> bool:
    for s in srcs:
        b = _norm_lower(s).rstrip("/").rsplit("/", 1)[-1]
        if b in _PROTECTED_NAMES or "$" in s or "`" in s or any(c in _GLOB_CHARS for c in s):
            return True
        if _classify(s, cwd):
            return True
    return False


def _non_options(args: list[str]) -> list[str]:
    out, after_dd = [], False
    for a in args:
        if after_dd:
            out.append(a)
        elif a == "--":
            after_dd = True
        elif not a.startswith("-"):
            out.append(a)
    return out


def _segment_writes_protected(w: list[str], cwd: str, depth: int) -> bool:
    base = os.path.basename(w[0]).lower()
    args = w[1:]
    nonopt = _non_options(args)
    if base == "tee":
        return any(_classify(a, cwd) for a in nonopt)
    if base in ("cp", "install", "rsync", "ln", "gcp", "ditto", "scp"):
        if base == "ln" and any(_classify(a, cwd) for a in nonopt):
            return True
        target = None
        for i, a in enumerate(args):
            if a in ("-t", "--target-directory") and i + 1 < len(args):
                target = args[i + 1]
            elif a.startswith("--target-directory="):
                target = a.split("=", 1)[1]
        srcs = nonopt if target is not None else nonopt[:-1]
        dest = target if target is not None else (nonopt[-1] if nonopt else None)
        if dest is None:
            return False
        kind = _classify(dest, cwd)
        if kind == "file":
            return True
        return kind == "dir" and _sources_protected(srcs, cwd)
    if base in ("mv", "gmv"):
        return any(_classify(a, cwd) for a in nonopt)
    if base in ("rm", "unlink", "shred", "srm", "trash"):
        for a in nonopt:
            kind = _classify(a, cwd)
            if kind == "dir":
                return True
            if kind == "file" and "bypass.log" in _norm_lower(a):
                return True
        return False
    if base in ("sed", "gsed", "perl", "ruby") and any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") or (a.startswith("-") and not a.startswith("--") and "i" in a[1:] and base != "sed") for a in args):
        if any(_classify(a, cwd) for a in nonopt):
            return True
    if base in ("truncate", "touch", "chmod", "chflags", "setfacl", "xattr"):
        return base in ("truncate",) and any(_classify(a, cwd) == "file" for a in nonopt)
    if base in ("dd",):
        return any(a.startswith("of=") and _classify(a[3:], cwd) for a in args)
    if base in _SHELLS and "-c" in args:
        idx = args.index("-c")
        if idx + 1 < len(args):
            return _command_writes_protected(args[idx + 1], cwd, depth + 1)
    if base == "eval":
        return _command_writes_protected(" ".join(args), cwd, depth + 1)
    if base == "xargs":
        # xargs feeds paths from stdin, so its targets are invisible here; this function only
        # runs when the command names gate state, so a write-ish xargs is refused outright.
        rest = [a for a in args if not a.startswith("-")]
        if rest and _segment_writes_protected(rest, cwd, depth + 1):
            return True
        return bool(rest) and os.path.basename(rest[0]).lower() in (
            "tee", "cp", "mv", "ln", "install", "rsync", "sed", "truncate", "dd"
        )
    if _INTERPRETERS.match(base):
        for i, a in enumerate(args):
            if a in ("-c", "-e", "-E", "--eval", "-p", "-r") and i + 1 < len(args):
                code = args[i + 1]
                if _PROTECTED_HINT.search(code) and any(n in code.lower() for n in _PROTECTED_NAMES) and _INLINE_WRITE.search(code):
                    return True
    return False


def _command_writes_protected(command: str, cwd: str, depth: int = 0) -> bool:
    if depth > 4 or not _PROTECTED_HINT.search(command):
        return False
    toks = _tokens(command)
    if toks is None:
        # Unlexable: refuse only if it both names a protected file and looks like a write.
        low = command.lower()
        return any(n in low for n in _PROTECTED_NAMES) and bool(
            re.search(r">|\btee\b|\bcp\b|\bmv\b|\bln\b|\binstall\b|\brsync\b|\bdd\b|\bsed\b|\btruncate\b|\bpython|\bperl\b|\bruby\b|\bnode\b", low)
        )
    if any(_classify(t, cwd) == "file" for t in _redirect_targets(toks)):
        return True
    # A plain `cd <dir> && ...` changes where later relative paths resolve.
    cur = cwd
    for seg in _segments(toks):
        w = _unwrap(seg)
        if not w:
            continue
        if w[0] in ("cd", "pushd") and len(w) >= 2:
            try:
                nxt = os.path.expanduser(w[-1])
                cur = os.path.normpath(nxt if os.path.isabs(nxt) else os.path.join(cur, nxt))
            except Exception:
                pass
            continue
        if _segment_writes_protected(w, cur, depth):
            return True
    if cur != cwd and any(_classify(t, cur) == "file" for t in _redirect_targets(toks)):
        return True
    return False


def _bash_forgery(command: str, cwd: str) -> bool:
    helper = getattr(rg, "command_writes_protected_state", None) if rg is not None else None
    if callable(helper):
        try:
            if helper(command):
                return True
        except TypeError:
            try:
                if helper(command, Path(cwd)):
                    return True
            except Exception:
                pass
        except Exception:
            pass
    return _command_writes_protected(command, cwd)


def _forgery_msg(what: str) -> str:
    return (
        f"RALPH GATE: refusing {what} — .ralph/state/{{stamp.json, codex_meta.json, "
        "CODEX_REVIEW.json, codex_lastmsg.txt, bypass.log} are written only by "
        "`python3 tools/ralph_gate.py` (stamp / codex-review / bypass logging); hand-writing "
        "them would forge the review gate. Read them with cat/jq or `python3 tools/ralph_gate.py "
        "status`. .ralph/state/ISSUES.md stays editable. Run /ralph-gate to earn a stamp."
    )


# --------------------------------------------------------------------------- commit/PR gate


def _operation_label(command: str) -> str:
    """Which gated operation(s) a command runs; never the raw text (it may carry a secret)."""
    ops = []
    try:
        if rg is not None and rg.command_creates_pr(command):
            ops.append("gh pr create")
    except Exception:
        pass
    if re.search(r"\bcommit\b", command):
        ops.append("git commit")
    return " + ".join(ops) or "a gated command"


def _gate_root(path: Path) -> Path:
    """The git checkout the command runs in (nearest .git on disk), so a nested checkout is
    never judged by a parent's stamp. A checkout with no stamp fails closed in stamp_valid."""
    try:
        co = rg.fs_checkout(path.resolve())
    except Exception:
        co = None
    return co or path


# git subcommands that change the index (a commit after one in the same command would take
# an index the guard never saw).
_INDEX_MUTATORS = frozenset({
    "add", "stage", "rm", "mv", "update-index", "read-tree", "reset", "restore", "checkout",
    "switch", "apply", "am", "stash", "merge", "cherry-pick", "rebase", "revert", "pull",
    "mergetool", "sparse-checkout", "submodule", "bisect", "filter-branch", "commit",
})
# `git add` argument lists that restage the WHOLE worktree (no narrowing pathspec).
_ADD_ALL_ARGS = frozenset({("-A",), ("--all",), (":/",), ("-A", ":/"), ("--all", ":/")})
# Environment / files that point git at another index or repository.
_INDEX_REDIRECT = re.compile(
    r"\bGIT_(?:INDEX_FILE|DIR|WORK_TREE|OBJECT_DIRECTORY|COMMON_DIR)\b|\.git/(?:[^\s/'\"]+/)*index\b"
)
_LEADING_WORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "(", "time"}


def _git_subcommand(w: list[str]) -> tuple[str | None, list[str], list[str]]:
    """(subcommand, its args, git's global options) of an unwrapped ``git …`` argv."""
    args = w[1:]
    opts: list[str] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        step = 2 if args[i] in _GIT_OPTS_WITH_ARG else 1
        opts.extend(args[i:i + step])
        i += step
    if i >= len(args):
        return None, [], opts
    return args[i].lower(), args[i + 1:], opts


def _commit_all_flag(rest: list[str]) -> bool:
    """``git commit -a`` / ``--all`` / ``-am msg`` (an ``a`` before a value-taking option)."""
    for a in rest:
        if a == "--":
            break
        if a == "--all":
            return True
        if re.match(r"^-[A-Za-z]+$", a):
            cluster = a[1:]
            cut = min([cluster.find(c) for c in "mFCctS" if c in cluster] or [len(cluster)])
            if "a" in cluster[:cut + 1] and cluster.find("a") <= cut:
                return True
    return False


def _classify_segment(seg: str) -> tuple[str, str]:
    """(kind, detail): kind is commit / commit-all / add-all / mutator / other."""
    try:
        toks = shlex.split(seg, posix=True)
    except ValueError:
        toks = None
    if toks is None:
        if re.search(r"\bgit\b", seg) and re.search(
            r"\b(?:" + "|".join(re.escape(m) for m in sorted(_INDEX_MUTATORS)) + r")\b", seg
        ):
            return "mutator", "an unparseable git command"
        return "other", ""
    assigns = bool(toks) and bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]))
    w = _unwrap(toks)
    while w and (w[0] in _LEADING_WORDS or w[0].startswith("(")):
        head = w[0].lstrip("(")
        w = ([head] + w[1:]) if head and head not in _LEADING_WORDS else w[1:]
    if not w:
        return "other", ""
    base = os.path.basename(w[0]).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if base == "git-commit":
        return ("commit-all" if _commit_all_flag(w[1:]) else "commit"), ""
    if base != "git":
        return "other", ""
    sub, rest, opts = _git_subcommand(w)
    if sub is None:
        return "other", ""
    if "$" in sub or "`" in sub:
        return "mutator", f"git {sub}"
    if sub == "commit":
        return ("commit-all" if _commit_all_flag(rest) else "commit"), ""
    if sub in ("add", "stage") and not opts and not assigns and tuple(rest) in _ADD_ALL_ARGS:
        return "add-all", ""
    if sub in _INDEX_MUTATORS:
        return "mutator", f"git {sub}"
    return "other", ""


def _commit_index_plan(command: str) -> tuple[str, str]:
    """How to judge the index a committing command will commit.

    ``("current", "")``: the index as it is now must be the reviewed snapshot;
    ``("all" | "update", "")``: as it will be after the command's own ``git add -A``
    (directly before the commit, joined by ``&&``, no pathspec) / ``git commit -a``;
    ``("deny", reason)``: the command changes the index in a way the guard cannot judge
    (an index change before / between commits, another index file).
    """
    if _INDEX_REDIRECT.search(command):
        return "deny", (
            "the command points git at another index / repository (GIT_INDEX_FILE, GIT_DIR, "
            "GIT_WORK_TREE, … or .git/index itself); commit the reviewed index with a plain "
            "`git commit`"
        )
    splitter = getattr(rg, "_shell_segments_seps", None)
    if not callable(splitter):
        return "current", ""
    try:
        parts = list(splitter(command))
    except Exception:
        return "deny", "cannot split the command into simple commands"
    kinds = [_classify_segment(seg) for seg, _sep in parts]
    commits = [i for i, (k, _d) in enumerate(kinds) if k in ("commit", "commit-all")]
    if not commits:
        return "current", ""  # commit-tree / alias / indirection forms: judge the index now
    c0 = commits[0]
    mode = "current"
    for i in range(c0):
        kind, detail = kinds[i]
        if kind == "mutator":
            return "deny", (
                f"the command changes the index ({detail}) before it commits, so the guard "
                "cannot see what would be committed — stage in its own command (or use a "
                "pathspec-less `git add -A && git commit …`), then commit"
            )
        if kind == "add-all":
            if i == c0 - 1 and parts[i][1] == "&&":
                mode = "all"
            else:
                return "deny", (
                    "a `git add -A` that does not directly precede the commit (joined by &&) "
                    "leaves the committed index unknown — run `git add -A` as its own "
                    "command, then a plain `git commit -m …`"
                )
    later = [i for i in range(c0 + 1, len(kinds)) if kinds[i][0] in ("mutator", "add-all")]
    if later and any(c > min(later) for c in commits):
        return "deny", (
            "the command changes the index between two commits; run each commit as its own "
            "command"
        )
    if mode == "current" and any(kinds[c][0] == "commit-all" for c in commits):
        mode = "update"
    return mode, ""


# --------------------------------------------------------------------------- pre-commit backstop

# Second layer only (the allowlist in _commit_shape is the rule): anything in the dequoted
# words of an allowed compound commit that can switch the hook off, point git at other
# hooks / config, or name the backstop itself.
_BACKSTOP_DEFEAT = re.compile(
    r"core\.hookspath|\bGIT_CONFIG\w*|--config-env|\bRALPH_GATE_MODE\b|\bcommit-tree\b"
    r"|hooks/pre-commit|\.git/hooks|\bgit-hooks\b|ralph_gate\.py|ralph_gate_guard",
    re.IGNORECASE,
)
# A `git commit` value option (its next word is data, never a flag).
_COMMIT_VALUE_OPTS = frozenset({
    "-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
    "--author", "--date", "-t", "--template", "--trailer", "--fixup", "--squash",
    "--cleanup", "--pathspec-from-file",
})
_COMMIT_WORD = re.compile(r"(?:^|[=!/])(?:git-)?commit$", re.IGNORECASE)
# Last resort for text the lexer cannot split (heredoc bodies, unbalanced quotes).
_LOOSE_NO_VERIFY = re.compile(
    r"\bcommit\b(?:(?!&&|\|\||[;\n|]).)*?(?:\s-[A-Za-z]*n[A-Za-z]*\b|\s--no-v)",
    re.IGNORECASE | re.DOTALL,
)


def _no_verify_opt(a: str) -> bool:
    """``-n`` (also inside a short cluster, before a value-taking letter) or ``--no-verify``
    (git accepts any unambiguous prefix)."""
    if a.startswith("--"):
        name = a.split("=", 1)[0]
        return len(name) >= 6 and "--no-verify".startswith(name)
    if re.match(r"^-[A-Za-z]+$", a):
        cluster = a[1:]
        cut = min([cluster.find(c) for c in "mFCcStu" if c in cluster] or [len(cluster)])
        return "n" in cluster[:cut]
    return False


def _split_heredocs(text: str) -> tuple[str, list[str]]:
    """(text without heredoc bodies, the bodies)."""
    kept: list[str] = []
    bodies: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        delims = [m.group(2) for m in _HEREDOC.finditer(line)]
        i += 1
        for delim in delims:
            body: list[str] = []
            while i < len(lines) and lines[i].strip() != delim:
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("\n".join(body))
    return "\n".join(kept), bodies


def _skips_verification(text: str, depth: int = 0, aliases: frozenset[str] = frozenset()) -> bool:
    """Whether a committing command may skip the git pre-commit hook anywhere — in any
    segment, nested shell string (``bash -c``, ``eval``, an alias body, a here-string) or
    heredoc. Fail-closed: unknown words after a commit (``$flags``) count as skipping."""
    if depth > 6 or _BACKSTOP_DEFEAT.search(text):
        return True
    kept, bodies = _split_heredocs(text)
    if any(_LOOSE_NO_VERIFY.search(b) for b in bodies):
        return True
    try:
        lx = shlex.shlex(kept.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        lx.commenters = ""
        words = list(lx)
    except ValueError:
        return depth == 0 or bool(_LOOSE_NO_VERIFY.search(text))
    names = set(aliases)
    for w in words:
        m = re.match(r"^alias\.([^=]+)=(.*)$", w, re.IGNORECASE | re.DOTALL)
        if m and re.search(r"commit", m.group(2), re.IGNORECASE):
            names.add(m.group(1).lower())  # an inline alias for commit (`-c alias.ci=commit`)
    frozen = frozenset(names)
    after = False  # inside the argv of a commit
    value_next = False
    for w in words:
        if w and all(c in ";|&()" for c in w):
            after = value_next = False
            continue
        if after:
            if value_next:
                value_next = False
                continue  # a message / file / author value: data
            if w in _COMMIT_VALUE_OPTS or re.match(r"^-[A-Za-z]*[mFCct]$", w):
                value_next = True
                if _no_verify_opt(w):
                    return True
                continue
            if _no_verify_opt(w):
                return True
            if w.startswith("--") and "=" not in w and any(
                o.startswith(w) for o in _COMMIT_VALUE_OPTS if o.startswith("--")
            ):
                return True  # an abbreviated value option (`--templ -m -n`): unknown
            if w.startswith(("$", "`")):
                return True  # flags from a variable / substitution: unknown
        if _COMMIT_WORD.search(w) or w.lower() in frozen:
            after = True
            value_next = False
            continue
        if re.search(r"\s|[;&|]", w) and _skips_verification(w, depth + 1, frozen):
            return True  # bash -c '…', eval '…', an alias body, a here-string
    return False


# --------------------------------------------------------------------------- compound allowlist
#
# A committing command may hold ONE plain `git commit` and, besides it, ONLY the steps
# below — they change neither the worktree nor git's config / hooks and run no git that
# reads the worktree before the commit (git status / diff / log / show would run fsmonitor
# / diff / textconv / filter drivers), so the guard's own judgement of the index stays
# exact. Everything else is refused (an allowlist: no list of "bad" shell text is ever
# consulted to let a compound commit through).

_ALLOWED_SEPS = frozenset({"&&", "||", ";"})
_NULL_TARGETS = frozenset({"/dev/null", "-", "0", "1", "2"})
_BYPASS_ASSIGN = re.compile(r"^RALPH_GATE_BYPASS=")


def _plain_git_argv(vals: list[str]) -> list[str] | None:
    """``["git", <subcommand>, …]`` when the words are a PLAIN git call — only
    ``RALPH_GATE_BYPASS=…`` assignments and ``rtk`` / ``rtk proxy`` before a bare ``git``,
    and no git global option (``-c``, ``-C``, ``--config-env``, ``--exec-path``,
    ``--git-dir``, ``-p``, …) before the subcommand — else None. Any other ``VAR=`` / ``env``
    prefix (GIT_EDITOR, GIT_CONFIG_*, …) or global option can make git run a program the
    guard never saw."""
    v = list(vals)
    while v and _BYPASS_ASSIGN.match(v[0]):
        v = v[1:]
    if v[:1] == ["rtk"]:
        v = v[2:] if v[1:2] == ["proxy"] else v[1:]
    if len(v) < 2 or v[0] != "git" or v[1].startswith("-"):
        return None
    return v


def _commit_runs_hook(argv: list[str]) -> bool:
    """Whether ``git commit <argv[2:]>`` runs the pre-commit hook: false only with an
    explicit ``-n`` / ``--no-verify`` not re-enabled later (``--verify``, ``--no-no-…``).
    Unknown words count as running it (the stricter check)."""
    runs = True
    value_next = False
    for a in argv[2:]:
        if value_next:
            value_next = False
            continue
        if a == "--":
            break
        if _no_verify_opt(a):
            runs = False
        elif a.startswith(("--ve", "--no-no")):
            runs = True
        if a in _COMMIT_VALUE_OPTS or re.match(r"^-[A-Za-z]*[mFCct]$", a):
            value_next = True
    return runs


def _pr_shape_ok(masked: str) -> bool:
    """A PR-creating command must be the PR step alone, optionally after literal
    ``cd``/``pushd <dir> &&`` steps: anything else before it (``git switch other &&``,
    ``git checkout``, ``git reset``, …) could move HEAD after the guard judged it, so the
    PR would publish a tree that was never reviewed (Codex pass 22). Fails closed."""
    try:
        toks = _scan_words(masked)
    except Exception:
        return False
    segs: list[tuple[list, str]] = []
    cur: list = []
    for t in toks:
        if t[0] == "op":
            if t[3] not in _ALLOWED_SEPS:
                return False  # redirects, pipes, background, subshells, …
            segs.append((cur, t[3]))
            cur = []
            continue
        cur.append(t)
    segs.append((cur, ""))
    segs = [s for s in segs if s[0]]
    if not segs:
        return False
    *pre, last = segs
    if not rg.command_creates_pr(shlex.join([t[3] for t in last[0]])):
        return False  # the PR step must come last
    # ...and be a DIRECT gh invocation (after assignments / rtk / transparent wrappers): a
    # nested shell (`bash -c '… && gh pr create'`) would hide its own steps (Codex pass 23).
    direct = _unwrap([t[3] for t in last[0]])
    if not direct or os.path.basename(direct[0]).lower().removesuffix(".exe") != "gh":
        return False
    for words, sep in pre:
        vals = [t[3] for t in words]
        if any(t[4] for t in words):
            return False
        if not (vals[0] in ("cd", "pushd") and len(vals) == 2 and vals[1] != "-" and sep == "&&"):
            return False
    return True


_PR_SHAPE_MSG = (
    "gh pr create must run as its own command (optionally after a literal `cd <dir> &&`): "
    "a step before it (git switch / checkout / reset, …) could change the branch after this "
    "check — switch branches in a separate command, then run gh pr create"
)


def _commit_shape(masked: str) -> tuple[str, list[str], bool]:
    """(shape, dequoted words of the whole masked command, whether the commit runs the
    pre-commit hook). shape: ``simple`` (one plain ``git commit``, optionally after literal
    ``cd <dir> &&`` steps), ``compound`` (one plain ``git commit`` plus only allowlisted
    steps), ``impure`` (the commit is not a plain ``git commit``: a git global option or an
    environment prefix) or ``refuse`` (anything else)."""
    try:
        toks = _scan_words(masked)
    except Exception:
        return "refuse", [], True
    # (words, redirect targets, following separator)
    segs: list[tuple[list, list[str], str]] = []
    cur: list = []
    targets: list[str] = []
    want_target = False
    for t in toks:
        if t[0] == "op":
            if want_target:
                return "refuse", [], True
            if t[3] in _REDIR_OPS:
                want_target = True
                continue
            if t[3] not in _ALLOWED_SEPS:
                return "refuse", [], True  # pipes, background, ( ), ;; …
            segs.append((cur, targets, t[3]))
            cur, targets = [], []
            continue
        if want_target:
            want_target = False
            targets.append(t[3] if not t[4] else "$")
            continue
        cur.append(t)
    if want_target:
        return "refuse", [], True
    segs.append((cur, targets, ""))
    segs = [s for s in segs if s[0]]  # empty: a trailing ; / newline
    all_vals = [t[3] for s in segs for t in s[0]] + [x for s in segs for x in s[1]]
    if not segs:
        return "refuse", all_vals, True

    def is_commit(words: list) -> bool:
        vals = [t[3] for t in words]
        if vals[0] in _LEADING_WORDS:
            return False
        w = _unwrap(vals)
        if not w:
            return False
        base = os.path.basename(w[0]).lower()
        if base.endswith(".exe"):
            base = base[:-4]
        if base not in ("git", "git-commit"):
            return False
        return _classify_segment(shlex.join(w))[0] in ("commit", "commit-all")

    commits = [i for i, s in enumerate(segs) if is_commit(s[0])]
    if len(commits) != 1:
        return "refuse", all_vals, True  # no plain commit (indirect form) or several commits
    c = commits[0]
    argv = _plain_git_argv([t[3] for t in segs[c][0]])
    if argv is None or argv[1] != "commit":
        return "impure", all_vals, True
    runs_hook = _commit_runs_hook(argv)
    simple = True
    for i, (words, tgts, sep) in enumerate(segs):
        if i == c:
            continue
        vals = [t[3] for t in words]
        unsafe = any(t[4] for t in words)
        if unsafe or tgts:
            return "refuse", all_vals, runs_hook  # an expansion / glob, or any redirect, on a step
        if vals[0] in ("cd", "pushd") and len(vals) == 2 and vals[1] != "-" and sep == "&&":
            if i > c:
                simple = False
            continue
        simple = False
        add = _plain_git_argv(vals)  # rtk / rtk proxy ok; no env, no git global option
        if (
            add is not None and add[1] in ("add", "stage")
            and tuple(add[2:]) in _ADD_ALL_ARGS and sep == "&&" and i + 1 == c
        ):
            continue
        if vals == ["true"]:
            continue
        return "refuse", all_vals, runs_hook
    if not simple:
        words, tgts, _sep = segs[c]
        # In a compound form the commit's own words must be literal and its redirects inert
        # (`> .git/hooks/pre-commit` would empty the backstop before git runs it).
        if any(t[4] for t in words) or any(x not in _NULL_TARGETS for x in tgts):
            return "refuse", all_vals, runs_hook
    return ("simple" if simple else "compound"), all_vals, runs_hook


def _hook_template_renderings() -> set[bytes]:
    """The exact bytes an installed Ralph pre-commit may have: this checkout's
    ``tools/git-hooks/pre-commit`` verbatim (a byte copy), as ``install-git-hooks`` writes it
    now (LF-normalised — a CRLF bash hook breaks under Git for Windows), or as older installs
    wrote it (text mode: ``os.linesep`` line endings)."""
    rel = getattr(rg, "GIT_HOOK_SRC_REL", None) or Path("tools") / "git-hooks" / "pre-commit"
    raw = (_ROOT / rel).read_bytes()
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return {raw, text.encode("utf-8"), text.replace("\n", os.linesep).encode("utf-8")}


def _precommit_state(r: Path) -> tuple[str, str]:
    """(state, hook path) of the pre-commit git would run for ``r`` (``git rev-parse
    --git-path hooks/pre-commit``: linked worktrees' common dir; a set core.hooksPath is
    refused earlier by the config check). state:
    ``template`` (executable and byte-identical to the template of the hook's own checkout —
    a forged hook that merely contains the check line is not the backstop), ``absent``,
    ``other`` (anything else at that path) or ``error`` (cannot tell; fail closed)."""
    git = getattr(rg, "_git", None)
    if not callable(git):
        return "error", ""
    try:
        out = str(git(r, "rev-parse", "--git-path", "hooks/pre-commit", check=False)).strip()
        if not out:
            return "error", ""
        hook = Path(out)
        if not hook.is_absolute():
            hook = r / hook
        if not hook.exists() and not hook.is_symlink():
            return "absent", str(hook)
        if (
            hook.is_file() and os.access(hook, os.X_OK)
            and hook.read_bytes() in _hook_template_renderings()
        ):
            return "template", str(hook)
        return "other", str(hook)
    except Exception:
        return "error", ""


def _precommit_installed(r: Path) -> bool:
    """The Ralph pre-commit (``check --index``) is where git will run it for ``r``."""
    return _precommit_state(r)[0] == "template"


# Config keys that make git run a program while it commits / stages / diffs (read with
# `git config --get-regexp`; section and key lower-case, subsection as written).
_RUNTIME_CFG_QUERY = r"^(core\.(hookspath|fsmonitor)|diff\..*|filter\..*)$"
_CFG_FALSE = frozenset({"false", "0", "no", "off", ""})
_CFG_TRUE = frozenset({"true", "1", "yes", "on"})
# The stock `git lfs install` filter driver (a common global config): it stores / restores
# LFS pointers and never stages other paths, so it does not refuse the commit.
_LFS_FILTER = frozenset({
    ("filter.lfs.clean", "git-lfs clean -- %f"),
    ("filter.lfs.smudge", "git-lfs smudge -- %f"),
    ("filter.lfs.process", "git-lfs filter-process"),
})
_FIX_HINT = "remove it, or run `python3 tools/ralph_gate.py install-git-hooks --force`"


def _config_program_keys(r: Path) -> list[str] | None:
    """Effective-config entries of ``r`` that run a program during a commit, or None when
    the config cannot be read (fail closed). Runs only ``git -c core.fsmonitor=false config``
    — no status / diff, so no repo-configured program runs here."""
    git = getattr(rg, "_git", None)
    if not callable(git):
        return None
    try:
        out = str(git(r, "config", "--null", "--get-regexp", _RUNTIME_CFG_QUERY, check=True))
    except Exception as exc:
        if getattr(exc, "returncode", None) == 1:
            return []  # no matching key
        return None
    bad: list[str] = []
    for entry in out.split("\0"):
        if not entry:
            continue
        key, nl, value = entry.partition("\n")
        val: str | None = value if nl else None  # a bare `key` (no `=`) means true
        low = key.lower()
        parts = low.split(".")
        hit = False
        if low == "core.hookspath":
            hit = True
        elif low == "core.fsmonitor":
            # A boolean (or a bare key = true) selects git's built-in daemon, which runs no
            # user program; only a path value names a program git would execute.
            hit = val is not None and val.strip().lower() not in _CFG_FALSE | _CFG_TRUE
        elif low == "diff.external":
            hit = True
        elif parts[0] == "diff" and len(parts) >= 3 and parts[-1] in ("textconv", "command"):
            hit = True
        elif parts[0] == "filter" and len(parts) >= 3 and parts[-1] in ("clean", "smudge", "process"):
            hit = (low, (val or "").strip()) not in _LFS_FILTER
        if hit:
            shown = key if val is None else f"{key}={val}"
            if shown not in bad:
                bad.append(shown)
    return bad


def _runtime_problem(r: Path, runs_hook: bool) -> str | None:
    """Why git itself could run a program that changes what ``r`` commits (config drivers /
    fsmonitor / hooksPath, or a non-template pre-commit the commit would run), or None."""
    bad = _config_program_keys(r)
    if bad is None:
        return (
            f"cannot read the effective git config of {r} to check for programs git would "
            "run during the commit (fail-closed)"
        )
    if any(b.lower().startswith("core.hookspath") for b in bad):
        return (
            f"the effective git config of {r} sets core.hooksPath — unsupported under the Ralph "
            "guard (git would run whatever that directory holds). Run `git config --unset "
            "core.hooksPath` (in the file `git config --show-origin core.hooksPath` names), then "
            "`python3 tools/ralph_gate.py install-git-hooks`"
        )
    if bad:
        return (
            f"the effective git config of {r} sets {', '.join(bad)} — git runs that program "
            "while it commits (or stages / diffs), so it could change what is committed after "
            f"the guard looked; {_FIX_HINT} (then `git config --unset <key>` for config keys, "
            "in whichever file `git config --show-origin` names)"
        )
    if runs_hook:
        state, path = _precommit_state(r)
        if state == "error":
            return f"cannot locate the pre-commit hook git would run in {r} (fail-closed)"
        if state == "other":
            return (
                f"{path} is not the Ralph pre-commit template (git would run it during this "
                f"commit, and it could restage unreviewed bytes); {_FIX_HINT}"
            )
    return None


_UNSAFE_HEREDOC_MSG = (
    "a commit/PR command the guard cannot read exactly — every gated command must be plain "
    "literal words around message data. Refused: any `$(…)`, backtick, `<(…)`, `${…}`, "
    "`$'…'` or heredoc that cannot be proven to be plain message data (only `-m \"$(cat "
    "<<'EOF' … EOF)\"` whose text has none of ' \" \\ ` $ ( ) is accepted, since bash 3.2 may "
    "re-pair quotes around anything else), and any `$`, glob, brace or mid-word quote splice "
    "(`core.hooks''Path`, `-\"\"n`) inside a git / gh word. Write the words literally; drop "
    "those characters from the message, or write it with the Write tool to a file OUTSIDE "
    "the worktree and use `git commit -F <file>` / `gh pr create --body-file <file>`. "
    "Interpreter code or a heredoc program whose text mentions commits counts as a commit "
    "here (fail-closed): use the Write tool to create files whose text mentions commits"
)
_COMPOUND_MSG = (
    "this command commits together with steps the guard does not allow next to a commit. "
    "Only a literal `cd <dir> &&` / `pushd <dir> &&`, a pathspec-less `git add -A &&` "
    "directly before the commit and `true` may share a command with ONE plain `git commit`; "
    "anything else (`git status` / `diff` / `log` / `show`, `bash -c`, `eval`, aliases, "
    "functions, `{ …; }`, subshells, if/for/while, pipes, xargs, source, `git config`, any "
    "other program) is refused, even with the pre-commit backstop "
    "installed — run each step as its own command, then a plain `git commit -m …` as its own "
    "command. Interpreter code or a heredoc program whose text mentions commits counts as a "
    "commit here (fail-closed): use the Write tool to create files whose text mentions commits"
)
_IMPURE_MSG = (
    "the commit must be a plain `git commit …`: no git global option between `git` and "
    "`commit` (-c, -C, --config-env, --exec-path, --git-dir, --work-tree, --namespace, "
    "--bare, -p, …) and no environment prefix (`VAR=…`, `env`) except "
    "RALPH_GATE_BYPASS=… — those make git run programs (hooks, fsmonitor, editors) the guard "
    "never saw. Use `cd /abs/repo && git commit -m …` (only `rtk` / `rtk proxy` may precede "
    "`git`)"
)
_SKIP_MSG = (
    "this compound commit can skip the git pre-commit backstop (-n / --no-verify, "
    "core.hooksPath, GIT_CONFIG_* / --config-env, RALPH_GATE_MODE, or a mention of the hook "
    "/ gate module outside the message) — run `git add -A` as its own command, then a plain "
    "`git commit -m …` as its own command (a lone `git commit -n -m …` is fine: the guard "
    "checks its index exactly)"
)


def _no_backstop_msg(r: Path) -> str:
    return (
        f"the git pre-commit backstop is not installed in {r}, and only it can check what a "
        "compound or indirect commit really commits — install the backstop: python3 "
        "tools/ralph_gate.py install-git-hooks (or run `git add -A` as its own command, "
        "then a plain `git commit -m …` as its own command; interpreter code whose text "
        "mentions commits counts as a commit here: use the Write tool to create files whose "
        "text mentions commits)"
    )


def _index_check(r: Path, stamp_reason: str, plan: str, plan_reason: str) -> tuple[bool, str]:
    """The index a commit takes must be exactly the reviewed snapshot (fail closed)."""
    if plan == "deny":
        return False, plan_reason
    if plan in ("all", "update"):
        fn = getattr(rg, "restaged_index_matches_stamp", None)
        if not callable(fn):
            return False, "the gate module cannot judge a restaged index (fail-closed)"
        return fn(r, mode=plan)
    if stamp_reason == "ok (committed reviewed tree)":
        # The reviewed tree is HEAD already: anything staged is not part of it.
        fn = getattr(rg, "index_equals_head", None)
        same = fn(r) if callable(fn) else None
        if same is None:
            return False, "cannot compare the index with the reviewed commit"
        if not same:
            return False, (
                "the index stages changes that are not in the reviewed commit — unstage them "
                "(git restore --staged …) or review them with /ralph-gate"
            )
        return True, stamp_reason
    fn = getattr(rg, "index_matches_stamp", None)
    if not callable(fn):
        return False, "the gate module cannot compare the index with the stamp (fail-closed)"
    return fn(r)


# --------------------------------------------------------------------------- message data
#
# The VALUE of a commit / PR message option is data git or gh only stores: it never runs,
# so the backstop-defeat / no-verify scans and the "simple commit" test must not read it.
# _mask_message_data replaces exactly those values with MSG, and the quoted-delimiter
# heredoc form `-m "$(cat <<'EOF' … EOF)"` too. Anything it cannot lex exactly (another
# substitution, an unquoted expansion / glob, an abbreviated value option, …) makes it give
# up, and the caller judges the raw command as before (fail-closed).


class _Bail(Exception):
    """The command is not plain enough to mask message data exactly."""


# `git commit` options whose value is the message or its metadata (masked).
_GIT_MSG_OPTS = frozenset({
    "-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
    "--fixup", "--squash", "--trailer", "--author",
})
# Other `git commit` options that take the NEXT word: skipped (not masked) so the
# option / value alignment matches git's.
_GIT_OTHER_VALUE_OPTS = frozenset({"-t", "--template", "--date", "--cleanup", "--pathspec-from-file"})
_GIT_LONG_VALUE_OPTS = tuple(sorted(o for o in _GIT_MSG_OPTS | _GIT_OTHER_VALUE_OPTS if o.startswith("--")))
# `gh pr create` message options, and gh's global repository option (before `pr`).
_GH_MSG_OPTS = frozenset({"--title", "-t", "--body", "-b", "--body-file", "-F"})
_GH_REPO_OPTS = frozenset({"-R", "--repo"})
_MSG_MASK = "MSG"
_MSG_HOLDER = "RALPH-MSG-DATA-"
# `"$(cat <<'EOF'\n…\nEOF\n)"`: a quoted-delimiter heredoc (no expansion) fed only to cat
# inside a double-quoted command substitution — its bytes are literal message data.
_CAT_HEREDOC_SUBST = re.compile(
    r"\"\$\(cat[ \t]+<<(-?)[ \t]*(['\"])([A-Za-z_][A-Za-z0-9_]*)\2[ \t]*\n"
    r"(.*?)\n(\t*)\3\n[ \t\n]*\)\"",
    re.DOTALL,
)
_COMSUB_SPECIAL = ("'", '"', "\\", "`", "$", "(", ")")
_UNPLAIN = ("$(","`", "<(", ">(", "<<", "$'", '$"', "${", "$@", "$*")
_REDIR_OPS = frozenset({"<", ">", ">>", ">&", "&>", "&>>", "<>", ">|", "<&"})


def _scan_words(text: str) -> list[tuple[str, int, int, str, bool]]:
    """POSIX-ish lexer: [(kind, start, end, value, unsafe)] with kind ``w`` (word) or ``op``
    (operator; a newline is ``;``). ``unsafe``: the word has a ``$`` outside single quotes
    or an unquoted glob / brace (it may expand to other / several words)."""
    out: list[tuple[str, int, int, str, bool]] = []
    i, n = 0, len(text)
    stop = " \t\n;&|()<>"
    while i < n:
        c = text[i]
        if c in " \t":
            i += 1
            continue
        if c == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
            continue
        if c == "\n":
            out.append(("op", i, i + 1, ";", False))
            i += 1
            continue
        if c in ";&|()<>":
            j = i
            while j < n and text[j] in ";&|()<>":
                j += 1
            out.append(("op", i, j, text[i:j], False))
            i = j
            continue
        if c == "#":  # a comment (only at the start of a word)
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        start, val, unsafe = i, [], False
        while i < n and text[i] not in stop:
            c = text[i]
            if c == "'":
                j = text.find("'", i + 1)
                if j < 0:
                    raise _Bail
                val.append(text[i + 1:j])
                i = j + 1
            elif c == '"':
                j = i + 1
                while True:
                    if j >= n:
                        raise _Bail
                    d = text[j]
                    if d == "\\" and j + 1 < n:
                        e = text[j + 1]
                        if e in '$`"\\':
                            val.append(e)
                        elif e != "\n":
                            val.append("\\" + e)
                        j += 2
                        continue
                    if d == '"':
                        break
                    if d == "$":
                        unsafe = True
                    val.append(d)
                    j += 1
                i = j + 1
            elif c == "\\":
                if i + 1 >= n:
                    raise _Bail
                if text[i + 1] != "\n":
                    val.append(text[i + 1])
                i += 2
            else:
                if c in "$*?[{":
                    unsafe = True
                val.append(c)
                i += 1
        out.append(("w", start, i, "".join(val), unsafe))
    return out


def _git_msg_spans(args: list) -> list[tuple[tuple, str]]:
    """(word, replacement) for the message values in a ``git commit`` argv tail."""
    spans: list[tuple[tuple, str]] = []
    i = 0
    while i < len(args):
        a = args[i][3]
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, _v = a.partition("=")
            if eq:
                if name in _GIT_MSG_OPTS:
                    spans.append((args[i], f"{name}={_MSG_MASK}"))
                i += 1
                continue
            if a in _GIT_MSG_OPTS:
                if i + 1 < len(args):
                    spans.append((args[i + 1], _MSG_MASK))
                i += 2
                continue
            if a in _GIT_OTHER_VALUE_OPTS:
                i += 2
                continue
            if any(o.startswith(a) for o in _GIT_LONG_VALUE_OPTS):
                raise _Bail  # an abbreviated value option: git's alignment is unknown here
            i += 1
            continue
        if re.match(r"^-[A-Za-z]+$", a):
            cluster = a[1:]
            takes_next = ""
            for j, ch in enumerate(cluster):
                if ch in "Su":
                    break  # optional ATTACHED value: the rest of the cluster is it
                if ch in "mFCct":
                    if j == len(cluster) - 1:
                        takes_next = ch
                    break  # otherwise the rest of the cluster is the value
            if takes_next:
                if takes_next in "mFCc" and i + 1 < len(args):
                    spans.append((args[i + 1], _MSG_MASK))
                i += 2
                continue
        i += 1
    return spans


def _gh_msg_spans(args: list) -> list[tuple[tuple, str]]:
    """(word, replacement) for the title / body values in a ``gh pr create`` argv tail."""
    spans: list[tuple[tuple, str]] = []
    i = 0
    while i < len(args):
        a = args[i][3]
        if a == "--":
            break
        name, eq, _v = a.partition("=")
        if eq and name.startswith("--") and name in _GH_MSG_OPTS:
            spans.append((args[i], f"{name}={_MSG_MASK}"))
        elif a in _GH_MSG_OPTS and i + 1 < len(args):
            spans.append((args[i + 1], _MSG_MASK))
            i += 1
        i += 1
    return spans


def _segment_argv(words: list) -> tuple[list, str]:
    """(the words from argv0 on — leading reserved words, assignments and wrappers
    dropped —, argv0's basename without ``.exe``)."""
    vals = [t[3] for t in words]
    k = 0
    while k < len(vals) and (vals[k] in _LEADING_WORDS or vals[k].startswith("(")):
        k += 1
    off = k + (len(vals) - k - len(_unwrap(vals[k:])))
    w = words[off:]
    if not w:
        return w, ""
    base = os.path.basename(w[0][3]).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return w, base


def _whole_quoted(raw: str) -> bool:
    """``raw`` is ONE quoted string from its first to its last character."""
    if len(raw) < 2:
        return False
    if raw[0] == "'":
        return raw.find("'", 1) == len(raw) - 1
    if raw[0] == '"':
        j = 1
        while j < len(raw):
            if raw[j] == "\\":
                j += 2
                continue
            if raw[j] == '"':
                return j == len(raw) - 1
            j += 1
    return False


def _quote_spliced(raw: str) -> bool:
    """A word whose quoting splices pieces together (``core.hooks''Path``, ``-""n``,
    ``-\\n``): fine for bash, but its raw text no longer reads as the word git sees. Plain
    words, one whole quoted string, and an unquoted ``--opt=`` / ``key=`` + one whole quoted
    value are not."""
    if not any(c in raw for c in "'\"\\"):
        return False
    if _whole_quoted(raw):
        return False
    if "=" in raw:
        name, _eq, val = raw.partition("=")
        if not any(c in name for c in "'\"\\") and (_whole_quoted(val) or not any(c in val for c in "'\"\\")):
            return False
    return True


def _segment_message_spans(words: list) -> tuple[str, list[tuple[tuple, str]]]:
    """(kind, spans) of one simple command: kind is ``commit`` / ``pr`` / ``cd`` / ``other``."""
    vals = [t[3] for t in words]
    w, base = _segment_argv(words)
    if not w:
        return "other", []
    if len(words) == 2 and vals[0] in ("cd", "pushd") and not words[1][4]:
        return "cd", []
    if base in ("git", "git-commit", "gh") and any(t[4] for t in w):
        raise _Bail  # an expansion may become other / several words
    if base == "git-commit":
        return "commit", _git_msg_spans(w[1:])
    if base == "git":
        i = 1
        while i < len(w) and w[i][3].startswith("-"):
            i += 2 if w[i][3] in _GIT_OPTS_WITH_ARG else 1
        if i < len(w) and w[i][3] == "commit":
            return "commit", _git_msg_spans(w[i + 1:])
        return "other", []
    if base == "gh":
        i = 1
        while i < len(w) and (w[i][3] in _GH_REPO_OPTS or w[i][3].startswith("--repo=")):
            i += 2 if w[i][3] in _GH_REPO_OPTS else 1
        if i + 1 < len(w) and w[i][3] == "pr" and w[i + 1][3] == "create":
            return "pr", _gh_msg_spans(w[i + 2:])
    return "other", []


def _mask_message_data_strict(command: str) -> tuple[str, bool]:
    if _MSG_HOLDER in command:
        raise _Bail
    holders: list[str] = []

    def hold(m: re.Match) -> str:
        if m.group(5) and not m.group(1):
            raise _Bail  # a tab-indented delimiter ends only a <<- heredoc
        # bash ends the heredoc at the FIRST terminator line; the lazy match can run past it,
        # and every line after it up to `)` would run as commands — not message data.
        term = (r"\t*" if m.group(1) else "") + re.escape(m.group(3))
        if re.search(rf"(?m)^{term}$", m.group(4)):
            raise _Bail
        # bash can end the `$(` / heredoc early inside the body: bash 3.2's comsub pre-scan
        # honours quotes, `\`-newline, backticks, `$(` and parens; bash 5 ends at a line
        # `EOF)`. Then the rest runs as commands. Only a body free of every character that
        # scan interprets is provably data; anything else → the fail-closed raw judgement.
        if any(c in m.group(4) for c in _COMSUB_SPECIAL):
            raise _Bail
        holders.append(f"{_MSG_HOLDER}{len(holders)}")
        return f"'{holders[-1]}'"

    text = _CAT_HEREDOC_SUBST.sub(hold, command)
    if any(s in text for s in _UNPLAIN):
        raise _Bail
    segs: list[tuple[list, str]] = []
    cur: list = []
    redirect = False
    for t in _scan_words(text):
        if t[0] == "op":
            if t[3] in _REDIR_OPS:
                redirect = True
                continue
            if "<" in t[3] or ">" in t[3]:
                raise _Bail
            segs.append((cur, t[3]))
            cur, redirect = [], False
            continue
        if redirect:
            redirect = False  # a redirect target, not an argument
            continue
        cur.append(t)
    segs.append((cur, ""))
    kinds: list[tuple[str, str]] = []
    spans: list[tuple[tuple, str]] = []
    for words, sep in segs:
        if not words:
            continue
        kind, sp = _segment_message_spans(words)
        kinds.append((kind, sep))
        spans.extend(sp)
        if _segment_argv(words)[1] in ("git", "git-commit", "gh"):
            # Every git / gh word except a masked message value must read as git sees it.
            exempt = {(s[1], s[2]) for s, _r in sp}
            for t in words:
                if (t[1], t[2]) not in exempt and _quote_spliced(text[t[1]:t[2]]):
                    raise _Bail
    # Every heredoc placeholder must be exactly one masked value (never code or a comment).
    masked_raw = {text[s[1]:s[2]] for s, _r in spans}
    for h in holders:
        if not any(raw == f"'{h}'" or raw.endswith(f"='{h}'") and raw.startswith("--")
                   for raw in masked_raw):
            raise _Bail
    for s, rep in sorted(spans, key=lambda x: x[0][1], reverse=True):
        text = text[:s[1]] + rep + text[s[2]:]
    if _MSG_HOLDER in text:
        raise _Bail
    while len(kinds) > 1 and kinds[0] == ("cd", "&&"):
        kinds = kinds[1:]
    lone_pr = len(kinds) == 1 and kinds[0][0] == "pr" and kinds[0][1] in ("", ";")
    return text, lone_pr


def _mask_message_data(command: str) -> tuple[str, bool] | None:
    """(command with commit / PR message values replaced by MSG, whether it is ONE lone
    ``gh pr create``), or None when the command cannot be masked exactly."""
    try:
        return _mask_message_data_strict(command)
    except Exception:
        return None


def _fail_closed_gated(why: str) -> None:
    _deny(
        f"RALPH GATE ERROR ({why}); denying a commit/PR command (fail-closed). Fix "
        "tools/ralph_gate.py (the bypass needs a working gate module to log it); only the "
        "user can disable the gate (RALPH_GATE_MODE=off)."
    )


def _commit_gate(data: dict, command: str, mode: str) -> None:
    """Exit 0 (allowed / not gated) or deny. Assumes rg is importable."""
    gated = False
    try:
        gated = bool(rg.is_gated_command(command))
    except Exception as exc:
        if _local_gated(command, full=True) or _LOOSE_GATED.search(command):
            _fail_closed_gated(f"is_gated_command crashed: {type(exc).__name__}: {exc}")
        sys.exit(0)
    if not gated:
        gated = _local_gated(command, full=False)
    if not gated:
        sys.exit(0)

    base = Path(str(data.get("cwd") or _ROOT))
    root = _gate_root(base)
    commons = rg.trusted_commons(data, _ROOT)
    # Resolve the checkout(s) the command runs in BEFORE the bypass branch, so a bypassed
    # `cd /other && git commit` is logged in the repo that takes the commit.
    dirs = rg.gated_command_dirs(command, base)

    br = rg.bypass_reason() or rg.command_bypass_reason(command)
    if br is not None:
        targets: list[Path] = []
        for d in dirs or [base]:
            t = _gate_root(Path(d))
            if t not in targets:
                targets.append(t)
        foreign = [t for t in targets if rg.untrusted_target(t, commons)]
        if foreign:
            _deny(
                f"RALPH GATE: refusing a bypassed commit/PR in {foreign[0]}, which is not a "
                "checkout of a repository this session runs in (the bypass could not be "
                "logged there). Run it from a session in that repository."
            )
        msg = (
            f"RALPH GATE BYPASS ({str(br).replace(chr(10), ' ')[:200]}): allowing "
            f"{_operation_label(command)} without a valid stamp. Logged to "
            ".ralph/state/bypass.log"
            + (f" in {', '.join(str(t) for t in targets)}" if targets != [root] else "")
            + ". Prefer /ralph-gate next time."
        )
        for t in targets:
            try:
                rg.log_bypass(t, br, command)
            except Exception as exc:
                msg += f" (bypass logging failed in {t}: {type(exc).__name__})"
        print(msg, file=sys.stderr)
        _emit(msg, deny=False)
        sys.exit(0)

    if dirs is None:
        ok, reason = False, (
            "cannot tell which checkout the commit/PR runs in (a cd/pushd/git -C with a "
            "variable, cd -, popd, a directory change inside a subshell / nested shell / "
            "if-for-while, or a cd joined by ;, ||, | or a newline). Join the cd to the "
            "commit with && (`cd /abs/repo && git commit ...`)"
        )
    else:
        ok, reason = True, "ok"
        runtime_bad = False
        creates_pr = bool(rg.command_creates_pr(command)) or _local_gated(command, full=False) and bool(
            re.search(r"\bgh\b.*\bapi\b", command)
        )
        # Commit / PR message values are data: judge the command with them masked. Masking
        # is REQUIRED: None means some word is not plain literal text (a substitution, an
        # expansion, a glob / brace, a quote splice in a git / gh word, a heredoc program) —
        # no reading of the raw text can be trusted, so the command is refused outright,
        # backstop or not.
        masked = _mask_message_data(command)
        unmaskable = masked is None
        analysis, lone_pr = masked if masked is not None else (command, False)
        # Anything that may commit: a lone `gh pr create` (parsed) never does; any other
        # PR command that mentions commit outside its message data counts as one, and
        # unknown forms count as commits (fail closed).
        commits = not (creates_pr and lone_pr) and (
            not creates_pr or bool(re.search(r"commit", analysis, re.IGNORECASE))
        )
        # The compound ALLOWLIST: one plain `git commit` plus only inert steps (literal cd,
        # `git add -A &&` right before it, true).
        shape, words, runs_hook = (
            _commit_shape(analysis) if commits and not unmaskable else ("simple", [], True)
        )
        plan, plan_reason = _commit_index_plan(analysis) if commits else ("current", "")
        # Allowed compound forms also rely on the pre-commit backstop (it checks the REAL
        # index at commit time), so it must be installed and nothing visible may skip it —
        # judged on the masked text and on its dequoted words (second layer).
        backstop = commits and shape == "compound"
        skips = backstop and (
            _skips_verification(analysis) or bool(_BACKSTOP_DEFEAT.search(" ".join(words)))
        )
        for d in dirs or [base]:
            d = Path(d)
            r = _gate_root(d)
            if rg.untrusted_target(d, commons):
                ok, reason = False, (
                    f"the commit/PR targets {d}, which is not a checkout of a repository this "
                    "session runs in; run it (and the gate) from a session in that repository"
                )
                break
            if commits:
                # Runtime check FIRST (before stamp_valid runs any git that reads the
                # worktree): config that makes git run programs, or a forged pre-commit.
                problem = _runtime_problem(r, runs_hook)
                if problem:
                    ok, reason = False, problem
                    runtime_bad = True
                    if r != root:
                        reason = f"{reason} (in {r})"
                        root = r
                    break
            ok, reason = rg.stamp_valid(r)
            if ok and unmaskable:
                ok, reason = False, _UNSAFE_HEREDOC_MSG
            elif ok and commits and shape == "impure":
                ok, reason = False, _IMPURE_MSG
            elif ok and commits and shape == "refuse":
                ok, reason = False, _COMPOUND_MSG
            elif ok and skips:
                ok, reason = False, _SKIP_MSG
            elif ok and backstop and not _precommit_installed(r):
                ok, reason = False, _no_backstop_msg(r)
            if ok and commits:
                # stamp_valid fingerprints the WORKING tree; git commits the INDEX. Check the
                # index exactly for every committing command (the pre-commit `check --index`
                # is the backstop; a lone `git commit --no-verify` skips it, so this check
                # is exact for it).
                stamp_reason = reason
                ok, reason = _index_check(r, stamp_reason, plan, plan_reason)
                if ok:
                    reason = stamp_reason
            if ok and creates_pr and reason != "ok (committed reviewed tree)":
                ok, reason = False, (
                    "the reviewed changes are not committed yet; commit the stamped snapshot "
                    "first, then run gh pr create as its own command"
                )
            if ok and creates_pr and not commits and not _pr_shape_ok(analysis):
                ok, reason = False, _PR_SHAPE_MSG
            if ok:
                problem = rg.pr_head_problem(command, r)
                if problem:
                    suffix = (
                        " (check out that branch and run the gate there)"
                        if "is not the reviewed HEAD" in str(problem)
                        else ""
                    )
                    ok, reason = False, f"{problem}{suffix}"
            if not ok:
                if r != root:
                    reason = f"{reason} (in {r})"
                    root = r
                break
    if ok:
        sys.exit(0)

    # Never run git (status_text fingerprints the tree) in a checkout outside the
    # repositories this session runs in: its config could execute before approval.
    try:
        if rg.untrusted_target(root, commons):
            status = "(no repository diagnostics: not a checkout this session runs in)"
        elif dirs is not None and runtime_bad:
            # status_text runs git status / diff: the flagged config would run its program.
            status = "(no repository diagnostics: git would run the configured program)"
        else:
            status = str(rg.status_text(root)).rstrip()
    except Exception as exc:
        status = f"(status unavailable: {type(exc).__name__})"
    msg = (
        f"RALPH GATE CLOSED: {reason}. "
        "Run /ralph-gate before git commit or gh pr create. "
        "Bypass (emergency): RALPH_GATE_BYPASS='your reason' <command> "
        "(the hook reads that prefix from the command text; git's pre-commit reads the "
        "environment). Soft mode: RALPH_GATE_MODE=soft. Disable: RALPH_GATE_MODE=off.\n"
        f"{status}"
    )
    if mode == "soft":
        _emit(msg, deny=False)
        sys.exit(0)
    _deny(msg)


# --------------------------------------------------------------------------- main


_PROBE_SUBCOMMANDS = {"writes-stamp", "is-gated"}


def _is_gate_probe(command: str) -> bool:
    """`python3 tools/ralph_gate.py writes-stamp|is-gated '<cmd>'` as the WHOLE command (one
    simple command, no redirect / pipe / substitution): its argument is quoted data, so
    neither the forgery check nor the commit gate should judge it."""
    if "$" in command or "`" in command or "\n" in command:
        return False
    toks = _tokens(command)
    if not toks or any(_is_punct(t) for t in toks):
        return False
    w = _unwrap(toks)
    if len(w) < 3 or not _INTERPRETERS.match(os.path.basename(w[0]).lower()):
        return False
    if not w[1].replace("\\", "/").endswith("tools/ralph_gate.py"):
        return False
    i = 2
    if w[i] == "--root" and i + 2 < len(w):
        i += 2
    return w[i] in _PROBE_SUBCOMMANDS


def _edit_path(tool_input: dict) -> str | None:
    for key in ("file_path", "notebook_path", "path"):
        v = tool_input.get(key)
        if isinstance(v, str) and v.strip():
            return v
    return None


def _run(data: dict) -> None:
    mode = _mode()
    if _mode_off(mode):
        sys.exit(0)

    tool = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    cwd = str(data.get("cwd") or _ROOT)

    if tool in _EDIT_TOOLS:
        path = _edit_path(tool_input)
        if path and _classify(path, cwd) == "file":
            _deny(_forgery_msg(f"{tool} on {path}"))
        sys.exit(0)

    command = tool_input.get("command")
    if tool not in ("Bash", "") or not isinstance(command, str) or not command.strip():
        sys.exit(0)

    if _is_gate_probe(command):
        sys.exit(0)  # a read-only gate CLI query whose argument merely quotes a command

    try:
        forged = _bash_forgery(command, cwd)
    except Exception:
        forged = False
    if forged:
        _deny(_forgery_msg("a shell command that writes gate state"))

    if rg is None:
        if _local_gated(command, full=True) or _LOOSE_GATED.search(command):
            _fail_closed_gated(f"cannot import tools/ralph_gate: {_IMPORT_ERROR}")
        sys.exit(0)

    try:
        _commit_gate(data, command, mode)
    except SystemExit:
        raise
    except Exception as exc:
        if _local_gated(command, full=True) or _LOOSE_GATED.search(command):
            _fail_closed_gated(f"{type(exc).__name__}: {exc}")
        sys.exit(0)


def main() -> None:
    try:
        raw = sys.stdin.read()
    except Exception:
        sys.exit(0)
    try:
        data = json.loads(raw)
    except Exception:
        data = None
    if not isinstance(data, dict):
        # Unreadable payload: deny only what looks like a gated Bash command.
        if '"Bash"' in raw and _LOOSE_GATED.search(raw) and not _mode_off(_mode()):
            _fail_closed_gated("unreadable hook payload")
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
