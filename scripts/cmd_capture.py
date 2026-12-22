#!/usr/bin/env python3
"""Stream-first command capture with ANSI stripping, multiline error-block middle extraction,
bounded-memory log offloading, strict byte budget, and log rotation.
"""

from __future__ import annotations

import argparse
import base64
import collections
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Deque, List, Optional, Tuple

IS_WINDOWS = os.name == "nt"

CHUNK_SIZE = 8192
MAX_SINGLE_READ_LINE = 65536
ANSI_ESCAPE_RE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
ERROR_LINE_RE = re.compile(
    rb"(?:^|[\s\[(:])(?:ERROR|FAIL|FAILED|FATAL|CRITICAL|PANIC|Traceback|AssertionError|"
    rb"TypeError|ValueError|SyntaxError|RuntimeError|AttributeError|ImportError|KeyError|"
    rb"ReferenceError|Exception|Segmentation fault)\b"
    rb"|error\[E\d+\]|\bERR_[A-Z0-9_]+|^_{3,}\s+\S+.*_{3,}$",
    re.IGNORECASE,
)


def _pick_shell_argv(command: str) -> List[str]:
    if IS_WINDOWS:
        ps = shutil.which("powershell.exe") or shutil.which("pwsh.exe") or "powershell.exe"
        wrapped_ps = (
            command
            + "\n$_cg_ok = $?\n"
            + "if (-not $_cg_ok) {\n"
            + "  if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
            + "  exit 1\n"
            + "}\n"
            + "exit 0\n"
        )
        return [ps, "-NoProfile", "-NonInteractive", "-Command", wrapped_ps]
    if os.path.exists("/bin/zsh"):
        return ["/bin/zsh", "-c", command]
    env_shell = os.environ.get("SHELL", "")
    if env_shell and os.path.exists(env_shell):
        return [env_shell, "-c", command]
    return ["/bin/sh", "-c", command]


def _prune_old_logs(log_dir: Path, max_files: int, max_age_days: int) -> None:
    try:
        entries = []
        now = time.time()
        max_age_sec = max(1, max_age_days) * 86400
        for p in log_dir.glob("cmd_*.log"):
            try:
                mtime = p.stat().st_mtime
                if now - mtime > max_age_sec:
                    p.unlink()
                else:
                    entries.append((mtime, p))
            except OSError:
                continue
        if len(entries) > max_files:
            entries.sort(key=lambda item: item[0])
            for _mtime, old_path in entries[: len(entries) - max_files]:
                try:
                    old_path.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _open_log_file(log_dir: Path, max_files: int, max_age_days: int) -> Optional[Path]:
    ts = time.strftime("%Y%m%d_%H%M%S")
    name = "cmd_{}_{}.log".format(ts, os.getpid())
    for candidate_dir in (log_dir, Path(tempfile.gettempdir()) / "agy-context-guard" / "cmd_logs"):
        try:
            candidate_dir.mkdir(parents=True, exist_ok=True)
            _prune_old_logs(candidate_dir, max_files=max_files, max_age_days=max_age_days)
            return candidate_dir / name
        except OSError:
            continue
    return None


def _normalize_line(raw: bytes, strip_ansi: bool) -> bytes:
    """Collapse \\r progress frames and optionally strip ANSI color codes."""
    has_nl = raw.endswith(b"\n")
    body = raw[:-1] if has_nl else raw
    if body.endswith(b"\r"):
        body = body[:-1]
    if b"\r" in body:
        parts = [seg for seg in body.split(b"\r") if seg]
        body = parts[-1] if parts else b""
    if strip_ansi and b"\x1b" in body:
        body = ANSI_ESCAPE_RE.sub(b"", body)
    return body + (b"\n" if has_nl else b"")


def _clip_line(raw: bytes, cap: int) -> bytes:
    """Middle-clip overly long lines so both file path prefix and error suffix survive."""
    if len(raw) <= cap:
        return raw
    has_nl = raw.endswith(b"\n")
    body = raw[:-1] if has_nl else raw
    omitted = len(body) - cap
    marker = " ... [clipped {} bytes] ... ".format(max(1, omitted)).encode("ascii")
    usable = max(32, cap - len(marker))
    head_len = int(usable * 0.55)
    tail_len = usable - head_len
    clipped = body[:head_len] + marker + body[len(body) - tail_len :]
    return clipped + (b"\n" if has_nl else b"")


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--label", default="")
    parser.add_argument("--b64", required=True)
    parser.add_argument("--log-dir", required=True)
    parser.add_argument("--max-lines", type=int, default=60)
    parser.add_argument("--max-bytes", type=int, default=4096)
    parser.add_argument("--head-lines", type=int, default=15)
    parser.add_argument("--tail-lines", type=int, default=45)
    parser.add_argument("--max-line-bytes", type=int, default=1024)
    parser.add_argument("--strip-ansi", type=int, default=1)
    parser.add_argument("--error-extract-lines", type=int, default=24)
    parser.add_argument("--error-context-after", type=int, default=5)
    parser.add_argument("--max-log-files", type=int, default=50)
    parser.add_argument("--max-log-age-days", type=int, default=7)
    args = parser.parse_args()

    try:
        command = base64.b64decode(args.b64.encode("ascii")).decode("utf-8")
    except Exception as exc:
        sys.stderr.write("agy-context-guard: failed to decode command: {}\n".format(exc))
        return 2

    max_lines = max(10, args.max_lines)
    max_bytes = max(2048, args.max_bytes)
    head_limit = max(5, min(args.head_lines, max_lines))
    tail_limit = max(5, min(args.tail_lines, max_lines))
    max_line_bytes = max(256, args.max_line_bytes)
    strip_ansi = bool(args.strip_ansi)
    error_extract_cap = max(0, args.error_extract_lines)
    error_context_after = max(0, min(8, args.error_context_after))
    max_block_lines = max(error_context_after + 1, 10)
    head_byte_budget = max(768, int(max_bytes * 0.35))

    shell_argv = _pick_shell_argv(command)
    child_env = os.environ.copy()
    child_env["AGY_CG_WRAPPED"] = "1"

    popen_kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "env": child_env,
    }
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(shell_argv, **popen_kwargs)

    interrupted_sig = [0]

    def _terminate_child(force: bool = False) -> None:
        if not IS_WINDOWS and hasattr(os, "killpg"):
            try:
                os.killpg(proc.pid, signal.SIGKILL if force else (interrupted_sig[0] or signal.SIGTERM))
                return
            except OSError:
                pass
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass

    def _forward_signal(signum: int, _frame: object) -> None:
        interrupted_sig[0] = signum
        _terminate_child(force=False)

    signal.signal(signal.SIGTERM, _forward_signal)
    signal.signal(signal.SIGINT, _forward_signal)

    out = sys.stdout.buffer
    emitted_head_lines = 0
    emitted_head_bytes = 0
    head_raw_for_log: List[bytes] = []
    middle_buf: List[Tuple[int, bytes]] = []
    tail_ring: Deque[Tuple[int, bytes]] = collections.deque(maxlen=tail_limit)
    middle_error_hits: List[Tuple[int, bytes]] = []
    seen_anchor_keys = set()
    error_context_remaining = 0
    current_block_len = 0
    total_lines = 0
    total_bytes = 0
    overflowed = False
    log_path: Optional[Path] = None
    log_fp = None

    def _record_error_candidate(line_no: int, norm: bytes) -> None:
        nonlocal error_context_remaining, current_block_len
        if error_extract_cap <= 0 or len(middle_error_hits) >= error_extract_cap:
            error_context_remaining = 0
            return

        stripped = norm.strip()
        if not stripped:
            if current_block_len >= 2:
                error_context_remaining = 0
                current_block_len = 0
            return

        if ERROR_LINE_RE.search(norm):
            if error_context_remaining > 0 and current_block_len < max_block_lines:
                # Continuation anchor inside an active traceback/failure block (e.g. AssertionError after Traceback)
                middle_error_hits.append((line_no, norm))
                current_block_len += 1
                error_context_remaining = min(error_context_after, max(0, max_block_lines - current_block_len))
                return

            key = stripped[:120]
            if key in seen_anchor_keys:
                error_context_remaining = 0
                current_block_len = 0
                return

            seen_anchor_keys.add(key)
            middle_error_hits.append((line_no, norm))
            current_block_len = 1
            error_context_remaining = min(error_context_after, max(0, max_block_lines - current_block_len))
            return

        if error_context_remaining > 0 and current_block_len < max_block_lines:
            middle_error_hits.append((line_no, norm))
            current_block_len += 1
            error_context_remaining -= 1
            if error_context_remaining <= 0 or current_block_len >= max_block_lines:
                error_context_remaining = 0
                current_block_len = 0

    def _enter_overflow(current_line_no: int, current_raw: bytes) -> None:
        nonlocal overflowed, log_path, log_fp, head_raw_for_log, middle_buf
        overflowed = True
        log_path = _open_log_file(
            Path(args.log_dir),
            max_files=args.max_log_files,
            max_age_days=args.max_log_age_days,
        )
        if log_path is not None:
            try:
                log_fp = open(log_path, "wb")
                for b in head_raw_for_log:
                    log_fp.write(b)
                for _ln, b in middle_buf:
                    log_fp.write(b)
                if current_raw:
                    log_fp.write(current_raw)
            except OSError:
                log_fp = None
                log_path = None
        for ln, b in middle_buf:
            norm_b = _normalize_line(b, strip_ansi)
            _record_error_candidate(ln, norm_b)
            tail_ring.append((ln, norm_b))
        if current_raw:
            norm_cur = _normalize_line(current_raw, strip_ansi)
            _record_error_candidate(current_line_no, norm_cur)
            tail_ring.append((current_line_no, norm_cur))
        head_raw_for_log = []
        middle_buf = []

    def _handle_line(raw_line: bytes) -> None:
        nonlocal emitted_head_lines, emitted_head_bytes, total_lines, total_bytes
        total_lines += 1
        norm = _normalize_line(raw_line, strip_ansi)
        total_bytes += len(norm)

        if overflowed:
            _record_error_candidate(total_lines, norm)
            tail_ring.append((total_lines, norm))
            if log_fp is not None:
                try:
                    log_fp.write(raw_line)
                except OSError:
                    pass
            return

        if emitted_head_lines < head_limit and (emitted_head_bytes + min(len(norm), max_line_bytes)) <= head_byte_budget:
            clipped = _clip_line(norm, max_line_bytes)
            out.write(clipped)
            out.flush()
            emitted_head_lines += 1
            emitted_head_bytes += len(clipped)
            head_raw_for_log.append(raw_line)
            if total_bytes > max_bytes:
                _enter_overflow(total_lines, b"")
            return

        if total_lines <= max_lines and total_bytes <= max_bytes:
            middle_buf.append((total_lines, raw_line))
            return

        _enter_overflow(total_lines, raw_line)

    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    pending = b""
    try:
        while True:
            try:
                chunk = os.read(fd, CHUNK_SIZE)
            except InterruptedError:
                if interrupted_sig[0]:
                    break
                continue
            if not chunk:
                break
            pending += chunk
            while True:
                nl_idx = pending.find(b"\n")
                if nl_idx != -1:
                    line = pending[: nl_idx + 1]
                    pending = pending[nl_idx + 1 :]
                    _handle_line(line)
                elif len(pending) >= MAX_SINGLE_READ_LINE:
                    line = pending
                    pending = b""
                    _handle_line(line)
                else:
                    break
        if pending:
            _handle_line(pending)
    finally:
        if log_fp is not None:
            try:
                log_fp.close()
            except OSError:
                pass

    try:
        returncode = proc.wait(timeout=2 if interrupted_sig[0] else None)
    except subprocess.TimeoutExpired:
        _terminate_child(force=True)
        returncode = proc.wait()

    if not overflowed:
        for _ln, b in middle_buf:
            out.write(_clip_line(_normalize_line(b, strip_ansi), max_line_bytes))
        out.flush()
        return returncode

    # Filter tail candidates so we don't duplicate head lines
    tail_candidates = [(ln, b) for ln, b in tail_ring if b and ln > emitted_head_lines]
    tail_line_nos = {ln for ln, _b in tail_candidates}

    # Keep only middle error hits that are NOT already in head or tail
    omitted_errors = [
        (ln, b) for ln, b in middle_error_hits
        if ln > emitted_head_lines and ln not in tail_line_nos
    ]

    # Strictly budget remaining bytes (head + banner + error blocks + tail <= max_bytes)
    size_kb = total_bytes / 1024.0
    location = str(log_path) if log_path is not None else "(log write failed)"
    sig_note = " [interrupted by signal {}]".format(interrupted_sig[0]) if interrupted_sig[0] else ""

    banner_overhead = len(location.encode("utf-8")) + 260
    remaining_budget = max(768, max_bytes - emitted_head_bytes - banner_overhead)

    # Allocate up to 38% of remaining budget to multiline error blocks from omitted middle
    selected_error_bytes: List[bytes] = []
    used_err_bytes = 0
    err_budget = int(remaining_budget * 0.38)
    prev_err_ln: Optional[int] = None
    for ln, raw_e in omitted_errors:
        sep = b"--\n" if (prev_err_ln is not None and ln > prev_err_ln + 1) else b""
        clipped_e = _clip_line(raw_e, min(max_line_bytes, 300))
        if not clipped_e.endswith(b"\n"):
            clipped_e += b"\n"
        prefixed = "L{}: ".format(ln).encode("ascii") + clipped_e
        entry = sep + prefixed
        if selected_error_bytes and (used_err_bytes + len(entry)) > err_budget:
            break
        if not selected_error_bytes and len(entry) > err_budget:
            entry = _clip_line(prefixed, max(120, err_budget))
        selected_error_bytes.append(entry)
        used_err_bytes += len(entry)
        prev_err_ln = ln

    err_header = b"\n[Key error blocks from omitted middle]\n" if selected_error_bytes else b""
    tail_budget = max(512, remaining_budget - used_err_bytes - len(err_header))
    selected_tail_rev: List[bytes] = []
    used_tail_bytes = 0
    for _ln, raw_t in reversed(tail_candidates):
        clipped_t = _clip_line(raw_t, max_line_bytes)
        if selected_tail_rev and (used_tail_bytes + len(clipped_t)) > tail_budget:
            break
        selected_tail_rev.append(clipped_t)
        used_tail_bytes += len(clipped_t)
    selected_tail = list(reversed(selected_tail_rev))

    omitted_lines = max(0, total_lines - emitted_head_lines - len(selected_tail))

    banner = (
        "\n--- [agy-context-guard] output truncated{sig}: "
        "{total_lines} lines / {size_kb:.1f} KB total "
        "(shown first {head_n} + last {tail_n}, omitted {omitted} lines). "
        "Full output saved to: {location} "
        "(inspect via read_file StartLine/EndLine or grep -n instead of re-running) ---\n"
    ).format(
        sig=sig_note,
        total_lines=total_lines,
        size_kb=size_kb,
        head_n=emitted_head_lines,
        tail_n=len(selected_tail),
        omitted=omitted_lines,
        location=location,
    )
    out.write(banner.encode("utf-8"))

    if selected_error_bytes:
        out.write(err_header)
        for eb in selected_error_bytes:
            out.write(eb)
        out.write(b"\n")
    else:
        out.write(b"\n")

    for b in selected_tail:
        out.write(b)
    out.flush()
    return returncode


if __name__ == "__main__":
    sys.exit(main())
