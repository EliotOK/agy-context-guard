#!/usr/bin/env python3
"""Shared utilities for agy-context-guard hooks (Python 3.9+ stdlib only)."""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PLUGIN_ROOT / "config.json"
USER_CONFIG_PATH = Path.home() / ".gemini" / "config" / "context-guard.json"


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _load_json_file(path: Path) -> Dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def load_config_layers() -> List[Dict[str, Any]]:
    """Return raw config layers in ascending precedence order:
    [default_config, plugin_data_config, user_config, env_override_config].
    """
    layers: List[Dict[str, Any]] = [_load_json_file(DEFAULT_CONFIG_PATH)]

    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        layers.append(_load_json_file(Path(plugin_data) / "config.json"))

    layers.append(_load_json_file(USER_CONFIG_PATH))

    env_path = os.environ.get("AGY_CONTEXT_GUARD_CONFIG", "").strip()
    if env_path:
        layers.append(_load_json_file(Path(env_path).expanduser()))

    return layers


def load_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    for layer in load_config_layers():
        if layer:
            cfg = deep_merge(cfg, layer)
    return cfg


def opt_pos_int(val: Any) -> Optional[int]:
    """Return a positive integer or None when disabled (None / <= 0)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        n = int(val)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _match_model_override(model: str, model_thresholds: Any) -> Dict[str, Any]:
    if not model or not isinstance(model_thresholds, dict):
        return {}
    norm = model.strip().lower()
    if not norm:
        return {}

    best_key = ""
    best_val: Dict[str, Any] = {}
    for key, val in model_thresholds.items():
        if not isinstance(key, str) or not isinstance(val, dict):
            continue
        k = key.strip().lower()
        if not k:
            continue
        if norm == k or norm.startswith(k) or k in norm:
            if len(k) > len(best_key):
                best_key = k
                best_val = val
    return best_val


def resolve_thresholds(model: str = "", layers: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Resolve effective thresholds for `model` with deterministic precedence:
    1. Plugin default `thresholds`
    2. Plugin default `modelThresholds` matching `model`
    3. Each override layer's `thresholds`, then that layer's matching `modelThresholds`
    """
    if layers is None:
        layers = load_config_layers()

    effective: Dict[str, Any] = {}
    for layer in layers:
        if not isinstance(layer, dict) or not layer:
            continue
        base_t = layer.get("thresholds")
        if isinstance(base_t, dict):
            effective = deep_merge(effective, base_t)
        model_ov = _match_model_override(model, layer.get("modelThresholds"))
        if model_ov:
            effective = deep_merge(effective, model_ov)
    return effective


def read_hook_stdin() -> Dict[str, Any]:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def emit_json(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def format_handoff_one_liner(pack_path: Path | str) -> str:
    return (
        "请先阅读交接包 {}（含已改文件、git 状态、已验证结论、已排除死路及原 transcript/日志回查指针），"
        "核对当前代码状态后直接从「Next Steps」继续。"
    ).format(str(pack_path))


def resolve_scratch_dir(payload: Dict[str, Any], subdir: Optional[str] = None) -> Path:
    artifact_dir = payload.get("artifactDirectoryPath")
    candidates = []
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        candidates.append(Path(artifact_dir) / "scratch")

    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        candidates.append(Path(plugin_data) / "scratch")

    candidates.append(Path(tempfile.gettempdir()) / "agy-context-guard")

    for base in candidates:
        target = base / subdir if subdir else base
        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            continue

    fallback = Path(tempfile.gettempdir()) / "agy-context-guard"
    if subdir:
        fallback = fallback / subdir
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback
