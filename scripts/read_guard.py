#!/usr/bin/env python3
"""PreToolUse hook for read_file: caps unbounded reads of large text & generated/lock files."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional, Tuple

from common import emit_json, load_config, read_hook_stdin

BINARY_OR_MEDIA_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg",
    ".pdf", ".mp4", ".mov", ".webm", ".avi", ".mkv",
    ".mp3", ".wav", ".ogg", ".flac", ".m4a",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".whl", ".jar",
    ".wasm", ".so", ".dylib", ".dll", ".exe", ".bin", ".sqlite", ".db",
}


def _is_generated_or_lockfile(target: Path, rg: dict) -> bool:
    name = target.name
    if name in set(rg.get("generatedFileNames", [])):
        return True
    lower = name.lower()
    for suf in rg.get("generatedFileSuffixes", []):
        if lower.endswith(str(suf).lower()):
            return True
    return False


def _is_exempt_skill_doc(target: Path, rg: dict) -> bool:
    """Exempt SKILL.md and markdown reference docs under skills/ so long skills load cleanly."""
    exempt_names = {str(n).lower() for n in rg.get("exemptFileNames", ["SKILL.md"])}
    if target.name.lower() in exempt_names:
        return True
    exempt_exts = {str(e).lower() for e in rg.get("exemptMarkdownExtensions", [".md", ".mdx"])}
    exempt_dirs = {str(d).lower() for d in rg.get("exemptPathSegments", ["skills"])}
    if target.suffix.lower() in exempt_exts and exempt_dirs:
        parent_parts = {part.lower() for part in target.parent.parts}
        if parent_parts & exempt_dirs:
            return True
    return False


def _measure_slice(
    path: Path,
    start_line: int,
    end_line: Optional[int],
    max_lines: int,
    max_bytes: int,
) -> Tuple[bool, bool]:
    """Return (is_binary, exceeds_budget) for 1-based lines in [start_line, end_line]."""
    current_line = 1
    rem_lines = 0
    rem_bytes = 0
    with open(path, "rb") as fp:
        for raw_line in fp:
            if b"\x00" in raw_line:
                return True, False
            if current_line >= start_line:
                if end_line is not None and current_line > end_line:
                    break
                rem_lines += 1
                rem_bytes += len(raw_line)
                if rem_lines > max_lines or rem_bytes > max_bytes:
                    return False, True
            current_line += 1
    return False, False


def main() -> int:
    payload = read_hook_stdin()
    cfg = load_config()
    rg = cfg.get("readFileGuard", {})
    if not rg.get("enabled", True):
        emit_json({})
        return 0

    tool_call = payload.get("toolCall") or {}
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        emit_json({})
        return 0

    byte_offset = args.get("ByteOffset")
    if isinstance(byte_offset, int) and byte_offset > 0:
        emit_json({})
        return 0

    raw_path = args.get("Path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        emit_json({})
        return 0

    target = Path(raw_path)
    if not target.is_absolute():
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd:
            target = Path(cwd) / target

    if target.suffix.lower() in BINARY_OR_MEDIA_EXTS:
        emit_json({})
        return 0

    try:
        st = target.stat()
    except OSError:
        emit_json({})
        return 0

    if st.st_size == 0:
        emit_json({})
        return 0

    is_generated = _is_generated_or_lockfile(target, rg)
    if not is_generated and _is_exempt_skill_doc(target, rg):
        emit_json({})
        return 0

    max_bytes = int(rg.get("maxUnboundedBytes", 32768))
    max_lines = int(rg.get("maxUnboundedLines", 450))
    window_lines = int(rg.get("generatedFileWindowLines", 60)) if is_generated else int(rg.get("defaultWindowLines", 300))
    effective_cap = window_lines if is_generated else max_lines

    start_line = args.get("StartLine")
    end_line = args.get("EndLine")
    start = int(start_line) if isinstance(start_line, int) and start_line >= 1 else 1

    # Respect caller if they already specified a reasonable EndLine, or if the actual
    # file slice is small enough (<= maxUnboundedBytes and <= 800 lines for normal files).
    if isinstance(end_line, int) and end_line >= start:
        requested_span = end_line - start + 1
        if requested_span <= effective_cap:
            emit_json({})
            return 0
        line_limit = effective_cap if is_generated else max(effective_cap, 800)
        try:
            is_binary, exceeds = _measure_slice(target, start, end_line, line_limit, max_bytes)
        except OSError:
            emit_json({})
            return 0
        if is_binary or not exceeds:
            emit_json({})
            return 0
        emit_json({
            "overwrite": {
                "StartLine": start,
                "EndLine": start + effective_cap - 1,
            },
        })
        return 0

    if start == 1 and st.st_size > max_bytes:
        try:
            with open(target, "rb") as fp:
                if b"\x00" in fp.read(8192):
                    emit_json({})
                    return 0
        except OSError:
            emit_json({})
            return 0
        exceeds = True
    else:
        try:
            is_binary, exceeds = _measure_slice(target, start, None, effective_cap, max_bytes)
        except OSError:
            emit_json({})
            return 0
        if is_binary:
            emit_json({})
            return 0

    if not exceeds:
        emit_json({})
        return 0

    emit_json({
        "overwrite": {
            "StartLine": start,
            "EndLine": start + window_lines - 1,
        },
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
