#!/usr/bin/env python3
"""PreToolUse hook for run_command: targeted, safe command output offloading."""

from __future__ import annotations

import base64
import os
import re
import shlex
import sys
from pathlib import Path, PureWindowsPath
from typing import List, Set

from common import emit_json, load_config, read_hook_stdin, resolve_scratch_dir

IS_WINDOWS = os.name == "nt"
SCRIPT_DIR = Path(__file__).resolve().parent
CAPTURE_SCRIPT = SCRIPT_DIR / "cmd_capture.py"
COMPOUND_OPERATORS = ("|", "&&", "||", ";", "\n")
SHORT_GIT_SUBCOMMANDS = {
    "status", "branch", "rev-parse", "remote", "add", "commit",
    "checkout", "switch", "stash", "tag", "fetch", "pull", "push", "init",
}
SHORT_GIT_DIFF_FLAGS = {"--stat", "--shortstat", "--name-only", "--name-status", "--numstat"}
BOUNDED_PIPE_TAIL_RE = re.compile(
    r"\|\s*(?:head|tail|wc|select-object\s+-(?:first|last)|measure-object)\b[^|]*$",
    re.IGNORECASE,
)
WINDOWS_DANGEROUS_RE = re.compile(
    r"(?:^|[;|&\n\s])(?:remove-item\b[^;|&\n]*-recurse|format-volume\b|clear-disk\b|restart-computer\b|stop-computer\b)",
    re.IGNORECASE,
)


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _norm_cmd_name(token: str) -> str:
    if IS_WINDOWS:
        name = PureWindowsPath(token).name
        lower = name.lower()
        for ext in (".exe", ".cmd", ".bat"):
            if lower.endswith(ext):
                return lower[: -len(ext)]
        return lower
    return Path(token).name


def _safe_split(cmd: str) -> List[str]:
    try:
        tokens = shlex.split(cmd.strip(), posix=not IS_WINDOWS)
    except ValueError:
        tokens = cmd.strip().split()
    if IS_WINDOWS:
        cleaned: List[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return tokens


def _make_label(cmd: str, max_len: int = 48) -> str:
    compact = " ".join(cmd.strip().split())
    safe = re.sub(r"[^A-Za-z0-9._/:@#%+=-]+", "_", compact).strip("_")
    if len(safe) > max_len:
        safe = safe[: max_len - 3] + "..."
    return safe or "cmd"


def _is_recursive_ls(tokens: List[str]) -> bool:
    if not tokens or _norm_cmd_name(tokens[0]) != "ls":
        return False
    for tok in tokens[1:]:
        if tok == "--recursive":
            return True
        if tok.startswith("-") and not tok.startswith("--") and "R" in tok[1:]:
            return True
    return False


def _is_short_git(tokens: List[str]) -> bool:
    if len(tokens) < 2 or _norm_cmd_name(tokens[0]) != "git":
        return False
    sub = tokens[1]
    if sub in SHORT_GIT_SUBCOMMANDS:
        return True
    if sub == "diff" and any(tok in SHORT_GIT_DIFF_FLAGS for tok in tokens[2:]):
        return True
    return False


def _is_bounded_grep(tokens: List[str]) -> bool:
    if not tokens or _norm_cmd_name(tokens[0]) not in ("grep", "egrep", "fgrep", "rg"):
        return False
    for tok in tokens[1:]:
        if tok in ("-m", "--max-count", "-c", "--count", "-l", "--files-with-matches"):
            return True
        if tok.startswith("-m") and tok[2:].isdigit():
            return True
    return False


def _should_wrap(cmd: str, cg: dict) -> bool:
    stripped = cmd.strip()
    if not stripped:
        return False

    if "AGY_CG_WRAPPED" in stripped:
        return False

    if IS_WINDOWS and WINDOWS_DANGEROUS_RE.search(stripped):
        return False

    for pattern in cg.get("dangerousPatterns", []):
        try:
            if re.search(pattern, stripped):
                return False
        except re.error:
            continue

    for pattern in cg.get("skipPatterns", []):
        try:
            if re.search(pattern, stripped):
                return False
        except re.error:
            continue

    # If the pipeline already ends with `| head`, `| tail`, or `| wc`, don't wrap needlessly.
    if BOUNDED_PIPE_TAIL_RE.search(stripped):
        return False

    has_compound = any(op in stripped for op in COMPOUND_OPERATORS)
    tokens = _safe_split(stripped)
    if not tokens:
        return False

    first = _norm_cmd_name(tokens[0])
    excluded: Set[str] = {s.lower() if IS_WINDOWS else s for s in cg.get("excludeSimpleCommands", [])}

    if not has_compound:
        if first == "ls":
            return _is_recursive_ls(tokens)
        if _is_short_git(tokens):
            return False
        if _is_bounded_grep(tokens):
            return False
        if first in excluded:
            return False

    mode = str(cg.get("mode", "targeted")).lower()
    if mode == "all":
        return True

    if has_compound:
        segments = [seg.strip() for seg in re.split(r"&&|\|\||;|\n", stripped) if seg.strip()]
        if segments and "|" not in stripped:
            all_tiny = True
            for seg in segments:
                stoks = _safe_split(seg)
                if not stoks:
                    continue
                sfirst = _norm_cmd_name(stoks[0])
                if sfirst == "ls" and not _is_recursive_ls(stoks):
                    continue
                if _is_short_git(stoks) or _is_bounded_grep(stoks):
                    continue
                if sfirst in excluded:
                    continue
                all_tiny = False
                break
            if all_tiny:
                return False
        return True

    verbose: Set[str] = {s.lower() if IS_WINDOWS else s for s in cg.get("verboseCommands", [])}
    cmd_head = first
    for tok in tokens:
        if IS_WINDOWS and tok == "&":
            continue
        if "=" in tok and not tok.startswith("-") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            continue
        cmd_head = _norm_cmd_name(tok)
        break

    if cmd_head in verbose:
        return True
    if cmd_head.startswith("./") or cmd_head.endswith((".sh", ".py", ".ps1")):
        return True
    return False


def main() -> int:
    payload = read_hook_stdin()
    cfg = load_config()
    cg = cfg.get("commandGuard", {})
    if not cg.get("enabled", True):
        emit_json({})
        return 0

    tool_call = payload.get("toolCall") or {}
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        emit_json({})
        return 0

    if cg.get("skipIfDaemon", True) and args.get("IsDaemon") is True:
        emit_json({})
        return 0

    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not _should_wrap(cmd, cg):
        emit_json({})
        return 0

    log_dir = resolve_scratch_dir(payload, "cmd_logs")
    encoded = base64.b64encode(cmd.encode("utf-8")).decode("ascii")
    py_exe = sys.executable or "python3"
    label = _make_label(cmd)

    if IS_WINDOWS:
        wrapped = (
            "$env:AGY_CG_WRAPPED='1'; & {py} {script} "
            "--label {label} "
            "--log-dir {log_dir} "
            "--max-lines {max_lines} "
            "--max-bytes {max_bytes} "
            "--head-lines {head_lines} "
            "--tail-lines {tail_lines} "
            "--max-line-bytes {max_line_bytes} "
            "--strip-ansi {strip_ansi} "
            "--error-extract-lines {err_lines} "
            "--error-context-after {err_ctx_after} "
            "--max-log-files {max_log_files} "
            "--max-log-age-days {max_log_age_days} "
            "--b64 {b64}; exit $LASTEXITCODE"
        ).format(
            py=_ps_quote(py_exe),
            script=_ps_quote(str(CAPTURE_SCRIPT)),
            label=_ps_quote(label),
            log_dir=_ps_quote(str(log_dir)),
            max_lines=int(cg.get("maxLines", 60)),
            max_bytes=int(cg.get("maxBytes", 4096)),
            head_lines=int(cg.get("headLines", 15)),
            tail_lines=int(cg.get("tailLines", 45)),
            max_line_bytes=int(cg.get("maxLineBytes", 1024)),
            strip_ansi=1 if cg.get("stripAnsi", True) else 0,
            err_lines=int(cg.get("errorExtractMaxLines", 24)),
            err_ctx_after=int(cg.get("errorContextAfterLines", 5)),
            max_log_files=int(cg.get("maxLogFiles", 50)),
            max_log_age_days=int(cg.get("maxLogAgeDays", 7)),
            b64=_ps_quote(encoded),
        )
    else:
        wrapped = (
            "AGY_CG_WRAPPED=1 {py} {script} "
            "--label {label} "
            "--log-dir {log_dir} "
            "--max-lines {max_lines} "
            "--max-bytes {max_bytes} "
            "--head-lines {head_lines} "
            "--tail-lines {tail_lines} "
            "--max-line-bytes {max_line_bytes} "
            "--strip-ansi {strip_ansi} "
            "--error-extract-lines {err_lines} "
            "--error-context-after {err_ctx_after} "
            "--max-log-files {max_log_files} "
            "--max-log-age-days {max_log_age_days} "
            "--b64 {b64}"
        ).format(
            py=shlex.quote(py_exe),
            script=shlex.quote(str(CAPTURE_SCRIPT)),
            label=shlex.quote(label),
            log_dir=shlex.quote(str(log_dir)),
            max_lines=int(cg.get("maxLines", 60)),
            max_bytes=int(cg.get("maxBytes", 4096)),
            head_lines=int(cg.get("headLines", 15)),
            tail_lines=int(cg.get("tailLines", 45)),
            max_line_bytes=int(cg.get("maxLineBytes", 1024)),
            strip_ansi=1 if cg.get("stripAnsi", True) else 0,
            err_lines=int(cg.get("errorExtractMaxLines", 24)),
            err_ctx_after=int(cg.get("errorContextAfterLines", 5)),
            max_log_files=int(cg.get("maxLogFiles", 50)),
            max_log_age_days=int(cg.get("maxLogAgeDays", 7)),
            b64=shlex.quote(encoded),
        )

    emit_json({
        "overwrite": {
            "CommandLine": wrapped,
        },
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
