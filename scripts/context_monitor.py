#!/usr/bin/env python3
"""PreInvocation hook: model-aware transcript.jsonl token thresholds, 3-compact
thread-switch state machine, and standalone cache-drop UI alerts.

Core invariants:
- Pure-Hooks zero static prefix tax; guidance is injected strictly on demand.
- Never instructs the model to write HANDOFF.md during 0 -> threshold or during
  the first `maxCompactionsBeforeSwitch` (default 3) compactions.
- Only triggers structured HANDOFF.md + HANDOFF_PACK.md generation once
  `compactionCount >= maxCompactionsBeforeSwitch` and context approaches threshold again.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common import (
    emit_json,
    format_handoff_one_liner,
    load_config,
    load_config_layers,
    opt_pos_int,
    read_hook_stdin,
    resolve_scratch_dir,
    resolve_thresholds,
)

BUCKET_RANK = {"ok": 0, "warn": 1, "compact": 2, "critical": 3}
COMPACTION_TYPES = {
    "COMPACTION",
    "COMPACT",
    "CONTEXT_COMPACTION",
    "CONTEXT_SUMMARY",
    "CONVERSATION_SUMMARY",
    "HISTORY_COMPACTED",
}
COMPACTION_TEXT_RE = re.compile(
    r"(?:conversation|context|history)\s+(?:was\s+)?compact(?:ed|ion)|compaction\s+summary",
    re.IGNORECASE,
)
USER_REQ_RE = re.compile(r"<user_request>(.*?)</user_request>", re.DOTALL | re.IGNORECASE)
OUTER_REQ_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)


def _read_tail_lines(path: Path, max_bytes: int = 262144) -> List[str]:
    size = path.stat().st_size
    with open(path, "rb") as fp:
        if size > max_bytes:
            fp.seek(size - max_bytes)
            chunk = fp.read()
            nl = chunk.find(b"\n")
            if nl != -1:
                chunk = chunk[nl + 1 :]
        else:
            chunk = fp.read()
    return chunk.decode("utf-8", errors="replace").splitlines()


def _parse_usage_entry(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if "input_tokens" not in obj:
        return None
    uncached = int(obj.get("input_tokens") or 0)
    cached = int(obj.get("cache_read_tokens") or 0)
    output = int(obj.get("output_tokens") or 0)
    total = uncached + cached
    if total <= 0:
        return None
    return {
        "step_index": int(obj.get("step_index") or 0),
        "model": str(obj.get("model") or ""),
        "uncached_tokens": uncached,
        "cached_tokens": cached,
        "total_tokens": total,
        "output_tokens": output,
        "hit_rate": (cached / total * 100.0) if total else 0.0,
    }


def _is_compaction_marker(obj: Dict[str, Any]) -> bool:
    if obj.get("is_compaction") is True or obj.get("compacted") is True:
        return True
    stype = str(obj.get("type") or "").upper()
    if stype in COMPACTION_TYPES or ("COMPACT" in stype and stype != "SYSTEM_MESSAGE"):
        return True
    if stype == "SYSTEM_MESSAGE":
        content = str(obj.get("content") or "")
        if "[agy-context-guard" not in content and COMPACTION_TEXT_RE.search(content):
            return True
    return False


def scan_transcript_usage_and_compactions(
    transcript_path: Path,
    drop_ratio: float = 0.30,
    min_drop_tokens: int = 25000,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[Tuple[int, str]]]:
    """Return (latest_usage, prev_usage, detected_compaction_events).

    Each compaction event is `(step_index, kind)` where `kind` is `"marker"` or `"cliff"`.
    """
    if not transcript_path.is_file():
        return None, None, []

    usages: List[Dict[str, Any]] = []
    markers: List[int] = []

    for window in (262144, 1048576, 4194304):
        lines = _read_tail_lines(transcript_path, max_bytes=window)
        usages = []
        markers = []
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if _is_compaction_marker(obj):
                markers.append(int(obj.get("step_index") or 0))
            u = _parse_usage_entry(obj)
            if u is not None:
                usages.append(u)
        if usages or transcript_path.stat().st_size <= window:
            break

    latest = usages[-1] if len(usages) >= 1 else None
    prev = usages[-2] if len(usages) >= 2 else None

    events: List[Tuple[int, str]] = [(s, "marker") for s in markers]
    for i in range(1, len(usages)):
        prev_u = usages[i - 1]
        curr_u = usages[i]
        prev_tok = prev_u["total_tokens"]
        curr_tok = curr_u["total_tokens"]
        drop = prev_tok - curr_tok
        if prev_tok > 0 and drop >= min_drop_tokens and (drop / prev_tok) >= drop_ratio:
            events.append((curr_u["step_index"], "cliff"))

    # Sort chronologically; marker before cliff at same step_index
    events.sort(key=lambda item: (item[0], 0 if item[1] == "marker" else 1))
    return latest, prev, events


def read_latest_usage(transcript_path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Backward-compatible helper returning (latest_usage, prev_usage)."""
    latest, prev, _events = scan_transcript_usage_and_compactions(transcript_path)
    return latest, prev


def _load_state(state_file: Path) -> Dict[str, Any]:
    try:
        if state_file.is_file():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_state(state_file: Path, data: Dict[str, Any]) -> None:
    try:
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(state_file)
    except OSError:
        pass


def _classify_bucket(total_tokens: int, thresholds: Dict[str, Any]) -> str:
    warn_t = opt_pos_int(thresholds.get("warnTokens"))
    compact_t = opt_pos_int(thresholds.get("compactTokens"))
    crit_t = opt_pos_int(thresholds.get("criticalTokens"))

    if crit_t is not None and total_tokens >= crit_t:
        return "critical"
    if compact_t is not None and total_tokens >= compact_t:
        return "compact"
    if warn_t is not None and total_tokens >= warn_t:
        return "warn"
    return "ok"


def _lowest_active_threshold(thresholds: Dict[str, Any]) -> Optional[int]:
    active = [
        v for v in (
            opt_pos_int(thresholds.get("warnTokens")),
            opt_pos_int(thresholds.get("compactTokens")),
            opt_pos_int(thresholds.get("criticalTokens")),
        )
        if v is not None
    ]
    return min(active) if active else None


def _fmt_k(tokens: int) -> str:
    return "{:.1f}k".format(tokens / 1000.0)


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


def _extract_focus_from_checkpoint(cp_path: Path) -> Tuple[List[str], str]:
    """Parse recent modified files & latest user goal from AUTO_CHECKPOINT.md."""
    if not cp_path.is_file():
        return [], ""
    try:
        text = cp_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], ""

    section = ""
    files: List[str] = []
    goals: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            section = stripped[3:].strip().lower()
            continue
        if section.startswith("files modified"):
            if stripped.startswith("- `") and stripped.endswith("`"):
                p = stripped[3:-1].strip()
                if p and p != "(none)":
                    files.append(Path(p).name)
        elif section.startswith("user requests"):
            m = re.match(r"^\d+\.\s+(.+)$", stripped)
            if m:
                goals.append(m.group(1).strip())

    # Deduplicate preserving order
    dedup_files: List[str] = []
    seen = set()
    for f in files:
        if f not in seen:
            seen.add(f)
            dedup_files.append(f)
    latest_goal = goals[-1] if goals else ""
    return dedup_files[-4:], latest_goal


def _extract_focus_from_transcript(transcript_path: Path) -> Tuple[List[str], str]:
    """Zero-LLM fallback if AUTO_CHECKPOINT.md does not exist yet."""
    if not transcript_path.is_file():
        return [], ""
    files: List[str] = []
    seen = set()
    latest_goal = ""
    try:
        lines = _read_tail_lines(transcript_path, max_bytes=262144)
    except OSError:
        return [], ""

    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        stype = obj.get("type")
        if stype == "USER_INPUT":
            raw = str(obj.get("content") or "")
            m = USER_REQ_RE.search(raw) or OUTER_REQ_RE.search(raw)
            txt = " ".join((m.group(1) if m else raw).split())
            if txt and not txt.startswith("/compact"):
                latest_goal = txt
        elif stype == "PLANNER_RESPONSE":
            for tc in obj.get("tool_calls") or []:
                if tc.get("name") in ("edit_file", "write_file"):
                    args = tc.get("args") or {}
                    p = _unquote_arg(args.get("Path"))
                    if p:
                        name = Path(p).name
                        if name not in seen:
                            seen.add(name)
                            files.append(name)
    return files[-4:], latest_goal


def build_compact_command(scratch_dir: Path, transcript_path: Path) -> str:
    """Build copy-ready `/compact 重点保留 ...，然后继续` command from AUTO_CHECKPOINT.md."""
    cp_path = scratch_dir / "AUTO_CHECKPOINT.md"
    files, goal = _extract_focus_from_checkpoint(cp_path)
    if not files and not goal:
        files, goal = _extract_focus_from_transcript(transcript_path)

    files_part = "、".join(files) if files else "近期修改文件"
    if goal:
        short_goal = goal if len(goal) <= 48 else goal[:45] + "..."
        progress_part = "「{}」的核心进展与未决问题".format(short_goal)
    else:
        progress_part = "核心进展与未决问题"

    return "/compact 重点保留 {}、{}，然后继续".format(files_part, progress_part)


def _update_compaction_state(
    conv_state: Dict[str, Any],
    events: List[Tuple[int, str]],
    latest: Dict[str, Any],
    drop_ratio: float,
    min_drop_tokens: int,
) -> Tuple[int, bool]:
    """Update compactionCount with step_index deduplication.
    Returns (new_compaction_count, compaction_detected_in_this_call).
    """
    compaction_count = int(conv_state.get("compactionCount") or 0)
    counted_steps: List[int] = [int(s) for s in (conv_state.get("countedCompactionSteps") or [])]
    counted_set = set(counted_steps)
    last_counted_step = int(conv_state.get("lastCompactionStep") if conv_state.get("lastCompactionStep") is not None else -1)
    last_counted_kind = str(conv_state.get("lastCompactionKind") or "")

    # Also detect cross-invocation cliff drop if transcript was truncated/rewritten
    prev_state_step = int(conv_state.get("lastStep") if conv_state.get("lastStep") is not None else -1)
    prev_state_total = int(conv_state.get("lastTotalTokens") or 0)
    all_events = list(events)
    if latest["step_index"] > prev_state_step and prev_state_total > 0:
        drop = prev_state_total - latest["total_tokens"]
        if drop >= min_drop_tokens and (drop / prev_state_total) >= drop_ratio:
            all_events.append((latest["step_index"], "cliff"))

    all_events.sort(key=lambda item: (item[0], 0 if item[1] == "marker" else 1))

    detected_new = False
    for ev_step, ev_kind in all_events:
        if ev_step in counted_set:
            continue
        # Merge marker + immediate cliff drop belonging to the same compaction
        if ev_kind == "cliff" and last_counted_kind == "marker" and 0 <= (ev_step - last_counted_step) <= 3:
            counted_steps.append(ev_step)
            counted_set.add(ev_step)
            last_counted_kind = "cliff"
            continue

        compaction_count += 1
        counted_steps.append(ev_step)
        counted_set.add(ev_step)
        last_counted_step = ev_step
        last_counted_kind = ev_kind
        detected_new = True

    conv_state["compactionCount"] = compaction_count
    conv_state["countedCompactionSteps"] = counted_steps[-50:]
    conv_state["lastCompactionStep"] = last_counted_step
    conv_state["lastCompactionKind"] = last_counted_kind
    return compaction_count, detected_new


def main() -> int:
    payload = read_hook_stdin()
    layers = load_config_layers()
    cfg = load_config()
    cache_cfg = cfg.get("cacheDropAlert", {})
    ui_cfg = cfg.get("uiNotice", {})

    transcript_raw = payload.get("transcriptPath")
    if not isinstance(transcript_raw, str) or not transcript_raw.strip():
        emit_json({})
        return 0

    transcript_path = Path(transcript_raw)
    base_t = cfg.get("thresholds", {})
    drop_ratio = float(base_t.get("compactionDetectDropRatio", 0.30))
    min_drop_tokens = int(base_t.get("compactionDetectMinDropTokens", 25000))

    latest, prev, compaction_events = scan_transcript_usage_and_compactions(
        transcript_path,
        drop_ratio=drop_ratio,
        min_drop_tokens=min_drop_tokens,
    )
    if latest is None:
        emit_json({})
        return 0

    model = latest.get("model") or ""
    thresholds = resolve_thresholds(model, layers=layers)

    # Re-check compaction detection if model-specific drop params were overridden
    eff_drop_ratio = float(thresholds.get("compactionDetectDropRatio", drop_ratio))
    eff_min_drop = int(thresholds.get("compactionDetectMinDropTokens", min_drop_tokens))
    if eff_drop_ratio != drop_ratio or eff_min_drop != min_drop_tokens:
        latest, prev, compaction_events = scan_transcript_usage_and_compactions(
            transcript_path,
            drop_ratio=eff_drop_ratio,
            min_drop_tokens=eff_min_drop,
        )
        if latest is None:
            emit_json({})
            return 0

    total = latest["total_tokens"]
    hit_rate = latest["hit_rate"]
    step_index = latest["step_index"]
    invocation_num = int(payload.get("invocationNum") or 0)

    conv_id = str(payload.get("conversationId") or "default")
    scratch_dir = resolve_scratch_dir(payload)
    state_file = scratch_dir / ".context_guard_state.json"
    all_state = _load_state(state_file)
    conv_state = dict(all_state.get(conv_id) or {})

    prev_bucket = str(conv_state.get("lastBucket") or "ok")
    last_cache_alert_step = int(conv_state.get("lastCacheAlertStep") or -1)

    compaction_count, compaction_detected = _update_compaction_state(
        conv_state, compaction_events, latest, eff_drop_ratio, eff_min_drop
    )

    compact_t = opt_pos_int(thresholds.get("compactTokens"))
    crit_t = opt_pos_int(thresholds.get("criticalTokens"))
    lowest_t = _lowest_active_threshold(thresholds)
    reset_ratio = float(thresholds.get("resetRatio", 0.75))
    hard_stop_at_critical = bool(thresholds.get("hardStopAtCritical", False))
    max_compactions = max(1, int(thresholds.get("maxCompactionsBeforeSwitch", 3)))

    bucket = _classify_bucket(total, thresholds)

    # Reset bucket after compaction or when context drops below lowest_t * reset_ratio
    state_dirty = compaction_detected
    if (compaction_detected or (lowest_t is not None and total < int(lowest_t * reset_ratio))) and prev_bucket != "ok":
        prev_bucket = "ok"
        conv_state["lastBucket"] = "ok"
        state_dirty = True

    if step_index > int(conv_state.get("lastStep") if conv_state.get("lastStep") is not None else -1):
        conv_state["lastStep"] = step_index
        conv_state["lastTotalTokens"] = total
        conv_state["lastHitRate"] = round(hit_rate, 1)
        state_dirty = True

    escalating = BUCKET_RANK.get(bucket, 0) > BUCKET_RANK.get(prev_bucket, 0)
    allow_now = (invocation_num == 0) or (bucket == "critical")

    cache_dropped = (
        bool(cache_cfg.get("enabled", True))
        and prev is not None
        and prev["total_tokens"] >= int(cache_cfg.get("minPrevTokens", 20000))
        and hit_rate < float(cache_cfg.get("dropBelowPercent", 30.0))
        and step_index > last_cache_alert_step
        and not compaction_detected
    )

    if escalating and allow_now:
        conv_state["lastBucket"] = bucket
        if cache_dropped:
            conv_state["lastCacheAlertStep"] = step_index
        all_state[conv_id] = conv_state
        _save_state(state_file, all_state)

        cache_note = "（检测到前缀缓存跌落/TTL过期）" if cache_dropped else ""
        handoff_path = scratch_dir / "HANDOFF.md"
        handoff_pack_path = scratch_dir / "HANDOFF_PACK.md"
        auto_cp_path = scratch_dir / "AUTO_CHECKPOINT.md"
        cg_script = Path(__file__).resolve().parent / "cg_config.py"

        if bucket == "critical" and hard_stop_at_critical:
            emit_json({
                "injectSteps": [
                    {
                        "errorMessage": {
                            "userMessage": (
                                "[agy-context-guard] 上下文已达 {} tokens（超过临界阈值 {}，"
                                "hardStopAtCritical=true 已拦截本次调用，已完成 {}/{} 次压缩）。"
                                "自动断点快照位于 {}，请先执行 /compact 或开新线程。"
                            ).format(
                                _fmt_k(total),
                                _fmt_k(crit_t or total),
                                compaction_count,
                                max_compactions,
                                str(auto_cp_path),
                            )
                        }
                    }
                ],
                "terminationBehavior": "terminate",
            })
            return 0

        if bucket == "warn":
            target_label = _fmt_k(compact_t) if compact_t else _fmt_k(crit_t or total)
            user_md = (
                "**[Context Guard | WARN]** 当前上下文 `{total}` tokens "
                "(缓存命中 `{hit:.1f}%`{cache_note}，压缩阈值 `{target}`) — "
                "建议后续大范围检索交由 subagent，避免主会话继续膨胀。"
            ).format(total=_fmt_k(total), hit=hit_rate, cache_note=cache_note, target=target_label)
            model_msg = (
                "[agy-context-guard: WARN] Exact context is {total} tokens "
                "(cache hit {hit:.1f}%, compact threshold {target}). "
                "Keep tool outputs lean, use StartLine/EndLine on large files, and delegate broad exploration to subagents. "
                "Do NOT write HANDOFF.md mid-session."
            ).format(total=_fmt_k(total), hit=hit_rate, target=target_label)
        elif compaction_count < max_compactions:
            # Stage 2: First 3 compactions -> recommend native /compact with copy-ready prompt; NEVER ask for HANDOFF.md.
            next_compaction_idx = compaction_count + 1
            compact_cmd = build_compact_command(scratch_dir, transcript_path)
            threshold_val = crit_t if (bucket == "critical" and crit_t) else (compact_t or total)
            tag = "CRITICAL" if bucket == "critical" else "COMPACT RECOMMENDED"
            user_md = (
                "**[Context Guard | {tag} | 第 {idx}/{max_c} 次压缩]** 当前上下文 `{total}` tokens "
                "(缓存命中 `{hit:.1f}%`{cache_note}，阈值 `{thresh}`)。\n"
                "建议完成当前步骤后执行原生压缩（可直接复制）：\n"
                "`{cmd}`"
            ).format(
                tag=tag,
                idx=next_compaction_idx,
                max_c=max_compactions,
                total=_fmt_k(total),
                hit=hit_rate,
                cache_note=cache_note,
                thresh=_fmt_k(threshold_val),
                cmd=compact_cmd,
            )
            model_msg = (
                "[agy-context-guard: {tag} (compaction {idx}/{max_c})] Exact context is {total} tokens "
                "(threshold {thresh}, cache hit {hit:.1f}%). Finish the current atomic step cleanly, "
                "do NOT write HANDOFF.md (session is append-only), and at the end of your reply remind the user "
                "to run: `{cmd}`"
            ).format(
                tag=tag,
                idx=next_compaction_idx,
                max_c=max_compactions,
                total=_fmt_k(total),
                thresh=_fmt_k(threshold_val),
                hit=hit_rate,
                cmd=compact_cmd,
            )
        else:
            # Stage 3: >= 3 compactions completed -> STOP recommending /compact, switch to new thread + HANDOFF_PACK.md
            threshold_val = crit_t if (bucket == "critical" and crit_t) else (compact_t or total)
            one_liner = format_handoff_one_liner(handoff_pack_path)
            user_md = (
                "**[Context Guard | SWITCH THREAD | 已完成 {cnt}/{max_c} 次压缩]** 当前上下文 `{total}` tokens "
                "(缓存命中 `{hit:.1f}%`{cache_note}，阈值 `{thresh}`)。\n"
                "本线程已完成 `{cnt}` 次 `/compact`，**不再建议继续压缩**，建议开新线程续跑。"
                "模型将生成校验交接包 `{pack}` 并提供一键续接 Prompt。"
            ).format(
                cnt=compaction_count,
                max_c=max_compactions,
                total=_fmt_k(total),
                hit=hit_rate,
                cache_note=cache_note,
                thresh=_fmt_k(threshold_val),
                pack=str(handoff_pack_path),
            )
            model_msg = (
                "[agy-context-guard: SWITCH THREAD RECOMMENDED ({cnt}/{max_c} compactions completed)] "
                "Exact context is {total} tokens (threshold {thresh}, cache hit {hit:.1f}%). "
                "STOP recommending further /compact; advise the user to open a fresh thread.\n"
                "Before finishing this turn, produce a verified handoff pack:\n"
                "1. Write `{handoff}` using this exact 5-section schema:\n"
                "   - `## Goal`\n"
                "   - `## Verified Facts` (every claim must include an evidence anchor such as `file:line` or command exit code)\n"
                "   - `## Open Hypotheses`\n"
                "   - `## Failed Approaches`\n"
                "   - `## Next Atomic Steps`\n"
                "2. Run `{py} {cg} handoff-pack --transcript {transcript} --handoff {handoff} --output {pack}` "
                "to cross-check file paths against git/workspace and generate `{pack}`.\n"
                "3. End your reply with this exact copy-ready prompt for the new thread:\n"
                "{one_liner}"
            ).format(
                cnt=compaction_count,
                max_c=max_compactions,
                total=_fmt_k(total),
                thresh=_fmt_k(threshold_val),
                hit=hit_rate,
                handoff=str(handoff_path),
                py="python" if sys.platform == "win32" else "python3",
                cg=str(cg_script),
                transcript=str(transcript_path),
                pack=str(handoff_pack_path),
                one_liner=one_liner,
            )

        step_body: Dict[str, Any] = {"systemMessage": model_msg}
        if ui_cfg.get("showMarkdownBanner", True):
            step_body["metadata"] = {"user_markdown": user_md}

        emit_json({"injectSteps": [{"systemMessage": step_body}]})
        return 0

    if cache_dropped and invocation_num == 0 and ui_cfg.get("showMarkdownBanner", True):
        conv_state["lastCacheAlertStep"] = step_index
        conv_state["lastHitRate"] = round(hit_rate, 1)
        all_state[conv_id] = conv_state
        _save_state(state_file, all_state)

        user_md = (
            "**[Context Guard | CACHE DROP]** 上一轮上下文 `{total}` tokens 缓存命中骤降至 `{hit:.1f}%` "
            "(前一轮 `{prev_total}` tokens，命中 `{prev_hit:.1f}%`) — 可能是缓存 TTL 过期或前缀变更。"
        ).format(
            total=_fmt_k(total),
            hit=hit_rate,
            prev_total=_fmt_k(prev["total_tokens"]),
            prev_hit=prev["hit_rate"],
        )
        emit_json({
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": user_md},
                    }
                }
            ]
        })
        return 0

    if state_dirty:
        all_state[conv_id] = conv_state
        _save_state(state_file, all_state)

    emit_json({})
    return 0


if __name__ == "__main__":
    sys.exit(main())
