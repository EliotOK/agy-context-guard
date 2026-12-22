#!/usr/bin/env python3
"""Cross-check HANDOFF.md against workspace/git and generate verified HANDOFF_PACK.md."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from auto_checkpoint import build_checkpoint_data, render_checkpoint_markdown
from common import format_handoff_one_liner

REQUIRED_SECTIONS = [
    ("Goal", ("goal",)),
    ("Verified Facts", ("verified facts",)),
    ("Open Hypotheses", ("open hypotheses",)),
    ("Failed Approaches", ("failed approaches",)),
    ("Next Atomic Steps", ("next atomic steps", "next steps")),
]

KNOWN_FILE_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".swift", ".c", ".cc", ".cpp", ".h", ".hpp",
    ".rb", ".php", ".sh", ".zsh", ".bash", ".sql", ".proto",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".md", ".txt", ".csv", ".html", ".css", ".scss", ".xml", ".log",
    ".lock", ".dockerfile",
}

MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
BACKTICK_RE = re.compile(r"`([^`\n]{2,300})`")
HEADING_RE = re.compile(r"^#{1,4}\s+(.+?)\s*$")
ANCHOR_SUFFIX_RE = re.compile(r"(?:#L\d+(?:-L?\d+)?|:\d+(?:[:-]\d+)?)$")


def _clean_path_candidate(raw: str) -> Optional[str]:
    s = raw.strip().strip("'\"<>()[]")
    if not s:
        return None
    if s.startswith("file://"):
        s = s[len("file://") :]
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", s):
            s = s[1:]
    if any(s.startswith(pfx) for pfx in ("http://", "https://", "mailto:", "conversation://", "#")):
        return None
    if any(bad in s for bad in (" ", "\t", "&&", "||", "|", ";", "$(", "*", "?", "<", ">", "...")):
        return None

    # Strip trailing :line or #L12-L34
    s = ANCHOR_SUFFIX_RE.sub("", s).rstrip(".,;:")
    if not s:
        return None

    # Exclude slash-commands like /compact, /plan, /handoff (single segment starting with / and no extension)
    if s.startswith("/") and s.count("/") == 1 and "." not in s[1:]:
        return None

    # Exclude CLI flags or pure numbers/versions
    if s.startswith("-") or re.fullmatch(r"[\d.]+", s):
        return None

    p = Path(s)
    ext = p.suffix.lower()
    has_slash = ("/" in s) or ("\\" in s)
    if not has_slash and ext not in KNOWN_FILE_EXTS:
        return None
    if has_slash and not ext and not s.startswith(("/", "./", "../", ".\\", "..\\")) and not re.match(r"^[A-Za-z]:[\\/]", s):
        # Avoid false positives like "WARN/CRITICAL" or "0/3" or "a/b"
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", s) and not any(ch in s for ch in (".", "_")):
            return None
        if re.search(r"^\d+/\d+$", s):
            return None

    return s


def extract_referenced_paths(markdown_text: str) -> List[str]:
    """Extract likely file path references from HANDOFF.md markdown."""
    found: List[str] = []
    seen: Set[str] = set()

    def _add(raw: str) -> None:
        cleaned = _clean_path_candidate(raw)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    in_fence = False
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        for m in MD_LINK_RE.finditer(line):
            _add(m.group(1))
        for m in BACKTICK_RE.finditer(line):
            _add(m.group(1))

    return found


def check_handoff_schema(markdown_text: str) -> Dict[str, Any]:
    """Verify presence of required 5 semantic sections in HANDOFF.md."""
    headings: List[str] = []
    for line in markdown_text.splitlines():
        m = HEADING_RE.match(line.strip())
        if m:
            headings.append(m.group(1).strip().lower())

    present: List[str] = []
    missing: List[str] = []
    for canonical, aliases in REQUIRED_SECTIONS:
        matched = any(any(alias in h for alias in aliases) for h in headings)
        if matched:
            present.append(canonical)
        else:
            missing.append(canonical)

    return {"present": present, "missing": missing, "ok": len(missing) == 0}


def verify_handoff_paths(
    markdown_text: str,
    cwd: Path,
    git_info: Dict[str, Any],
    transcript_edited_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Cross-check file paths in HANDOFF.md against filesystem & git status."""
    candidates = extract_referenced_paths(markdown_text)
    repo_root = Path(git_info["repo_root"]) if git_info.get("is_repo") and git_info.get("repo_root") else None

    verified_existing: List[str] = []
    missing_paths: List[str] = []
    verified_resolved: Set[Path] = set()

    for cand in candidates:
        p = Path(cand)
        resolved: Optional[Path] = None
        if p.is_absolute():
            if p.exists():
                resolved = p.resolve()
        else:
            for base in (cwd, repo_root):
                if base is None:
                    continue
                probe = base / p
                if probe.exists():
                    resolved = probe.resolve()
                    break

        if resolved is not None:
            verified_existing.append(cand)
            verified_resolved.add(resolved)
        else:
            missing_paths.append(cand)

    # Check git status files omitted from HANDOFF.md
    omitted_git_files: List[str] = []
    if repo_root is not None:
        for rel in git_info.get("status_paths") or []:
            abs_p = (repo_root / rel).resolve()
            if abs_p not in verified_resolved and rel not in markdown_text:
                omitted_git_files.append(rel)

    # Check transcript-edited files omitted from HANDOFF.md
    omitted_transcript_edits: List[str] = []
    for raw_edit in transcript_edited_files or []:
        ep = Path(raw_edit)
        try:
            abs_e = ep.resolve() if ep.is_absolute() else (cwd / ep).resolve()
        except OSError:
            abs_e = ep
        if abs_e not in verified_resolved and raw_edit not in markdown_text:
            # Avoid duplicating entries already listed in omitted_git_files
            rel_match = False
            if repo_root is not None:
                try:
                    rel_e = abs_e.relative_to(repo_root.resolve()).as_posix()
                    if rel_e in omitted_git_files:
                        rel_match = True
                except ValueError:
                    pass
            if not rel_match:
                omitted_transcript_edits.append(raw_edit)

    return {
        "referenced_count": len(candidates),
        "verified_existing": verified_existing,
        "missing_or_hallucinated": missing_paths,
        "omitted_git_files": omitted_git_files,
        "omitted_transcript_edits": omitted_transcript_edits,
    }


def generate_handoff_pack(
    handoff_path: Optional[Path],
    output_path: Path,
    transcript_path: Optional[Path] = None,
    cwd: Optional[Path] = None,
    conversation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate HANDOFF.md, merge factual layer + pointers, and write HANDOFF_PACK.md."""
    eff_cwd = (cwd or Path(os.getcwd())).resolve()
    scratch_dir = output_path.parent
    if conversation_id is None:
        if transcript_path is not None and transcript_path.parent.name == "logs":
            conversation_id = transcript_path.parent.parent.parent.name
        else:
            conversation_id = "manual"

    factual = build_checkpoint_data(
        transcript_path=transcript_path,
        conversation_id=conversation_id,
        cwd=eff_cwd,
        scratch_dir=scratch_dir,
    )

    handoff_text = ""
    handoff_exists = False
    if handoff_path is not None and handoff_path.is_file():
        handoff_exists = True
        handoff_text = handoff_path.read_text(encoding="utf-8", errors="replace").strip()

    schema_check = check_handoff_schema(handoff_text) if handoff_exists else {
        "present": [],
        "missing": [c for c, _ in REQUIRED_SECTIONS],
        "ok": False,
    }
    path_check = verify_handoff_paths(
        markdown_text=handoff_text,
        cwd=eff_cwd,
        git_info=factual.get("git") or {},
        transcript_edited_files=factual.get("edited_files") or [],
    ) if handoff_exists else {
        "referenced_count": 0,
        "verified_existing": [],
        "missing_or_hallucinated": [],
        "omitted_git_files": list((factual.get("git") or {}).get("status_paths") or []),
        "omitted_transcript_edits": list(factual.get("edited_files") or []),
    }

    output_abs = output_path.resolve()
    one_liner = format_handoff_one_liner(output_abs)

    lines: List[str] = [
        "# Verified Session Handoff Pack",
        "",
        "- **Generated**: `{}`".format(time.strftime("%Y-%m-%d %H:%M:%S")),
        "- **Workspace**: `{}`".format(str(eff_cwd)),
        "- **Source Handoff**: `{}`".format(str(handoff_path.resolve()) if handoff_exists and handoff_path else "(not provided)"),
        "",
        "## 1. Automated Cross-Check Report",
        "",
        "- **Schema Check**: {}".format(
            "PASS (all 5 required sections present)"
            if schema_check["ok"]
            else "WARN — missing sections: {}".format(", ".join(schema_check["missing"]))
        ),
        "- **Referenced Paths Verified**: `{}` existing / `{}` total".format(
            len(path_check["verified_existing"]),
            path_check["referenced_count"],
        ),
    ]

    if path_check["missing_or_hallucinated"]:
        lines.append("- **WARNING — Missing / Suspected Hallucinated Paths**:")
        for mp in path_check["missing_or_hallucinated"]:
            lines.append("  - `{}` (not found on disk)".format(mp))
    else:
        lines.append("- **Missing / Suspected Hallucinated Paths**: none")

    if path_check["omitted_git_files"]:
        lines.append("- **WARNING — Git Modified Files Omitted From HANDOFF.md**:")
        for gp in path_check["omitted_git_files"]:
            lines.append("  - `{}`".format(gp))
    else:
        lines.append("- **Git Modified Files Omitted From HANDOFF.md**: none")

    if path_check["omitted_transcript_edits"]:
        lines.append("- **NOTE — Transcript Edited Files Not Mentioned in HANDOFF.md**:")
        for ep in path_check["omitted_transcript_edits"]:
            lines.append("  - `{}`".format(ep))

    lines.extend(["", "---", "", "## 2. Semantic Handoff (`HANDOFF.md`)", ""])
    if handoff_exists and handoff_text:
        lines.append(handoff_text)
    else:
        lines.append("_(No HANDOFF.md content provided.)_")

    lines.extend(["", "---", "", "## 3. Deterministic Factual Layer (0-LLM-Cost)", ""])
    lines.append(render_checkpoint_markdown(factual, include_title=False).strip())

    lines.extend([
        "",
        "---",
        "",
        "## 4. Ready-to-Paste Prompt for New Thread",
        "",
        "> {}".format(one_liner),
        "",
    ])

    output_abs.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_abs.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(output_abs)

    return {
        "ok": True,
        "output_path": str(output_abs),
        "schema_check": schema_check,
        "path_check": path_check,
        "one_liner": one_liner,
        "transcript_path": factual.get("transcript_path", ""),
        "latest_step_index": factual.get("latest_step_index", 0),
    }
