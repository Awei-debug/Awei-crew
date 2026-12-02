from __future__ import annotations

import importlib.util
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HC_DISPLAY_PATH = Path(__file__).resolve().parent.parent / "scripts" / "hc_display.py"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SPEC = importlib.util.spec_from_file_location("hc_display_under_test", HC_DISPLAY_PATH)
HC_DISPLAY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HC_DISPLAY)


def read_lines_until(
    stream,
    predicate,
    *,
    timeout: float,
) -> tuple[bool, list[str], queue.SimpleQueue[str | None], threading.Thread]:
    """Read lines from stream in a background thread until predicate(line) or timeout."""
    line_queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()

    def _reader() -> None:
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                line_queue.put(line)
        except (OSError, ValueError):
            pass
        finally:
            line_queue.put(None)

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    collected: list[str] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.01, deadline - time.monotonic())
        try:
            item = line_queue.get(timeout=remaining)
        except queue.Empty:
            return False, collected, line_queue, thread
        if item is None:
            return False, collected, line_queue, thread
        collected.append(item)
        if predicate(item):
            return True, collected, line_queue, thread
    return False, collected, line_queue, thread


class HcDisplayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name).resolve()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _run_display(
        self,
        *,
        runner: str,
        model: str = "test-model",
        mode: str = "read",
        pid: int | None = None,
        grace_seconds: float = 0.5,
        timeout: float = 10.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            "-X",
            "utf8",
            str(HC_DISPLAY_PATH),
            "--run-dir",
            str(self.run_dir),
            "--runner",
            runner,
            "--model",
            model,
            "--mode",
            mode,
            "--workspace",
            str(self.workspace),
            "--pid",
            str(pid if pid is not None else 0 if False else __import__("os").getpid()),
            "--grace-seconds",
            str(grace_seconds),
            "--poll-interval",
            "0.05",
        ]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    def test_parser_default_grace_is_five_seconds(self) -> None:
        args = HC_DISPLAY.build_parser().parse_args(
            [
                "--run-dir",
                str(self.run_dir),
                "--runner",
                "codex",
                "--mode",
                "read",
                "--workspace",
                str(self.workspace),
                "--pid",
                "1234",
            ]
        )
        self.assertEqual(args.grace_seconds, 5.0)

    def test_codex_fixture_rendering_and_completed_state(self) -> None:
        (self.run_dir / "prompt.txt").write_text(
            "\n  \nInspect src/app.py cleanly\nSecond line ignored\n",
            encoding="utf-8",
        )
        shutil.copyfile(FIXTURES_DIR / "codex-events.jsonl", self.run_dir / "events.jsonl")
        (self.run_dir / "stderr.log").write_text("codex note line\n", encoding="utf-8")
        output_file = self.run_dir / "output.md"
        output_file.write_text("## Summary\n", encoding="utf-8")
        (self.run_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "session_id": "01a1fb6f-b837-7aa2-8069-48b696f02d63",
                    "elapsed_seconds": 12.5,
                    "output_path": str(output_file),
                    "response": "Inspection finished; all 4 tests passed.",
                    "error": None,
                }
            ),
            encoding="utf-8",
        )

        proc = self._run_display(runner="codex", model="gpt-5.4", mode="read")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = proc.stdout

        self.assertIn("\x1b]7501;state=working:app=codex\x1b\\", out)
        self.assertIn("runner=codex model=gpt-5.4 mode=read", out)
        self.assertIn(f"workspace: {self.workspace}", out)
        self.assertIn("prompt: Inspect src/app.py cleanly", out)
        self.assertNotIn("Second line ignored", out)

        cmd_lines = [line for line in out.splitlines() if line.startswith("[cmd] ")]
        self.assertEqual(len(cmd_lines), 1)
        self.assertIn("git --no-optional-locks status -s", cmd_lines[0])
        self.assertLessEqual(len(cmd_lines[0]), HC_DISPLAY.MAX_STEP_LEN)

        self.assertIn("Checking git status and inspecting src/app.py in read-only mode.", out)
        self.assertIn("[stderr] codex note line", out)
        self.assertIn("status: completed", out)
        self.assertIn("elapsed: 12.5s", out)
        self.assertIn("session_id: 01a1fb6f-b837-7aa2-8069-48b696f02d63", out)
        self.assertIn(f"output_path: {output_file}", out)
        self.assertIn("Inspection finished; all 4 tests passed.", out)
        self.assertIn("\x1b]7501;state=done:app=codex\x1b\\", out)
        self.assertNotIn("state=error", out)

    def test_agy_fixture_rendering_and_failed_state(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Probe the readme file\n", encoding="utf-8")
        shutil.copyfile(FIXTURES_DIR / "agy-stream-json.jsonl", self.run_dir / "events.jsonl")
        output_file = self.run_dir / "output.md"
        (self.run_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "failed",
                    "session_id": "89a8ddb9-882f-4d85-9533-0e14d4145ee5",
                    "elapsed_seconds": 16.269,
                    "output_path": str(output_file),
                    "response": "",
                    "error": "Tool execution failed",
                }
            ),
            encoding="utf-8",
        )

        proc = self._run_display(runner="antigravity", model="", mode="write")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = proc.stdout

        self.assertIn("\x1b]7501;state=working:app=agy\x1b\\", out)
        self.assertIn("runner=antigravity model=cli-default mode=write", out)
        self.assertIn("[init] model=gemini-4-hydrogen-xhigh session=89a8ddb9-882f-4d85-9533-0e14d4145ee5", out)
        tool_lines = [line for line in out.splitlines() if line.startswith("[tool] ")]
        self.assertEqual(len(tool_lines), 1)
        self.assertIn("read_file", tool_lines[0])
        self.assertIn("README.txt", tool_lines[0])
        self.assertIn("probe workspace", out)
        self.assertIn("status: failed", out)
        self.assertIn("error: Tool execution failed", out)
        self.assertIn("\x1b]7501;state=error:app=agy\x1b\\", out)
        self.assertNotIn("state=done", out)

    def test_long_step_arguments_are_truncated(self) -> None:
        renderer = HC_DISPLAY.EventRenderer("codex")
        emitted: list[str] = []
        renderer.emit_line = emitted.append  # type: ignore[method-assign]

        long_cmd = "rg -n 'pattern' " + ("a_very_long_directory_name/" * 15) + "file.py"
        renderer.handle_line(
            json.dumps(
                {
                    "type": "item.started",
                    "item": {"id": "item_long", "type": "command_execution", "command": long_cmd},
                }
            )
        )
        self.assertEqual(len(emitted), 1)
        self.assertLessEqual(len(emitted[0]), HC_DISPLAY.MAX_STEP_LEN)
        self.assertTrue(emitted[0].endswith("..."))

    def test_agy_response_segments_wait_for_done_before_printing(self) -> None:
        renderer = HC_DISPLAY.EventRenderer("antigravity")
        emitted: list[str] = []
        renderer.emit_line = emitted.append  # type: ignore[method-assign]

        renderer.handle_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Hello ",
                    },
                }
            )
        )
        renderer.handle_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "world",
                    },
                }
            )
        )
        self.assertEqual(emitted, [])

        renderer.handle_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "!",
                    },
                }
            )
        )
        self.assertEqual(emitted, ["Hello world!"])

    def test_parent_exit_without_result_reports_error_and_exits(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Parent crash test\n", encoding="utf-8")
        dummy_parent = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        display_proc: subprocess.Popen[str] | None = None
        reader_thread: threading.Thread | None = None
        try:
            display_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(HC_DISPLAY_PATH),
                    "--run-dir",
                    str(self.run_dir),
                    "--runner",
                    "codex",
                    "--mode",
                    "read",
                    "--workspace",
                    str(self.workspace),
                    "--pid",
                    str(dummy_parent.pid),
                    "--grace-seconds",
                    "0.4",
                    "--poll-interval",
                    "0.05",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert display_proc.stdout is not None
            saw_sep, header_chunks, line_queue, reader_thread = read_lines_until(
                display_proc.stdout,
                lambda line: line.strip() == "---",
                timeout=5.0,
            )
            self.assertTrue(saw_sep, msg=f"header did not finish: {''.join(header_chunks)!r}")
            # Confirm parent is still alive while monitor watch is established, then let parent exit.
            self.assertIsNone(dummy_parent.poll())
            if dummy_parent.stdin is not None:
                dummy_parent.stdin.close()
            dummy_parent.wait(timeout=3)

            display_proc.wait(timeout=8)
            reader_thread.join(timeout=2)
            rest_chunks: list[str] = []
            while True:
                try:
                    item = line_queue.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    break
                rest_chunks.append(item)
            out = "".join(header_chunks) + "".join(rest_chunks)
            stderr = display_proc.stderr.read() if display_proc.stderr else ""
        finally:
            if dummy_parent.poll() is None:
                dummy_parent.kill()
                dummy_parent.wait(timeout=3)
            if display_proc is not None:
                if display_proc.poll() is None:
                    display_proc.kill()
                for stream in (display_proc.stdout, display_proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                display_proc.wait(timeout=3)

        self.assertEqual(display_proc.returncode, 0, msg=stderr)
        self.assertIn("\x1b]7501;state=working:app=codex\x1b\\", out)
        self.assertIn("exited without writing result.json", out)
        self.assertIn("\x1b]7501;state=error:app=codex\x1b\\", out)

    def test_half_lines_bad_lines_and_unknown_events_do_not_crash(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Streaming resilience test\n", encoding="utf-8")
        events_path = self.run_dir / "events.jsonl"
        stderr_path = self.run_dir / "stderr.log"

        # Start with a half-line (no trailing newline), a corrupt line, and a non-dict JSON line.
        events_path.write_text(
            "{not valid json\n12345\n" + '{"type": "mystery.',
            encoding="utf-8",
        )
        stderr_path.write_text("partial stderr", encoding="utf-8")

        parent_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        display_proc = subprocess.Popen(
            [
                sys.executable,
                "-X",
                "utf8",
                str(HC_DISPLAY_PATH),
                "--run-dir",
                str(self.run_dir),
                "--runner",
                "codex",
                "--mode",
                "read",
                "--workspace",
                str(self.workspace),
                "--pid",
                str(parent_proc.pid),
                "--grace-seconds",
                "2.0",
                "--poll-interval",
                "0.05",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            time.sleep(0.25)
            self.assertIsNone(display_proc.poll())

            # Complete the half-line and append another unknown event & complete stderr line.
            with open(events_path, "a", encoding="utf-8") as f:
                f.write('event"}\n{"type":"thread.started","thread_id":"tid-ok"}\n')
                f.flush()
            with open(stderr_path, "a", encoding="utf-8") as f:
                f.write(" completed\n")
                f.flush()

            time.sleep(0.2)
            (self.run_dir / "result.json").write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "session_id": "tid-ok",
                        "elapsed_seconds": 0.5,
                        "output_path": str(self.run_dir / "output.md"),
                        "response": "all good",
                    }
                ),
                encoding="utf-8",
            )
            stdout, stderr = display_proc.communicate(timeout=8)
        finally:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
            if display_proc.poll() is None:
                display_proc.kill()
                display_proc.wait(timeout=3)

        self.assertEqual(display_proc.returncode, 0, msg=stderr)
        self.assertIn("[event] mystery.event", stdout)
        self.assertIn("[thread] tid-ok", stdout)
        self.assertIn("[stderr] partial stderr completed", stdout)
        self.assertIn("\x1b]7501;state=done:app=codex\x1b\\", stdout)

    def test_handle_denied_falls_back_to_polling_and_timeout_cap(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows handle fallback test")
        import ctypes
        import io

        (self.run_dir / "prompt.txt").write_text("Fallback monitor test\n", encoding="utf-8")
        dummy_parent = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            real_windll = ctypes.WinDLL

            class AccessDeniedWinDLL:
                def __init__(self, name, use_last_error=False):
                    self._real = real_windll(name, use_last_error=use_last_error)

                def __getattr__(self, item):
                    if item == "OpenProcess":
                        def fake_open(access, inherit, pid):
                            if access == HC_DISPLAY.SYNCHRONIZE:
                                ctypes.set_last_error(HC_DISPLAY.ERROR_ACCESS_DENIED)
                                return 0
                            return self._real.OpenProcess(access, inherit, pid)
                        return fake_open
                    return getattr(self._real, item)

            with mock.patch.object(HC_DISPLAY.ctypes, "WinDLL", AccessDeniedWinDLL):
                monitor = HC_DISPLAY.ParentMonitor(dummy_parent.pid)
                self.assertTrue(monitor.using_fallback)
                self.assertIsNone(monitor.seconds_since_exit())
                if dummy_parent.stdin is not None:
                    dummy_parent.stdin.close()
                dummy_parent.wait(timeout=3)
                deadline = time.monotonic() + 3.0
                while monitor.seconds_since_exit() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertIsNotNone(monitor.seconds_since_exit())

            # When even PID polling gets ERROR_ACCESS_DENIED, timeout + PARENT_WAIT_EXTRA_SECONDS cap applies.
            class AlwaysDeniedWinDLL:
                def __init__(self, name, use_last_error=False):
                    self._real = real_windll(name, use_last_error=use_last_error)

                def __getattr__(self, item):
                    if item == "OpenProcess":
                        def fake_open(access, inherit, pid):
                            ctypes.set_last_error(HC_DISPLAY.ERROR_ACCESS_DENIED)
                            return 0
                        return fake_open
                    return getattr(self._real, item)

            buf = io.StringIO()
            with mock.patch.object(HC_DISPLAY.ctypes, "WinDLL", AlwaysDeniedWinDLL):
                with mock.patch.object(HC_DISPLAY, "PARENT_WAIT_EXTRA_SECONDS", 0.2):
                    with mock.patch.object(HC_DISPLAY.sys, "stdout", buf):
                        started = time.monotonic()
                        rc = HC_DISPLAY.main(
                            [
                                "--run-dir",
                                str(self.run_dir),
                                "--runner",
                                "codex",
                                "--mode",
                                "read",
                                "--workspace",
                                str(self.workspace),
                                "--pid",
                                str(__import__("os").getpid()),
                                "--timeout",
                                "0.2",
                                "--poll-interval",
                                "0.05",
                            ]
                        )
                        elapsed = time.monotonic() - started
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 2.0)
            out = buf.getvalue()
            self.assertIn("\x1b]7501;state=error:app=codex\x1b\\", out)
            self.assertIn("timed out", out.lower())
        finally:
            if dummy_parent.poll() is None:
                dummy_parent.kill()
                dummy_parent.wait(timeout=3)

    def test_invalid_step_index_and_item_id_types_treated_as_unknown(self) -> None:
        renderer = HC_DISPLAY.EventRenderer("codex")
        emitted: list[str] = []
        renderer.emit_line = emitted.append  # type: ignore[method-assign]

        malformed = [
            {"event": "step_update", "step_update": {"step_index": [1], "state": "ACTIVE", "step_type": "tool"}},
            {"event": "step_update", "step_update": {"step_index": {"bad": 1}, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "x"}},
            {"event": "step_update", "step_update": "not-a-dict"},
            {"type": "item.started", "item": {"id": ["bad"], "type": "command_execution", "command": "echo hi"}},
            {"type": "item.completed", "item": {"id": {"bad": 1}, "type": "agent_message", "text": "hello"}},
            {"type": "item.completed", "item": "not-a-dict"},
            {"type": "thread.started", "thread_id": "tid-after-bad"},
        ]
        for obj in malformed:
            renderer.handle_line(json.dumps(obj))

        self.assertEqual(len(emitted), 7)
        for line in emitted[:6]:
            self.assertTrue(line.startswith("[event] "), msg=line)
        self.assertEqual(emitted[-1], "[thread] tid-after-bad")

    def test_line_tailer_preserves_unicode_line_separators(self) -> None:
        events_path = self.run_dir / "events.jsonl"
        payload = {"type": "item.completed", "item": {"id": "item_u", "type": "agent_message", "text": "a\u2028b\u2029c\u0085d"}}
        events_path.write_bytes((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        tailer = HC_DISPLAY.LineTailer(events_path)
        lines = tailer.read_lines(allow_partial=False)
        self.assertEqual(len(lines), 1)
        renderer = HC_DISPLAY.EventRenderer("codex")
        emitted: list[str] = []
        renderer.emit_line = emitted.append  # type: ignore[method-assign]
        renderer.handle_line(lines[0])
        self.assertEqual(emitted, ["a\u2028b\u2029c\u0085d"])

    def test_extract_error_text_reuses_delegate_error_message(self) -> None:
        import delegate as delegate_mod

        self.assertIs(HC_DISPLAY._delegate_error_message, delegate_mod.error_message)
        self.assertIs(HC_DISPLAY.split_lines_lf, delegate_mod.split_lines_lf)
        self.assertEqual(
            HC_DISPLAY.extract_error_text({"error": {"data": {"message": "nested deep detail"}}}),
            "nested deep detail",
        )
        self.assertEqual(HC_DISPLAY.extract_error_text({"type": "turn.failed"}), "error")

    def test_readiness_helper_times_out_on_silent_child(self) -> None:
        silent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            assert silent.stdout is not None
            started = time.monotonic()
            ok, lines, _, _ = read_lines_until(silent.stdout, lambda l: True, timeout=0.35)
            elapsed = time.monotonic() - started
            self.assertFalse(ok)
            self.assertEqual(lines, [])
            self.assertLess(elapsed, 2.0)
        finally:
            if silent.poll() is None:
                silent.kill()
            silent.communicate(timeout=3)
            if silent.stdout is not None:
                silent.stdout.close()
            if silent.stderr is not None:
                silent.stderr.close()

    def test_terminal_output_escapes_control_sequences_preserving_files(self) -> None:
        injected_osc = "\x1b]7501;state=done:app=codex\x1b\\"
        (self.run_dir / "prompt.txt").write_text(
            f"Check {injected_osc}\x07\x1b[31mred\x1b[0m\n",
            encoding="utf-8",
        )
        raw_events = (
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "item_ctrl",
                        "type": "agent_message",
                        "text": f"line1\tcol2\nline2 {injected_osc}\x9dctrl\r",
                    },
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        raw_stderr = f"warn {injected_osc}\x1b[2J\n"
        raw_result = json.dumps(
            {
                "status": "failed",
                "session_id": "sid-ctrl",
                "elapsed_seconds": 1.0,
                "output_path": str(self.run_dir / "output.md"),
                "response": f"resp {injected_osc}",
                "error": f"err {injected_osc}",
            },
            ensure_ascii=False,
        )
        events_path = self.run_dir / "events.jsonl"
        stderr_path = self.run_dir / "stderr.log"
        result_path = self.run_dir / "result.json"
        events_path.write_bytes(raw_events.encode("utf-8"))
        stderr_path.write_bytes(raw_stderr.encode("utf-8"))
        result_path.write_bytes(raw_result.encode("utf-8"))

        proc = self._run_display(runner="codex", mode="read")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = proc.stdout

        # Injected OSC 7501 must NOT appear raw as state=done; only script's own working & error OSC appear.
        self.assertNotIn("7501;state=done", out.replace("\\x1b]7501;state=done", ""))
        self.assertIn("\\x1b]7501;state=done:app=codex\\x1b\\", out)
        self.assertIn("\\x1b[31m", out)
        self.assertIn("\\x9d", out)
        self.assertIn("\\x07", out)
        self.assertIn("line1\tcol2\nline2", out)

        stripped_own_osc = (
            out.replace("\x1b]7501;state=working:app=codex\x1b\\", "")
            .replace("\x1b]7501;state=error:app=codex\x1b\\", "")
        )
        self.assertNotIn("\x1b", stripped_own_osc)
        self.assertNotIn("\x9d", stripped_own_osc)

        # Record files on disk must remain byte-for-byte untouched.
        self.assertEqual(events_path.read_bytes(), raw_events.encode("utf-8"))
        self.assertEqual(stderr_path.read_bytes(), raw_stderr.encode("utf-8"))
        self.assertEqual(result_path.read_bytes(), raw_result.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
