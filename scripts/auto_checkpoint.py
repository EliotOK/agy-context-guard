#!/usr/bin/env python3
"""Stop hook: zero-LLM-cost deterministic AUTO_CHECKPOINT.md generator from transcript.jsonl.

v0.4.0 factual layer includes:
- Exact transcript.jsonl absolute path and latest step_index pointer
- Git branch/commit, `git status --short`, and `git diff --stat` (timeout-protected, safe skip)
- Modified/read files and recent commands paired with real exit codes & offloaded `cmd_*.log` paths
"""

from __future__ import annotations

import base64
import collections
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from common import emit_json, load_config, read_hook_stdin, resolve_scratch_dir

USER_REQ_RE = re.compile(r"<user_request>(.*?)</user_request>", re.DOTALL | re.IGNORECASE)
OUTER_REQ_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)")
CMD_LOG_PATH_RE = re.compile(
    r"((?:[A-Za-z]:[\\/][^\s\"'<>()]+|/[^\s\"'<>()]+)?[\\/]scratch[\\/]cmd_logs[\\/]cmd_[^\s\"'<>()]+\.log"
    r"|/tmp/agy-context-guard/cmd_logs/cmd_[^\s\"'<>()]+\.log"
    r"|[A-Za-z]:[\\/][^\s\"'<>()]+[\\/]agy-context-guard[\\/]cmd_logs[\\/]cmd_[^\s\"'<>()]+\.log)"
)
WRAPPED_B64_RE = re.compile(r"--b64\s+['\"]?([A-Za-z0-9+/=]+)['\"]?")


def _unquote_arg(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded.strip()
        except Exception:
            pass
    return s


def _unwrap_command_display(cmd: str) -> str:
    """If a recorded command was wrapped by cmd_guard.py, decode its original command."""
    if ("AGY_CG_WRAPPED" in cmd or "cmd_capture.py" in cmd) and "--b64" in cmd:
        m = WRAPPED_B64_RE.search(cmd)
        if m:
            try:
                return base64.b64decode(m.group(1).encode("ascii")).decode("utf-8", errors="replace")
            except Exception:
                pass
    return cmd


def _extract_user_text(raw: str) -> str:
    m = USER_REQ_RE.search(raw)
    if m:
        txt = m.group(1).strip()
    else:
        m2 = OUTER_REQ_RE.search(raw)
        txt = m2.group(1).strip() if m2 else raw.strip()
    txt = " ".join(txt.split())
    if len(txt) > 220:
        txt = txt[:217] + "..."
    return txt


def _run_git(cwd: Path, args: List[str], timeout: float = 3.0) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def _parse_git_status_paths(status_text: str) -> List[str]:
    paths: List[str] = []
    seen = set()
    for line in status_text.splitlines():
        if len(line) < 4:
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        if raw.startswith('"') and raw.endswith('"'):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = raw.strip('"')
        if raw and raw not in seen:
            seen.add(raw)
            paths.append(raw)
    return paths


def collect_git_snapshot(cwd: Optional[Path], timeout: float = 3.0) -> Dict[str, Any]:
    """Safely capture git root, branch, `git status --short`, and `git diff --stat`."""
    if cwd is None:
        return {"is_repo": False}
    try:
        resolved = cwd.resolve()
        if not resolved.is_dir():
            return {"is_repo": False}
    except OSError:
        return {"is_repo": False}

    top = _run_git(resolved, ["rev-parse", "--show-toplevel"], timeout=timeout)
    if not top or not top.strip():
        return {"is_repo": False}

    repo_root = top.strip()
    branch_raw = _run_git(resolved, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=timeout)
    commit_raw = _run_git(resolved, ["rev-parse", "--short", "HEAD"], timeout=timeout)
    status_raw = _run_git(resolved, ["status", "--short"], timeout=timeout)
    diff_stat_raw = _run_git(resolved, ["diff", "--stat"], timeout=timeout)

    status_lines = [ln for ln in (status_raw or "").splitlines() if ln.strip()]
    diff_lines = [ln for ln in (diff_stat_raw or "").splitlines() if ln.strip()]

    return {
        "is_repo": True,
        "repo_root": repo_root,
        "branch": (branch_raw or "").strip() or "(unborn)",
        "commit": (commit_raw or "").strip() or "(none)",
        "status_short": "\n".join(status_lines[:40]),
        "status_truncated": len(status_lines) > 40,
        "status_paths": _parse_git_status_paths(status_raw or ""),
        "diff_stat": "\n".join(diff_lines[:30]),
        "diff_truncated": len(diff_lines) > 30,
    }


def _infer_cwd(explicit_cwd: Optional[Path], edited_files: List[str]) -> Optional[Path]:
    if explicit_cwd is not None and explicit_cwd.is_dir():
        return explicit_cwd
    for p_str in edited_files:
        p = Path(p_str)
        if p.is_absolute():
            parent = p.parent
            if parent.is_dir():
                return parent
    return None


def build_checkpoint_data(
    transcript_path: Optional[Path],
    conversation_id: str,
    cwd: Optional[Path] = None,
    scratch_dir: Optional[Path] = None,
    git_timeout: float = 3.0,
) -> Dict[str, Any]:
    """Deterministically extract factual state from transcript.jsonl + git (0 LLM tokens)."""
    user_goals: List[str] = []
    edited_files: List[str] = []
    seen_edits = set()
    read_files: List[str] = []
    seen_reads = set()
    commands: List[Dict[str, Any]] = []
    cmd_logs: List[str] = []
    seen_logs = set()
    latest_usage: Dict[str, Any] = {}
    planner_steps = 0
    latest_step_index = 0
    transcript_ok = False
    transcript_abs = ""

    if transcript_path is not None and transcript_path.is_file():
        transcript_ok = True
        transcript_abs = str(transcript_path.resolve())
        pending_tools: Deque[Dict[str, Any]] = collections.deque()

        for line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue

            step_idx = obj.get("step_index")
            if isinstance(step_idx, int) and step_idx > latest_step_index:
                latest_step_index = step_idx

            stype = obj.get("type")
            if stype == "USER_INPUT":
                txt = _extract_user_text(str(obj.get("content") or ""))
                if txt:
                    user_goals.append(txt)
            elif stype == "PLANNER_RESPONSE":
                planner_steps += 1
                pending_tools.clear()
                if "input_tokens" in obj:
                    uncached = int(obj.get("input_tokens") or 0)
                    cached = int(obj.get("cache_read_tokens") or 0)
                    total = uncached + cached
                    if total > 0:
                        latest_usage = {
                            "step": int(obj.get("step_index") or 0),
                            "model": str(obj.get("model") or ""),
                            "total_tokens": total,
                            "uncached_tokens": uncached,
                            "cached_tokens": cached,
                            "hit_rate": round(cached / total * 100.0, 1),
                        }
                for tc in obj.get("tool_calls") or []:
                    name = tc.get("name")
                    args = tc.get("args") or {}
                    if not isinstance(args, dict):
                        continue
                    if name in ("edit_file", "write_file"):
                        p = _unquote_arg(args.get("Path"))
                        if p and p not in seen_edits:
                            seen_edits.add(p)
                            edited_files.append(p)
                        pending_tools.append({"name": name})
                    elif name == "read_file":
                        p = _unquote_arg(args.get("Path"))
                        if p and p not in seen_reads:
                            seen_reads.add(p)
                            read_files.append(p)
                        pending_tools.append({"name": name})
                    elif name == "run_command":
                        c = _unwrap_command_display(_unquote_arg(args.get("CommandLine")))
                        if c:
                            one_line = " ".join(c.split())
                            if len(one_line) > 140:
                                one_line = one_line[:137] + "..."
                            rec = {
                                "cmd": one_line,
                                "step": int(obj.get("step_index") or 0),
                                "exit_code": None,
                                "log_path": None,
                            }
                            commands.append(rec)
                            pending_tools.append({"name": "run_command", "record": rec})
                    else:
                        pending_tools.append({"name": str(name or "")})
            elif stype not in ("SYSTEM_MESSAGE", "ERROR_MESSAGE"):
                content = str(obj.get("content") or "")
                found_logs = CMD_LOG_PATH_RE.findall(content)
                for lp in found_logs:
                    if lp not in seen_logs:
                        seen_logs.add(lp)
                        cmd_logs.append(lp)

                exit_code: Optional[int] = None
                if "exit_code" in obj and obj.get("exit_code") is not None:
                    try:
                        exit_code = int(obj["exit_code"])
                    except (TypeError, ValueError):
                        exit_code = None
                if exit_code is None:
                    m_ec = EXIT_CODE_RE.search(content)
                    if m_ec:
                        try:
                            exit_code = int(m_ec.group(1))
                        except ValueError:
                            exit_code = None

                is_cmd_result = (exit_code is not None) or bool(found_logs)
                matched_rec: Optional[Dict[str, Any]] = None
                if pending_tools:
                    if pending_tools[0]["name"] == "run_command":
                        matched_rec = pending_tools.popleft().get("record")
                    elif is_cmd_result:
                        # Sparse tool-result transcript: advance to next pending run_command
                        while pending_tools:
                            item = pending_tools.popleft()
                            if item["name"] == "run_command":
                                matched_rec = item.get("record")
                                break
                    else:
                        pending_tools.popleft()

                if matched_rec is not None:
                    if exit_code is not None:
                        matched_rec["exit_code"] = exit_code
                    if found_logs:
                        matched_rec["log_path"] = found_logs[0]

    # Also include existing cmd_*.log files from scratch/cmd_logs if available
    if scratch_dir is not None:
        log_dir = scratch_dir / "cmd_logs"
        if log_dir.is_dir():
            try:
                disk_logs = sorted(log_dir.glob("cmd_*.log"), key=lambda p: p.stat().st_mtime)
                for p in disk_logs[-10:]:
                    ps = str(p.resolve())
                    if ps not in seen_logs:
                        seen_logs.add(ps)
                        cmd_logs.append(ps)
            except OSError:
                pass

    effective_cwd = _infer_cwd(cwd, edited_files)
    git_info = collect_git_snapshot(effective_cwd, timeout=git_timeout)

    total_tok = int(latest_usage.get("total_tokens") or 0)
    return {
        "ok": transcript_ok or git_info.get("is_repo", False),
        "conversation_id": conversation_id,
        "transcript_path": transcript_abs,
        "latest_step_index": max(latest_step_index, int(latest_usage.get("step") or 0)),
        "planner_steps": planner_steps,
        "total_tokens": total_tok,
        "latest_usage": latest_usage,
        "user_goals": user_goals,
        "edited_files": edited_files,
        "read_files": read_files,
        "commands": commands,
        "cmd_logs": cmd_logs,
        "git": git_info,
    }


def render_checkpoint_markdown(data: Dict[str, Any], include_title: bool = True) -> str:
    latest_usage = data.get("latest_usage") or {}
    total_tok = int(data.get("total_tokens") or 0)
    git_info = data.get("git") or {}

    lines: List[str] = []
    if include_title:
        lines.extend(["# Auto Session Checkpoint (Zero-LLM-Cost)", ""])

    lines.extend([
        "- **Conversation ID**: `{}`".format(data.get("conversation_id") or "default"),
        "- **Updated**: `{}`".format(time.strftime("%Y-%m-%d %H:%M:%S")),
        "- **Model**: `{}`".format(latest_usage.get("model") or "unknown"),
        "- **Context**: `{:,}` tokens (cached `{:,}`, hit `{:.1f}%`, step `{}`)".format(
            total_tok,
            int(latest_usage.get("cached_tokens") or 0),
            float(latest_usage.get("hit_rate") or 0.0),
            int(data.get("latest_step_index") or 0),
        ),
    ])

    if data.get("transcript_path"):
        lines.append(
            "- **Transcript Pointer**: `{}` (latest `step_index`: `{}`)".format(
                data["transcript_path"],
                int(data.get("latest_step_index") or 0),
            )
        )

    lines.extend(["", "## Git State"])
    if git_info.get("is_repo"):
        lines.append("- **Repo**: `{}` (`{}` @ `{}`)".format(
            git_info.get("repo_root", ""),
            git_info.get("branch", ""),
            git_info.get("commit", ""),
        ))
        status_short = git_info.get("status_short") or ""
        if status_short:
            lines.extend(["", "### `git status --short`", "```text", status_short, "```"])
            if git_info.get("status_truncated"):
                lines.append("_(status output truncated to 40 lines)_")
        else:
            lines.append("- **Working Tree**: clean")
        diff_stat = git_info.get("diff_stat") or ""
        if diff_stat:
            lines.extend(["", "### `git diff --stat`", "```text", diff_stat, "```"])
            if git_info.get("diff_truncated"):
                lines.append("_(diff --stat truncated to 30 lines)_")
    else:
        lines.append("- (not a git repository / skipped)")

    user_goals = data.get("user_goals") or []
    lines.extend(["", "## User Requests (Latest 5)"])
    if user_goals:
        for idx, g in enumerate(user_goals[-5:], 1):
            lines.append("{}. {}".format(idx, g))
    else:
        lines.append("- (none)")

    edited_files = data.get("edited_files") or []
    lines.extend(["", "## Files Modified ({})".format(len(edited_files))])
    if edited_files:
        for p in edited_files[-25:]:
            lines.append("- `{}`".format(p))
    else:
        lines.append("- (none)")

    read_files = data.get("read_files") or []
    lines.extend(["", "## Key Files Read (Latest 15)"])
    if read_files:
        for p in read_files[-15:]:
            lines.append("- `{}`".format(p))
    else:
        lines.append("- (none)")

    commands = data.get("commands") or []
    lines.extend(["", "## Recent Commands (Latest 12)"])
    if commands:
        for rec in commands[-12:]:
            ec = rec.get("exit_code")
            ec_str = "exit={}".format(ec) if ec is not None else "exit=unknown"
            lp = rec.get("log_path")
            lp_str = " | log=`{}`".format(lp) if lp else ""
            lines.append("- `[{}]` `{}`{}".format(ec_str, rec.get("cmd", ""), lp_str))
    else:
        lines.append("- (none)")

    cmd_logs = data.get("cmd_logs") or []
    lines.extend(["", "## Raw Evidence Pointers"])
    if data.get("transcript_path"):
        lines.append("- **Transcript**: `{}` (latest `step_index`: `{}`)".format(
            data["transcript_path"],
            int(data.get("latest_step_index") or 0),
        ))
    if cmd_logs:
        lines.append("- **Offloaded Command Logs**:")
        for lp in cmd_logs[-10:]:
            lines.append("  - `{}`".format(lp))
    elif not data.get("transcript_path"):
        lines.append("- (none)")

    return "\n".join(lines) + "\n"


def build_checkpoint_markdown(
    transcript_path: Path,
    conversation_id: str,
    cwd: Optional[Path] = None,
    scratch_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Backward-compatible wrapper returning dict with `ok`, `planner_steps`, `total_tokens`, `markdown`, `data`."""
    data = build_checkpoint_data(
        transcript_path=transcript_path,
        conversation_id=conversation_id,
        cwd=cwd,
        scratch_dir=scratch_dir,
    )
    if not data.get("ok"):
        return {"ok": False}
    return {
        "ok": True,
        "planner_steps": data["planner_steps"],
        "total_tokens": data["total_tokens"],
        "markdown": render_checkpoint_markdown(data, include_title=True),
        "data": data,
    }


def main() -> int:
    payload = read_hook_stdin()
    cfg = load_config()
    ac = cfg.get("autoCheckpoint", {})
    if not ac.get("enabled", True):
        emit_json({})
        return 0

    transcript_raw = payload.get("transcriptPath")
    if not isinstance(transcript_raw, str) or not transcript_raw.strip():
        emit_json({})
        return 0

    conv_id = str(payload.get("conversationId") or "default")
    raw_cwd = payload.get("cwd")
    cwd_path = Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else Path(os.getcwd())
    scratch_dir = resolve_scratch_dir(payload)

    result = build_checkpoint_markdown(
        Path(transcript_raw),
        conv_id,
        cwd=cwd_path,
        scratch_dir=scratch_dir,
    )
    if not result.get("ok"):
        emit_json({})
        return 0

    min_tokens = int(ac.get("minTokens", 25000))
    min_steps = int(ac.get("minSteps", 6))
    if result["total_tokens"] >= min_tokens or result["planner_steps"] >= min_steps:
        cp_path = scratch_dir / "AUTO_CHECKPOINT.md"
        try:
            tmp = cp_path.with_suffix(".tmp")
            tmp.write_text(result["markdown"], encoding="utf-8")
            tmp.replace(cp_path)
        except OSError:
            pass

    emit_json({})
    return 0


if __name__ == "__main__":
    sys.exit(main())
