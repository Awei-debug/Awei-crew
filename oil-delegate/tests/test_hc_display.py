from __future__ import annotations

import importlib.util
import io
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
GIT_REPO_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
)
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
        env_extra: dict[str, str] | None = None,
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
            str(pid if pid is not None else os.getpid()),
            "--grace-seconds",
            str(grace_seconds),
            "--poll-interval",
            "0.05",
        ]
        env = self._clean_git_env(env_extra)
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
        )

    def _clean_git_env(self, env_extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        for var in GIT_REPO_ENV_VARS:
            env.pop(var, None)
        if env_extra:
            env.update(env_extra)
        return env

    def _run_git(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self.workspace),
            env=self._clean_git_env(),
            capture_output=True,
            text=True,
            check=True,
        )

    def _init_git_repo(self) -> None:
        for args in (
            ["init"],
            ["config", "user.name", "Test User"],
            ["config", "user.email", "test@example.com"],
        ):
            self._run_git(args)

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
        plain = HC_DISPLAY.strip_ansi(out)

        self.assertIn("\x1b]7501;state=working:app=codex\x1b\\", out)
        self.assertIn("\x1b[1;36m", out)
        self.assertIn("runner=codex model=gpt-5.4 mode=read", plain)
        self.assertIn(f"workspace: {self.workspace}", plain)
        self.assertIn("prompt: Inspect src/app.py cleanly", plain)
        self.assertNotIn("Second line ignored", plain)

        cmd_lines = [line for line in plain.splitlines() if line.startswith("\u25cf Run ")]
        self.assertEqual(len(cmd_lines), 1)
        self.assertIn(
            "git --no-optional-locks status -s; git --no-optional-locks diff --stat HEAD; python -m unittest tests/test_app.py",
            cmd_lines[0],
        )
        self.assertIn("exit=0", plain)
        self.assertIn("M src/app.py", plain)
        self.assertIn("Ran 4 tests in 0.012s", plain)
        self.assertIn("in=12400 cached=8192 out=410 reasoning=120", plain)

        self.assertIn("Checking git status and inspecting src/app.py in read-only mode.", plain)
        self.assertIn("[stderr] codex note line", plain)
        self.assertIn("status: completed", plain)
        self.assertIn("elapsed: 12.5s", plain)
        self.assertIn("session_id: 01a1fb6f-b837-7aa2-8069-48b696f02d63", plain)
        self.assertIn(f"output_path: {output_file}", plain)
        # Response is shown once inline and NOT repeated in the ending summary.
        self.assertEqual(plain.count("Inspection finished; all 4 tests passed."), 1)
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
        plain = HC_DISPLAY.strip_ansi(out)

        self.assertIn("\x1b]7501;state=working:app=agy\x1b\\", out)
        self.assertIn("runner=antigravity model=cli-default mode=write", plain)
        self.assertIn("[init] model=gemini-4-hydrogen-xhigh session=89a8ddb9-882f-4d85-9533-0e14d4145ee5", plain)
        tool_lines = [line for line in plain.splitlines() if line.startswith("\u25cf Read ")]
        self.assertEqual(len(tool_lines), 1)
        self.assertIn("README.txt:1-10", tool_lines[0])
        self.assertIn("0.4s \u00b7 1 lines, 16 bytes", plain)
        self.assertIn("in=2616 out=1306 think=1303 cache=9192 total=3922", plain)
        self.assertEqual(plain.count("probe workspace"), 1)
        self.assertIn("status: failed", plain)
        self.assertIn("error: Tool execution failed", plain)
        self.assertIn("\x1b]7501;state=error:app=agy\x1b\\", out)
        self.assertNotIn("state=done", out)

    def test_long_step_arguments_are_truncated(self) -> None:
        """Verify long tool arguments are NOT truncated in the updated renderer."""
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
        plain = HC_DISPLAY.strip_ansi(emitted[0])
        self.assertGreater(len(plain), HC_DISPLAY.MAX_STEP_LEN)
        self.assertIn(long_cmd, plain)
        self.assertFalse(plain.endswith("..."))

    def test_agy_response_segments_wait_for_done_before_printing(self) -> None:
        """Verify agy text_delta chunks stream immediately before DONE arrives."""
        renderer = HC_DISPLAY.EventRenderer("antigravity")
        raw_chunks: list[str] = []
        renderer.emit_raw = raw_chunks.append  # type: ignore[method-assign]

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
        # First text_delta must already be emitted before DONE.
        self.assertEqual(HC_DISPLAY.strip_ansi("".join(raw_chunks)), "Hello ")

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
        self.assertEqual(HC_DISPLAY.strip_ansi("".join(raw_chunks)), "Hello world")

        renderer.handle_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "!",
                        "duration_seconds": 1.25,
                        "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                    },
                }
            )
        )
        plain = HC_DISPLAY.strip_ansi("".join(raw_chunks))
        self.assertIn("Hello world!\n", plain)
        self.assertIn("1.2s \u00b7 tokens: in=100 out=20 total=120", plain)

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
                lambda line: HC_DISPLAY.strip_ansi(line).strip() == "---",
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
        plain = HC_DISPLAY.strip_ansi(stdout)
        self.assertIn("[event] mystery.event", plain)
        self.assertIn("[thread] tid-ok", plain)
        self.assertIn("[stderr] partial stderr completed", plain)
        self.assertIn("\x1b]7501;state=done:app=codex\x1b\\", stdout)

    def test_handle_denied_falls_back_to_polling_and_timeout_cap(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows handle fallback test")
        import ctypes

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
                                str(os.getpid()),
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
            plain = HC_DISPLAY.strip_ansi(line)
            self.assertTrue(plain.startswith("[event] "), msg=plain)
            self.assertIn("\x1b[90m", line)
        self.assertEqual(HC_DISPLAY.strip_ansi(emitted[-1]), "[thread] tid-after-bad")

    def test_line_tailer_preserves_unicode_line_separators(self) -> None:
        events_path = self.run_dir / "events.jsonl"
        payload = {"type": "item.completed", "item": {"id": "item_u", "type": "agent_message", "text": "a\u2028b\u2029c\u0085d"}}
        events_path.write_bytes((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        tailer = HC_DISPLAY.LineTailer(events_path)
        lines = tailer.read_lines(allow_partial=False)
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["item"]["text"], "a\u2028b\u2029c\u0085d")
        renderer = HC_DISPLAY.EventRenderer("codex")
        emitted: list[str] = []
        renderer.emit_line = emitted.append  # type: ignore[method-assign]
        renderer.handle_line(lines[0])
        self.assertEqual(len(emitted), 1)
        self.assertEqual(HC_DISPLAY.strip_ansi(emitted[0]), "a\u2028b\u2029c\\x85d")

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

        stripped_own_controls = out.replace(
            "\x1b]7501;state=working:app=codex\x1b\\", ""
        ).replace("\x1b]7501;state=error:app=codex\x1b\\", "")
        own_sgr_codes = (
            HC_DISPLAY.ANSI_BOLD_MAGENTA,
            HC_DISPLAY.ANSI_BOLD_GREEN,
            HC_DISPLAY.ANSI_BOLD_CYAN,
            HC_DISPLAY.ANSI_BOLD_RED,
            HC_DISPLAY.ANSI_DEFAULT_FG,
            HC_DISPLAY.ANSI_YELLOW,
            HC_DISPLAY.ANSI_GREEN,
            HC_DISPLAY.ANSI_CYAN,
            HC_DISPLAY.ANSI_GRAY,
            HC_DISPLAY.ANSI_BOLD,
            HC_DISPLAY.ANSI_RED,
            HC_DISPLAY.ANSI_RESET,
        )
        for code in own_sgr_codes:
            stripped_own_controls = stripped_own_controls.replace(code, "")
        self.assertNotIn("\x1b", stripped_own_controls)
        self.assertNotIn("\x9d", stripped_own_controls)

        # Record files on disk must remain byte-for-byte untouched.
        self.assertEqual(events_path.read_bytes(), raw_events.encode("utf-8"))
        self.assertEqual(stderr_path.read_bytes(), raw_stderr.encode("utf-8"))
        self.assertEqual(result_path.read_bytes(), raw_result.encode("utf-8"))

    def test_real_agy_sample_rendering(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Fake agy task prompt\n", encoding="utf-8")
        shutil.copyfile(FIXTURES_DIR / "agy-real-sample.jsonl", self.run_dir / "events.jsonl")
        output_file = self.run_dir / "output.md"
        (self.run_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "session_id": "2f02a9b7-521d-4b8b-ba8b-f4f5f34dec76",
                    "elapsed_seconds": 42.3,
                    "output_path": str(output_file),
                    "response": "1. 修改文件",
                    "error": None,
                }
            ),
            encoding="utf-8",
        )

        proc = self._run_display(runner="antigravity", model="gemini-4-hydrogen-xhigh", mode="read")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        plain = HC_DISPLAY.strip_ansi(proc.stdout)

        # Tool start lines appear only once per call, untruncated, with finish duration & output.
        self.assertEqual(plain.count("\u25cf Read D:\\FakeWorkbench\\AGENTS.md"), 1)
        self.assertIn("1.1s \u00b7 104 lines, 11332 bytes", plain)
        self.assertEqual(plain.count("\u25cf Run Get-ChildItem -Recurse 'D:\\FakeWorkbench\\wt\\T02\\oil-delegate' | Select-Object FullName"), 1)
        self.assertIn("2.1s \u00b7 exit=0", plain)
        self.assertIn("\u2026 \u53e6\u5916 23 \u884c", plain)

        # Checklist redraws across updates with done/in_progress/pending markers.
        self.assertIn("\u25cf Steps (0/4)", plain)
        self.assertIn("\u25cf Steps (3/4)", plain)
        self.assertIn("\u25cf Steps (4/4)", plain)
        self.assertIn("[\u2713] Update delegate.py for OIL_DELEGATE_HC_NAME", plain)
        self.assertIn("[\u25b6] Run py_compile and test suite", plain)
        self.assertIn("[ ] Run py_compile and test suite", plain)

        # system_message step is hidden.
        self.assertNotIn("system_message", plain)

        # Full streamed response (concatenated across all deltas) appears verbatim inline.
        agy_events = [
            json.loads(line)
            for line in (FIXTURES_DIR / "agy-real-sample.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        expected_response = "".join(
            ev["step_update"]["text_delta"]
            for ev in agy_events
            if ev.get("event") == "step_update"
            and ev["step_update"].get("step_type") == "agent_response"
            and isinstance(ev["step_update"].get("text_delta"), str)
        ).strip()
        self.assertIn(f"\n\n{expected_response}\n", plain)
        self.assertIn("11.2s \u00b7 tokens: in=3571 out=1425 think=881 cache=54454 total=4996", plain)

    def test_real_codex_sample_rendering(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Fake codex review prompt\n", encoding="utf-8")
        shutil.copyfile(FIXTURES_DIR / "codex-real-sample.jsonl", self.run_dir / "events.jsonl")
        output_file = self.run_dir / "output.md"
        (self.run_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "session_id": "01a23718-c358-7601-9e31-336c5d8d036f",
                    "elapsed_seconds": 51.0,
                    "output_path": str(output_file),
                    "response": "PASS",
                    "error": None,
                }
            ),
            encoding="utf-8",
        )

        proc = self._run_display(runner="codex", model="gpt-5.4", mode="read")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        plain = HC_DISPLAY.strip_ansi(proc.stdout)

        # Full agent messages + blank line separation around commands.
        self.assertIn("只读源码和 Git 记录，不运行测试或委托执行器。\n\n\u25cf Run ", plain)
        self.assertIn("PASS", plain)

        # Garbled GBK output recovered to readable Chinese, limited to 5 lines + fold indicator.
        self.assertIn("桌面端里跑现有的", plain)
        self.assertIn("质量门禁仍由 oil 技能负责", plain)
        self.assertIn("\u2026 \u53e6\u5916 9 \u884c", plain)

        # Normal Chinese output preserved intact, plus failed command exit code.
        self.assertIn("CLI 放进作业对象之前的一瞬间", plain)
        self.assertIn("\u2026 \u53e6\u5916 11 \u884c", plain)
        self.assertIn("exit=1", plain)
        self.assertIn("系统找不到指定的文件。", plain)

        # Total token line on turn.completed.
        self.assertIn("[turn] completed \u00b7 tokens: in=326049 cached=279680 out=6481 reasoning=3293", plain)

    def test_agy_text_delta_streams_live_before_done(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Live stream check\n", encoding="utf-8")
        events_path = self.run_dir / "events.jsonl"
        events_path.write_text("", encoding="utf-8")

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
                "antigravity",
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
            assert display_proc.stdout is not None
            saw_sep, _, line_queue, reader_thread = read_lines_until(
                display_proc.stdout,
                lambda line: HC_DISPLAY.strip_ansi(line).strip() == "---",
                timeout=5.0,
            )
            self.assertTrue(saw_sep)

            with open(events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"event": "init", "conversation_id": "cid-live", "init": {"model": "agy-test"}}) + "\n")
                f.write(
                    json.dumps(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_index": 1,
                                "state": "ACTIVE",
                                "step_type": "agent_response",
                                "text_delta": "Live delta before DONE\n",
                            },
                        }
                    )
                    + "\n"
                )
                f.flush()

            deadline = time.monotonic() + 4.0
            streamed: list[str] = []
            while time.monotonic() < deadline:
                try:
                    item = line_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if item is None:
                    break
                streamed.append(item)
                if "Live delta before DONE" in HC_DISPLAY.strip_ansi("".join(streamed)):
                    break

            self.assertIn("Live delta before DONE", HC_DISPLAY.strip_ansi("".join(streamed)))
            self.assertIsNone(display_proc.poll())

            with open(events_path, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_index": 1,
                                "state": "DONE",
                                "step_type": "agent_response",
                                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                            },
                        }
                    )
                    + "\n"
                )
                f.flush()
            (self.run_dir / "result.json").write_text(
                json.dumps({"status": "completed", "session_id": "cid-live", "elapsed_seconds": 0.4}),
                encoding="utf-8",
            )
            reader_thread.join(timeout=5)
            display_proc.wait(timeout=5)
        finally:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
            if display_proc.poll() is None:
                display_proc.kill()
                display_proc.wait(timeout=3)
            for stream in (display_proc.stdout, display_proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        self.assertEqual(display_proc.returncode, 0)

    def test_write_mode_git_diff_and_fold_and_new_file(self) -> None:
        self._init_git_repo()
        tracked = self.workspace / "app.py"
        tracked.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 31)) + "\n", encoding="utf-8")
        self._run_git(["add", "app.py"])
        self._run_git(["commit", "-m", "init"])

        # Modify 15 lines -> +15 -15 (> 20 diff lines so folding kicks in).
        modified_lines = [f"line_{i} = {i * 10}" if i <= 15 else f"line_{i} = {i}" for i in range(1, 31)]
        tracked.write_text("\n".join(modified_lines) + "\n", encoding="utf-8")

        # Add an untracked new file.
        new_file = self.workspace / "new_notes.txt"
        new_file.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")

        outside_file = self.root / "outside.txt"
        outside_file.write_text("outside\n", encoding="utf-8")

        events = [
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "edit_file",
                    "duration_seconds": 0.5,
                    "tool_info": {"name": "edit_file", "parameters": {"Path": str(tracked)}},
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "write_file",
                    "duration_seconds": 0.2,
                    "tool_info": {"name": "write_file", "parameters": {"Path": str(new_file)}},
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "edit_file",
                    "duration_seconds": 0.1,
                    "tool_info": {"name": "edit_file", "parameters": {"Path": str(outside_file)}},
                },
            },
        ]
        (self.run_dir / "prompt.txt").write_text("Edit repo files\n", encoding="utf-8")
        (self.run_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
        )
        (self.run_dir / "result.json").write_text(
            json.dumps({"status": "completed", "session_id": "s-diff", "elapsed_seconds": 1.0}),
            encoding="utf-8",
        )

        proc = self._run_display(runner="antigravity", mode="write")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = proc.stdout
        plain = HC_DISPLAY.strip_ansi(out)

        self.assertIn("diff app.py: +15 \u221215", plain)
        plain_lines = plain.splitlines()
        diff_idx = plain_lines.index("    diff app.py: +15 \u221215")
        diff_block_lines: list[str] = []
        fold_line = ""
        for ln in plain_lines[diff_idx + 1 :]:
            if ln.startswith("    \u2026 "):
                fold_line = ln
                break
            diff_block_lines.append(ln)
        # 1 hunk header + 15 removed + 15 added + 3 trailing context = 34 diff body lines -> 20 shown + 14 folded.
        self.assertEqual(len(diff_block_lines), 20)
        self.assertEqual(diff_block_lines[0], "    @@ -1,18 +1,18 @@")
        self.assertEqual(diff_block_lines[1], "    -line_1 = 1")
        self.assertEqual(diff_block_lines[15], "    -line_15 = 15")
        self.assertEqual(diff_block_lines[16], "    +line_1 = 10")
        self.assertEqual(diff_block_lines[19], "    +line_4 = 40")
        self.assertNotIn("    +line_5 = 50", diff_block_lines)
        self.assertEqual(fold_line, "    \u2026 \u53e6\u5916 14 \u884c")
        self.assertIn("\x1b[32m", out)
        self.assertIn("\x1b[31m", out)
        self.assertIn("\x1b[36m", out)
        self.assertIn("diff new_notes.txt: \u65b0\u6587\u4ef6 4 \u884c", plain)
        self.assertNotIn("diff outside.txt", plain)

        # Verify codex file_change also renders git diff in write mode.
        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._clean_git_env(), clear=True):
            with mock.patch.object(HC_DISPLAY.sys, "stdout", buf):
                renderer = HC_DISPLAY.EventRenderer("codex", mode="write", workspace=self.workspace)
                renderer.handle_line(
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {
                                "id": "fc1",
                                "type": "file_change",
                                "changes": [{"path": "app.py", "kind": "update"}],
                                "status": "completed",
                            },
                        }
                    )
                )
        self.assertIn("diff app.py: +15 \u221215", HC_DISPLAY.strip_ansi(buf.getvalue()))

    def test_read_mode_does_not_run_git(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(HC_DISPLAY.sys, "stdout", buf):
            with mock.patch.object(HC_DISPLAY.subprocess, "run") as mock_run:
                renderer = HC_DISPLAY.EventRenderer("antigravity", mode="read", workspace=self.workspace)
                renderer.handle_line(
                    json.dumps(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_index": 1,
                                "state": "DONE",
                                "step_type": "tool",
                                "tool_name": "edit_file",
                                "duration_seconds": 0.2,
                                "tool_info": {"name": "edit_file", "parameters": {"Path": str(self.workspace / "a.py")}},
                            },
                        }
                    )
                )
                codex_renderer = HC_DISPLAY.EventRenderer("codex", mode="read", workspace=self.workspace)
                codex_renderer.handle_line(
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {"id": "fc1", "type": "file_change", "path": "a.py", "status": "completed"},
                        }
                    )
                )
                mock_run.assert_not_called()

    def test_non_git_workspace_and_git_error_do_not_break_stream(self) -> None:
        # self.workspace is NOT a git repository; edit_file in write mode prints one gray note and continues.
        plain_file = self.workspace / "note.txt"
        plain_file.write_text("hello\n", encoding="utf-8")
        (self.run_dir / "prompt.txt").write_text("Non-git workspace test\n", encoding="utf-8")
        events = [
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "edit_file",
                    "duration_seconds": 0.3,
                    "tool_info": {"name": "edit_file", "parameters": {"Path": str(plain_file)}},
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Subsequent response still prints.\n",
                },
            },
        ]
        (self.run_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
        )
        (self.run_dir / "result.json").write_text(
            json.dumps({"status": "completed", "session_id": "s-nongit", "elapsed_seconds": 0.5}),
            encoding="utf-8",
        )

        proc = self._run_display(runner="antigravity", mode="write")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        plain = HC_DISPLAY.strip_ansi(proc.stdout)
        self.assertIn("git diff unavailable", plain)
        self.assertIn("Subsequent response still prints.", plain)

        # Also verify git timeout / OSError falls back to one gray note line without raising.
        buf = io.StringIO()
        with mock.patch.object(HC_DISPLAY.sys, "stdout", buf):
            with mock.patch.object(
                HC_DISPLAY.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd="git", timeout=5.0),
            ):
                renderer = HC_DISPLAY.EventRenderer("antigravity", mode="write", workspace=self.workspace)
                renderer.handle_line(json.dumps(events[0]))
                renderer.handle_line(json.dumps(events[1]))
        out = buf.getvalue()
        self.assertIn("\x1b[90m", out)
        self.assertIn("git diff timed out", HC_DISPLAY.strip_ansi(out))
        self.assertIn("Subsequent response still prints.", HC_DISPLAY.strip_ansi(out))

    def test_garbled_gbk_recovery_and_normal_text_preservation(self) -> None:
        real_sample = json.loads(
            (FIXTURES_DIR / "codex-real-sample.jsonl").read_text(encoding="utf-8").splitlines()[4]
        )["item"]["aggregated_output"]
        recovered = HC_DISPLAY.recover_codex_output(real_sample)
        self.assertIn("桌面端里跑现有的", recovered)
        self.assertIn("调度、记录和质量门禁仍由 oil 技能负责", recovered)
        self.assertIn("已定决策", recovered)

        # Also verify Windows CP936 PUA + 0x80 Euro recovery (e.g. \ue76c + €).
        pua_sample = "ASCII銆?- **鍒嗚瘖**鎸変笅闈\ue76c€屽\ue178鏌ュ垎璇娿€嶄竴鑺傘€?"
        pua_recovered = HC_DISPLAY.recover_codex_output(pua_sample)
        self.assertIn("按下面「审查分诊」一节", pua_recovered)

        # Normal Chinese and English text must remain 100% identical (including "榻板长 180 cm").
        normal_samples = [
            "没",
            "也为",
            "榻板长 180 cm",
            "测试完成。",
            "检查工作树：已完成，共 3 项。",
            "English + 中文混合：status=completed, exit=0, 路径 C:\\temp\\测试.py",
            "价格 100€ 和表情 😀 保持原样",
        ]
        for sample in normal_samples:
            self.assertEqual(HC_DISPLAY.recover_codex_output(sample), sample)

        # Whole-output check: weak evidence mixed with normal Chinese stays intact.
        mixed = "测试完成，没有异常。\n## 宸插畾鍐崇瓥\n"
        self.assertEqual(HC_DISPLAY.recover_codex_output(mixed), mixed)

        # End-to-end codex command_execution output with "榻板长 180 cm" stays intact.
        buf = io.StringIO()
        with mock.patch.object(HC_DISPLAY.sys, "stdout", buf):
            renderer = HC_DISPLAY.EventRenderer("codex")
            renderer.handle_line(
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "cmd_taban",
                            "type": "command_execution",
                            "command": "echo check",
                            "aggregated_output": "榻板长 180 cm\n",
                            "exit_code": 0,
                            "status": "completed",
                        },
                    },
                    ensure_ascii=False,
                )
            )
        self.assertIn("榻板长 180 cm", HC_DISPLAY.strip_ansi(buf.getvalue()))

    def test_git_diff_uses_no_color_and_literal_pathspecs(self) -> None:
        self._init_git_repo()
        # Force git diff color in local repo config so missing --no-color would inject ANSI codes.
        self._run_git(["config", "color.diff", "always"])
        a_file = self.workspace / "a.txt"
        bracket_file = self.workspace / "[ab].txt"
        a_file.write_text("a_old\n", encoding="utf-8")
        bracket_file.write_text("bracket_old\n", encoding="utf-8")
        self._run_git(["add", "--", "a.txt", "[ab].txt"])
        self._run_git(["commit", "-m", "init"])

        # Modify ONLY a.txt; querying diff for [ab].txt must NOT match a.txt via globbing.
        a_file.write_text("a_new\n", encoding="utf-8")

        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._clean_git_env(), clear=True):
            with mock.patch.object(HC_DISPLAY.sys, "stdout", buf):
                renderer = HC_DISPLAY.EventRenderer("antigravity", mode="write", workspace=self.workspace)
                renderer.handle_line(
                    json.dumps(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_index": 1,
                                "state": "DONE",
                                "step_type": "tool",
                                "tool_name": "edit_file",
                                "duration_seconds": 0.1,
                                "tool_info": {"name": "edit_file", "parameters": {"Path": str(bracket_file)}},
                            },
                        }
                    )
                )
        plain_unmodified = HC_DISPLAY.strip_ansi(buf.getvalue())
        self.assertNotIn("diff a.txt", plain_unmodified)
        self.assertNotIn("-a_old", plain_unmodified)
        self.assertNotIn("+a_new", plain_unmodified)

        # Now modify [ab].txt too and verify --no-color keeps git's own ANSI out of diff lines.
        bracket_file.write_text("bracket_new\n", encoding="utf-8")
        buf2 = io.StringIO()
        with mock.patch.dict(os.environ, self._clean_git_env(), clear=True):
            with mock.patch.object(HC_DISPLAY.sys, "stdout", buf2):
                renderer2 = HC_DISPLAY.EventRenderer("antigravity", mode="write", workspace=self.workspace)
                renderer2.handle_line(
                    json.dumps(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_index": 2,
                                "state": "DONE",
                                "step_type": "tool",
                                "tool_name": "edit_file",
                                "duration_seconds": 0.1,
                                "tool_info": {"name": "edit_file", "parameters": {"Path": str(bracket_file)}},
                            },
                        }
                    )
                )
        out2 = buf2.getvalue()
        plain2 = HC_DISPLAY.strip_ansi(out2)
        self.assertIn("diff [ab].txt: +1 \u22121", plain2)
        self.assertIn("    -bracket_old", plain2)
        self.assertIn("    +bracket_new", plain2)
        self.assertNotIn("\\x1b[", plain2)

    def test_git_tests_ignore_inherited_git_repo_env_vars(self) -> None:
        bogus_git_dir = str(self.root / "nonexistent_git_dir")
        with mock.patch.dict(
            os.environ,
            {
                "GIT_DIR": bogus_git_dir,
                "GIT_WORK_TREE": bogus_git_dir,
                "GIT_INDEX_FILE": str(self.root / "nonexistent_index"),
            },
        ):
            self._init_git_repo()
            target = self.workspace / "file.txt"
            target.write_text("before\n", encoding="utf-8")
            self._run_git(["add", "file.txt"])
            self._run_git(["commit", "-m", "init"])
            target.write_text("after\n", encoding="utf-8")
            (self.run_dir / "prompt.txt").write_text("Env isolation\n", encoding="utf-8")
            (self.run_dir / "events.jsonl").write_text(
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 1,
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": "edit_file",
                            "duration_seconds": 0.1,
                            "tool_info": {"name": "edit_file", "parameters": {"Path": str(target)}},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (self.run_dir / "result.json").write_text(
                json.dumps({"status": "completed", "session_id": "s-env", "elapsed_seconds": 0.2}),
                encoding="utf-8",
            )
            proc = self._run_display(runner="antigravity", mode="write")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("diff file.txt: +1 \u22121", HC_DISPLAY.strip_ansi(proc.stdout))

    def test_colors_enabled_even_when_no_color_is_set(self) -> None:
        (self.run_dir / "prompt.txt").write_text("Color under NO_COLOR=1\n", encoding="utf-8")
        shutil.copyfile(FIXTURES_DIR / "codex-events.jsonl", self.run_dir / "events.jsonl")
        (self.run_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "failed",
                    "session_id": "s-color",
                    "elapsed_seconds": 1.0,
                    "error": "boom",
                }
            ),
            encoding="utf-8",
        )
        proc = self._run_display(
            runner="codex",
            mode="read",
            env_extra={"NO_COLOR": "1"},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("\x1b[39m", proc.stdout)
        self.assertIn("\x1b[1;36m", proc.stdout)
        self.assertIn("\x1b[32m", proc.stdout)
        self.assertIn("\x1b[90m", proc.stdout)
        self.assertIn("\x1b[1;31m", proc.stdout)
        self.assertIn("\x1b[0m", proc.stdout)


if __name__ == "__main__":
    unittest.main()
