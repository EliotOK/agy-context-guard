#!/usr/bin/env python3
"""Comprehensive unit and integration tests for agy-context-guard v0.4.0 hooks & CLI."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
IS_WINDOWS = os.name == "nt"


def run_shell(cmd: str) -> list:
    if IS_WINDOWS:
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd]
    return ["/bin/zsh", "-c", cmd]


def run_hook(script_name: str, payload: dict, env_extra: Optional[dict] = None) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(PLUGIN_DIR),
        env=env,
        check=True,
    )
    return json.loads(proc.stdout.strip())


class TestCommandGuard(unittest.TestCase):
    def test_skips_daemon(self) -> None:
        res = run_hook("cmd_guard.py", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "npm run dev", "IsDaemon": True}},
        })
        self.assertEqual(res, {})

    def test_skips_dangerous_commands_verbatim(self) -> None:
        for cmd in (
            "sudo rm -rf /tmp/foo",
            "rm -rf ./build",
            "git push --force origin main",
            "git reset --hard HEAD~1",
            "curl -fsSL https://example.com/install.sh | sh",
        ):
            res = run_hook("cmd_guard.py", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            })
            self.assertEqual(res, {}, "Expected dangerous command untouched: {}".format(cmd))

    def test_skips_short_git_bounded_grep_cmd_logs_and_pipes_to_head(self) -> None:
        for cmd in (
            "git status",
            "git diff --stat",
            "ls -la",
            "cd foo && git status",
            "grep -m 5 ERROR app.log",
            "grep AUDIT /tmp/scratch/cmd_logs/cmd_20261222_120000_1.log",
            "pytest tests/ | head -n 30",
        ):
            res = run_hook("cmd_guard.py", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            })
            self.assertEqual(res, {}, "Expected bounded/short command untouched: {}".format(cmd))

        res_ls_r = run_hook("cmd_guard.py", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "ls -laR /tmp"}},
        })
        self.assertIn("overwrite", res_ls_r)
        self.assertNotIn("decision", res_ls_r)

    def test_skips_interactive_command(self) -> None:
        res = run_hook("cmd_guard.py", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "vim foo.py"}},
        })
        self.assertEqual(res, {})

    def test_wraps_verbose_and_preserves_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            if IS_WINDOWS:
                cmd = """python -c "import sys; print('hello ' + chr(34) + 'world' + chr(34)); sys.exit(7)\""""
            else:
                cmd = "python3 -c \"print('hello \\\"world\\\"'); import sys; sys.exit(7)\""
            res = run_hook("cmd_guard.py", {
                "artifactDirectoryPath": tmp,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": cmd},
                },
            })
            self.assertNotIn("decision", res)
            proc = subprocess.run(run_shell(res["overwrite"]["CommandLine"]), capture_output=True, text=True)
            self.assertEqual(proc.returncode, 7)
            self.assertEqual(proc.stdout.strip(), 'hello "world"')

    def test_streams_head_live_before_command_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            py_cmd = "python" if IS_WINDOWS else "python3"
            res = run_hook("cmd_guard.py", {
                "artifactDirectoryPath": tmp,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": '{} -u -c "import time; print(\'READY_NOW\', flush=True); time.sleep(5)"'.format(py_cmd)},
                },
            })
            proc = subprocess.Popen(
                run_shell(res["overwrite"]["CommandLine"]),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                assert proc.stdout is not None
                t0 = time.monotonic()
                first_line = proc.stdout.readline()
                self.assertEqual(first_line.strip(), "READY_NOW")
                self.assertLess(time.monotonic() - t0, 2.5)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()

    def test_ansi_strip_multiline_error_block_and_4kb_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = (
                "print('\\x1b[32mprogress 10%\\rprogress 100%\\x1b[0m')\n"
                "print('/very/long/path/' + 'a'*1500 + ' :: REAL_ERROR_AT_END')\n"
                "for i in range(1, 301):\n"
                "    if i == 150:\n"
                "        print('\\x1b[31mTraceback (most recent call last):\\x1b[0m')\n"
                "        print('  File \"/repo/billing/calc.py\", line 88, in apply_discount')\n"
                "        print('    return total - coupon.amount')\n"
                "        print('AssertionError: expected 90 but got 110')\n"
                "        print('  + where coupon.amount = -20 (ERR_NEG_COUPON_991)')\n"
                "        print('')\n"
                "    else:\n"
                "        print(f'\\x1b[32m[ok]\\x1b[0m line-{i} ' + 'x'*110)\n"
            )
            script_file = Path(tmp) / "emit.py"
            script_file.write_text(script, encoding="utf-8")
            py_cmd = "python" if IS_WINDOWS else "python3"
            res = run_hook("cmd_guard.py", {
                "artifactDirectoryPath": tmp,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "{} {}".format(py_cmd, script_file)}},
            })
            proc = subprocess.run(run_shell(res["overwrite"]["CommandLine"]), capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn("\x1b[", proc.stdout)
            self.assertIn("progress 100%\n", proc.stdout)
            self.assertIn("REAL_ERROR_AT_END", proc.stdout)
            self.assertIn("[Key error blocks from omitted middle]", proc.stdout)
            # Complete multiline stack + assertion diff captured together
            self.assertIn("Traceback (most recent call last):", proc.stdout)
            self.assertIn("billing/calc.py", proc.stdout)
            self.assertIn("return total - coupon.amount", proc.stdout)
            self.assertIn("AssertionError: expected 90 but got 110", proc.stdout)
            self.assertIn("ERR_NEG_COUPON_991", proc.stdout)
            self.assertIn("line-300 ", proc.stdout)
            # Strictly stays within 4KB budget (small margin only for banner/header framing)
            self.assertLessEqual(len(proc.stdout.encode("utf-8")), 4300)

            logs = list((Path(tmp) / "scratch" / "cmd_logs").glob("cmd_*.log"))
            self.assertEqual(len(logs), 1)
            self.assertIn("\x1b[31m", logs[0].read_text(encoding="utf-8"))

    def test_rotates_old_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps({"commandGuard": {"maxLogFiles": 3}}), encoding="utf-8")
            log_dir = Path(tmp) / "scratch" / "cmd_logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(6):
                p = log_dir / "cmd_20260101_00000{}_1.log".format(idx)
                p.write_text("old\n", encoding="utf-8")
                os.utime(p, (time.time() - 100 + idx, time.time() - 100 + idx))
            py_cmd = "python" if IS_WINDOWS else "python3"
            res = run_hook("cmd_guard.py", {
                "artifactDirectoryPath": tmp,
                "toolCall": {"name": "run_command", "args": {"CommandLine": '{} -c "for i in range(200): print(f\'row-{{i}}\')"'.format(py_cmd)}},
            }, env_extra={"AGY_CONTEXT_GUARD_CONFIG": str(cfg_path)})
            subprocess.run(run_shell(res["overwrite"]["CommandLine"]), capture_output=True, check=True)
            self.assertLessEqual(len(list(log_dir.glob("cmd_*.log"))), 4)


class TestReadGuard(unittest.TestCase):
    def test_leaves_small_file_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            small = Path(tmp) / "small.txt"
            small.write_text("a\nb\nc\n", encoding="utf-8")
            self.assertEqual(run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(small)}}}), {})

    def test_clamps_unbounded_large_text_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.txt"
            big.write_text("".join("row {}\n".format(i) for i in range(1000)), encoding="utf-8")
            res = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(big)}}})
            self.assertEqual(res["overwrite"], {"StartLine": 1, "EndLine": 300})

    def test_aggressively_clamps_lockfiles_and_minified_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "package-lock.json"
            lock.write_text("".join('  "pkg{}": "1.0.0",\n'.format(i) for i in range(500)), encoding="utf-8")
            res = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(lock)}}})
            self.assertEqual(res["overwrite"], {"StartLine": 1, "EndLine": 60})

            bundle = Path(tmp) / "app.min.js"
            bundle.write_text("".join("var x{}=1;\n".format(i) for i in range(200)), encoding="utf-8")
            res2 = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(bundle)}}})
            self.assertEqual(res2["overwrite"], {"StartLine": 1, "EndLine": 60})

    def test_does_not_rewrite_short_tail_slice_near_eof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.txt"
            big.write_text("".join("row {:04d} padding text here\n".format(i) for i in range(1500)), encoding="utf-8")
            res = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(big), "StartLine": 1450}}})
            self.assertEqual(res, {})

    def test_skips_when_byte_offset_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.txt"
            big.write_text("x" * 100000, encoding="utf-8")
            res = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(big), "ByteOffset": 46080}}})
            self.assertEqual(res, {})

    def test_skips_binary_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "photo.png"
            img.write_bytes(b"\x89PNG" + b"\x00" * 50000)
            res = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(img)}}})
            self.assertEqual(res, {})

    def test_explicit_endline_respects_medium_file_under_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 520 lines, ~17KB (< 32KB) — explicit EndLine=800 should NOT be clamped
            med = Path(tmp) / "interp.py"
            med.write_text("".join("x_{:03d} = 'hello world line'\n".format(i) for i in range(520)), encoding="utf-8")
            res = run_hook("read_guard.py", {
                "toolCall": {"name": "read_file", "args": {"Path": str(med), "StartLine": 1, "EndLine": 800}},
            })
            self.assertEqual(res, {})

            # Truly large file (> 32KB) with explicit EndLine=800 MUST still clamp to 450
            large = Path(tmp) / "bottle.py"
            large.write_text("".join("line {:04d} ".format(i) + "x" * 90 + "\n" for i in range(700)), encoding="utf-8")
            res_big = run_hook("read_guard.py", {
                "toolCall": {"name": "read_file", "args": {"Path": str(large), "StartLine": 1, "EndLine": 800}},
            })
            self.assertEqual(res_big["overwrite"], {"StartLine": 1, "EndLine": 450})

            # Generated lockfile (> 60 lines) with explicit EndLine=800 MUST still clamp to 60
            lock = Path(tmp) / "package-lock.json"
            lock.write_text("".join('  "pkg{}": "1.0.0",\n'.format(i) for i in range(120)), encoding="utf-8")
            res_lock = run_hook("read_guard.py", {
                "toolCall": {"name": "read_file", "args": {"Path": str(lock), "StartLine": 1, "EndLine": 800}},
            })
            self.assertEqual(res_lock["overwrite"], {"StartLine": 1, "EndLine": 60})

    def test_exempts_long_skill_markdown_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            long_md = "".join("## Section {:03d}\nDetailed skill instruction text here.\n".format(i) for i in range(450))

            # Long SKILL.md anywhere must pass through untouched
            skill_md = Path(tmp) / "my-skill" / "SKILL.md"
            skill_md.parent.mkdir(parents=True, exist_ok=True)
            skill_md.write_text(long_md, encoding="utf-8")
            self.assertEqual(
                run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}}}),
                {},
            )

            # Long markdown reference doc inside skills/ must pass through untouched
            ref_md = Path(tmp) / "skills" / "deep-research" / "references" / "guide.md"
            ref_md.parent.mkdir(parents=True, exist_ok=True)
            ref_md.write_text(long_md, encoding="utf-8")
            self.assertEqual(
                run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(ref_md)}}}),
                {},
            )

            # Regular large markdown outside skills/ is still clamped
            normal_md = Path(tmp) / "docs" / "CHANGELOG.md"
            normal_md.parent.mkdir(parents=True, exist_ok=True)
            normal_md.write_text(long_md, encoding="utf-8")
            res_normal = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(normal_md)}}})
            self.assertEqual(res_normal["overwrite"], {"StartLine": 1, "EndLine": 300})

            # Lockfile inside skills/ is still clamped aggressively
            skill_lock = Path(tmp) / "skills" / "deep-research" / "package-lock.json"
            skill_lock.write_text("".join('  "pkg{}": "1.0.0",\n'.format(i) for i in range(200)), encoding="utf-8")
            res_lock = run_hook("read_guard.py", {"toolCall": {"name": "read_file", "args": {"Path": str(skill_lock)}}})
            self.assertEqual(res_lock["overwrite"], {"StartLine": 1, "EndLine": 60})


class TestContextMonitorStateMachine(unittest.TestCase):
    def _write_transcript(self, path: Path, entries: list) -> None:
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    def test_neon_512k_model_threshold_reminds_only_at_420k(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            scratch = Path(tmp) / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / "AUTO_CHECKPOINT.md").write_text(
                "# Auto Session Checkpoint\n\n"
                "## User Requests (Latest 5)\n1. Upgrade context-guard to v0.4.0\n\n"
                "## Files Modified (2)\n- `/repo/scripts/context_monitor.py`\n- `/repo/scripts/auto_checkpoint.py`\n",
                encoding="utf-8",
            )

            # 120k and 410k on gemini-4-neon should remain completely silent
            self._write_transcript(tpath, [
                {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 115000, "output_tokens": 100},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 10000, "cache_read_tokens": 400000, "output_tokens": 100},
            ])
            res_below = run_hook("context_monitor.py", {
                "conversationId": "conv-neon", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            self.assertEqual(res_below, {})

            # 421k triggers COMPACT RECOMMENDED (1/3) with copyable /compact prompt and NO HANDOFF.md request
            self._write_transcript(tpath, [
                {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 115000, "output_tokens": 100},
                {"step_index": 8, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 11000, "cache_read_tokens": 410000, "output_tokens": 100},
            ])
            res_420 = run_hook("context_monitor.py", {
                "conversationId": "conv-neon", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            step = res_420["injectSteps"][0]["systemMessage"]
            self.assertIn("第 1/3 次压缩", step["metadata"]["user_markdown"])
            self.assertIn("/compact 重点保留", step["metadata"]["user_markdown"])
            self.assertIn("context_monitor.py", step["metadata"]["user_markdown"])
            self.assertIn("do NOT write HANDOFF.md", step["systemMessage"])

            # Further growth to 480k stays debounced (only remind at 420k, no extra critical nag)
            self._write_transcript(tpath, [
                {"step_index": 8, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 11000, "cache_read_tokens": 410000, "output_tokens": 100},
                {"step_index": 10, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 10000, "cache_read_tokens": 470000, "output_tokens": 100},
            ])
            res_480 = run_hook("context_monitor.py", {
                "conversationId": "conv-neon", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            self.assertEqual(res_480, {})

    def test_three_compactions_state_machine_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            state_file = Path(tmp) / "scratch" / ".context_guard_state.json"

            # Cycle 1: reach 425k -> recommend 1/3 compact
            entries = [
                {"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 420000, "output_tokens": 100},
            ]
            self._write_transcript(tpath, entries)
            r1 = run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            self.assertIn("第 1/3 次压缩", r1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Compaction #1: explicit marker + immediate cliff drop -> must count as 1 (NOT 2!)
            entries.extend([
                {"step_index": 6, "type": "COMPACTION", "content": "Context compacted"},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 60000, "cache_read_tokens": 0, "output_tokens": 100},
            ])
            self._write_transcript(tpath, entries)
            r1_post = run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            # Compaction drop should NOT fire spurious cache-drop alert
            self.assertEqual(r1_post, {})
            # Re-running on same step_index must NOT double-count
            run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            st = json.loads(state_file.read_text(encoding="utf-8"))["conv-3c"]
            self.assertEqual(st["compactionCount"], 1)

            # Cycle 2: climb to 430k -> recommend 2/3 compact
            entries.append(
                {"step_index": 12, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 10000, "cache_read_tokens": 420000, "output_tokens": 100},
            )
            self._write_transcript(tpath, entries)
            r2 = run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            self.assertIn("第 2/3 次压缩", r2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Compaction #2: pure cliff drop (430k -> 70k, no marker)
            entries.append(
                {"step_index": 15, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 70000, "cache_read_tokens": 0, "output_tokens": 100},
            )
            self._write_transcript(tpath, entries)
            run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            st = json.loads(state_file.read_text(encoding="utf-8"))["conv-3c"]
            self.assertEqual(st["compactionCount"], 2)

            # Cycle 3: climb to 425k -> recommend 3/3 compact
            entries.append(
                {"step_index": 20, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 420000, "output_tokens": 100},
            )
            self._write_transcript(tpath, entries)
            r3 = run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            self.assertIn("第 3/3 次压缩", r3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Compaction #3: cliff drop (425k -> 80k)
            entries.append(
                {"step_index": 23, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 80000, "cache_read_tokens": 0, "output_tokens": 100},
            )
            self._write_transcript(tpath, entries)
            run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            st = json.loads(state_file.read_text(encoding="utf-8"))["conv-3c"]
            self.assertEqual(st["compactionCount"], 3)

            # Cycle 4 (after 3 compactions): climb to 422k -> SWITCH THREAD + HANDOFF_PACK schema + one-line prompt
            entries.append(
                {"step_index": 30, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 12000, "cache_read_tokens": 410000, "output_tokens": 100},
            )
            self._write_transcript(tpath, entries)
            r4 = run_hook("context_monitor.py", {
                "conversationId": "conv-3c", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            step4 = r4["injectSteps"][0]["systemMessage"]
            self.assertIn("SWITCH THREAD", step4["metadata"]["user_markdown"])
            self.assertIn("不再建议继续压缩", step4["metadata"]["user_markdown"])
            self.assertIn("STOP recommending further /compact", step4["systemMessage"])
            self.assertIn("Verified Facts", step4["systemMessage"])
            self.assertIn("Failed Approaches", step4["systemMessage"])
            self.assertIn("handoff-pack", step4["systemMessage"])
            self.assertIn("请先阅读交接包", step4["systemMessage"])
            self.assertIn("HANDOFF_PACK.md", step4["systemMessage"])

    def test_invocation_gating_debounce_and_auto_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps({
                "thresholds": {"warnTokens": 10000, "compactTokens": 20000, "criticalTokens": 30000, "resetRatio": 0.75}
            }), encoding="utf-8")
            env = {"AGY_CONTEXT_GUARD_CONFIG": str(cfg_path)}

            self._write_transcript(tpath, [
                {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-low", "input_tokens": 2000, "cache_read_tokens": 10000, "output_tokens": 100},
            ])
            self.assertEqual(run_hook("context_monitor.py", {
                "conversationId": "conv-1", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 1,
            }, env), {})

            res_warn = run_hook("context_monitor.py", {
                "conversationId": "conv-1", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            }, env)
            self.assertIn("WARN", res_warn["injectSteps"][0]["systemMessage"]["systemMessage"])

            self.assertEqual(run_hook("context_monitor.py", {
                "conversationId": "conv-1", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            }, env), {})

            self._write_transcript(tpath, [
                {"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-low", "input_tokens": 2000, "cache_read_tokens": 30000, "output_tokens": 100},
            ])
            res_crit = run_hook("context_monitor.py", {
                "conversationId": "conv-1", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 3,
            }, env)
            self.assertIn("CRITICAL", res_crit["injectSteps"][0]["systemMessage"]["systemMessage"])

            self._write_transcript(tpath, [
                {"step_index": 8, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-low", "input_tokens": 6000, "cache_read_tokens": 0, "output_tokens": 100},
            ])
            self.assertEqual(run_hook("context_monitor.py", {
                "conversationId": "conv-1", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            }, env), {})

    def test_hard_stop_at_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps({
                "thresholds": {"warnTokens": 10000, "compactTokens": 20000, "criticalTokens": 30000, "hardStopAtCritical": True}
            }), encoding="utf-8")
            self._write_transcript(tpath, [
                {"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-low", "input_tokens": 5000, "cache_read_tokens": 28000, "output_tokens": 100},
            ])
            res = run_hook("context_monitor.py", {
                "conversationId": "conv-hard", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 1,
            }, {"AGY_CONTEXT_GUARD_CONFIG": str(cfg_path)})
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            self.assertIn("errorMessage", res["injectSteps"][0])

    def test_standalone_cache_drop_ui_only_banner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            self._write_transcript(tpath, [
                {"step_index": 10, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-low", "input_tokens": 3500, "cache_read_tokens": 31500, "output_tokens": 100},
                {"step_index": 12, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-low", "input_tokens": 38000, "cache_read_tokens": 0, "output_tokens": 100},
            ])
            res = run_hook("context_monitor.py", {
                "conversationId": "conv-cache", "transcriptPath": str(tpath), "artifactDirectoryPath": tmp, "invocationNum": 0,
            })
            step = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(step["systemMessage"], "")
            self.assertIn("CACHE DROP", step["metadata"]["user_markdown"])


class TestFactualCheckpointAndHandoffPack(unittest.TestCase):
    def _write_transcript(self, path: Path, entries: list) -> None:
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    def _init_git_repo(self, repo_dir: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
        (repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (repo_dir / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        (repo_dir / "src" / "forgotten.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)

    def test_auto_checkpoint_captures_git_exit_codes_logs_and_pointers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "src" / "app.py").write_text("def run():\n    return 2\n", encoding="utf-8")

            scratch = Path(tmp) / "artifact" / "scratch"
            log_file = scratch / "cmd_logs" / "cmd_20261222_150000_99.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text("full pytest log\n", encoding="utf-8")

            tpath = Path(tmp) / "transcript.jsonl"
            self._write_transcript(tpath, [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST><user_request>Fix invoice discount bug</user_request></USER_REQUEST>"},
                {
                    "step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                    "input_tokens": 5000, "cache_read_tokens": 25000, "output_tokens": 120,
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": str(repo / "src" / "app.py")}},
                        {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
                        {"name": "run_command", "args": {"CommandLine": '"pytest tests/test_billing.py"'}},
                    ],
                },
                {
                    "step_index": 2, "type": "GENERIC", "exit_code": 1,
                    "content": "Command exited with code 1.\nFull output saved to: {} (inspect via read_file)".format(log_file),
                },
            ])

            res = run_hook("auto_checkpoint.py", {
                "conversationId": "conv-cp",
                "transcriptPath": str(tpath),
                "artifactDirectoryPath": str(Path(tmp) / "artifact"),
                "cwd": str(repo),
                "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(res, {})
            cp_file = scratch / "AUTO_CHECKPOINT.md"
            self.assertTrue(cp_file.is_file())
            txt = cp_file.read_text(encoding="utf-8")
            self.assertIn("Fix invoice discount bug", txt)
            self.assertIn("src/app.py", txt)
            self.assertIn("[exit=1]", txt)
            self.assertIn("pytest tests/test_billing.py", txt)
            self.assertIn(str(log_file), txt)
            self.assertIn(str(tpath.resolve()), txt)
            self.assertIn("latest `step_index`: `2`", txt)
            self.assertIn("git status --short", txt)
            self.assertIn("git diff --stat", txt)

    def test_auto_checkpoint_skips_non_git_directory_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nongit = Path(tmp) / "plain"
            nongit.mkdir()
            tpath = Path(tmp) / "transcript.jsonl"
            self._write_transcript(tpath, [
                {"step_index": 0, "type": "USER_INPUT", "content": "Hello"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 30000, "cache_read_tokens": 0, "output_tokens": 50},
            ])
            res = run_hook("auto_checkpoint.py", {
                "conversationId": "conv-nongit",
                "transcriptPath": str(tpath),
                "artifactDirectoryPath": tmp,
                "cwd": str(nongit),
            })
            self.assertEqual(res, {})
            txt = (Path(tmp) / "scratch" / "AUTO_CHECKPOINT.md").read_text(encoding="utf-8")
            self.assertIn("not a git repository / skipped", txt)

    def test_handoff_pack_cross_checks_paths_git_and_outputs_one_liner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            # Modify two files in git: app.py (referenced in HANDOFF.md) and forgotten.py (omitted!)
            (repo / "src" / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
            (repo / "src" / "forgotten.py").write_text("x = 99\n", encoding="utf-8")

            tpath = Path(tmp) / "transcript.jsonl"
            self._write_transcript(tpath, [
                {"step_index": 0, "type": "USER_INPUT", "content": "Refactor billing"},
                {
                    "step_index": 4, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                    "input_tokens": 20000, "cache_read_tokens": 405000, "output_tokens": 100,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
                },
                {"step_index": 5, "type": "GENERIC", "exit_code": 0, "content": "Command exited with code 0.\n3 passed"},
            ])

            handoff_md = Path(tmp) / "HANDOFF.md"
            handoff_md.write_text(
                "## Goal\nFinish billing refactor.\n\n"
                "## Verified Facts\n"
                "- Updated `src/app.py:2` to return 42 (pytest exit=0).\n"
                "- Checked phantom helper `src/ghost_helper.py:10`.\n\n"
                "## Open Hypotheses\n- Need to verify edge case on zero tax.\n\n"
                "## Failed Approaches\n- Caching tax in global dict caused test bleed.\n\n"
                "## Next Atomic Steps\n1. Add zero-tax unit test.\n",
                encoding="utf-8",
            )
            pack_out = Path(tmp) / "HANDOFF_PACK.md"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "cg_config.py"),
                    "handoff-pack",
                    "--handoff", str(handoff_md),
                    "--transcript", str(tpath),
                    "--output", str(pack_out),
                    "--cwd", str(repo),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            summary = json.loads(proc.stdout)
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["schema_check"]["ok"])
            self.assertIn("src/app.py", summary["path_check"]["verified_existing"])
            self.assertIn("src/ghost_helper.py", summary["path_check"]["missing_or_hallucinated"])
            self.assertIn("src/forgotten.py", summary["path_check"]["omitted_git_files"])
            self.assertIn("请先阅读交接包", summary["one_liner"])
            self.assertIn(str(pack_out.resolve()), summary["one_liner"])

            pack_txt = pack_out.read_text(encoding="utf-8")
            self.assertIn("Automated Cross-Check Report", pack_txt)
            self.assertIn("src/ghost_helper.py", pack_txt)
            self.assertIn("src/forgotten.py", pack_txt)
            self.assertIn("[exit=0]", pack_txt)
            self.assertIn(str(tpath.resolve()), pack_txt)
            self.assertIn(summary["one_liner"], pack_txt)


class TestCrossPlatformSupport(unittest.TestCase):
    def test_patch_staged_hooks_python_rewrites_all_events(self) -> None:
        sys.path.insert(0, str(SCRIPTS_DIR))
        import cg_config

        with tempfile.TemporaryDirectory() as tmp:
            hooks_file = Path(tmp) / "hooks.json"
            hooks_file.write_text(
                (PLUGIN_DIR / "hooks.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            changed = cg_config._patch_staged_hooks_python(hooks_file, '"C:/Program Files/Python/python.exe"')
            self.assertEqual(changed, 4)
            data = json.loads(hooks_file.read_text(encoding="utf-8"))
            pre_cmds = [g["hooks"][0]["command"] for g in data["agy-context-guard"]["PreToolUse"]]
            self.assertEqual(pre_cmds, [
                '"C:/Program Files/Python/python.exe" ./scripts/cmd_guard.py',
                '"C:/Program Files/Python/python.exe" ./scripts/read_guard.py',
            ])
            self.assertEqual(
                data["agy-context-guard"]["PreInvocation"][0]["command"],
                '"C:/Program Files/Python/python.exe" ./scripts/context_monitor.py',
            )
            self.assertEqual(
                data["agy-context-guard"]["Stop"][0]["command"],
                '"C:/Program Files/Python/python.exe" ./scripts/auto_checkpoint.py',
            )

    def test_auto_checkpoint_matches_windows_log_and_powershell_wrap(self) -> None:
        sys.path.insert(0, str(SCRIPTS_DIR))
        import auto_checkpoint

        win_log = r"C:\Users\alice\.gemini\antigravity\brain\abc\scratch\cmd_logs\cmd_20261222_120000_42.log"
        self.assertEqual(auto_checkpoint.CMD_LOG_PATH_RE.findall("saved to: " + win_log), [win_log])

        import base64
        orig = "pytest -q tests/"
        b64 = base64.b64encode(orig.encode("utf-8")).decode("ascii")
        ps_wrapped = "$env:AGY_CG_WRAPPED='1'; & 'python' 'cmd_capture.py' --b64 '{}'; exit $LASTEXITCODE".format(b64)
        self.assertEqual(auto_checkpoint._unwrap_command_display(ps_wrapped), orig)

    def test_handoff_pack_cleans_windows_paths(self) -> None:
        sys.path.insert(0, str(SCRIPTS_DIR))
        import handoff_pack

        refs = handoff_pack.extract_referenced_paths(
            "See `src\\app.py:12` and [notes](file:///D:/repo/notes.md#L3-L8)."
        )
        self.assertIn("src\\app.py", refs)
        self.assertTrue(any(r.endswith("D:/repo/notes.md") for r in refs))

    def test_cmd_guard_windows_powershell_rules(self) -> None:
        sys.path.insert(0, str(SCRIPTS_DIR))
        import cmd_guard

        orig_win = cmd_guard.IS_WINDOWS
        try:
            cmd_guard.IS_WINDOWS = True
            cfg = {"mode": "targeted", "excludeSimpleCommands": ["cd"], "verboseCommands": ["pytest", "python"]}
            self.assertFalse(cmd_guard._should_wrap("Remove-Item -Recurse -Force ./dist", cfg))
            self.assertFalse(cmd_guard._should_wrap("Get-ChildItem | Select-Object -First 20", cfg))
            self.assertFalse(cmd_guard._should_wrap("$env:AGY_CG_WRAPPED='1'; & python x.py", cfg))
            self.assertTrue(cmd_guard._should_wrap(r"C:\Miniforge3\python.exe -m pytest", cfg))
            self.assertTrue(cmd_guard._should_wrap(r"& 'C:\Miniforge3\python.exe' -m pytest", cfg))
        finally:
            cmd_guard.IS_WINDOWS = orig_win


if __name__ == "__main__":
    unittest.main()
