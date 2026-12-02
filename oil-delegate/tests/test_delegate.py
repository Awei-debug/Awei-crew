from __future__ import annotations

import base64
import datetime as dt
import hashlib
import importlib.resources
import importlib.util
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "delegate.py"
HC_DISPLAY_PATH = Path(__file__).resolve().parent.parent / "scripts" / "hc_display.py"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SPEC = importlib.util.spec_from_file_location("delegate_under_test", SCRIPT_PATH)
DELEGATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DELEGATE)
RUNNERS = ("claude", "workbuddy", "antigravity", "codex", "opencode", "dsh", "grok", "kimi", "cursor")
_DISTLIB_T64_CACHE: bytes | None = None


def read_pid_file_when_ready(path: Path, timeout: float = 8.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            raw = path.read_text(encoding="utf-8")
            if raw.endswith("\n") and raw.strip().isdigit():
                return int(raw.strip())
        time.sleep(0.02)
    raise AssertionError(f"PID file not ready within {timeout}s: {path}")


def open_live_process_handle(pid: int) -> Any:
    if pid <= 0:
        raise AssertionError(f"Invalid PID: {pid}")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        # SYNCHRONIZE (0x00100000) | PROCESS_QUERY_LIMITED_INFORMATION (0x1000)
        handle = kernel32.OpenProcess(0x00101000, False, pid)
        if not handle:
            raise AssertionError(f"Process {pid} already exited or inaccessible (err={ctypes.get_last_error()})")
        return handle
    return pid


def close_process_handle(handle: Any) -> None:
    if os.name == "nt" and handle:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)


def is_handle_alive(handle: Any, timeout_ms: int = 0) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        return kernel32.WaitForSingleObject(handle, timeout_ms) == 0x00000102  # WAIT_TIMEOUT
    try:
        os.kill(int(handle), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def wait_handle_dead(handle: Any, timeout_seconds: float = 3.0) -> bool:
    if os.name == "nt":
        return not is_handle_alive(handle, timeout_ms=int(timeout_seconds * 1000))
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not is_handle_alive(handle):
            return True
        time.sleep(0.05)
    return not is_handle_alive(handle)


class TestJobObject:
    """Contain test-spawned processes and clean up the entire process tree in finally."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._kernel32: Any = None
        self._posix_procs: list[subprocess.Popen[Any]] = []
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _LARGE_INTEGER(ctypes.Structure):
                _fields_ = [("QuadPart", ctypes.c_longlong)]

            class _BASIC(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", _LARGE_INTEGER),
                    ("PerJobUserTimeLimit", _LARGE_INTEGER),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _IO(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _EXTENDED(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC),
                    ("IoInfo", _IO),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.TerminateJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                err = ctypes.get_last_error()
                raise RuntimeError(f"CreateJobObjectW failed (winerror={err})")
            info = _EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                err = ctypes.get_last_error()
                kernel32.CloseHandle(handle)
                raise RuntimeError(f"SetInformationJobObject failed (winerror={err})")
            self._kernel32 = kernel32
            self._handle = handle

    def assign(self, proc: subprocess.Popen[Any]) -> None:
        if os.name == "nt":
            import ctypes

            if not self._handle or self._kernel32 is None:
                raise RuntimeError("TestJobObject is not initialized")
            proc_handle = getattr(proc, "_handle", None)
            if not proc_handle:
                raise RuntimeError("Process handle unavailable for TestJobObject.assign")
            if not self._kernel32.AssignProcessToJobObject(self._handle, int(proc_handle)):
                err = ctypes.get_last_error()
                raise RuntimeError(f"AssignProcessToJobObject failed (winerror={err})")
        else:
            self._posix_procs.append(proc)

    def terminate_and_close(self) -> None:
        if os.name == "nt":
            if self._handle and self._kernel32 is not None:
                handle = self._handle
                self._handle = None
                try:
                    self._kernel32.TerminateJobObject(handle, 1)
                finally:
                    self._kernel32.CloseHandle(handle)
        else:
            for proc in self._posix_procs:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


def _kill_proc_fallback(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        proc.wait(timeout=3)
    except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
        pass
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def run_subprocess_bounded(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    job = TestJobObject()
    popen_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        **popen_kwargs,
    )
    try:
        job.assign(proc)
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        job.terminate_and_close()
        _kill_proc_fallback(proc)


def _get_t64_launcher() -> bytes:
    global _DISTLIB_T64_CACHE
    if _DISTLIB_T64_CACHE is None:
        _DISTLIB_T64_CACHE = (
            importlib.resources.files("pip._vendor.distlib")
            .joinpath("t64.exe")
            .read_bytes()
        )
    return _DISTLIB_T64_CACHE


def write_fake_executable(path: Path, source: str) -> Path:
    if os.name == "nt":
        exe_path = path if path.suffix.lower() == ".exe" else path.with_suffix(".exe")
        py_exe = f'"{sys.executable}"' if " " in sys.executable else sys.executable
        shebang = f"#!{py_exe}\n".encode("utf-8")
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("__main__.py", source.encode("utf-8"))
        exe_path.write_bytes(_get_t64_launcher() + shebang + zip_buf.getvalue())
        return exe_path
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path

FAKE_CLI = r'''#!{python}
import base64
import hashlib
import json
import os
import subprocess
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

runner = {runner!r}
args = sys.argv[1:]
if os.environ.get("FAKE_CHILD_PID"):
    with open(os.environ["FAKE_CHILD_PID"], "w", encoding="utf-8") as handle:
        handle.write(f"{{os.getpid()}}\n")
        handle.flush()
if os.environ.get("FAKE_CALL_LOG"):
    with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"runner": runner, "argv": args}}) + "\n")
if "--version" in args:
    print("fake-" + runner + "-1.0")
    raise SystemExit(0)
if args == ["models"] or "--list-models" in args:
    if os.environ.get("FAKE_MODELS_FAIL") == "1":
        sys.stderr.write("models listing failed\n")
        raise SystemExit(2)
    if runner == "antigravity":
        sys.stderr.write("Fetching available models...\n")
        print("gemini-4-carbon-medium\tGemini 4 Carbon (Medium)")
        print("gemini-4-carbon-high\tGemini 4 Carbon (High)")
        raise SystemExit(0)
    if runner == "grok":
        print("Default model: grok-4.6\n\nAvailable models:\n  * grok-4.6 (default)\n  - grok-4.5")
        raise SystemExit(0)
    if runner == "opencode":
        print("anthropic/claude-sonnet-4-5\nopenai/gpt-5")
        raise SystemExit(0)
    if runner == "cursor":
        if os.environ.get("FAKE_CURSOR_NO_MODELS") == "1":
            print("No models available for this account.")
        else:
            print("Available models:\n  - gpt-5 (default)\n  - sonnet-4-thinking")
        raise SystemExit(0)
if runner == "dsh" and "--help" in args:
    if os.environ.get("FAKE_DSH_LEGACY") == "1":
        print("--json --session-id")
    else:
        print("--json --session-id --permission-mode --approval-policy")
    raise SystemExit(0)
if os.environ.get("FAKE_SKIP_STDIN") == "1":
    stdin_bytes = b""
else:
    stdin_bytes = sys.stdin.buffer.read()
stdin_text = stdin_bytes.decode("utf-8", errors="replace")
record = os.environ.get("FAKE_RECORD")
if record:
    filtered_env = sorted(
        (k, v)
        for k, v in os.environ.items()
        if k not in ("FAKE_RECORD", "HC_TERMINAL_ID", "OIL_DELEGATE_HC", "OIL_DELEGATE_HC_BIN", "OIL_DELEGATE_HC_NAME")
    )
    env_digest = hashlib.sha256(
        json.dumps(filtered_env, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    with open(record, "w", encoding="utf-8") as handle:
        json.dump({{
            "runner": runner,
            "argv": args,
            "stdin": stdin_text,
            "stdin_b64": base64.b64encode(stdin_bytes).decode("ascii"),
            "cwd": os.getcwd(),
            "env_digest": env_digest,
            "sentinel_env": os.environ.get("OIL_DELEGATE_TEST_SENTINEL"),
            "permission": os.environ.get("OPENCODE_PERMISSION"),
            "dsh_mode": os.environ.get("DSH_PERMISSION_MODE"),
            "disable_background": os.environ.get("CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS"),
            "codebuddy_sandbox": os.environ.get("CODEBUDDY_IS_SANDBOX"),
        }}, handle)
if os.environ.get("FAKE_GRANDCHILD_PID"):
    gc_sleep = float(os.environ.get("FAKE_GRANDCHILD_STDOUT_SLEEP", "30"))
    gc_line = os.environ.get("FAKE_GRANDCHILD_STDOUT_LINE", "")
    gc_code = (
        "import sys, time; "
        f"line = {{gc_line!r}}; "
        "line and (sys.stdout.write(line), sys.stdout.flush()); "
        f"time.sleep({{gc_sleep!r}})"
    )
    child = subprocess.Popen([sys.executable, "-c", gc_code])
    with open(os.environ["FAKE_GRANDCHILD_PID"], "w", encoding="utf-8") as handle:
        handle.write(f"{{child.pid}}\n")
        handle.flush()
if os.environ.get("FAKE_LARGE_STDOUT_LINES"):
    count = int(os.environ["FAKE_LARGE_STDOUT_LINES"])
    for idx in range(count):
        print(json.dumps({{"type": "item.started", "item": {{"id": f"item_{{idx}}", "type": "command_execution", "command": "x" * 512}}}}))
    sys.stdout.flush()
if os.environ.get("FAKE_STREAM_READY_TEST"):
    print(json.dumps({{"type": "thread.started", "thread_id": "stream-session"}} if runner == "codex" else {{"event": "init", "conversation_id": "stream-session"}}), flush=True)
    sys.stderr.write("stderr line 1\n")
    sys.stderr.flush()
    with open(os.environ["FAKE_STREAM_READY_TEST"], "w", encoding="utf-8") as handle:
        handle.write("ready")
    time.sleep(float(os.environ.get("FAKE_STREAM_WAIT", "0.6")))
if os.environ.get("FAKE_SLEEP"):
    time.sleep(float(os.environ["FAKE_SLEEP"]))
if os.environ.get("FAKE_STDERR"):
    for err_line in os.environ["FAKE_STDERR"].splitlines():
        sys.stderr.write(err_line + "\n")
    sys.stderr.flush()
if os.environ.get("FAKE_FAIL") == "1":
    sys.stderr.write("fake failure\n")
    raise SystemExit(2)

session = None
for flag in ("--resume", "--conversation", "--session", "--session-id", "-S"):
    if flag in args:
        session = args[args.index(flag) + 1]
if runner == "codex" and "resume" in args:
    session = args[-2]
session = session or ("fake-" + runner + "-session")

if os.environ.get("FAKE_DSH_BAD_FINAL") == "1":
    print(json.dumps({{"type": "session", "sessionId": session}}))
    print(json.dumps({{"type": "final", "sessionId": session, "text": "", "reason": {{"kind": "error", "error": {{"message": "bad final"}}}}}}))
    raise SystemExit(0)

if os.environ.get("FAKE_CURSOR_BAD_SUBTYPE") == "1":
    print(json.dumps({{"type": "result", "subtype": "error_during_execution", "is_error": False, "result": "partial", "session_id": session}}))
    raise SystemExit(0)

if os.environ.get("FAKE_AGY_NO_RESULT") == "1":
    print(json.dumps({{"event": "init", "conversation_id": session, "init": {{"model": "gemini-4-hydrogen-xhigh"}}}}))
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": session, "step_index": 0, "state": "DONE", "step_type": "user_input"}}}}))
    raise SystemExit(0)

if os.environ.get("FAKE_AGY_BAD_STATUS") == "1":
    print(json.dumps({{"event": "init", "conversation_id": session, "init": {{}}}}))
    print(json.dumps({{"event": "result", "result": {{"conversation_id": session, "status": "FAILED", "error": "agy failed", "response": ""}}}}))
    raise SystemExit(0)

if os.environ.get("FAKE_EMPTY") == "1":
    if runner in ("claude", "workbuddy", "cursor"):
        print(json.dumps({{"type": "result", "subtype": "success", "session_id": session, "result": "", "is_error": False}}))
    elif runner == "antigravity":
        if "stream-json" in args and os.environ.get("FAKE_AGY_LEGACY") != "1":
            print(json.dumps({{"event": "init", "conversation_id": session, "init": {{}}}}))
            print(json.dumps({{"event": "result", "result": {{"conversation_id": session, "status": "SUCCESS", "response": ""}}}}))
        else:
            print(json.dumps({{"conversation_id": session, "status": "SUCCESS", "response": ""}}))
    elif runner == "grok":
        print(json.dumps({{"text": "", "stopReason": "end_turn", "sessionId": session}}))
    elif runner == "kimi":
        print(json.dumps({{"type": "session.resume_hint", "session_id": session}}))
    elif runner == "codex":
        print(json.dumps({{"type": "thread.started", "thread_id": session}}))
    elif runner == "opencode":
        print(json.dumps({{"type": "init", "sessionID": session}}))
    elif runner == "dsh":
        print(json.dumps({{"type": "session", "sessionId": session}}))
        print(json.dumps({{"type": "status", "phase": "turn_end", "reason": {{"kind": "completed"}}}}))
        print(json.dumps({{"type": "final", "text": ""}}))
    raise SystemExit(0)

if os.environ.get("FAKE_CODEX_FAIL_NO_DETAIL") == "1":
    print(json.dumps({{"type": "thread.started", "thread_id": session}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "partial"}}}}))
    print(json.dumps({{"type": "turn.failed"}}))
    raise SystemExit(0)

if runner in ("claude", "workbuddy", "cursor"):
    print(json.dumps({{"type": "result", "subtype": "success", "session_id": session, "result": "fake response", "is_error": False}}))
elif runner == "antigravity":
    if "stream-json" in args and os.environ.get("FAKE_AGY_LEGACY") != "1":
        print(json.dumps({{"event": "init", "conversation_id": session, "init": {{"model": "fake-agy"}}}}))
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": session, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "fake "}}}}))
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": session, "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "response"}}}}))
        print(json.dumps({{"event": "result", "result": {{"conversation_id": session, "status": "SUCCESS", "response": "fake response"}}}}))
    else:
        print(json.dumps({{"conversation_id": session, "status": "SUCCESS", "response": "fake response"}}))
elif runner == "grok":
    print(json.dumps({{"text": "fake response", "stopReason": "end_turn", "sessionId": session, "requestId": "fake-request"}}))
elif runner == "kimi":
    print(json.dumps({{"role": "assistant", "content": "fake response"}}))
    print(json.dumps({{"type": "session.resume_hint", "session_id": session}}))
elif runner == "codex":
    print(json.dumps({{"type": "thread.started", "thread_id": session}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "fake response"}}}}))
elif runner == "opencode":
    print(json.dumps({{"type": "text", "sessionID": session, "part": {{"text": "fake response"}}}}))
elif runner == "dsh":
    print(json.dumps({{"type": "session", "sessionId": session}}))
    print(json.dumps({{"type": "text", "text": "fake response"}}))
    print(json.dumps({{"type": "status", "phase": "turn_end", "reason": {{"kind": "completed"}}}}))
    print(json.dumps({{"type": "final", "text": "fake response"}}))
if os.environ.get("FAKE_EXIT_CODE"):
    sys.stdout.flush()
    sys.stderr.flush()
    raise SystemExit(int(os.environ["FAKE_EXIT_CODE"]))
'''


class DelegateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name).resolve()
        self.state_dir = self.root / "state"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.path_dir = self.root / "path"
        self.path_dir.mkdir()
        self.cwd_dir = self.root / "cwd"
        self.cwd_dir.mkdir()
        self.binaries = {runner: self.make_fake_cli(runner) for runner in RUNNERS}

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def make_fake_cli(self, runner: str) -> Path:
        return write_fake_executable(
            self.bin_dir / runner,
            FAKE_CLI.format(python=sys.executable, runner=runner),
        )

    def make_fake_hc(
        self,
        *,
        fail_first: bool = False,
        always_fail: bool = False,
        sleep_seconds: float = 0.0,
        directory: Path | None = None,
    ) -> tuple[Path, Path]:
        log_path = self.root / f"hc-calls-{time.monotonic_ns()}.jsonl"
        target_dir = directory or self.bin_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        source = (
            "import json, os, sys, time\n"
            "for _s in (sys.stdout, sys.stderr):\n"
            "    if hasattr(_s, 'reconfigure'):\n"
            "        _s.reconfigure(encoding='utf-8', errors='replace')\n"
            f"log_path = {str(log_path)!r}\n"
            "existing = []\n"
            "if os.path.exists(log_path):\n"
            "    with open(log_path, 'r', encoding='utf-8') as f:\n"
            "        existing = [line for line in f.read().splitlines() if line.strip()]\n"
            "with open(log_path, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'hc_terminal_id': os.environ.get('HC_TERMINAL_ID')}) + '\\n')\n"
            f"sleep_s = {sleep_seconds!r}\n"
            "if sleep_s > 0:\n"
            "    time.sleep(sleep_s)\n"
            f"if {always_fail!r}:\n"
            "    sys.stderr.write('simulated hc failure\\n')\n"
            "    raise SystemExit(1)\n"
            f"if {fail_first!r} and len(existing) == 0:\n"
            "    sys.stderr.write('duplicate terminal name\\n')\n"
            "    raise SystemExit(1)\n"
            "raise SystemExit(0)\n"
        )
        hc_path = write_fake_executable(target_dir / "hc", source)
        return hc_path, log_path

    def base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["OIL_DELEGATE_HOME"] = str(self.state_dir)
        # Every data root points into the fixture, including official CLI subprocesses.
        env["HOME"] = str(self.root / "home")
        if os.name == "nt":
            env["USERPROFILE"] = env["HOME"]
            env["LOCALAPPDATA"] = str(self.root / "localappdata")
            drive, home_tail = os.path.splitdrive(env["HOME"])
            if drive and home_tail:
                env["HOMEDRIVE"] = drive
                env["HOMEPATH"] = home_tail
        env["CODEX_HOME"] = str(self.root / "codex-home")
        env["KIMI_CODE_HOME"] = str(self.root / "kimi-home")
        env["CLAUDE_CONFIG_DIR"] = str(self.root / "claude-home")
        env["PATH"] = str(self.path_dir)
        for key in ("HC_TERMINAL_ID", "OIL_DELEGATE_HC", "OIL_DELEGATE_HC_BIN", "OIL_DELEGATE_HC_NAME"):
            env.pop(key, None)
        for key in list(env):
            if key.startswith("FAKE_"):
                env.pop(key, None)
        for runner, path in self.binaries.items():
            env[f"OIL_DELEGATE_{runner.upper()}_BIN"] = str(path)
        return env

    def run_cli(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
        remove_env: list[str] | None = None,
        cwd: str | Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        env = self.base_env()
        for key in remove_env or []:
            env.pop(key, None)
        env.update(extra_env or {})
        return run_subprocess_bounded(
            [sys.executable, str(SCRIPT_PATH), *args],
            env=env,
            cwd=self.cwd_dir if cwd is None else cwd,
            timeout=timeout,
        )

    def onboard_all(self) -> None:
        result = self.run_cli(
            "onboard",
            "--enable",
            ",".join(RUNNERS),
            "--default-runner",
            "ask",
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def run_task(
        self,
        runner: str,
        mode: str = "read",
        session: str | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: str = "20",
    ) -> subprocess.CompletedProcess[str]:
        args = [
            "run",
            "--runner",
            runner,
            "--workspace",
            str(self.workspace),
            "--mode",
            mode,
            "--prompt",
            "inspect the fixture",
            "--timeout",
            timeout,
        ]
        if session:
            args.extend(["--session", session])
        return self.run_cli(*args, extra_env=extra_env)

    def result_of(self, proc: subprocess.CompletedProcess[str]) -> dict:
        self.assertIn("result_path=", proc.stdout, msg=proc.stdout + proc.stderr)
        values = dict(
            line.split("=", 1)
            for line in proc.stdout.splitlines()
            if "=" in line
        )
        return json.loads(Path(values["result_path"]).read_text(encoding="utf-8"))

    def record_of(self) -> dict:
        return json.loads((self.root / "record.json").read_text(encoding="utf-8"))

    def test_scan_is_read_only_and_reports_nine_runners(self) -> None:
        result = self.run_cli("onboard", "--scan")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "NEEDS_ONBOARDING")
        self.assertEqual(set(payload["installed_runners"]), set(RUNNERS))
        self.assertTrue(payload["detected_runners"]["dsh"]["capabilities"]["json"])
        self.assertTrue(payload["detected_runners"]["dsh"]["capabilities"]["resume"])
        self.assertTrue(payload["detected_runners"]["dsh"]["capabilities"]["permission_flag"])
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_onboarding_choice_alias_default_and_merge(self) -> None:
        record_path = self.root / "record.json"
        direct = self.run_task("cc", extra_env={"FAKE_RECORD": str(record_path)})
        self.assertEqual(direct.returncode, 0, msg=direct.stderr)
        self.assertEqual(self.result_of(direct)["runner"], "claude")
        self.assertFalse((self.state_dir / "config.json").exists())
        record_path.unlink()

        missing_before = self.run_cli(
            "run",
            "--runner",
            "opencode",
            "--workspace",
            str(self.workspace),
            "--prompt",
            "inspect",
            remove_env=["OIL_DELEGATE_OPENCODE_BIN"],
        )
        self.assertEqual(missing_before.returncode, 1)
        self.assertIn("Command not found", missing_before.stderr)

        before = self.run_cli(
            "run",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "inspect",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(before.returncode, 10)
        before_payload = json.loads(before.stdout)
        self.assertEqual(before_payload["status"], "NEEDS_ONBOARDING")
        self.assertEqual(set(before_payload["installed_runners"]), set(RUNNERS))
        self.assertIn("detected_runners", before_payload)
        self.assertFalse((self.state_dir / "config.json").exists())
        self.assertFalse(record_path.exists())

        onboard = self.run_cli("onboard", "--enable", "claude,dsh", "--default-runner", "ask")
        self.assertEqual(onboard.returncode, 0, msg=onboard.stderr)
        choice = self.run_cli(
            "run",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "inspect",
        )
        self.assertEqual(choice.returncode, 11)
        self.assertEqual(json.loads(choice.stdout)["status"], "NEEDS_RUNNER_CHOICE")

        configured = self.run_cli("config", "--set-default-runner", "agy")
        self.assertEqual(configured.returncode, 0, msg=configured.stderr)
        self.assertEqual(json.loads(configured.stdout)["default_runner"], "antigravity")
        default_run = self.run_cli(
            "run",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "inspect",
        )
        self.assertEqual(default_run.returncode, 0, msg=default_run.stderr)
        self.assertEqual(self.result_of(default_run)["runner"], "antigravity")

        config_path = self.state_dir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["future_field"] = {"keep": True}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        again = self.run_cli(
            "onboard",
            "--enable",
            "claude,codebuddy,deepseek-harness,agy,claude",
            "--default-runner",
            "claude-code",
        )
        self.assertEqual(again.returncode, 0, msg=again.stderr)
        merged = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["future_field"], {"keep": True})
        self.assertEqual(merged["default_runner"], "claude")
        self.assertEqual(len(merged["enabled_runners"]), len(set(merged["enabled_runners"])))

    def test_short_aliases_work_in_onboarding_run_and_config(self) -> None:
        onboard = self.run_cli(
            "onboard",
            "--enable",
            "cc,wb,agy,dsh,claude,grok-build,kimi-code,cursor-cli",
            "--default-runner",
            "CC",
        )
        self.assertEqual(onboard.returncode, 0, msg=onboard.stderr)
        payload = json.loads(onboard.stdout)
        self.assertEqual(
            payload["enabled_runners"],
            ["claude", "workbuddy", "antigravity", "dsh", "grok", "kimi", "cursor"],
        )
        self.assertEqual(payload["default_runner"], "claude")
        self.assertIn("cc", payload["detected_runners"]["claude"]["aliases"])
        self.assertIn("wb", payload["detected_runners"]["workbuddy"]["aliases"])
        self.assertIn("anti", payload["detected_runners"]["antigravity"]["aliases"])
        self.assertIn("grok-build", payload["detected_runners"]["grok"]["aliases"])
        self.assertIn("kimi-code", payload["detected_runners"]["kimi"]["aliases"])
        self.assertIn("cursor-agent", payload["detected_runners"]["cursor"]["aliases"])
        self.assertIn("cursor-cli", payload["detected_runners"]["cursor"]["aliases"])

        for alias, canonical in (
            ("wb", "workbuddy"),
            ("kimi-code", "kimi"),
            ("anti", "antigravity"),
            ("cursor-agent", "cursor"),
            ("cursor-cli", "cursor"),
        ):
            with self.subTest(alias=alias):
                proc = self.run_task(alias, mode="write")
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(self.result_of(proc)["runner"], canonical)

        configured = self.run_cli("config", "--set-default-runner", "WB")
        self.assertEqual(configured.returncode, 0, msg=configured.stderr)
        self.assertEqual(json.loads(configured.stdout)["default_runner"], "workbuddy")

        binary = self.run_cli("config", "--set-bin", f"CC={self.binaries['claude']}")
        self.assertEqual(binary.returncode, 0, msg=binary.stderr)
        config_path = self.state_dir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["runner_paths"]["claude"], str(self.binaries["claude"]))
        cleared = self.run_cli("config", "--clear-bin", "cc")
        self.assertEqual(cleared.returncode, 0, msg=cleared.stderr)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertNotIn("claude", config["runner_paths"])

    def test_disabled_runner_is_not_silently_substituted(self) -> None:
        onboard = self.run_cli("onboard", "--enable", "claude", "--default-runner", "claude")
        self.assertEqual(onboard.returncode, 0, msg=onboard.stderr)
        result = self.run_task("codex")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not enabled", result.stderr)

    def test_all_runner_modes_and_resume(self) -> None:
        self.onboard_all()
        expected_read = {
            "claude": ["--permission-mode", "plan"],
            "workbuddy": ["--permission-mode", "plan"],
            "antigravity": ["--mode", "plan"],
            "codex": ["--sandbox", "read-only"],
            "opencode": ["--agent", "plan"],
            "dsh": ["--permission-mode", "read-only"],
            "grok": ["--permission-mode", "plan"],
            "cursor": ["--mode", "plan"],
        }
        expected_write = {
            "claude": ["--dangerously-skip-permissions"],
            "workbuddy": ["--permission-mode", "bypassPermissions"],
            "antigravity": ["--dangerously-skip-permissions"],
            "codex": ["--dangerously-bypass-approvals-and-sandbox"],
            "opencode": [],
            "dsh": ["--permission-mode", "danger-full-access"],
            "grok": ["--always-approve"],
            "kimi": [],
            "cursor": ["--force"],
        }
        resume_flags = {
            "claude": "--resume",
            "workbuddy": "--resume",
            "antigravity": "--conversation",
            "codex": "resume",
            "opencode": "--session",
            "dsh": "--session-id",
            "grok": "--resume",
            "kimi": "-S",
            "cursor": "--resume",
        }

        for runner in RUNNERS:
            if runner == "kimi":
                with self.subTest(runner=runner, mode="read_unsupported"):
                    proc = self.run_task(runner)
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn("cannot guarantee read-only", proc.stderr)
            else:
                with self.subTest(runner=runner, mode="read"):
                    record_path = self.root / "record.json"
                    proc = self.run_task(runner, extra_env={"FAKE_RECORD": str(record_path)})
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    result = self.result_of(proc)
                    record = self.record_of()
                    self.assertEqual(result["status"], "completed")
                    self.assertEqual(result["response"], "fake response")
                    self.assertEqual(result["session_id"], f"fake-{runner}-session")
                    self.assertEqual(record["cwd"], str(self.workspace))
                    self.assertIn(expected_read[runner], [record["argv"][i:i + len(expected_read[runner])] for i in range(len(record["argv"]))])
                    self.assertFalse(any("inspect the fixture" in part for part in result["command"]))
                    if runner in ("codex", "dsh"):
                        self.assertEqual(result["command"][-1], "-")
                    elif runner == "cursor":
                        self.assertIn("--trust", record["argv"])
                        self.assertNotIn("--force", record["argv"])
                        self.assertIn("inspect the fixture", record["stdin"])
                    else:
                        self.assertIn("<prompt>", result["command"])
                    for artifact in (result["output_path"], result["events_path"], result["raw_stdout_path"], result["stderr_path"]):
                        self.assertTrue(Path(artifact).is_file())
                    if runner == "opencode":
                        self.assertEqual(json.loads(record["permission"])["edit"], "deny")
                        self.assertEqual(json.loads(record["permission"])["bash"], "deny")
                    if runner == "workbuddy":
                        self.assertEqual(record["disable_background"], "1")

            with self.subTest(runner=runner, mode="write"):
                record_path = self.root / "record.json"
                proc = self.run_task(runner, mode="write", extra_env={"FAKE_RECORD": str(record_path)})
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                write_result = self.result_of(proc)
                record = self.record_of()
                if expected_write[runner]:
                    flags = expected_write[runner]
                    self.assertIn(flags, [record["argv"][i:i + len(flags)] for i in range(len(record["argv"]))])
                if runner == "opencode":
                    self.assertEqual(json.loads(record["permission"])["edit"], "allow")
                    self.assertEqual(json.loads(record["permission"])["bash"], "allow")
                    self.assertEqual(json.loads(record["permission"])["external_directory"], "allow")
                if runner == "dsh":
                    self.assertIn("--approval-policy", record["argv"])
                    self.assertIn("never", record["argv"])
                if runner == "workbuddy":
                    self.assertEqual(record["codebuddy_sandbox"], "1")
                if runner == "kimi":
                    self.assertNotIn("--auto", record["argv"])
                    self.assertIn("stream-json", record["argv"])
                if runner == "cursor":
                    self.assertIn("--trust", record["argv"])
                    self.assertIn("inspect the fixture", record["stdin"])

            with self.subTest(runner=runner, mode="resume"):
                record_path = self.root / "record.json"
                proc = self.run_task(
                    runner,
                    mode="write" if runner == "kimi" else "read",
                    session=write_result["session_id"],
                    extra_env={"FAKE_RECORD": str(record_path)},
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                resumed = self.result_of(proc)
                record = self.record_of()
                self.assertEqual(resumed["session_id"], write_result["session_id"])
                self.assertIn(resume_flags[runner], record["argv"])
                if runner == "codex":
                    self.assertIn('sandbox_mode="read-only"', record["argv"])

    def test_default_mode_is_full_access(self) -> None:
        # The parser leaves --mode empty so a role can supply its own mode; a plain run still writes.
        args = DELEGATE.build_parser().parse_args(["run", "--prompt", "inspect"])
        self.assertIsNone(args.mode)

        self.onboard_all()
        record_path = self.root / "record.json"
        proc = self.run_cli(
            "run",
            "--runner",
            "grok",
            "--workspace",
            str(self.workspace),
            "--prompt",
            "use default permissions",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(self.result_of(proc)["mode"], "write")
        record = self.record_of()
        self.assertIn("--always-approve", record["argv"])

    def run_role(self, role: str, *extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return self.run_cli(
            "run",
            "--role",
            role,
            "--workspace",
            str(self.workspace),
            "--prompt",
            "review the fixture",
            *extra,
            extra_env=env,
        )

    def test_role_is_asked_once_then_saved_and_review_roles_force_read_mode(self) -> None:
        self.onboard_all()
        asked = self.run_role("review", "--dry-run")
        self.assertEqual(asked.returncode, DELEGATE.EXIT_NEEDS_ROLE_CHOICE, msg=asked.stderr)
        payload = json.loads(asked.stdout)
        self.assertEqual(payload["status"], "NEEDS_ROLE_CHOICE")
        self.assertEqual(payload["mode"], "read")
        self.assertEqual(payload["candidates"][0], "host")
        self.assertNotIn("kimi", payload["candidates"])
        self.assertIn("kimi", json.loads(self.run_role("implement", "--dry-run").stdout)["candidates"])

        rejected = self.run_cli("config", "--set-role", "review=kimi")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("read-only", rejected.stderr)

        saved = self.run_cli("config", "--set-role", "review=cc")
        self.assertEqual(saved.returncode, 0, msg=saved.stderr)
        self.assertEqual(json.loads(saved.stdout)["roles"], {"review": ["claude"]})

        record_path = self.root / "record.json"
        proc = self.run_role("review", env={"FAKE_RECORD": str(record_path)})
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        result = self.result_of(proc)
        self.assertEqual((result["runner"], result["role"], result["mode"]), ("claude", "review", "read"))
        self.assertIn("plan", self.record_of()["argv"])

        conflict = self.run_role("review", "--mode", "write")
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("always runs in read mode", conflict.stderr)

        # An explicitly named runner wins over the saved one, but the role still decides the mode.
        explicit = self.run_role("review", "--runner", "codex", "--dry-run")
        self.assertEqual(
            (json.loads(explicit.stdout)["runner"], json.loads(explicit.stdout)["mode"]), ("codex", "read")
        )

    def test_host_role_and_diagnose_slots(self) -> None:
        # Host-only preferences work without onboarding or any installed runner.
        self.assertEqual(self.run_cli("config", "--set-role", "critique=host").returncode, 0)
        host = self.run_role("critique")
        self.assertEqual(host.returncode, DELEGATE.EXIT_USE_HOST, msg=host.stderr)
        self.assertEqual(json.loads(host.stdout)["status"], "USE_HOST")
        self.assertFalse((self.state_dir / "runs").exists())

        for bad in ("diagnose=codex", "diagnose=codex,codex", "review=claude,codex", "triage=codex"):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_cli("config", "--set-role", bad).returncode, 1)

        self.assertEqual(self.run_cli("config", "--set-role", "diagnose=host,codex").returncode, 0)
        self.assertEqual(self.run_role("diagnose").returncode, DELEGATE.EXIT_USE_HOST)
        second = self.run_role("diagnose", "--role-slot", "2", "--dry-run")
        self.assertEqual(second.returncode, 0, msg=second.stderr)
        self.assertEqual(json.loads(second.stdout)["runner"], "codex")
        self.assertEqual(self.run_role("diagnose", "--role-slot", "3", "--dry-run").returncode, 1)

    def test_role_warnings_reset_and_disabled_runner_cleanup(self) -> None:
        self.onboard_all()
        same = self.run_cli("config", "--set-role", "implement=codex", "--set-role", "review=codex")
        self.assertEqual(same.returncode, 0, msg=same.stderr)
        self.assertIn("same runner", json.loads(same.stdout)["warnings"][0])

        self.run_cli("config", "--set-role", "critique=host")
        self.assertEqual(self.run_cli("config", "--set-role", "review=ask").returncode, 0)
        roles = json.loads(self.run_cli("config").stdout)["roles"]
        self.assertEqual(roles, {"implement": ["codex"], "critique": ["host"]})

        narrowed = self.run_cli("config", "--set-enabled-runners", "claude")
        self.assertEqual(json.loads(narrowed.stdout)["roles"], {"critique": ["host"]})

    def test_dsh_legacy_permission_flags_use_environment(self) -> None:
        self.onboard_all()
        for mode, expected in (("read", "read-only"), ("write", "danger-full-access")):
            with self.subTest(mode=mode):
                record_path = self.root / "record.json"
                proc = self.run_task(
                    "dsh",
                    mode=mode,
                    extra_env={"FAKE_RECORD": str(record_path), "FAKE_DSH_LEGACY": "1"},
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                record = self.record_of()
                self.assertEqual(record["dsh_mode"], expected)
                self.assertNotIn("--permission-mode", record["argv"])

    def test_prompt_does_not_forbid_git_operations(self) -> None:
        prompt = DELEGATE.compose_prompt("inspect", self.workspace, "write", [])
        self.assertNotIn("Do not run git add", prompt)
        self.assertNotIn("git commit", prompt)
        self.assertNotIn("git push", prompt)
        self.assertNotIn("publish", prompt)
        self.assertIn("Final report", prompt)

    def test_dry_run_has_no_process_or_run_artifacts(self) -> None:
        self.onboard_all()
        record_path = self.root / "record.json"
        result = self.run_cli(
            "run",
            "--runner",
            "claude",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "do not execute",
            "--dry-run",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "DRY_RUN")
        self.assertFalse(record_path.exists())
        self.assertFalse((self.state_dir / "runs").exists())

    def test_failure_timeout_and_dsh_bad_final(self) -> None:
        self.onboard_all()
        failed = self.run_task("claude", extra_env={"FAKE_FAIL": "1"})
        self.assertEqual(failed.returncode, 2)
        failed_result = self.result_of(failed)
        self.assertEqual(failed_result["status"], "failed")
        self.assertIn("fake failure", failed_result["error"])

        timed = self.run_task(
            "antigravity",
            timeout="1",
            extra_env={"FAKE_SLEEP": "3"},
        )
        self.assertEqual(timed.returncode, 124)
        self.assertEqual(self.result_of(timed)["status"], "failed")

        bad_final = self.run_task("dsh", extra_env={"FAKE_DSH_BAD_FINAL": "1"})
        self.assertEqual(bad_final.returncode, 1)
        bad_result = self.result_of(bad_final)
        self.assertEqual(bad_result["status"], "failed")
        self.assertIn("bad final", bad_result["error"])

    def test_json_output_contract_and_resume_commands(self) -> None:
        self.onboard_all()
        # Fake CLIs live at custom paths, so only the arguments after the executable are compared.
        expected = {
            "claude": "--resume fake-claude-session",
            "antigravity": "--conversation fake-antigravity-session",
            "codex": "resume fake-codex-session",
            "opencode": "--session fake-opencode-session",
            "dsh": "tui --resume fake-dsh-session",
            "grok": "--resume fake-grok-session",
            "kimi": "-S fake-kimi-session",
            "cursor": "--resume fake-cursor-session",
        }
        for runner, command in expected.items():
            mode = "write" if runner == "kimi" else "read"
            proc = self.run_cli(
                "run", "--runner", runner, "--workspace", str(self.workspace), "--mode", mode,
                "--prompt", "inspect", "--json",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["contract_version"], 1)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["runner"], runner)
            self.assertTrue(payload["resume_command"].endswith(" " + command), msg=payload["resume_command"])
            stored = json.loads(Path(payload["result_path"]).read_text(encoding="utf-8"))
            self.assertEqual(stored["resume_command"], payload["resume_command"])

        dry = json.loads(
            self.run_cli(
                "run", "--runner", "agy", "--workspace", str(self.workspace), "--prompt", "x",
                "--dry-run", "--json",
            ).stdout
        )
        self.assertEqual((dry["status"], dry["runner"], dry["contract_version"]), ("DRY_RUN", "antigravity", 1))

    def test_json_mode_reports_errors_and_keeps_exit_codes(self) -> None:
        self.onboard_all()
        refused = self.run_cli(
            "run", "--runner", "kimi", "--workspace", str(self.workspace), "--mode", "read",
            "--prompt", "x", "--dry-run", "--json",
        )
        self.assertEqual(refused.returncode, 1)
        payload = json.loads(refused.stdout)
        self.assertEqual(payload["status"], "ERROR")
        self.assertTrue(payload["error"])

        timed = self.run_cli(
            "run", "--runner", "claude", "--workspace", str(self.workspace), "--prompt", "x",
            "--timeout", "1", "--json", extra_env={"FAKE_SLEEP": "3"},
        )
        self.assertEqual(timed.returncode, 124)
        self.assertEqual(json.loads(timed.stdout)["status"], "failed")

        choice = self.run_cli("run", "--workspace", str(self.workspace), "--prompt", "x", "--json")
        self.assertEqual(choice.returncode, 11)
        self.assertEqual(json.loads(choice.stdout)["status"], "NEEDS_RUNNER_CHOICE")

    def test_parallel_runs_use_distinct_result_paths(self) -> None:
        self.onboard_all()
        job = TestJobObject()
        popen_kwargs: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
        processes = []
        results = []
        try:
            for index in range(2):
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "run",
                        "--runner",
                        "claude",
                        "--workspace",
                        str(self.workspace),
                        "--mode",
                        "read",
                        "--prompt",
                        f"task {index}",
                    ],
                    cwd=str(self.cwd_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=self.base_env(),
                    **popen_kwargs,
                )
                job.assign(proc)
                processes.append(proc)
            for proc in processes:
                stdout, stderr = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, msg=stderr)
                values = dict(line.split("=", 1) for line in stdout.splitlines() if "=" in line)
                results.append(values["result_path"])
        finally:
            job.terminate_and_close()
            for proc in processes:
                try:
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        self.assertNotEqual(results[0], results[1])
        self.assertTrue(all(Path(path).is_file() for path in results))

    def test_secret_environment_is_not_copied_into_result(self) -> None:
        self.onboard_all()
        sentinel = "oil-delegate-test-sentinel"
        proc = self.run_task("dsh", extra_env={"DEEPSEEK_API_KEY": sentinel})
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        result = self.result_of(proc)
        self.assertNotIn(sentinel, json.dumps(result))
        self.assertNotIn(sentinel, Path(result["events_path"]).read_text(encoding="utf-8"))

    def test_entry_file_is_validated_and_included_only_in_prompt(self) -> None:
        self.onboard_all()
        missing = self.run_cli(
            "run",
            "--runner",
            "claude",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "inspect",
            "--file",
            "missing.py",
        )
        self.assertEqual(missing.returncode, 1)
        entry = self.workspace / "entry.py"
        entry.write_text("print('ok')\n", encoding="utf-8")
        record_path = self.root / "record.json"
        valid = self.run_cli(
            "run",
            "--runner",
            "claude",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "inspect",
            "--file",
            "entry.py",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(valid.returncode, 0, msg=valid.stderr)
        record = self.record_of()
        self.assertIn(str(entry), record["stdin"] + " ".join(record["argv"]))
        result = self.result_of(valid)
        self.assertNotIn(str(entry), " ".join(result["command"]))

    def test_empty_responses_are_failures_for_all_runners(self) -> None:
        self.onboard_all()
        for runner in RUNNERS:
            with self.subTest(runner=runner):
                proc = self.run_task(
                    runner,
                    mode="write" if runner == "kimi" else "read",
                    extra_env={"FAKE_EMPTY": "1"},
                )
                self.assertNotEqual(proc.returncode, 0)
                result = self.result_of(proc)
                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["error"])

    def test_codex_failure_without_detail_is_not_success(self) -> None:
        self.onboard_all()
        proc = self.run_task("codex", extra_env={"FAKE_CODEX_FAIL_NO_DETAIL": "1"})
        self.assertNotEqual(proc.returncode, 0)
        result = self.result_of(proc)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Codex turn failed", result["error"])

    def test_codex_prefers_macos_chatgpt_app_before_path(self) -> None:
        app_codex = self.root / "ChatGPT.app" / "Contents" / "Resources" / "codex-cli" / "bin" / "codex"
        app_codex.parent.mkdir(parents=True)
        app_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        app_codex.chmod(0o755)
        path_dir = self.root / "path-codex"
        path_dir.mkdir()
        path_codex = path_dir / "codex"
        path_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path_codex.chmod(0o755)

        with mock.patch.dict(os.environ, {"PATH": str(path_dir)}, clear=True):
            with mock.patch.object(DELEGATE.sys, "platform", "darwin"):
                with mock.patch.object(DELEGATE, "chatgpt_codex_candidates", return_value=(app_codex,)):
                    detected = DELEGATE.detect_binary("codex", DELEGATE.default_config())
                    self.assertEqual(detected["source"], "chatgpt-app")
                    self.assertEqual(detected["path"], str(app_codex))
                    configured = DELEGATE.detect_binary(
                        "codex",
                        {**DELEGATE.default_config(), "runner_paths": {"codex": str(path_codex)}},
                    )
                    self.assertEqual(configured["source"], "config")
                    self.assertEqual(configured["path"], str(path_codex.resolve()))
                with mock.patch.object(DELEGATE, "chatgpt_codex_candidates", return_value=(self.root / "missing",)):
                    fallback = DELEGATE.detect_binary("codex", DELEGATE.default_config())
                    self.assertEqual(fallback["source"], "PATH")
                    self.assertEqual(Path(fallback["path"]).resolve(), path_codex.resolve())
        resumed = DELEGATE.resume_command("codex", str(app_codex), "sid-1", source="chatgpt-app")
        self.assertEqual(resumed, f"{shlex.quote(str(app_codex))} resume sid-1")

    def test_set_bin_and_default_runner_in_same_request(self) -> None:
        missing = self.run_cli(
            "config",
            "--set-default-runner",
            "opencode",
            remove_env=["OIL_DELEGATE_OPENCODE_BIN"],
        )
        self.assertEqual(missing.returncode, 1)
        self.assertFalse((self.state_dir / "config.json").exists())

        configured = self.run_cli(
            "config",
            "--set-bin",
            f"opencode={self.binaries['opencode']}",
            "--set-default-runner",
            "opencode",
            remove_env=["OIL_DELEGATE_OPENCODE_BIN"],
        )
        self.assertEqual(configured.returncode, 0, msg=configured.stderr)
        payload = json.loads(configured.stdout)
        self.assertEqual(payload["default_runner"], "opencode")
        config = json.loads((self.state_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["runner_paths"]["opencode"], str(self.binaries["opencode"]))

    def test_config_and_runner_choice_skip_version_probes(self) -> None:
        call_log = self.root / "calls.jsonl"
        self.run_cli("onboard", "--enable", ",".join(RUNNERS), "--default-runner", "ask", extra_env={"FAKE_CALL_LOG": str(call_log)})
        call_log.unlink()

        configured = self.run_cli("config")
        self.assertEqual(configured.returncode, 0, msg=configured.stderr)
        self.assertFalse(call_log.exists())

        choice = self.run_cli("run", "--workspace", str(self.workspace), "--prompt", "x")
        self.assertEqual(choice.returncode, 11)
        self.assertFalse(call_log.exists())

    def test_stdout_aliases_share_one_file_and_no_timeout_config(self) -> None:
        self.onboard_all()
        proc = self.run_task("claude")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        result = self.result_of(proc)
        self.assertEqual(result["events_path"], result["raw_stdout_path"])
        self.assertTrue(Path(result["events_path"]).is_file())
        self.assertNotIn("run_timeout_seconds", DELEGATE.default_config())

    def test_cursor_bad_subtype_and_binary_isolation(self) -> None:
        self.onboard_all()
        bad_subtype = self.run_task("cursor", extra_env={"FAKE_CURSOR_BAD_SUBTYPE": "1"})
        self.assertEqual(bad_subtype.returncode, 1)
        bad_result = self.result_of(bad_subtype)
        self.assertEqual(bad_result["status"], "failed")
        self.assertTrue(bad_result["error"])

        isolated_dir = self.root / "ide-only-bin"
        isolated_dir.mkdir()
        for decoy_name in ("cursor", "agent"):
            write_fake_executable(isolated_dir / decoy_name, "#!/bin/sh\nexit 0\n")
        with mock.patch.dict(os.environ, {"PATH": str(isolated_dir)}, clear=True):
            with mock.patch.object(Path, "home", return_value=self.root / "empty-home"):
                detected = DELEGATE.detect_binary("cursor", DELEGATE.default_config())
        self.assertFalse(detected["installed"])
        self.assertIn("cursor-agent", detected["error"])

    def test_model_passthrough_for_all_nine_runners_new_and_resume(self) -> None:
        self.onboard_all()
        record_path = self.root / "record.json"
        sample_models = {
            "claude": "claude-opus-4-6",
            "workbuddy": "glm-5.1",
            "antigravity": "gemini-4-carbon-high",
            "codex": "gpt-5.4",
            "opencode": "anthropic/claude-sonnet-4-5",
            "grok": "grok-4.6",
            "kimi": "kimi-k3.1-pro",
            "cursor": "sonnet-4-thinking",
        }
        for runner, model_id in sample_models.items():
            mode = "write" if runner == "kimi" else "read"
            with self.subTest(runner=runner, phase="dry_run"):
                dry = self.run_cli(
                    "run",
                    "--runner",
                    runner,
                    "--model",
                    model_id,
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    mode,
                    "--prompt",
                    "preview model flag",
                    "--dry-run",
                    "--json",
                )
                self.assertEqual(dry.returncode, 0, msg=dry.stderr)
                dry_payload = json.loads(dry.stdout)
                self.assertEqual((dry_payload["model"], dry_payload["model_source"]), (model_id, "flag"))
                self.assertIn(
                    ["--model", model_id],
                    [dry_payload["command"][i:i + 2] for i in range(len(dry_payload["command"]) - 1)],
                )

            with self.subTest(runner=runner, phase="new"):
                proc = self.run_cli(
                    "run",
                    "--runner",
                    runner,
                    "--model",
                    model_id,
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    mode,
                    "--prompt",
                    "run with model",
                    extra_env={"FAKE_RECORD": str(record_path)},
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                kv = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
                self.assertEqual((kv["model"], kv["model_source"]), (model_id, "flag"))
                result = self.result_of(proc)
                self.assertEqual((result["model"], result["model_source"]), (model_id, "flag"))
                argv = self.record_of()["argv"]
                self.assertIn(["--model", model_id], [argv[i:i + 2] for i in range(len(argv) - 1)])

            with self.subTest(runner=runner, phase="resume"):
                resumed_model = model_id + "-next"
                resumed_proc = self.run_cli(
                    "run",
                    "--runner",
                    runner,
                    "--model",
                    resumed_model,
                    "--session",
                    result["session_id"],
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    mode,
                    "--prompt",
                    "resume with switched model",
                    "--json",
                    extra_env={"FAKE_RECORD": str(record_path)},
                )
                self.assertEqual(resumed_proc.returncode, 0, msg=resumed_proc.stdout + resumed_proc.stderr)
                resumed_payload = json.loads(resumed_proc.stdout)
                self.assertEqual((resumed_payload["model"], resumed_payload["model_source"]), (resumed_model, "flag"))
                self.assertEqual(resumed_payload["session_id"], result["session_id"])
                argv = self.record_of()["argv"]
                self.assertIn(["--model", resumed_model], [argv[i:i + 2] for i in range(len(argv) - 1)])
                if runner == "codex":
                    self.assertLess(argv.index("--model"), argv.index(result["session_id"]))

        record_path.unlink(missing_ok=True)
        for extra_flags in (["--dry-run", "--json"], []):
            with self.subTest(runner="dsh", flags=extra_flags):
                rejected = self.run_cli(
                    "run",
                    "--runner",
                    "dsh",
                    "--model",
                    "deepseek-reasoner",
                    "--workspace",
                    str(self.workspace),
                    "--prompt",
                    "must reject",
                    *extra_flags,
                    extra_env={"FAKE_RECORD": str(record_path)},
                )
                self.assertEqual(rejected.returncode, 1)
                combined = rejected.stdout + rejected.stderr
                self.assertIn("--model", combined)
                self.assertFalse(record_path.exists())

    def test_model_priority_flag_over_config_over_cli_default_and_clear(self) -> None:
        self.onboard_all()
        record_path = self.root / "record.json"

        baseline = self.run_cli(
            "run",
            "--runner",
            "agy",
            "--workspace",
            str(self.workspace),
            "--prompt",
            "baseline default",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(baseline.returncode, 0, msg=baseline.stderr)
        base_kv = dict(line.split("=", 1) for line in baseline.stdout.splitlines() if "=" in line)
        self.assertEqual((base_kv["model"], base_kv["model_source"]), ("", "cli-default"))
        base_result = self.result_of(baseline)
        self.assertIsNone(base_result["model"])
        self.assertEqual(base_result["model_source"], "cli-default")
        self.assertNotIn("--model", self.record_of()["argv"])

        saved = self.run_cli("config", "--set-model", "AGY=gemini-4-argon-medium")
        self.assertEqual(saved.returncode, 0, msg=saved.stderr)
        self.assertEqual(json.loads(saved.stdout)["runner_models"], {"antigravity": "gemini-4-argon-medium"})
        viewed = json.loads(self.run_cli("config").stdout)
        self.assertEqual(viewed["runner_models"], {"antigravity": "gemini-4-argon-medium"})

        from_config = self.run_cli(
            "run",
            "--runner",
            "antigravity",
            "--workspace",
            str(self.workspace),
            "--prompt",
            "use saved config model",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(from_config.returncode, 0, msg=from_config.stderr)
        cfg_result = self.result_of(from_config)
        self.assertEqual((cfg_result["model"], cfg_result["model_source"]), ("gemini-4-argon-medium", "config"))
        self.assertIn(
            ["--model", "gemini-4-argon-medium"],
            [self.record_of()["argv"][i:i + 2] for i in range(len(self.record_of()["argv"]) - 1)],
        )

        overridden = self.run_cli(
            "run",
            "--runner",
            "agy",
            "--model",
            "gemini-4-carbon-high",
            "--workspace",
            str(self.workspace),
            "--prompt",
            "override saved model",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(overridden.returncode, 0, msg=overridden.stderr)
        flag_result = self.result_of(overridden)
        self.assertEqual((flag_result["model"], flag_result["model_source"]), ("gemini-4-carbon-high", "flag"))
        self.assertIn(
            ["--model", "gemini-4-carbon-high"],
            [self.record_of()["argv"][i:i + 2] for i in range(len(self.record_of()["argv"]) - 1)],
        )

        cleared = self.run_cli("config", "--set-model", "agy=default")
        self.assertEqual(cleared.returncode, 0, msg=cleared.stderr)
        self.assertEqual(json.loads(cleared.stdout)["runner_models"], {})

        after_clear = self.run_cli(
            "run",
            "--runner",
            "agy",
            "--workspace",
            str(self.workspace),
            "--prompt",
            "back to cli default",
            extra_env={"FAKE_RECORD": str(record_path)},
        )
        self.assertEqual(after_clear.returncode, 0, msg=after_clear.stderr)
        cleared_result = self.result_of(after_clear)
        self.assertEqual((cleared_result["model"], cleared_result["model_source"]), (None, "cli-default"))
        self.assertNotIn("--model", self.record_of()["argv"])

        self.assertEqual(self.run_cli("config", "--set-model", "dsh=default").returncode, 0)
        for bad in ("dsh=deepseek-chat", "codex=", "codex", "unknown=gpt-5"):
            with self.subTest(bad_set_model=bad):
                self.assertEqual(self.run_cli("config", "--set-model", bad).returncode, 1)
        blank_flag = self.run_cli(
            "run", "--runner", "codex", "--model", "   ", "--workspace", str(self.workspace), "--prompt", "x"
        )
        self.assertEqual(blank_flag.returncode, 1)

    def test_effort_passthrough_priority_and_unsupported_rejection(self) -> None:
        self.onboard_all()
        expected_effort_flags = {
            "claude": ["--effort", "high"],
            "workbuddy": ["--effort", "high"],
            "antigravity": ["--effort", "high"],
            "codex": ["-c", 'model_reasoning_effort="high"'],
            "opencode": ["--variant", "high"],
            "grok": ["--effort", "high"],
        }
        for runner, expected in expected_effort_flags.items():
            with self.subTest(runner=runner):
                dry = self.run_cli(
                    "run",
                    "--runner",
                    runner,
                    "--effort",
                    "high",
                    "--workspace",
                    str(self.workspace),
                    "--prompt",
                    "effort preview",
                    "--dry-run",
                    "--json",
                )
                self.assertEqual(dry.returncode, 0, msg=dry.stderr)
                payload = json.loads(dry.stdout)
                self.assertEqual((payload["effort"], payload["effort_source"]), ("high", "flag"))
                self.assertIn(
                    expected,
                    [payload["command"][i:i + 2] for i in range(len(payload["command"]) - 1)],
                )

        self.assertEqual(self.run_cli("config", "--set-effort", "codex=xhigh").returncode, 0)
        cfg_dry = json.loads(
            self.run_cli(
                "run", "--runner", "codex", "--workspace", str(self.workspace),
                "--prompt", "x", "--dry-run", "--json",
            ).stdout
        )
        self.assertEqual((cfg_dry["effort"], cfg_dry["effort_source"]), ("xhigh", "config"))
        self.assertIn('model_reasoning_effort="xhigh"', cfg_dry["command"])
        self.assertEqual(self.run_cli("config", "--set-effort", "codex=default").returncode, 0)

        for unsupported in ("dsh", "kimi", "cursor"):
            with self.subTest(unsupported_effort=unsupported):
                self.assertEqual(self.run_cli("config", "--set-effort", f"{unsupported}=high").returncode, 1)
                mode = "write" if unsupported == "kimi" else "read"
                rejected = self.run_cli(
                    "run", "--runner", unsupported, "--effort", "high", "--mode", mode,
                    "--workspace", str(self.workspace), "--prompt", "x", "--dry-run",
                )
                self.assertEqual(rejected.returncode, 1)
                self.assertIn("--effort", rejected.stderr)

    def test_models_subcommand_for_all_nine_runners(self) -> None:
        self.run_cli("config", "--set-model", "agy=gemini-4-carbon-high")
        agy = self.run_cli("models", "--runner", "agy", "--json")
        self.assertEqual(agy.returncode, 0, msg=agy.stderr)
        agy_payload = json.loads(agy.stdout)
        self.assertEqual(agy_payload["status"], "OK")
        self.assertEqual(agy_payload["runner"], "antigravity")
        self.assertTrue(agy_payload["list_supported"])
        self.assertEqual(agy_payload["configured_model"], "gemini-4-carbon-high")
        self.assertEqual(
            agy_payload["models"],
            [
                {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
                {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
            ],
        )

        agy_text = self.run_cli("models", "--runner", "antigravity")
        self.assertEqual(agy_text.returncode, 0, msg=agy_text.stderr)
        self.assertIn("model=gemini-4-carbon-high\tGemini 4 Carbon (High)", agy_text.stdout)

        grok_payload = json.loads(self.run_cli("models", "--runner", "grok", "--json").stdout)
        self.assertEqual(grok_payload["cli_default_model"], "grok-4.6")
        self.assertEqual([m["id"] for m in grok_payload["models"]], ["grok-4.6", "grok-4.5"])
        self.assertTrue(grok_payload["models"][0]["is_default"])

        opencode_payload = json.loads(self.run_cli("models", "--runner", "opencode", "--json").stdout)
        self.assertEqual([m["id"] for m in opencode_payload["models"]], ["anthropic/claude-sonnet-4-5", "openai/gpt-5"])

        cursor_payload = json.loads(self.run_cli("models", "--runner", "cursor-cli", "--json").stdout)
        self.assertEqual([m["id"] for m in cursor_payload["models"]], ["gpt-5", "sonnet-4-thinking"])

        cursor_empty = json.loads(
            self.run_cli("models", "--runner", "cursor", "--json", extra_env={"FAKE_CURSOR_NO_MODELS": "1"}).stdout
        )
        self.assertEqual(cursor_empty["status"], "OK")
        self.assertEqual(cursor_empty["models"], [])
        self.assertIn("No models available", cursor_empty["note"])

        failed_list = self.run_cli("models", "--runner", "agy", "--json", extra_env={"FAKE_MODELS_FAIL": "1"})
        self.assertEqual(failed_list.returncode, 1)
        self.assertEqual(json.loads(failed_list.stdout)["status"], "ERROR")

        missing_bin = self.run_cli(
            "models", "--runner", "opencode", "--json", remove_env=["OIL_DELEGATE_OPENCODE_BIN"]
        )
        self.assertEqual(missing_bin.returncode, 1)

        call_log = self.root / "models_calls.jsonl"
        for runner in ("claude", "workbuddy", "codex", "kimi"):
            with self.subTest(no_list_runner=runner):
                proc = self.run_cli("models", "--runner", runner, "--json", extra_env={"FAKE_CALL_LOG": str(call_log)})
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], "NO_MODEL_LIST_COMMAND")
                self.assertTrue(payload["supports_model_flag"])
                self.assertFalse(payload["list_supported"])
                self.assertEqual(payload["models"], [])
                self.assertTrue(payload["docs_url"].startswith("https://"))
                self.assertTrue(payload["hint"])
        self.assertFalse(call_log.exists())

        dsh_models = json.loads(self.run_cli("models", "--runner", "deepseek", "--json").stdout)
        self.assertEqual(dsh_models["status"], "MODEL_FLAG_UNSUPPORTED")
        self.assertFalse(dsh_models["supports_model_flag"])
        self.assertFalse(dsh_models["list_supported"])
        self.assertEqual(dsh_models["models"], [])
        self.assertTrue(dsh_models["docs_url"].startswith("https://"))

    def test_timeout_kills_process_tree_including_grandchild(self) -> None:
        self.onboard_all()
        child_pid_file = self.root / "child.pid"
        grandchild_pid_file = self.root / "grandchild.pid"
        job = TestJobObject()
        popen_kwargs: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
        env = self.base_env()
        env.update(
            {
                "FAKE_SLEEP": "30",
                "FAKE_CHILD_PID": str(child_pid_file),
                "FAKE_GRANDCHILD_PID": str(grandchild_pid_file),
            }
        )
        proc: subprocess.Popen[str] | None = None
        child_handle: Any = None
        gc_handle: Any = None
        try:
            started = time.monotonic()
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "run",
                    "--runner",
                    "codex",
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    "read",
                    "--prompt",
                    "inspect the fixture",
                    "--timeout",
                    "1",
                ],
                cwd=str(self.cwd_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
                **popen_kwargs,
            )
            job.assign(proc)
            child_pid = read_pid_file_when_ready(child_pid_file)
            gc_pid = read_pid_file_when_ready(grandchild_pid_file)
            child_handle = open_live_process_handle(child_pid)
            gc_handle = open_live_process_handle(gc_pid)
            self.assertTrue(is_handle_alive(child_handle))
            self.assertTrue(is_handle_alive(gc_handle))

            stdout, stderr = proc.communicate(timeout=15)
            elapsed = time.monotonic() - started
            self.assertEqual(proc.returncode, 124, msg=stderr)
            self.assertLess(elapsed, 10.0)
            timed = subprocess.CompletedProcess([], proc.returncode, stdout, stderr)
            self.assertEqual(self.result_of(timed)["status"], "failed")
            self.assertTrue(wait_handle_dead(child_handle, timeout_seconds=2.0))
            self.assertTrue(wait_handle_dead(gc_handle, timeout_seconds=2.0))
        finally:
            close_process_handle(gc_handle)
            close_process_handle(child_handle)
            job.terminate_and_close()
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    def test_codex_no_daemon_before_exec_on_new_and_resume(self) -> None:
        self.onboard_all()
        record_path = self.root / "record.json"
        for mode in ("read", "write"):
            with self.subTest(phase="new", mode=mode):
                proc = self.run_task("codex", mode=mode, extra_env={"FAKE_RECORD": str(record_path)})
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                argv = self.record_of()["argv"]
                self.assertIn("--no-daemon", argv)
                self.assertIn("exec", argv)
                self.assertLess(argv.index("--no-daemon"), argv.index("exec"))
            with self.subTest(phase="resume", mode=mode):
                proc = self.run_task(
                    "codex",
                    mode=mode,
                    session="codex-sid-1",
                    extra_env={"FAKE_RECORD": str(record_path)},
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                argv = self.record_of()["argv"]
                self.assertIn("--no-daemon", argv)
                self.assertIn("exec", argv)
                self.assertLess(argv.index("--no-daemon"), argv.index("exec"))

    def test_antigravity_stream_json_args_and_parsing(self) -> None:
        self.onboard_all()
        record_path = self.root / "record.json"
        for session in (None, "agy-sid-1"):
            with self.subTest(session=session):
                proc = self.run_task(
                    "agy",
                    session=session,
                    extra_env={"FAKE_RECORD": str(record_path)},
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                argv = self.record_of()["argv"]
                idx = argv.index("--output-format")
                self.assertEqual(argv[idx + 1], "stream-json")

        fixture_text = (FIXTURES_DIR / "agy-stream-json.jsonl").read_text(encoding="utf-8")
        result_events = [
            json.loads(line)["result"]
            for line in fixture_text.splitlines()
            if line.strip() and json.loads(line).get("event") == "result"
        ]
        self.assertTrue(result_events)
        parsed_stream = DELEGATE.parse_runner_output("antigravity", fixture_text, "", 0, None)
        parsed_legacy = DELEGATE.parse_runner_output(
            "antigravity", json.dumps(result_events[-1]), "", 0, None
        )
        self.assertEqual(parsed_stream["status"], "completed")
        self.assertEqual(
            (parsed_stream["status"], parsed_stream["session_id"], parsed_stream["response"]),
            (parsed_legacy["status"], parsed_legacy["session_id"], parsed_legacy["response"]),
        )

        # Multiple result events pick the last one.
        multi_stream = "\n".join(
            [
                json.dumps({"event": "init", "conversation_id": "cid-multi"}),
                json.dumps({"event": "result", "result": {"conversation_id": "cid-multi", "status": "SUCCESS", "response": "first"}}),
                json.dumps({"event": "result", "result": {"conversation_id": "cid-multi", "status": "SUCCESS", "response": "second"}}),
            ]
        )
        parsed_multi = DELEGATE.parse_runner_output("antigravity", multi_stream, "", 0, None)
        self.assertEqual((parsed_multi["status"], parsed_multi["response"]), ("completed", "second"))

        # Missing result event fails with "CLI did not return a JSON result", keeping session_id from init/step_update.
        init_only = json.dumps({"event": "init", "conversation_id": "cid-from-init", "init": {}})
        parsed_init = DELEGATE.parse_runner_output("antigravity", init_only, "", 0, None)
        self.assertEqual(parsed_init["status"], "failed")
        self.assertEqual(parsed_init["session_id"], "cid-from-init")
        self.assertIn("CLI did not return a JSON result", parsed_init["error"])

        step_only = json.dumps(
            {"event": "step_update", "step_update": {"conversation_id": "cid-from-step", "step_index": 0, "state": "DONE", "step_type": "user_input"}}
        )
        parsed_step = DELEGATE.parse_runner_output("antigravity", step_only, "", 0, None)
        self.assertEqual(parsed_step["status"], "failed")
        self.assertEqual(parsed_step["session_id"], "cid-from-step")
        self.assertIn("CLI did not return a JSON result", parsed_step["error"])

        no_res_proc = self.run_task("agy", extra_env={"FAKE_AGY_NO_RESULT": "1"})
        self.assertNotEqual(no_res_proc.returncode, 0)
        no_res = self.result_of(no_res_proc)
        self.assertEqual(no_res["status"], "failed")
        self.assertEqual(no_res["session_id"], "fake-antigravity-session")
        self.assertIn("CLI did not return a JSON result", no_res["error"])

        bad_status_proc = self.run_task("agy", extra_env={"FAKE_AGY_BAD_STATUS": "1"})
        self.assertNotEqual(bad_status_proc.returncode, 0)
        bad_status = self.result_of(bad_status_proc)
        self.assertEqual(bad_status["status"], "failed")
        self.assertIn("agy failed", bad_status["error"])

        legacy_proc = self.run_task("agy", extra_env={"FAKE_AGY_LEGACY": "1"})
        self.assertEqual(legacy_proc.returncode, 0, msg=legacy_proc.stderr)
        legacy_res = self.result_of(legacy_proc)
        self.assertEqual(legacy_res["status"], "completed")
        self.assertEqual(legacy_res["response"], "fake response")

    def test_hc_env_validation_and_trigger_conditions(self) -> None:
        self.onboard_all()
        hc_path, hc_log = self.make_fake_hc()

        for bad_val in ("invalid", "true", "false", "1", "   "):
            with self.subTest(bad_hc=bad_val):
                bad = self.run_task("codex", extra_env={"OIL_DELEGATE_HC": bad_val})
                self.assertEqual(bad.returncode, 1)
                self.assertIn("OIL_DELEGATE_HC", bad.stderr)
                bad_json = self.run_cli(
                    "run", "--runner", "codex", "--workspace", str(self.workspace),
                    "--prompt", "x", "--json", extra_env={"OIL_DELEGATE_HC": bad_val},
                )
                self.assertEqual(bad_json.returncode, 1)
                self.assertEqual(json.loads(bad_json.stdout)["status"], "ERROR")

        # Missing any one of the 3 conditions must NOT invoke hc.
        no_term = self.run_task("codex", extra_env={"OIL_DELEGATE_HC_BIN": str(hc_path)})
        self.assertEqual(no_term.returncode, 0, msg=no_term.stderr)
        self.assertFalse(hc_log.exists())

        empty_term = self.run_task(
            "codex",
            extra_env={"HC_TERMINAL_ID": "  ", "OIL_DELEGATE_HC_BIN": str(hc_path)},
        )
        self.assertEqual(empty_term.returncode, 0, msg=empty_term.stderr)
        self.assertFalse(hc_log.exists())

        wrong_runner = self.run_task(
            "claude",
            extra_env={"HC_TERMINAL_ID": "term-1", "OIL_DELEGATE_HC_BIN": str(hc_path)},
        )
        self.assertEqual(wrong_runner.returncode, 0, msg=wrong_runner.stderr)
        self.assertFalse(hc_log.exists())

        hc_off = self.run_task(
            "codex",
            extra_env={
                "HC_TERMINAL_ID": "term-1",
                "OIL_DELEGATE_HC": "off",
                "OIL_DELEGATE_HC_BIN": str(hc_path),
            },
        )
        self.assertEqual(hc_off.returncode, 0, msg=hc_off.stderr)
        self.assertFalse(hc_log.exists())

        # When all 3 conditions hold, check exact command line for codex & agy, including PATH fallback.
        path_hc_dir = self.root / "path-hc"
        _, path_hc_log = self.make_fake_hc(directory=path_hc_dir)
        for runner, expected_runner, prefix, use_path in (
            ("codex", "codex", "codex", False),
            ("agy", "antigravity", "agy", True),
        ):
            with self.subTest(runner=runner, use_path=use_path):
                env = self.base_env()
                env.update({"HC_TERMINAL_ID": "term-42", "OIL_DELEGATE_HC": "auto"})
                if use_path:
                    env["PATH"] = str(path_hc_dir)
                    active_log = path_hc_log
                else:
                    env["OIL_DELEGATE_HC_BIN"] = str(hc_path)
                    active_log = hc_log
                if active_log.exists():
                    active_log.unlink()
                job = TestJobObject()
                popen_kwargs: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
                delegate_proc = subprocess.Popen(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "run",
                        "--runner",
                        runner,
                        "--model",
                        "test-model",
                        "--workspace",
                        str(self.workspace),
                        "--mode",
                        "read",
                        "--prompt",
                        "inspect hc invocation",
                        "--timeout",
                        "20",
                    ],
                    cwd=str(self.cwd_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=env,
                    **popen_kwargs,
                )
                try:
                    job.assign(delegate_proc)
                    delegate_pid = delegate_proc.pid
                    stdout, stderr = delegate_proc.communicate(timeout=20)
                finally:
                    job.terminate_and_close()
                    _kill_proc_fallback(delegate_proc)
                proc = subprocess.CompletedProcess([], delegate_proc.returncode, stdout, stderr)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                result = self.result_of(proc)
                run_dir = Path(result["result_path"]).parent
                self.assertFalse((run_dir / "hc-display.log").exists())
                calls = [json.loads(line) for line in active_log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["cwd"], str(self.workspace))
                self.assertEqual(calls[0]["hc_terminal_id"], "term-42")
                argv = calls[0]["argv"]
                self.assertNotIn("--rm", argv)
                self.assertNotIn("--keep", argv)
                self.assertEqual(argv[:4], ["run", "--bg", "--no-notify", "--name"])
                self.assertRegex(argv[4], rf"^{prefix}-\d{{6}}$")
                self.assertEqual(argv[5:8], ["--cwd", str(self.workspace), "--"])
                self.assertEqual(argv[8:12], [sys.executable, "-X", "utf8", str(HC_DISPLAY_PATH)])
                self.assertEqual(
                    argv[12:],
                    [
                        "--run-dir",
                        str(run_dir),
                        "--runner",
                        expected_runner,
                        "--model",
                        "test-model",
                        "--mode",
                        "read",
                        "--workspace",
                        str(self.workspace),
                        "--pid",
                        str(delegate_pid),
                        "--timeout",
                        "20",
                    ],
                )

    def test_hc_retry_and_failure_fallback_writes_only_log(self) -> None:
        self.onboard_all()
        retry_hc, retry_log = self.make_fake_hc(fail_first=True)
        proc = self.run_task(
            "codex",
            extra_env={"HC_TERMINAL_ID": "term-1", "OIL_DELEGATE_HC_BIN": str(retry_hc)},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = self.result_of(proc)
        run_dir = Path(res["result_path"]).parent
        self.assertFalse((run_dir / "hc-display.log").exists())
        calls = [json.loads(line) for line in retry_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 2)
        first_name = calls[0]["argv"][4]
        second_name = calls[1]["argv"][4]
        run_id = run_dir.name
        self.assertEqual(second_name, f"{first_name}-{run_id[-4:]}")

        # Twice failed: task completes normally, stdout/stderr clean, only hc-display.log added.
        fail_hc, fail_log = self.make_fake_hc(always_fail=True)
        failed_hc_proc = self.run_task(
            "agy",
            extra_env={"HC_TERMINAL_ID": "term-1", "OIL_DELEGATE_HC_BIN": str(fail_hc)},
        )
        self.assertEqual(failed_hc_proc.returncode, 0, msg=failed_hc_proc.stderr)
        self.assertEqual(failed_hc_proc.stderr, "")
        self.assertNotIn("hc", failed_hc_proc.stdout)
        fail_res = self.result_of(failed_hc_proc)
        self.assertEqual(fail_res["status"], "completed")
        fail_run_dir = Path(fail_res["result_path"]).parent
        files = {p.name for p in fail_run_dir.iterdir()}
        self.assertEqual(
            files,
            {"prompt.txt", "stderr.log", "events.jsonl", "output.md", "result.json", "hc-display.log"},
        )
        log_lines = (fail_run_dir / "hc-display.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(log_lines), 1)
        self.assertIn("hc exited 1", log_lines[0])
        self.assertEqual(len(fail_log.read_text(encoding="utf-8").splitlines()), 2)

        # Missing hc binary: task completes normally, hc-display.log written.
        missing_hc_proc = self.run_task(
            "codex",
            extra_env={
                "HC_TERMINAL_ID": "term-1",
                "OIL_DELEGATE_HC_BIN": str(self.root / "nonexistent-hc.exe"),
            },
        )
        self.assertEqual(missing_hc_proc.returncode, 0, msg=missing_hc_proc.stderr)
        self.assertEqual(missing_hc_proc.stderr, "")
        missing_dir = Path(self.result_of(missing_hc_proc)["result_path"]).parent
        self.assertTrue((missing_dir / "hc-display.log").is_file())

        # Timeout >10s (patched timeout in-process): task completes normally, hc-display.log written.
        slow_hc, _ = self.make_fake_hc(sleep_seconds=5.0)
        timeout_run_dir = self.state_dir / "runs" / "timeout-test"
        timeout_run_dir.mkdir(parents=True)
        with mock.patch.dict(
            os.environ,
            {**self.base_env(), "HC_TERMINAL_ID": "term-1", "OIL_DELEGATE_HC_BIN": str(slow_hc)},
            clear=True,
        ):
            with mock.patch.object(DELEGATE, "HC_LAUNCH_TIMEOUT_SECONDS", 0.3):
                started = time.monotonic()
                opened = DELEGATE.launch_hc_display(
                    runner="codex",
                    model=None,
                    mode="read",
                    workspace=self.workspace,
                    run_dir=timeout_run_dir,
                    run_id="20261202T120000-abcd1234ef",
                )
                elapsed = time.monotonic() - started
        self.assertFalse(opened)
        self.assertLess(elapsed, 3.0)
        self.assertIn("timed out", (timeout_run_dir / "hc-display.log").read_text(encoding="utf-8"))

    def test_hc_display_streaming_parity_and_live_flush(self) -> None:
        self.onboard_all()
        hc_path, _ = self.make_fake_hc()
        ignore_keys = {
            "started_at",
            "finished_at",
            "elapsed_seconds",
            "output_path",
            "result_path",
            "events_path",
            "raw_stdout_path",
            "stderr_path",
        }

        for runner in ("codex", "agy"):
            with self.subTest(runner=runner):
                off_proc = self.run_task(
                    runner,
                    extra_env={"FAKE_STDERR": "warn 1\nwarn 2"},
                )
                on_proc = self.run_task(
                    runner,
                    extra_env={
                        "FAKE_STDERR": "warn 1\nwarn 2",
                        "HC_TERMINAL_ID": "term-parity",
                        "OIL_DELEGATE_HC_BIN": str(hc_path),
                    },
                )
                self.assertEqual(off_proc.returncode, 0, msg=off_proc.stderr)
                self.assertEqual(on_proc.returncode, 0, msg=on_proc.stderr)
                off_res = self.result_of(off_proc)
                on_res = self.result_of(on_proc)
                off_dir = Path(off_res["result_path"]).parent
                on_dir = Path(on_res["result_path"]).parent

                for fname in ("events.jsonl", "stderr.log", "output.md"):
                    self.assertEqual(
                        (on_dir / fname).read_text(encoding="utf-8"),
                        (off_dir / fname).read_text(encoding="utf-8"),
                        msg=f"mismatch in {fname} for {runner}",
                    )
                off_cmp = {k: v for k, v in off_res.items() if k not in ignore_keys}
                on_cmp = {k: v for k, v in on_res.items() if k not in ignore_keys}
                self.assertEqual(on_cmp, off_cmp)

        # Verify events.jsonl and stderr.log receive flushed lines BEFORE CLI finishes.
        before_dirs = set((self.state_dir / "runs").iterdir())
        ready_flag = self.root / "stream_ready.txt"
        env = self.base_env()
        env.update(
            {
                "HC_TERMINAL_ID": "term-live",
                "OIL_DELEGATE_HC_BIN": str(hc_path),
                "FAKE_STREAM_READY_TEST": str(ready_flag),
                "FAKE_STREAM_WAIT": "1.2",
            }
        )
        job = TestJobObject()
        popen_kwargs: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
        proc = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "run",
                "--runner",
                "codex",
                "--workspace",
                str(self.workspace),
                "--mode",
                "read",
                "--prompt",
                "stream check",
            ],
            cwd=str(self.cwd_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            **popen_kwargs,
        )
        try:
            job.assign(proc)
            deadline = time.monotonic() + 8.0
            while not ready_flag.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready_flag.is_file())
            time.sleep(0.15)
            new_dirs = [p for p in (self.state_dir / "runs").iterdir() if p not in before_dirs]
            self.assertEqual(len(new_dirs), 1)
            live_events = (new_dirs[0] / "events.jsonl").read_text(encoding="utf-8")
            live_stderr = (new_dirs[0] / "stderr.log").read_text(encoding="utf-8")
            self.assertIn("stream-session", live_events)
            self.assertIn("stderr line 1", live_stderr)
            self.assertFalse((new_dirs[0] / "result.json").exists())
            stdout, stderr = proc.communicate(timeout=15)
        finally:
            job.terminate_and_close()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            _kill_proc_fallback(proc)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        self.assertIn("status=completed", stdout)

    def test_missing_runner_ignores_cwd_and_host_path(self) -> None:
        host_dir = self.root / "host-path"
        host_dir.mkdir()
        write_fake_executable(host_dir / "opencode", "raise SystemExit(0)\n")
        caller_cwd = self.root / "caller-cwd-decoy"
        caller_cwd.mkdir()
        write_fake_executable(caller_cwd / "opencode", "raise SystemExit(0)\n")

        host_home = self.root / "host-profile"
        (host_home / ".local" / "bin").mkdir(parents=True)
        (host_home / ".kimi-code" / "bin").mkdir(parents=True)
        write_fake_executable(host_home / ".local" / "bin" / "opencode", "raise SystemExit(0)\n")
        write_fake_executable(host_home / ".kimi-code" / "bin" / "kimi", "raise SystemExit(0)\n")

        host_localappdata = self.root / "host-localappdata"
        (host_localappdata / "cursor-agent").mkdir(parents=True)
        write_fake_executable(host_localappdata / "cursor-agent" / "cursor-agent", "raise SystemExit(0)\n")

        host_overrides: dict[str, str] = {
            "PATH": f"{host_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(host_home),
            "USERPROFILE": str(host_home),
            "LOCALAPPDATA": str(host_localappdata),
        }
        drive, tail = os.path.splitdrive(str(host_home))
        if drive and tail:
            host_overrides["HOMEDRIVE"] = drive
            host_overrides["HOMEPATH"] = tail

        prev_cwd = os.getcwd()
        try:
            os.chdir(caller_cwd)
            with mock.patch.dict(os.environ, host_overrides):
                base = self.base_env()
                self.assertNotIn(str(host_dir), base["PATH"])
                self.assertEqual(Path(base["HOME"]), self.root / "home")
                if os.name == "nt":
                    self.assertEqual(Path(base["USERPROFILE"]), self.root / "home")
                    self.assertEqual(Path(base["LOCALAPPDATA"]), self.root / "localappdata")
                    self.assertNotEqual(Path(base["USERPROFILE"]), host_home)
                    self.assertNotEqual(Path(base["LOCALAPPDATA"]), host_localappdata)
                for runner, env_key in (
                    ("opencode", "OIL_DELEGATE_OPENCODE_BIN"),
                    ("kimi", "OIL_DELEGATE_KIMI_BIN"),
                    ("cursor", "OIL_DELEGATE_CURSOR_BIN"),
                ):
                    proc = self.run_cli(
                        "run",
                        "--runner",
                        runner,
                        "--workspace",
                        str(self.workspace),
                        "--prompt",
                        "inspect",
                        remove_env=[env_key],
                    )
                    self.assertEqual(proc.returncode, 1, msg=f"{runner}: {proc.stderr}")
                    self.assertIn("Command not found", proc.stderr, msg=runner)

                # Confirm fixed-directory lookups resolve inside fixture home/localappdata, not host.
                fix_local_bin = self.root / "home" / ".local" / "bin"
                fix_kimi_bin = self.root / "home" / ".kimi-code" / "bin"
                fix_cursor_dir = self.root / "localappdata" / "cursor-agent"
                fix_local_bin.mkdir(parents=True, exist_ok=True)
                fix_kimi_bin.mkdir(parents=True, exist_ok=True)
                fix_cursor_dir.mkdir(parents=True, exist_ok=True)
                created = {
                    "opencode": write_fake_executable(fix_local_bin / "opencode", "raise SystemExit(0)\n"),
                    "kimi": write_fake_executable(fix_kimi_bin / "kimi", "raise SystemExit(0)\n"),
                    "cursor": write_fake_executable(fix_cursor_dir / "cursor-agent", "raise SystemExit(0)\n"),
                }
                try:
                    scan_proc = self.run_cli(
                        "onboard",
                        "--scan",
                        remove_env=[
                            "OIL_DELEGATE_OPENCODE_BIN",
                            "OIL_DELEGATE_KIMI_BIN",
                            "OIL_DELEGATE_CURSOR_BIN",
                        ],
                    )
                    self.assertEqual(scan_proc.returncode, 0, msg=scan_proc.stderr)
                    detected = json.loads(scan_proc.stdout)["detected_runners"]
                    for runner, bin_path in created.items():
                        self.assertTrue(detected[runner]["installed"], msg=runner)
                        self.assertEqual(detected[runner]["source"], "known-path", msg=runner)
                        self.assertEqual(Path(detected[runner]["path"]), bin_path.resolve(), msg=runner)
                finally:
                    for bin_path in created.values():
                        bin_path.unlink(missing_ok=True)
        finally:
            os.chdir(prev_cwd)

    def test_timeout_does_not_execute_cwd_or_env_taskkill(self) -> None:
        if os.name != "nt":
            self.skipTest("taskkill is Windows-specific")
        self.onboard_all()
        cwd_marker = self.root / "cwd_taskkill_ran.txt"
        write_fake_executable(
            self.workspace / "taskkill",
            f"with open({str(cwd_marker)!r}, 'w', encoding='utf-8') as f:\n    f.write('ran')\nraise SystemExit(0)\n",
        )
        fake_win = self.root / "fake-win"
        (fake_win / "System32").mkdir(parents=True)
        env_marker = self.root / "env_taskkill_ran.txt"
        write_fake_executable(
            fake_win / "System32" / "taskkill",
            f"with open({str(env_marker)!r}, 'w', encoding='utf-8') as f:\n    f.write('ran')\nraise SystemExit(0)\n",
        )
        child_pid_file = self.root / "cwd_child.pid"
        grandchild_pid_file = self.root / "cwd_grandchild.pid"
        job = TestJobObject()
        env = self.base_env()
        env.update(
            {
                "SystemRoot": str(fake_win),
                "WINDIR": str(fake_win),
                "FAKE_SLEEP": "30",
                "FAKE_CHILD_PID": str(child_pid_file),
                "FAKE_GRANDCHILD_PID": str(grandchild_pid_file),
            }
        )
        proc: subprocess.Popen[str] | None = None
        child_handle: Any = None
        gc_handle: Any = None
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "run",
                    "--runner",
                    "codex",
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    "read",
                    "--prompt",
                    "cwd taskkill check",
                    "--timeout",
                    "1",
                ],
                cwd=str(self.workspace),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            job.assign(proc)
            child_pid = read_pid_file_when_ready(child_pid_file)
            gc_pid = read_pid_file_when_ready(grandchild_pid_file)
            child_handle = open_live_process_handle(child_pid)
            gc_handle = open_live_process_handle(gc_pid)
            self.assertTrue(is_handle_alive(child_handle))
            self.assertTrue(is_handle_alive(gc_handle))

            _, stderr = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 124, msg=stderr)
            self.assertFalse(cwd_marker.exists())
            self.assertFalse(env_marker.exists())
            self.assertTrue(wait_handle_dead(child_handle, timeout_seconds=2.0))
            self.assertTrue(wait_handle_dead(gc_handle, timeout_seconds=2.0))
        finally:
            close_process_handle(gc_handle)
            close_process_handle(child_handle)
            job.terminate_and_close()
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass

        # Also verify fallback terminate_process directly ignores corrupted SystemRoot/WINDIR.
        with mock.patch.dict(os.environ, {"SystemRoot": str(fake_win), "WINDIR": str(fake_win)}):
            fallback_job = TestJobObject()
            fb_gc_file = self.root / "fb_gc.pid"
            fb_proc: subprocess.Popen[str] | None = None
            fb_c_handle: Any = None
            fb_gc_handle: Any = None
            try:
                fb_proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import subprocess, sys, time; "
                            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                            f"open({str(fb_gc_file)!r}, 'w').write(f'{{gc.pid}}\\n'); "
                            "time.sleep(30)"
                        ),
                    ],
                    cwd=str(self.workspace),
                )
                fallback_job.assign(fb_proc)
                fb_gc_pid = read_pid_file_when_ready(fb_gc_file)
                fb_c_handle = open_live_process_handle(fb_proc.pid)
                fb_gc_handle = open_live_process_handle(fb_gc_pid)
                DELEGATE.terminate_process(fb_proc)
                self.assertFalse(env_marker.exists())
                self.assertFalse(cwd_marker.exists())
                self.assertTrue(wait_handle_dead(fb_c_handle, timeout_seconds=2.0))
                self.assertTrue(wait_handle_dead(fb_gc_handle, timeout_seconds=2.0))
            finally:
                close_process_handle(fb_gc_handle)
                close_process_handle(fb_c_handle)
                fallback_job.terminate_and_close()
                if fb_proc is not None:
                    try:
                        fb_proc.wait(timeout=3)
                    except (OSError, subprocess.TimeoutExpired):
                        pass

    def test_bounded_helper_reaps_process_tree_on_timeout(self) -> None:
        child_pid_file = self.root / "bounded_child.pid"
        grandchild_pid_file = self.root / "bounded_gc.pid"
        script = (
            "import os, subprocess, sys, time\n"
            f"open({str(child_pid_file)!r}, 'w').write(f'{{os.getpid()}}\\n')\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(grandchild_pid_file)!r}, 'w').write(f'{{gc.pid}}\\n')\n"
            "time.sleep(30)\n"
        )
        handle_holder: list[Any] = []

        def open_handles_when_ready() -> None:
            c_pid = read_pid_file_when_ready(child_pid_file)
            gc_pid = read_pid_file_when_ready(grandchild_pid_file)
            handle_holder.append(open_live_process_handle(c_pid))
            handle_holder.append(open_live_process_handle(gc_pid))

        import threading
        watcher = threading.Thread(target=open_handles_when_ready, daemon=True)
        watcher.start()
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                run_subprocess_bounded([sys.executable, "-c", script], cwd=self.cwd_dir, timeout=1.0)
            watcher.join(timeout=2.0)
            self.assertEqual(len(handle_holder), 2)
            self.assertTrue(wait_handle_dead(handle_holder[0], timeout_seconds=2.0))
            self.assertTrue(wait_handle_dead(handle_holder[1], timeout_seconds=2.0))
        finally:
            for h in handle_holder:
                close_process_handle(h)

    def test_f4_streaming_unified_collection_matrix(self) -> None:
        self.onboard_all()
        hc_path, _ = self.make_fake_hc()
        ignore_result_keys = {
            "started_at",
            "finished_at",
            "elapsed_seconds",
            "output_path",
            "result_path",
            "events_path",
            "raw_stdout_path",
            "stderr_path",
        }

        def assert_parity(off_proc: subprocess.CompletedProcess[str], on_proc: subprocess.CompletedProcess[str], off_rec: dict, on_rec: dict) -> None:
            self.assertEqual(on_proc.returncode, off_proc.returncode, msg=f"off={off_proc.stderr}\non={on_proc.stderr}")
            off_res = self.result_of(off_proc)
            on_res = self.result_of(on_proc)
            off_dir = Path(off_res["result_path"]).parent
            on_dir = Path(on_res["result_path"]).parent
            for fname in ("events.jsonl", "stderr.log", "output.md"):
                self.assertEqual(
                    (on_dir / fname).read_bytes(),
                    (off_dir / fname).read_bytes(),
                    msg=f"raw bytes mismatch in {fname}",
                )
            self.assertEqual(
                {k: v for k, v in on_res.items() if k not in ignore_result_keys},
                {k: v for k, v in off_res.items() if k not in ignore_result_keys},
            )
            self.assertEqual(on_rec["argv"], off_rec["argv"])
            self.assertEqual(on_rec["stdin_b64"], off_rec["stdin_b64"])
            self.assertEqual(on_rec["cwd"], off_rec["cwd"])
            self.assertEqual(on_rec["env_digest"], off_rec["env_digest"])
            self.assertEqual(on_rec["sentinel_env"], off_rec["sentinel_env"])
            self.assertNotIn("env", on_rec)
            self.assertNotIn("env", off_rec)

        # 1) Normal completion parity + F14 secret env values NOT written to FAKE_RECORD.
        secret_val = "oil-secret-must-not-appear-in-record"
        sentinel_val = "expected-sentinel-value"
        rec_off = self.root / "rec_norm_off.json"
        rec_on = self.root / "rec_norm_on.json"
        p_off = self.run_task(
            "codex",
            extra_env={
                "FAKE_RECORD": str(rec_off),
                "FAKE_STDERR": "line A\nline B",
                "OIL_DELEGATE_TEST_SECRET": secret_val,
                "OIL_DELEGATE_TEST_SENTINEL": sentinel_val,
            },
        )
        p_on = self.run_task(
            "codex",
            extra_env={
                "FAKE_RECORD": str(rec_on),
                "FAKE_STDERR": "line A\nline B",
                "OIL_DELEGATE_TEST_SECRET": secret_val,
                "OIL_DELEGATE_TEST_SENTINEL": sentinel_val,
                "HC_TERMINAL_ID": "term-f4",
                "OIL_DELEGATE_HC_BIN": str(hc_path),
            },
        )
        rec_off_raw = rec_off.read_text("utf-8")
        rec_on_raw = rec_on.read_text("utf-8")
        self.assertNotIn(secret_val, rec_off_raw)
        self.assertNotIn(secret_val, rec_on_raw)
        off_rec_obj = json.loads(rec_off_raw)
        on_rec_obj = json.loads(rec_on_raw)
        self.assertEqual(off_rec_obj["sentinel_env"], sentinel_val)
        assert_parity(p_off, p_on, off_rec_obj, on_rec_obj)

        # 2) Timeout parity (child + grandchild handles opened while alive; both dead before test job cleanup).
        c_pid_file = self.root / "f4_to_c.pid"
        gc_pid_file = self.root / "f4_to_gc.pid"
        to_results: list[tuple[subprocess.CompletedProcess[str], dict]] = []
        for label, extra in (
            ("off", {}),
            ("on", {"HC_TERMINAL_ID": "term-f4", "OIL_DELEGATE_HC_BIN": str(hc_path)}),
        ):
            rec_file = self.root / f"f4_to_rec_{label}.json"
            job = TestJobObject()
            popen_kwargs: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
            env = self.base_env()
            env.update(
                {
                    "FAKE_SLEEP": "30",
                    "FAKE_CHILD_PID": str(c_pid_file),
                    "FAKE_GRANDCHILD_PID": str(gc_pid_file),
                    "FAKE_RECORD": str(rec_file),
                    **extra,
                }
            )
            proc: subprocess.Popen[str] | None = None
            c_handle: Any = None
            gc_handle: Any = None
            try:
                started = time.monotonic()
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "run",
                        "--runner",
                        "codex",
                        "--workspace",
                        str(self.workspace),
                        "--mode",
                        "read",
                        "--prompt",
                        "inspect the fixture",
                        "--timeout",
                        "1",
                    ],
                    cwd=str(self.cwd_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=env,
                    **popen_kwargs,
                )
                job.assign(proc)
                c_pid = read_pid_file_when_ready(c_pid_file)
                gc_pid = read_pid_file_when_ready(gc_pid_file)
                c_handle = open_live_process_handle(c_pid)
                gc_handle = open_live_process_handle(gc_pid)
                self.assertTrue(is_handle_alive(c_handle))
                self.assertTrue(is_handle_alive(gc_handle))
                stdout, stderr = proc.communicate(timeout=15)
                self.assertLess(time.monotonic() - started, 8.0)
                self.assertEqual(proc.returncode, 124)
                self.assertTrue(wait_handle_dead(c_handle, timeout_seconds=2.0))
                self.assertTrue(wait_handle_dead(gc_handle, timeout_seconds=2.0))
                to_results.append(
                    (subprocess.CompletedProcess([], proc.returncode, stdout, stderr), json.loads(rec_file.read_text("utf-8")))
                )
            finally:
                close_process_handle(gc_handle)
                close_process_handle(c_handle)
                job.terminate_and_close()
                if proc is not None:
                    try:
                        proc.wait(timeout=3)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                for pf in (gc_pid_file, c_pid_file):
                    pf.unlink(missing_ok=True)
        assert_parity(to_results[0][0], to_results[1][0], to_results[0][1], to_results[1][1])

        # 3) Root exits early (exit 3) while grandchild holds stdout -> killed by delegate Job Object (Windows only),
        #    no truncated stdout, grandchild dead BEFORE test job cleanup, root exit code 3 preserved.
        if os.name == "nt":
            gc_hold_procs: list[tuple[subprocess.CompletedProcess[str], dict]] = []
            gc_hold_pid_file = self.root / "f4_hold_gc.pid"
            for label, extra in (
                ("off", {}),
                ("on", {"HC_TERMINAL_ID": "term-f4", "OIL_DELEGATE_HC_BIN": str(hc_path)}),
            ):
                rec_file = self.root / f"f4_hold_rec_{label}.json"
                job = TestJobObject()
                popen_kwargs = {}
                env = self.base_env()
                env.update(
                    {
                        "FAKE_GRANDCHILD_PID": str(gc_hold_pid_file),
                        "FAKE_GRANDCHILD_STDOUT_SLEEP": "20",
                        "FAKE_GRANDCHILD_STDOUT_LINE": json.dumps({"type": "turn.completed"}) + "\n",
                        "FAKE_EXIT_CODE": "3",
                        "FAKE_RECORD": str(rec_file),
                        **extra,
                    }
                )
                proc = None
                gc_handle = None
                try:
                    started = time.monotonic()
                    proc = subprocess.Popen(
                        [
                            sys.executable,
                            str(SCRIPT_PATH),
                            "run",
                            "--runner",
                            "codex",
                            "--workspace",
                            str(self.workspace),
                            "--mode",
                            "read",
                            "--prompt",
                            "inspect the fixture",
                            "--timeout",
                            "15",
                        ],
                        cwd=str(self.cwd_dir),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        env=env,
                        **popen_kwargs,
                    )
                    job.assign(proc)
                    gc_pid = read_pid_file_when_ready(gc_hold_pid_file)
                    gc_handle = open_live_process_handle(gc_pid)
                    self.assertTrue(is_handle_alive(gc_handle))
                    stdout, stderr = proc.communicate(timeout=15)
                    elapsed = time.monotonic() - started
                    self.assertLess(elapsed, 8.5)
                    self.assertEqual(proc.returncode, 3, msg=stderr)
                    # Assert grandchild already terminated by delegate.py BEFORE test job cleanup runs!
                    self.assertTrue(wait_handle_dead(gc_handle, timeout_seconds=2.0))
                    completed_proc = subprocess.CompletedProcess([], proc.returncode, stdout, stderr)
                    events_text = Path(self.result_of(completed_proc)["events_path"]).read_text("utf-8")
                    self.assertIn("turn.completed", events_text)
                    gc_hold_procs.append((completed_proc, json.loads(rec_file.read_text("utf-8"))))
                finally:
                    close_process_handle(gc_handle)
                    job.terminate_and_close()
                    _kill_proc_fallback(proc)
                    gc_hold_pid_file.unlink(missing_ok=True)
            assert_parity(gc_hold_procs[0][0], gc_hold_procs[1][0], gc_hold_procs[0][1], gc_hold_procs[1][1])

        # 4) Child ignores huge stdin without deadlock (both via CLI and >256KB in-process execute_run).
        cli_prompt = "x" * (24 * 1024)
        huge_procs: list[tuple[subprocess.CompletedProcess[str], dict]] = []
        for label, extra in (
            ("off", {}),
            ("on", {"HC_TERMINAL_ID": "term-f4", "OIL_DELEGATE_HC_BIN": str(hc_path)}),
        ):
            rec_file = self.root / f"f4_stdin_rec_{label}.json"
            started = time.monotonic()
            proc = self.run_cli(
                "run",
                "--runner",
                "codex",
                "--workspace",
                str(self.workspace),
                "--mode",
                "read",
                "--prompt",
                cli_prompt,
                "--timeout",
                "10",
                timeout=15.0,
                extra_env={
                    "FAKE_SKIP_STDIN": "1",
                    "FAKE_SLEEP": "0.3",
                    "FAKE_LARGE_STDOUT_LINES": "120",
                    "FAKE_RECORD": str(rec_file),
                    **extra,
                },
            )
            self.assertLess(time.monotonic() - started, 8.0)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            huge_procs.append((proc, json.loads(rec_file.read_text("utf-8"))))
        assert_parity(huge_procs[0][0], huge_procs[1][0], huge_procs[0][1], huge_procs[1][1])

        # Also exercise >256KB stdin directly via execute_run (bypasses Windows 32KB CreateProcess CLI limit).
        huge_stdin_prompt = "y" * (280 * 1024)
        config = DELEGATE.load_config(self.state_dir)
        inproc_results: list[tuple[int, dict, Path]] = []
        for label, extra in (
            ("off", {}),
            ("on", {"HC_TERMINAL_ID": "term-f4-256k", "OIL_DELEGATE_HC_BIN": str(hc_path)}),
        ):
            rec_file = self.root / f"f4_256k_rec_{label}.json"
            args = DELEGATE.build_parser().parse_args(
                [
                    "run",
                    "--runner",
                    "codex",
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    "read",
                    "--prompt",
                    huge_stdin_prompt,
                    "--timeout",
                    "10",
                ]
            )
            with mock.patch.dict(
                os.environ,
                {
                    **self.base_env(),
                    "FAKE_SKIP_STDIN": "1",
                    "FAKE_SLEEP": "0.3",
                    "FAKE_RECORD": str(rec_file),
                    **extra,
                },
                clear=True,
            ):
                buf = io.StringIO()
                started = time.monotonic()
                with contextlib.redirect_stdout(buf):
                    rc = DELEGATE.execute_run(args, self.state_dir, config)
                self.assertLess(time.monotonic() - started, 8.0)
            self.assertEqual(rc, 0)
            kv = dict(line.split("=", 1) for line in buf.getvalue().splitlines() if "=" in line)
            res_path = Path(kv["result_path"])
            inproc_results.append((rc, json.loads(res_path.read_text("utf-8")), res_path.parent))
        self.assertEqual(inproc_results[0][0], inproc_results[1][0])
        for fname in ("events.jsonl", "stderr.log", "output.md"):
            self.assertEqual(
                (inproc_results[1][2] / fname).read_bytes(),
                (inproc_results[0][2] / fname).read_bytes(),
            )
        self.assertEqual(
            {k: v for k, v in inproc_results[1][1].items() if k not in ignore_result_keys},
            {k: v for k, v in inproc_results[0][1].items() if k not in ignore_result_keys},
        )

    @unittest.skipUnless(os.name == "nt", "Windows Job Object KILL_ON_JOB_CLOSE behavior")
    def test_f4_delegate_killed_terminates_cli_and_grandchild(self) -> None:
        self.onboard_all()
        child_pid_file = self.root / "kill_delegate_c.pid"
        grandchild_pid_file = self.root / "kill_delegate_gc.pid"
        job = TestJobObject()
        popen_kwargs: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
        env = self.base_env()
        env.update(
            {
                "FAKE_SLEEP": "30",
                "FAKE_CHILD_PID": str(child_pid_file),
                "FAKE_GRANDCHILD_PID": str(grandchild_pid_file),
            }
        )
        proc: subprocess.Popen[str] | None = None
        c_handle: Any = None
        gc_handle: Any = None
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "run",
                    "--runner",
                    "codex",
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    "read",
                    "--prompt",
                    "kill parent check",
                    "--timeout",
                    "30",
                ],
                cwd=str(self.cwd_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
                **popen_kwargs,
            )
            job.assign(proc)
            c_pid = read_pid_file_when_ready(child_pid_file)
            gc_pid = read_pid_file_when_ready(grandchild_pid_file)
            c_handle = open_live_process_handle(c_pid)
            gc_handle = open_live_process_handle(gc_pid)
            self.assertTrue(is_handle_alive(c_handle))
            self.assertTrue(is_handle_alive(gc_handle))

            # Force-kill ONLY delegate.py; its Job Object (KILL_ON_JOB_CLOSE) must terminate CLI & grandchild.
            proc.kill()
            proc.wait(timeout=3)
            self.assertTrue(wait_handle_dead(c_handle, timeout_seconds=3.0))
            self.assertTrue(wait_handle_dead(gc_handle, timeout_seconds=3.0))
        finally:
            close_process_handle(gc_handle)
            close_process_handle(c_handle)
            job.terminate_and_close()
            if proc is not None:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                try:
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    @unittest.skipUnless(os.name == "nt", "Windows Job Object and taskkill fallback")
    def test_f4_job_fallback_uses_taskkill_and_checks_returncode(self) -> None:
        self.onboard_all()
        # 1) Job creation failure falls back to taskkill and still kills child + grandchild (guarded by outer TestJobObject).
        c_pid_file = self.root / "fb_c.pid"
        gc_pid_file = self.root / "fb_gc.pid"
        args = DELEGATE.build_parser().parse_args(
            [
                "run",
                "--runner",
                "codex",
                "--workspace",
                str(self.workspace),
                "--mode",
                "read",
                "--prompt",
                "job fallback",
                "--timeout",
                "1",
            ]
        )
        config = DELEGATE.load_config(self.state_dir)
        handle_holder: list[Any] = []
        import threading

        stop_watching = threading.Event()

        def watch_pids() -> None:
            deadline = time.monotonic() + 8.0
            while not stop_watching.is_set() and time.monotonic() < deadline:
                if (
                    c_pid_file.is_file()
                    and c_pid_file.read_text(encoding="utf-8").endswith("\n")
                    and gc_pid_file.is_file()
                    and gc_pid_file.read_text(encoding="utf-8").endswith("\n")
                ):
                    c_pid = int(c_pid_file.read_text(encoding="utf-8").strip())
                    gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
                    handle_holder.append(open_live_process_handle(c_pid))
                    handle_holder.append(open_live_process_handle(gc_pid))
                    return
                time.sleep(0.02)

        outer_job = TestJobObject()
        real_popen = DELEGATE.subprocess.Popen
        spawned_procs: list[subprocess.Popen[Any]] = []

        def tracked_popen(*popen_args: Any, **popen_kwargs: Any) -> subprocess.Popen[Any]:
            spawned = real_popen(*popen_args, **popen_kwargs)
            spawned_procs.append(spawned)
            try:
                outer_job.assign(spawned)
            except Exception:
                _kill_proc_fallback(spawned)
                raise
            return spawned

        watcher = threading.Thread(target=watch_pids, daemon=True)
        watcher.start()
        try:
            with mock.patch.dict(
                os.environ,
                {
                    **self.base_env(),
                    "FAKE_SLEEP": "30",
                    "FAKE_CHILD_PID": str(c_pid_file),
                    "FAKE_GRANDCHILD_PID": str(gc_pid_file),
                },
                clear=True,
            ):
                with mock.patch.object(DELEGATE.ProcessTreeGuard, "create", return_value=False):
                    with mock.patch.object(DELEGATE.subprocess, "Popen", side_effect=tracked_popen):
                        buf = io.StringIO()
                        with contextlib.redirect_stdout(buf):
                            rc = DELEGATE.execute_run(args, self.state_dir, config)
            stop_watching.set()
            watcher.join(timeout=2.0)
            self.assertEqual(rc, 124)
            self.assertEqual(len(handle_holder), 2)
            self.assertTrue(wait_handle_dead(handle_holder[0], timeout_seconds=2.0))
            self.assertTrue(wait_handle_dead(handle_holder[1], timeout_seconds=2.0))
        finally:
            stop_watching.set()
            watcher.join(timeout=2.0)
            for h in handle_holder:
                close_process_handle(h)
            outer_job.terminate_and_close()
            for spawned in spawned_procs:
                _kill_proc_fallback(spawned)

        # 2) If taskkill returns non-zero failure, terminate_process checks returncode and kills root process.
        job = TestJobObject()
        dummy_proc: subprocess.Popen[Any] | None = None
        try:
            dummy_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            job.assign(dummy_proc)
            with mock.patch.object(
                DELEGATE.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 1, "", "access denied"),
            ):
                DELEGATE.terminate_process(dummy_proc)
            self.assertIsNotNone(dummy_proc.poll())
        finally:
            job.terminate_and_close()
            _kill_proc_fallback(dummy_proc)

    def test_live_write_slow_or_stuck_does_not_delay_collection(self) -> None:
        self.onboard_all()
        hc_path, _ = self.make_fake_hc()
        args = DELEGATE.build_parser().parse_args(
            [
                "run",
                "--runner",
                "codex",
                "--workspace",
                str(self.workspace),
                "--mode",
                "read",
                "--prompt",
                "slow live writer test",
                "--timeout",
                "10",
            ]
        )
        config = DELEGATE.load_config(self.state_dir)
        import threading

        unblock = threading.Event()
        entered = threading.Event()

        def stuck_append(path: Path, line: str) -> None:
            entered.set()
            unblock.wait(timeout=15.0)

        try:
            with mock.patch.dict(
                os.environ,
                {
                    **self.base_env(),
                    "HC_TERMINAL_ID": "term-f16",
                    "OIL_DELEGATE_HC_BIN": str(hc_path),
                    "FAKE_LARGE_STDOUT_LINES": "200",
                },
                clear=True,
            ):
                with mock.patch.object(DELEGATE, "_append_live_line", side_effect=stuck_append):
                    buf = io.StringIO()
                    started = time.monotonic()
                    with contextlib.redirect_stdout(buf):
                        rc = DELEGATE.execute_run(args, self.state_dir, config)
                    elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 6.0)
            kv = dict(line.split("=", 1) for line in buf.getvalue().splitlines() if "=" in line)
            result = json.loads(Path(kv["result_path"]).read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "completed")
            events_lines = Path(result["events_path"]).read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(events_lines), 200)
        finally:
            unblock.set()

    def test_live_write_failure_does_not_stall_collection(self) -> None:
        self.onboard_all()
        hc_path, _ = self.make_fake_hc()
        args = DELEGATE.build_parser().parse_args(
            [
                "run",
                "--runner",
                "codex",
                "--workspace",
                str(self.workspace),
                "--mode",
                "read",
                "--prompt",
                "large output live fail",
                "--timeout",
                "10",
            ]
        )
        config = DELEGATE.load_config(self.state_dir)
        attempts = 0

        def fail_live_append(path: Path, line: str) -> None:
            nonlocal attempts
            attempts += 1
            raise OSError("disk full during live append")

        real_open = open

        def wrapped_open(file, mode="r", *pargs, **kwargs):
            if mode == "a" and Path(file).name == "events.jsonl":
                fail_live_append(Path(file), "")
            return real_open(file, mode, *pargs, **kwargs)

        with mock.patch.dict(
            os.environ,
            {
                **self.base_env(),
                "HC_TERMINAL_ID": "term-f5",
                "OIL_DELEGATE_HC_BIN": str(hc_path),
                "FAKE_LARGE_STDOUT_LINES": "400",
            },
            clear=True,
        ):
            with mock.patch("builtins.open", side_effect=wrapped_open):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = DELEGATE.execute_run(args, self.state_dir, config)
        self.assertEqual(rc, 0)
        # Once per stream that tried to live-write (events.jsonl failed on first line and stopped retrying).
        self.assertEqual(attempts, 1)
        out_kv = dict(line.split("=", 1) for line in buf.getvalue().splitlines() if "=" in line)
        result = json.loads(Path(out_kv["result_path"]).read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "completed")
        events_lines = Path(result["events_path"]).read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(events_lines), 400)

    def test_hc_relative_path_and_exception_fallback_retry(self) -> None:
        self.onboard_all()
        hc_sub = self.root / "rel-hc-dir"
        hc_path, hc_log = self.make_fake_hc(directory=hc_sub)
        caller_cwd = self.root / "caller_cwd"
        caller_cwd.mkdir()
        rel_hc = os.path.relpath(hc_path, caller_cwd)
        # Relative OIL_DELEGATE_HC_BIN must be resolved to absolute path so cwd=workspace still works.
        proc = self.run_cli(
            "run",
            "--runner",
            "codex",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "relative hc bin check",
            "--timeout",
            "20",
            cwd=caller_cwd,
            extra_env={"HC_TERMINAL_ID": "term-f6", "OIL_DELEGATE_HC_BIN": rel_hc},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = self.result_of(proc)
        run_dir = Path(res["result_path"]).parent
        self.assertFalse((run_dir / "hc-display.log").exists())
        calls = [json.loads(line) for line in hc_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)

        # First launch raises OSError -> retries once with -<run_id[-4:]> and succeeds.
        retry_dir = self.state_dir / "runs" / "retry-exc-run-abcd"
        retry_dir.mkdir(parents=True)
        seen_names: list[str] = []
        real_popen = subprocess.Popen

        def popen_first_raises(cmd, *pargs, **kwargs):
            if Path(cmd[0]).resolve() == hc_path.resolve():
                seen_names.append(cmd[cmd.index("--name") + 1])
                if len(seen_names) == 1:
                    raise OSError("transient launch error")
            return real_popen(cmd, *pargs, **kwargs)

        with mock.patch.dict(
            os.environ,
            {**self.base_env(), "HC_TERMINAL_ID": "term-f6", "OIL_DELEGATE_HC_BIN": str(hc_path)},
            clear=True,
        ):
            with mock.patch.object(DELEGATE.subprocess, "Popen", side_effect=popen_first_raises):
                opened = DELEGATE.launch_hc_display(
                    runner="codex",
                    model=None,
                    mode="read",
                    workspace=self.workspace,
                    run_dir=retry_dir,
                    run_id="20261202T120000-1234efab",
                    timeout=20,
                )
        self.assertTrue(opened)
        self.assertEqual(len(seen_names), 2)
        self.assertTrue(seen_names[1].endswith("-efab"))
        self.assertFalse((retry_dir / "hc-display.log").exists())

        # Unexpected exception during resolve_hc_binary -> degrades silently, writes hc-display.log, task runs.
        args = DELEGATE.build_parser().parse_args(
            [
                "run",
                "--runner",
                "codex",
                "--workspace",
                str(self.workspace),
                "--mode",
                "read",
                "--prompt",
                "resolve boom",
            ]
        )
        config = DELEGATE.load_config(self.state_dir)
        with mock.patch.dict(
            os.environ,
            {**self.base_env(), "HC_TERMINAL_ID": "term-f6"},
            clear=True,
        ):
            with mock.patch.object(DELEGATE, "resolve_hc_binary", side_effect=RuntimeError("boom")):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = DELEGATE.execute_run(args, self.state_dir, config)
        self.assertEqual(rc, 0)
        kv = dict(line.split("=", 1) for line in buf.getvalue().splitlines() if "=" in line)
        log_path = Path(kv["result_path"]).parent / "hc-display.log"
        self.assertTrue(log_path.is_file())
        self.assertIn("boom", log_path.read_text(encoding="utf-8"))

    def test_agy_unicode_line_separators_not_split(self) -> None:
        resp_text = "alpha\u2028beta\u2029gamma\u0085delta"
        stream = "\n".join(
            [
                json.dumps({"event": "init", "conversation_id": "cid-u2028"}, ensure_ascii=False),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "cid-u2028",
                            "status": "SUCCESS",
                            "response": resp_text,
                        },
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        parsed = DELEGATE.parse_runner_output("antigravity", stream, "", 0, None)
        self.assertEqual(parsed["status"], "completed")
        self.assertEqual(parsed["session_id"], "cid-u2028")
        self.assertEqual(parsed["response"], resp_text)

    @unittest.skipUnless(os.name == "nt", "Windows TestJobObject checks")
    def test_test_job_object_raises_on_create_or_assign_failure(self) -> None:
        import ctypes

        real_windll = ctypes.WinDLL

        def make_fake_kernel32(*, create_ok: bool = True, set_info_ok: bool = True) -> tuple[Any, list[int]]:
            real_k32 = real_windll("kernel32", use_last_error=True)
            closed_handles: list[int] = []

            class _FakeKernel32:
                def __getattr__(self, item: str) -> Any:
                    return getattr(real_k32, item)

                class _Create:
                    argtypes: list[Any] = []
                    restype: Any = None

                    def __call__(self_fn, *fn_args: Any) -> Any:
                        if not create_ok:
                            ctypes.set_last_error(5)
                            return 0
                        return real_k32.CreateJobObjectW(*fn_args)

                class _SetInfo:
                    argtypes: list[Any] = []
                    restype: Any = None

                    def __call__(self_fn, *fn_args: Any) -> Any:
                        if not set_info_ok:
                            ctypes.set_last_error(87)
                            return 0
                        return real_k32.SetInformationJobObject(*fn_args)

                class _Close:
                    argtypes: list[Any] = []
                    restype: Any = None

                    def __call__(self_fn, handle: int) -> Any:
                        closed_handles.append(int(handle))
                        return real_k32.CloseHandle(handle)

                def __init__(self) -> None:
                    self.CreateJobObjectW = self._Create()
                    self.SetInformationJobObject = self._SetInfo()
                    self.CloseHandle = self._Close()

            return _FakeKernel32(), closed_handles

        fake_create_fail, _ = make_fake_kernel32(create_ok=False)
        with mock.patch.object(ctypes, "WinDLL", return_value=fake_create_fail):
            with mock.patch.object(subprocess, "Popen") as popen_mock:
                with self.assertRaises(RuntimeError):
                    run_subprocess_bounded([sys.executable, "-c", "pass"])
                popen_mock.assert_not_called()

        fake_set_fail, closed_on_set_fail = make_fake_kernel32(set_info_ok=False)
        with mock.patch.object(ctypes, "WinDLL", return_value=fake_set_fail):
            with self.assertRaises(RuntimeError):
                TestJobObject()
        self.assertEqual(len(closed_on_set_fail), 1)

        # Assign failure raises and run_subprocess_bounded kills the spawned process in finally.
        job = TestJobObject()
        dummy: subprocess.Popen[Any] | None = None
        try:
            dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            with mock.patch.object(job._kernel32, "AssignProcessToJobObject", return_value=0):
                with self.assertRaises(RuntimeError):
                    job.assign(dummy)
        finally:
            job.terminate_and_close()
            _kill_proc_fallback(dummy)

        spawned_on_assign_fail: list[subprocess.Popen[Any]] = []
        real_popen = subprocess.Popen

        def spy_popen(*p_args: Any, **p_kwargs: Any) -> subprocess.Popen[Any]:
            p = real_popen(*p_args, **p_kwargs)
            spawned_on_assign_fail.append(p)
            return p

        with mock.patch.object(TestJobObject, "assign", side_effect=RuntimeError("assign failed")):
            with mock.patch.object(subprocess, "Popen", side_effect=spy_popen):
                with self.assertRaisesRegex(RuntimeError, "assign failed"):
                    run_subprocess_bounded([sys.executable, "-c", "import time; time.sleep(30)"])
        self.assertEqual(len(spawned_on_assign_fail), 1)
        self.assertIsNotNone(spawned_on_assign_fail[0].poll())

    def test_posix_normal_exit_does_not_kill_pg_and_timeout_sends_sigterm_then_sigkill(self) -> None:
        self.onboard_all()
        real_os = os
        config = DELEGATE.load_config(self.state_dir)
        sigkill_value = getattr(signal, "SIGKILL", 9)

        class _PosixOsProxy:
            def __init__(self, killpg_fn: Any) -> None:
                self.name = "posix"
                self.killpg = killpg_fn

            def __getattr__(self, item: str) -> Any:
                return getattr(real_os, item)

        def run_case(mode: str) -> tuple[int, list[tuple[int, int]], dict[str, Any]]:
            killpg_mock = mock.Mock()
            captured_kwargs: dict[str, Any] = {}
            fake_pid = 42424

            class _FakeProc:
                def __init__(self) -> None:
                    self.pid = fake_pid
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO(
                        json.dumps({"type": "thread.started", "thread_id": "t-posix"})
                        + "\n"
                        + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})
                        + "\n"
                        + json.dumps({"type": "turn.completed"})
                        + "\n"
                    )
                    self.stderr = io.StringIO("")
                    self._rc: int | None = None
                    self._wait_calls = 0

                def poll(self) -> int | None:
                    return self._rc

                def wait(self, timeout: float | None = None) -> int:
                    self._wait_calls += 1
                    if mode == "normal":
                        self._rc = 0
                        return 0
                    if mode == "timeout_ignores_sigterm":
                        raise subprocess.TimeoutExpired(["codex"], timeout or 1)
                    # timeout_obeys_sigterm: first wait times out, second wait (after SIGTERM) succeeds.
                    if self._wait_calls == 1:
                        raise subprocess.TimeoutExpired(["codex"], timeout or 1)
                    self._rc = -signal.SIGTERM
                    return self._rc

                def kill(self) -> None:
                    raise AssertionError("POSIX terminate_process must use os.killpg, not proc.kill()")

            def fake_popen(*p_args: Any, **p_kwargs: Any) -> _FakeProc:
                captured_kwargs.update(p_kwargs)
                return _FakeProc()

            args = DELEGATE.build_parser().parse_args(
                [
                    "run",
                    "--runner",
                    "codex",
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    "read",
                    "--prompt",
                    f"posix {mode}",
                    "--timeout",
                    "1",
                ]
            )
            env_map = self.base_env()
            posix_os = _PosixOsProxy(killpg_mock)
            with mock.patch.dict(os.environ, env_map, clear=True):
                with mock.patch.object(DELEGATE, "os", posix_os):
                    with mock.patch.object(DELEGATE.signal, "SIGKILL", sigkill_value, create=True):
                        with mock.patch.object(DELEGATE.subprocess, "Popen", side_effect=fake_popen):
                            buf = io.StringIO()
                            with contextlib.redirect_stdout(buf):
                                rc = DELEGATE.execute_run(args, self.state_dir, config)
            calls = [(int(c.args[0]), int(c.args[1])) for c in killpg_mock.mock_calls]
            return rc, calls, captured_kwargs

        rc_normal, calls_normal, kw_normal = run_case("normal")
        self.assertEqual(rc_normal, 0)
        self.assertTrue(kw_normal.get("start_new_session"))
        self.assertEqual(calls_normal, [])

        rc_ignore, calls_ignore, kw_ignore = run_case("timeout_ignores_sigterm")
        self.assertEqual(rc_ignore, 124)
        self.assertTrue(kw_ignore.get("start_new_session"))
        self.assertEqual(calls_ignore, [(42424, int(signal.SIGTERM)), (42424, int(sigkill_value))])

        rc_term, calls_term, kw_term = run_case("timeout_obeys_sigterm")
        self.assertEqual(rc_term, 124)
        self.assertTrue(kw_term.get("start_new_session"))
        self.assertEqual(calls_term, [(42424, int(signal.SIGTERM))])

    def test_hc_display_name_override_validation_and_retry(self) -> None:
        self.onboard_all()
        hc_path, hc_log = self.make_fake_hc()
        ignore_result_keys = {
            "started_at",
            "finished_at",
            "elapsed_seconds",
            "output_path",
            "result_path",
            "events_path",
            "raw_stdout_path",
            "stderr_path",
        }

        # Baseline without OIL_DELEGATE_HC_NAME to verify CLI, result.json, --json, and record files stay identical.
        baseline_rec = self.root / "hc_name_baseline_rec.json"
        baseline_proc = self.run_cli(
            "run",
            "--runner",
            "codex",
            "--workspace",
            str(self.workspace),
            "--mode",
            "read",
            "--prompt",
            "inspect the fixture",
            "--timeout",
            "20",
            "--json",
            extra_env={
                "HC_TERMINAL_ID": "term-name",
                "OIL_DELEGATE_HC_BIN": str(hc_path),
                "FAKE_RECORD": str(baseline_rec),
            },
        )
        self.assertEqual(baseline_proc.returncode, 0, msg=baseline_proc.stderr)
        baseline_json = json.loads(baseline_proc.stdout)
        baseline_dir = Path(baseline_json["result_path"]).parent
        baseline_rec_obj = json.loads(baseline_rec.read_text(encoding="utf-8"))

        # 1) Valid names (including uppercase and surrounding whitespace) pass normalized --name to fake hc.
        for runner, expected_prefix, raw_name, expected_name in (
            ("codex", "codex", "t03-r1-dev-codex", "t03-r1-dev-codex"),
            ("agy", "agy", "  T03-R1-Dev_Agy \t\n", "t03-r1-dev_agy"),
            ("codex", "codex", "a", "a"),
            ("agy", "agy", "  " + ("A" * 27) + " ", "a" * 27),
        ):
            with self.subTest(valid_name=raw_name, runner=runner):
                if hc_log.exists():
                    hc_log.unlink()
                rec_path = self.root / f"hc_name_valid_{expected_prefix}_{len(expected_name)}.json"
                proc = self.run_cli(
                    "run",
                    "--runner",
                    runner,
                    "--workspace",
                    str(self.workspace),
                    "--mode",
                    "read",
                    "--prompt",
                    "inspect the fixture",
                    "--timeout",
                    "20",
                    "--json",
                    extra_env={
                        "HC_TERMINAL_ID": "term-name",
                        "OIL_DELEGATE_HC_BIN": str(hc_path),
                        "OIL_DELEGATE_HC_NAME": raw_name,
                        "FAKE_RECORD": str(rec_path),
                    },
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                payload = json.loads(proc.stdout)
                run_dir = Path(payload["result_path"]).parent
                self.assertFalse((run_dir / "hc-display.log").exists())
                calls = [json.loads(line) for line in hc_log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(calls), 1)
                argv = calls[0]["argv"]
                self.assertEqual(argv[:4], ["run", "--bg", "--no-notify", "--name"])
                self.assertEqual(argv[4], expected_name)
                if runner == "codex":
                    self.assertEqual(
                        {k: v for k, v in payload.items() if k not in ignore_result_keys},
                        {k: v for k, v in baseline_json.items() if k not in ignore_result_keys},
                    )
                    self.assertEqual(
                        {k: v for k, v in json.loads(Path(payload["result_path"]).read_text(encoding="utf-8")).items() if k not in ignore_result_keys},
                        {k: v for k, v in json.loads((baseline_dir / "result.json").read_text(encoding="utf-8")).items() if k not in ignore_result_keys},
                    )
                    for fname in ("prompt.txt", "stderr.log", "events.jsonl", "output.md"):
                        self.assertEqual(
                            (run_dir / fname).read_bytes(),
                            (baseline_dir / fname).read_bytes(),
                            msg=f"mismatch in {fname}",
                        )
                    rec_obj = json.loads(rec_path.read_text(encoding="utf-8"))
                    self.assertEqual(rec_obj["argv"], baseline_rec_obj["argv"])
                    self.assertEqual(rec_obj["env_digest"], baseline_rec_obj["env_digest"])

        # 2) Invalid names (bad chars, >27 chars after normalization, whitespace-only/empty) fall back to v1 naming.
        for runner, expected_prefix, bad_name in (
            ("codex", "codex", "   \t\n "),
            ("agy", "agy", ""),
            ("codex", "codex", "  " + ("A" * 28) + " "),
            ("agy", "agy", "t03.r1"),
            ("codex", "codex", "t03 r1"),
            ("agy", "agy", "任务-03"),
        ):
            with self.subTest(invalid_name=bad_name, runner=runner):
                if hc_log.exists():
                    hc_log.unlink()
                proc = self.run_task(
                    runner,
                    extra_env={
                        "HC_TERMINAL_ID": "term-name",
                        "OIL_DELEGATE_HC_BIN": str(hc_path),
                        "OIL_DELEGATE_HC_NAME": bad_name,
                    },
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                res = self.result_of(proc)
                run_dir = Path(res["result_path"]).parent
                self.assertFalse((run_dir / "hc-display.log").exists())
                calls = [json.loads(line) for line in hc_log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(calls), 1)
                self.assertRegex(calls[0]["argv"][4], rf"^{expected_prefix}-\d{{6}}$")

        for extra_bad in ("t03/r1", "t03:r1", "t03\nr1", "a+b", "a" * 28):
            with mock.patch.dict(os.environ, {"OIL_DELEGATE_HC_NAME": extra_bad}, clear=False):
                self.assertRegex(DELEGATE.resolve_hc_display_name("codex"), r"^codex-\d{6}$")

        # 3) First hc failure retries once with <name>-<run_id[-4:]> (including 27-char -> 32-char boundary).
        for idx, (raw_name, expected_base) in enumerate(
            (
                ("  T03-R1-Review_Codex  ", "t03-r1-review_codex"),
                ("x" * 27, "x" * 27),
            )
        ):
            with self.subTest(retry_name=expected_base):
                retry_hc, retry_log = self.make_fake_hc(
                    fail_first=True,
                    directory=self.root / f"hc-retry-{idx}",
                )
                proc = self.run_task(
                    "codex",
                    extra_env={
                        "HC_TERMINAL_ID": "term-retry",
                        "OIL_DELEGATE_HC_BIN": str(retry_hc),
                        "OIL_DELEGATE_HC_NAME": raw_name,
                    },
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                res = self.result_of(proc)
                run_dir = Path(res["result_path"]).parent
                self.assertFalse((run_dir / "hc-display.log").exists())
                calls = [json.loads(line) for line in retry_log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0]["argv"][4], expected_base)
                self.assertEqual(calls[1]["argv"][4], f"{expected_base}-{run_dir.name[-4:]}")
                self.assertLessEqual(len(calls[1]["argv"][4]), 32)

        # Twice failed with OIL_DELEGATE_HC_NAME still degrades silently to hc-display.log.
        fail_hc, fail_log = self.make_fake_hc(
            always_fail=True,
            directory=self.root / "hc-always-fail",
        )
        fail_proc = self.run_task(
            "agy",
            extra_env={
                "HC_TERMINAL_ID": "term-fail",
                "OIL_DELEGATE_HC_BIN": str(fail_hc),
                "OIL_DELEGATE_HC_NAME": "t03-r1-fail",
            },
        )
        self.assertEqual(fail_proc.returncode, 0, msg=fail_proc.stderr)
        fail_dir = Path(self.result_of(fail_proc)["result_path"]).parent
        self.assertTrue((fail_dir / "hc-display.log").is_file())
        fail_calls = [json.loads(line) for line in fail_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(fail_calls), 2)
        self.assertEqual(fail_calls[0]["argv"][4], "t03-r1-fail")
        self.assertEqual(fail_calls[1]["argv"][4], f"t03-r1-fail-{fail_dir.name[-4:]}")

        # 4) Inherited OIL_DELEGATE_HC_NAME in parent test environment does not leak into base_env().
        with mock.patch.dict(os.environ, {"OIL_DELEGATE_HC_NAME": "inherited-from-parent"}, clear=False):
            self.assertNotIn("OIL_DELEGATE_HC_NAME", self.base_env())
            if hc_log.exists():
                hc_log.unlink()
            inherited_proc = self.run_task(
                "codex",
                extra_env={"HC_TERMINAL_ID": "term-inherit", "OIL_DELEGATE_HC_BIN": str(hc_path)},
            )
            self.assertEqual(inherited_proc.returncode, 0, msg=inherited_proc.stderr)
            calls = [json.loads(line) for line in hc_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 1)
            self.assertRegex(calls[0]["argv"][4], r"^codex-\d{6}$")


if __name__ == "__main__":
    unittest.main()
