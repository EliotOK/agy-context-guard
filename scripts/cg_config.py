#!/usr/bin/env python3
"""CLI helper to configure agy-context-guard, inspect transcripts, generate checkpoints,
validate/build HANDOFF_PACK.md, and sync installations across agy CLI & T3 Code.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict

from auto_checkpoint import build_checkpoint_markdown
from common import (
    PLUGIN_ROOT,
    USER_CONFIG_PATH,
    deep_merge,
    load_config,
    load_config_layers,
    opt_pos_int,
    resolve_thresholds,
)
from context_monitor import read_latest_usage
from handoff_pack import generate_handoff_pack

T3_AGY_PROVIDERS_ROOT = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"
PLUGIN_DIR_NAME = "agy-context-guard"


def _fmt_opt_int(val: Any) -> str:
    n = opt_pos_int(val)
    return "{:,}".format(n) if n is not None else "disabled"


def cmd_show(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.model:
        resolved = resolve_thresholds(args.model, layers=load_config_layers())
        print(json.dumps({"model": args.model, "effectiveThresholds": resolved}, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
    print("\nUser override file: {}".format(USER_CONFIG_PATH))
    return 0


def cmd_set_thresholds(args: argparse.Namespace) -> int:
    existing: Dict[str, Any] = {}
    if USER_CONFIG_PATH.is_file():
        try:
            existing = json.loads(USER_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    updates: Dict[str, Any] = {}
    if args.warn is not None:
        updates["warnTokens"] = None if args.warn <= 0 else args.warn
    if args.compact is not None:
        updates["compactTokens"] = None if args.compact <= 0 else args.compact
    if args.critical is not None:
        updates["criticalTokens"] = None if args.critical <= 0 else args.critical
    if args.reset_ratio is not None:
        updates["resetRatio"] = args.reset_ratio
    if args.max_compactions is not None:
        updates["maxCompactionsBeforeSwitch"] = max(1, args.max_compactions)
    if args.hard_stop is not None:
        updates["hardStopAtCritical"] = args.hard_stop

    if not updates:
        sys.stderr.write("Provide at least one threshold flag\n")
        return 1

    if args.model:
        patch: Dict[str, Any] = {"modelThresholds": {args.model: updates}}
    else:
        patch = {"thresholds": updates}

    merged = deep_merge(existing, patch)
    USER_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_CONFIG_PATH.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Updated {}".format(USER_CONFIG_PATH))
    if args.model:
        print(json.dumps(resolve_thresholds(args.model), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(load_config().get("thresholds", {}), indent=2, ensure_ascii=False))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    path = Path(args.transcript).expanduser()
    latest, prev = read_latest_usage(path)
    if latest is None:
        print("No token usage entries found in {}".format(path))
        return 1
    model = latest.get("model") or ""
    t = resolve_thresholds(model)
    print("Transcript: {}".format(path))
    print("Step:       {}".format(latest["step_index"]))
    print("Model:      {}".format(model or "unknown"))
    print("Total ctx:  {:,} tokens (uncached {:,} + cached {:,})".format(
        latest["total_tokens"], latest["uncached_tokens"], latest["cached_tokens"]
    ))
    print("Cache hit:  {:.1f}%".format(latest["hit_rate"]))
    print("Thresholds: warn={} | compact={} | critical={} | maxCompactions={} | hardStop={}".format(
        _fmt_opt_int(t.get("warnTokens")),
        _fmt_opt_int(t.get("compactTokens")),
        _fmt_opt_int(t.get("criticalTokens")),
        int(t.get("maxCompactionsBeforeSwitch", 3)),
        bool(t.get("hardStopAtCritical", False)),
    ))
    if prev:
        delta = latest["total_tokens"] - prev["total_tokens"]
        print("Last delta: {:+,} tokens (prev cache hit {:.1f}%)".format(delta, prev["hit_rate"]))
    return 0


def cmd_checkpoint(args: argparse.Namespace) -> int:
    path = Path(args.transcript).expanduser()
    conv_id = path.parent.parent.parent.name if path.parent.name == "logs" else "manual"
    cwd = Path(args.cwd).expanduser() if args.cwd else Path(os.getcwd())
    res = build_checkpoint_markdown(path, conv_id, cwd=cwd)
    if not res.get("ok"):
        sys.stderr.write("Could not parse transcript: {}\n".format(path))
        return 1
    print(res["markdown"])
    return 0


def cmd_handoff_pack(args: argparse.Namespace) -> int:
    handoff_path = Path(args.handoff).expanduser() if args.handoff else None
    transcript_path = Path(args.transcript).expanduser() if args.transcript else None
    cwd = Path(args.cwd).expanduser() if args.cwd else Path(os.getcwd())

    if args.output:
        output_path = Path(args.output).expanduser()
    elif handoff_path is not None:
        output_path = handoff_path.parent / "HANDOFF_PACK.md"
    else:
        output_path = cwd / "HANDOFF_PACK.md"

    result = generate_handoff_pack(
        handoff_path=handoff_path,
        output_path=output_path,
        transcript_path=transcript_path,
        cwd=cwd,
    )

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    pc = result["path_check"]
    sc = result["schema_check"]
    print("Generated handoff pack: {}".format(result["output_path"]))
    print("Schema check: {}".format("PASS" if sc["ok"] else "WARN (missing: {})".format(", ".join(sc["missing"]))))
    print("Paths verified: {}/{} | missing: {} | omitted git files: {}".format(
        len(pc["verified_existing"]),
        pc["referenced_count"],
        len(pc["missing_or_hallucinated"]),
        len(pc["omitted_git_files"]),
    ))
    if pc["missing_or_hallucinated"]:
        print("  Missing/suspected hallucinated: {}".format(", ".join(pc["missing_or_hallucinated"])))
    if pc["omitted_git_files"]:
        print("  Omitted git modified files: {}".format(", ".join(pc["omitted_git_files"])))
    print("\n--- Copy-ready prompt for new thread ---")
    print(result["one_liner"])
    return 0


def _copy_plugin_dir(src: Path, dst: Path) -> None:
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns(
        ".git", ".gitignore", "bench", "docs", "assets",
        "__pycache__", "*.pyc", ".DS_Store",
    )
    shutil.copytree(src, dst, ignore=ignore)


def _ensure_t3_plugin_enabled(cfg_dir: Path) -> None:
    """Register & enable agy-context-guard inside a T3 Code provider config dir."""
    cfg_file = cfg_dir / "config.json"
    if cfg_file.is_file():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        plugins = data.get("plugins")
        if not isinstance(plugins, dict):
            plugins = {}
            data["plugins"] = plugins
        entry = plugins.get(PLUGIN_DIR_NAME)
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            plugins[PLUGIN_DIR_NAME] = {"enabled": True}
            mode = cfg_file.stat().st_mode & 0o777
            cfg_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            try:
                cfg_file.chmod(mode)
            except Exception:
                pass

    src_manifest = Path.home() / ".gemini" / "config" / "import_manifest.json"
    if src_manifest.is_file():
        try:
            src_data = json.loads(src_manifest.read_text(encoding="utf-8"))
            src_entries = [
                e for e in (src_data.get("imports") or [])
                if isinstance(e, dict) and e.get("name") == PLUGIN_DIR_NAME
            ]
        except Exception:
            src_entries = []
        if src_entries:
            dst_manifest = cfg_dir / "import_manifest.json"
            dst_data = {"imports": []}
            if dst_manifest.is_file():
                try:
                    loaded = json.loads(dst_manifest.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("imports"), list):
                        dst_data = loaded
                except Exception:
                    pass
            kept = [
                e for e in dst_data["imports"]
                if not (isinstance(e, dict) and e.get("name") == PLUGIN_DIR_NAME)
            ]
            kept.append(src_entries[-1])
            dst_data["imports"] = kept
            dst_manifest.write_text(json.dumps(dst_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _probe_python(candidate: str) -> bool:
    """Return True if `candidate` launches a real Python 3.9+ interpreter (not a Store stub)."""
    if not candidate:
        return False
    resolved = shutil.which(candidate)
    if not resolved and not Path(candidate).is_file():
        return False
    try:
        proc = subprocess.run(
            [resolved or candidate, "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)"],
            capture_output=True,
            timeout=5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _resolve_hook_python() -> str:
    """Pick the most portable working Python 3.9+ command for installed hooks.json."""
    preferred = ("python", "python3") if os.name == "nt" else ("python3", "python")
    for name in preferred:
        if _probe_python(name):
            return name
    exe = sys.executable or preferred[0]
    if " " in exe and not (exe.startswith('"') and exe.endswith('"')):
        return '"{}"'.format(exe)
    return exe


def _patch_staged_hooks_python(hooks_path: Path, py_cmd: str) -> int:
    """Rewrite `python3 ./scripts/...` or `python ./scripts/...` in staged hooks.json."""
    if not hooks_path.is_file():
        return 0
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return 0

    changed = 0

    def _rewrite_handler(handler: Any) -> None:
        nonlocal changed
        if not isinstance(handler, dict):
            return
        cmd = handler.get("command")
        if not isinstance(cmd, str):
            return
        for prefix in ("python3 ", "python "):
            if cmd.startswith(prefix) and "./scripts/" in cmd:
                new_cmd = "{} {}".format(py_cmd, cmd[len(prefix) :].lstrip())
                if new_cmd != cmd:
                    handler["command"] = new_cmd
                    changed += 1
                break

    for spec in data.values():
        if not isinstance(spec, dict):
            continue
        for event, entries in spec.items():
            if event == "enabled" or not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if isinstance(entry.get("hooks"), list):
                    for h in entry["hooks"]:
                        _rewrite_handler(h)
                else:
                    _rewrite_handler(entry)

    if changed:
        hooks_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


def cmd_sync(args: argparse.Namespace) -> int:
    """Validate and install clean plugin bundle to agy CLI (~/.gemini) and T3 Code isolated gemini-dirs."""
    agy_exe = shutil.which("agy") or "agy"
    hook_py = _resolve_hook_python()
    with tempfile.TemporaryDirectory(prefix="agy_cg_stage_") as stage_tmp:
        staged = Path(stage_tmp) / PLUGIN_DIR_NAME
        _copy_plugin_dir(PLUGIN_ROOT, staged)
        patched = _patch_staged_hooks_python(staged / "hooks.json", hook_py)
        if patched:
            print("Configured {} hook command(s) to use `{}`".format(patched, hook_py))

        r1 = subprocess.run([agy_exe, "plugin", "validate", str(staged), "--strict"])
        if r1.returncode != 0:
            return r1.returncode
        r2 = subprocess.run([agy_exe, "plugin", "install", str(staged)])
        if r2.returncode != 0:
            return r2.returncode

        if not args.skip_t3 and T3_AGY_PROVIDERS_ROOT.is_dir():
            synced = 0
            for provider_dir in sorted(T3_AGY_PROVIDERS_ROOT.iterdir()):
                cfg_dir = provider_dir / "config"
                if not cfg_dir.is_dir():
                    continue
                target = cfg_dir / "plugins" / PLUGIN_DIR_NAME
                _copy_plugin_dir(staged, target)
                _ensure_t3_plugin_enabled(cfg_dir)
                print("Synced & enabled in T3 Code provider dir: {}".format(target))
                synced += 1
            if synced == 0:
                print("No T3 Code antigravity provider directories found under {}".format(T3_AGY_PROVIDERS_ROOT))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="cg_config.py", description="Configure agy-context-guard")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show", help="Print effective merged configuration")
    p_show.add_argument("--model", help="Show resolved thresholds for a specific model name")
    p_show.set_defaults(func=cmd_show)

    p_set = sub.add_parser("set-thresholds", help="Update user threshold overrides (use 0 to disable a tier)")
    p_set.add_argument("--model", help="Model pattern override (e.g. gemini-4-neon)")
    p_set.add_argument("--warn", type=int)
    p_set.add_argument("--compact", type=int)
    p_set.add_argument("--critical", type=int)
    p_set.add_argument("--reset-ratio", type=float)
    p_set.add_argument("--max-compactions", type=int)
    group = p_set.add_mutually_exclusive_group()
    group.add_argument("--hard-stop", dest="hard_stop", action="store_true", default=None)
    group.add_argument("--no-hard-stop", dest="hard_stop", action="store_false", default=None)
    p_set.set_defaults(func=cmd_set_thresholds)

    p_status = sub.add_parser("status", help="Inspect exact token/cache stats from a transcript.jsonl")
    p_status.add_argument("transcript", help="Path to transcript.jsonl")
    p_status.set_defaults(func=cmd_status)

    p_cp = sub.add_parser("checkpoint", help="Generate zero-LLM-cost checkpoint markdown from a transcript.jsonl")
    p_cp.add_argument("transcript", help="Path to transcript.jsonl")
    p_cp.add_argument("--cwd", help="Workspace directory for git snapshot")
    p_cp.set_defaults(func=cmd_checkpoint)

    p_pack = sub.add_parser("handoff-pack", help="Cross-check HANDOFF.md and build HANDOFF_PACK.md")
    p_pack.add_argument("--handoff", help="Path to HANDOFF.md")
    p_pack.add_argument("--transcript", help="Path to transcript.jsonl")
    p_pack.add_argument("--output", help="Output path for HANDOFF_PACK.md")
    p_pack.add_argument("--cwd", help="Workspace directory for git & relative path resolution")
    p_pack.add_argument("--json", action="store_true", help="Print JSON summary")
    p_pack.set_defaults(func=cmd_handoff_pack)

    p_sync = sub.add_parser("sync", help="Validate and sync plugin to ~/.gemini and T3 Code")
    p_sync.add_argument("--skip-t3", action="store_true", help="Only install into ~/.gemini/config/plugins/")
    p_sync.set_defaults(func=cmd_sync)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
