#!/usr/bin/env python3
"""Stream oil-delegate run progress in a Herdr background display terminal."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import select
import sys
import threading
import time
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from delegate import error_message as _delegate_error_message, split_lines_lf

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
INFINITE = 0xFFFFFFFF
ERROR_ACCESS_DENIED = 5
PARENT_WAIT_EXTRA_SECONDS = 60.0
MAX_STEP_LEN = 160
MAX_SUMMARY_LEN = 800

SHELL_WRAPPER_RE = re.compile(
    r'^\s*(?:"[^"]*(?:pwsh|powershell|cmd|bash|zsh|sh)(?:\.exe)?"|\S*(?:pwsh|powershell|cmd|bash|zsh|sh)(?:\.exe)?)\s+'
    r'(?:(?:-\w+|/\w+)\s+)*?(?:-Command|-c|/c)\s+(.+?)\s*$',
    re.IGNORECASE | re.DOTALL,
)


def app_name_for_runner(runner: str) -> str:
    return "agy" if runner.strip().lower() in ("antigravity", "agy", "anti") else "codex"


def emit_osc7501(state: str, app: str) -> None:
    sys.stdout.write(f"\x1b]7501;state={state}:app={app}\x1b\\")
    sys.stdout.flush()


def sanitize_terminal_text(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\n", "\t"):
            out.append(ch)
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            out.append("\\r" if ch == "\r" else f"\\x{code:02x}")
        else:
            out.append(ch)
    return "".join(out)


def emit_safe(text: str) -> None:
    print(sanitize_terminal_text(text), flush=True)


def truncate_text(text: str, max_len: int) -> str:
    collapsed = " ".join(sanitize_terminal_text(text).split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max(0, max_len - 3)].rstrip() + "..."


def truncate_multiline(text: str, max_len: int) -> str:
    cleaned = sanitize_terminal_text(text).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(0, max_len - 15)].rstrip() + "\n... (truncated)"


def first_non_empty_line(path: Path, max_len: int = MAX_STEP_LEN) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in split_lines_lf(content):
        stripped = line.strip()
        if stripped:
            return truncate_text(stripped, max_len)
    return ""


def summarize_command(command: str) -> str:
    raw = command.strip()
    match = SHELL_WRAPPER_RE.match(raw)
    if match:
        inner = match.group(1).strip()
        if (
            len(inner) >= 2
            and inner[0] == inner[-1]
            and inner[0] in ('"', "'")
            and inner[0] not in inner[1:-1]
        ):
            inner = inner[1:-1]
        raw = inner
    return " ".join(raw.split())


def summarize_tool_params(tool_name: str, params: dict[str, Any]) -> str:
    if not params:
        return ""
    preferred_keys = (
        "CommandLine",
        "command",
        "cmd",
        "Path",
        "path",
        "TargetFile",
        "AbsolutePath",
        "file_path",
        "DirectoryPath",
        "SearchDirectory",
        "SearchPath",
        "Query",
        "query",
        "Pattern",
        "pattern",
        "Url",
        "url",
        "Role",
        "TypeName",
    )
    parts: list[str] = []
    for key in preferred_keys:
        val = params.get(key)
        if val is None or val == "":
            continue
        text = summarize_command(str(val)) if key in ("CommandLine", "command", "cmd") else str(val)
        parts.append(text)
        if len(parts) >= 2:
            break
    if not parts:
        for key, val in params.items():
            if val is None or val == "":
                continue
            if isinstance(val, (str, int, float, bool)):
                parts.append(f"{key}={val}")
            if len(parts) >= 2:
                break
    return " ".join(parts)


def summarize_codex_item(item: dict[str, Any]) -> str:
    for key in ("path", "file", "target"):
        if item.get(key):
            return str(item[key])
    changes = item.get("changes") or item.get("files")
    if isinstance(changes, list) and changes:
        names: list[str] = []
        for entry in changes[:4]:
            if isinstance(entry, dict):
                names.append(str(entry.get("path") or entry.get("file") or ""))
            elif isinstance(entry, str):
                names.append(entry)
        names = [n for n in names if n]
        if names:
            suffix = f" (+{len(changes) - len(names)})" if len(changes) > len(names) else ""
            return ", ".join(names) + suffix
    return ""


def extract_error_text(obj: dict[str, Any]) -> str:
    for key in ("error", "message", "reason"):
        val = obj.get(key)
        if val is not None:
            msg = _delegate_error_message(val)
            if msg and msg != "{}":
                return msg
    return "error"


class LineTailer:
    """Incrementally read complete newline-terminated UTF-8 lines by byte offset."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0

    def read_lines(self, *, allow_partial: bool = False) -> list[str]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size <= self.offset:
            return []
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
        except OSError:
            return []
        if not chunk:
            return []
        if allow_partial:
            complete = chunk
            self.offset += len(chunk)
        else:
            nl = chunk.rfind(b"\n")
            if nl == -1:
                return []
            complete = chunk[: nl + 1]
            self.offset += nl + 1
        return split_lines_lf(complete.decode("utf-8", errors="replace"))


class EventRenderer:
    """Format codex and antigravity JSONL events into concise terminal lines."""

    def __init__(self, runner: str) -> None:
        self.runner = runner
        self.reported_steps: set[Any] = set()
        self.response_buffers: dict[Any, list[str]] = {}
        self.response_order: list[Any] = []

    def emit_line(self, text: str) -> None:
        emit_safe(text)

    def flush_responses(self) -> None:
        for key in list(self.response_order):
            chunks = self.response_buffers.pop(key, [])
            full_text = "".join(chunks).strip()
            if full_text:
                self.emit_line(full_text)
        self.response_order.clear()
        for key in list(self.response_buffers):
            chunks = self.response_buffers.pop(key, [])
            full_text = "".join(chunks).strip()
            if full_text:
                self.emit_line(full_text)

    def handle_line(self, raw_line: str) -> None:
        stripped = raw_line.strip()
        if not stripped:
            return
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return

        if "event" in obj:
            self._handle_agy_event(obj)
        elif "type" in obj:
            self._handle_codex_event(obj)
        else:
            self.emit_line("[event] unknown")

    def _handle_agy_event(self, obj: dict[str, Any]) -> None:
        ev = obj.get("event")
        if ev == "init":
            init = obj.get("init") if isinstance(obj.get("init"), dict) else {}
            model = init.get("model") or ""
            cid = obj.get("conversation_id") or ""
            parts = ["[init]"]
            if model:
                parts.append(f"model={model}")
            if cid:
                parts.append(f"session={cid}")
            self.emit_line(truncate_text(" ".join(parts), MAX_STEP_LEN))
            return

        if ev == "step_update":
            if "step_update" in obj and not isinstance(obj.get("step_update"), dict):
                self.emit_line("[event] step_update")
                return
            su = obj["step_update"] if isinstance(obj.get("step_update"), dict) else obj
            step_idx = su.get("step_index")
            state = su.get("state")
            step_type = su.get("step_type")

            if step_idx is not None and (isinstance(step_idx, bool) or not isinstance(step_idx, int)):
                self.emit_line("[event] step_update")
                return
            if not isinstance(step_type, str) or (state is not None and not isinstance(state, str)):
                label = f"step_update:{step_type}" if isinstance(step_type, str) and step_type else "step_update"
                self.emit_line(f"[event] {label}")
                return

            if step_type == "user_input":
                return

            if step_type == "tool":
                key = ("agy", step_idx) if step_idx is not None else None
                if key is not None and key in self.reported_steps:
                    return
                if key is not None:
                    self.reported_steps.add(key)
                tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                tool_name = str(su.get("tool_name") or tool_info.get("name") or "tool")
                params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
                summary = summarize_tool_params(tool_name, params)
                line = f"[tool] {tool_name}: {summary}" if summary else f"[tool] {tool_name}"
                self.emit_line(truncate_text(line, MAX_STEP_LEN))
                return

            if step_type == "agent_response":
                key = step_idx if step_idx is not None else "_default"
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    if key not in self.response_buffers:
                        self.response_buffers[key] = []
                        self.response_order.append(key)
                    self.response_buffers[key].append(delta)
                if state == "DONE":
                    chunks = self.response_buffers.pop(key, [])
                    if key in self.response_order:
                        self.response_order.remove(key)
                    full_text = "".join(chunks).strip()
                    if full_text:
                        self.emit_line(full_text)
                return

            label = f"step_update:{step_type}" if step_type else "step_update"
            self.emit_line(f"[event] {label}")
            return

        if ev == "result":
            self.flush_responses()
            res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
            status = res.get("status") or ""
            self.emit_line(f"[result] status={status}" if status else "[result]")
            return

        label = ev if isinstance(ev, str) and ev else "unknown"
        self.emit_line(f"[event] {label}")

    def _handle_codex_event(self, obj: dict[str, Any]) -> None:
        ev_type = obj.get("type")
        if ev_type == "thread.started":
            tid = obj.get("thread_id") or ""
            self.emit_line(truncate_text(f"[thread] {tid}" if tid else "[thread]", MAX_STEP_LEN))
            return
        if ev_type == "turn.started":
            self.emit_line("[turn] started")
            return
        if ev_type == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            if usage and ("input_tokens" in usage or "output_tokens" in usage):
                self.emit_line(
                    f"[turn] completed (in={usage.get('input_tokens', 0)}, out={usage.get('output_tokens', 0)})"
                )
            else:
                self.emit_line("[turn] completed")
            return
        if ev_type in ("turn.failed", "error"):
            msg = extract_error_text(obj)
            self.emit_line(truncate_text(f"[error] {msg}", MAX_STEP_LEN))
            return
        if ev_type in ("item.started", "item.completed"):
            item = obj.get("item")
            if not isinstance(item, dict):
                self.emit_line(f"[event] {ev_type}")
                return
            item_id = item.get("id")
            if item_id is not None and (isinstance(item_id, bool) or not isinstance(item_id, (str, int))):
                self.emit_line(f"[event] {ev_type}")
                return
            item_type = item.get("type")
            if not isinstance(item_type, str) or not item_type:
                self.emit_line(f"[event] {ev_type}")
                return
            key = ("codex", item_id) if item_id is not None else None

            if item_type == "agent_message":
                text = str(item.get("text") or "").strip()
                if text and (key is None or key not in self.reported_steps):
                    if key is not None:
                        self.reported_steps.add(key)
                    self.emit_line(text)
                return

            if key is not None and key in self.reported_steps:
                return
            if key is not None:
                self.reported_steps.add(key)

            if item_type == "command_execution":
                cmd = summarize_command(str(item.get("command") or ""))
                self.emit_line(truncate_text(f"[cmd] {cmd}" if cmd else "[cmd]", MAX_STEP_LEN))
                return
            if item_type in ("file_change", "patch", "apply_patch"):
                detail = summarize_codex_item(item)
                self.emit_line(
                    truncate_text(f"[{item_type}] {detail}" if detail else f"[{item_type}]", MAX_STEP_LEN)
                )
                return
            if item_type == "mcp_tool_call":
                tool = str(item.get("tool") or item.get("name") or "mcp")
                server = str(item.get("server") or "")
                label = f"{server}.{tool}" if server else tool
                args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                detail = summarize_tool_params(tool, args)
                self.emit_line(
                    truncate_text(f"[tool] {label}: {detail}" if detail else f"[tool] {label}", MAX_STEP_LEN)
                )
                return
            if item_type == "web_search":
                query = str(item.get("query") or "")
                self.emit_line(
                    truncate_text(f"[web_search] {query}" if query else "[web_search]", MAX_STEP_LEN)
                )
                return
            if item_type == "reasoning":
                text = " ".join(str(item.get("text") or "").split())
                self.emit_line(
                    truncate_text(f"[reasoning] {text}" if text else "[reasoning]", MAX_STEP_LEN)
                )
                return
            self.emit_line(f"[item] {item_type}")
            return

        label = ev_type if isinstance(ev_type, str) and ev_type else "unknown"
        self.emit_line(f"[event] {label}")


class ParentMonitor:
    """Watch the parent delegate.py process via a handle opened once at startup."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.exited = threading.Event()
        self.exited_at: float | None = None
        self.using_fallback = False
        self._lock = threading.Lock()
        self._start_watch()

    def _mark_exited(self) -> None:
        with self._lock:
            if self.exited_at is None:
                self.exited_at = time.monotonic()
            self.exited.set()

    def seconds_since_exit(self) -> float | None:
        with self._lock:
            if self.exited_at is None:
                return None
            return time.monotonic() - self.exited_at

    def _start_watch(self) -> None:
        if self.pid <= 0:
            self._mark_exited()
            return

        if os.name == "nt":
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(SYNCHRONIZE, False, self.pid)
            if handle:
                def _wait_win() -> None:
                    try:
                        kernel32.WaitForSingleObject(handle, INFINITE)
                    finally:
                        kernel32.CloseHandle(handle)
                        self._mark_exited()

                threading.Thread(target=_wait_win, daemon=True).start()
                return

            if ctypes.get_last_error() != ERROR_ACCESS_DENIED:
                self._mark_exited()
                return

            self.using_fallback = True

            def _wait_win_poll_fallback() -> None:
                while True:
                    query_handle = kernel32.OpenProcess(
                        PROCESS_QUERY_LIMITED_INFORMATION, False, self.pid
                    )
                    if query_handle:
                        try:
                            code = wintypes.DWORD()
                            if not kernel32.GetExitCodeProcess(query_handle, ctypes.byref(code)):
                                self._mark_exited()
                                return
                            if code.value != STILL_ACTIVE:
                                self._mark_exited()
                                return
                        finally:
                            kernel32.CloseHandle(query_handle)
                    elif ctypes.get_last_error() != ERROR_ACCESS_DENIED:
                        self._mark_exited()
                        return
                    time.sleep(0.25)

            threading.Thread(target=_wait_win_poll_fallback, daemon=True).start()
            return

        if hasattr(os, "pidfd_open"):
            try:
                pidfd = os.pidfd_open(self.pid)
            except ProcessLookupError:
                self._mark_exited()
                return
            except OSError:
                pidfd = None

            if pidfd is not None:
                def _wait_pidfd() -> None:
                    try:
                        select.select([pidfd], [], [])
                    finally:
                        try:
                            os.close(pidfd)
                        except OSError:
                            pass
                        self._mark_exited()

                threading.Thread(target=_wait_pidfd, daemon=True).start()
                return

        self.using_fallback = True

        def _wait_posix_fallback() -> None:
            while True:
                try:
                    os.kill(self.pid, 0)
                except ProcessLookupError:
                    self._mark_exited()
                    return
                except PermissionError:
                    pass
                time.sleep(0.25)

        threading.Thread(target=_wait_posix_fallback, daemon=True).start()


def read_result_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def drain_logs(
    events_tailer: LineTailer,
    stderr_tailer: LineTailer,
    renderer: EventRenderer,
    *,
    allow_partial: bool = False,
) -> None:
    for line in events_tailer.read_lines(allow_partial=allow_partial):
        renderer.handle_line(line)
    for line in stderr_tailer.read_lines(allow_partial=allow_partial):
        if line.strip():
            emit_safe(truncate_text(f"[stderr] {line}", MAX_STEP_LEN))


def print_result_summary(result: dict[str, Any]) -> None:
    status = str(result.get("status") or "unknown")
    elapsed = result.get("elapsed_seconds")
    elapsed_str = f"{elapsed}s" if elapsed is not None else "unknown"
    session_id = result.get("session_id") or "(none)"
    output_path = result.get("output_path") or "(none)"
    response = str(result.get("response") or "")
    error = result.get("error")

    emit_safe("---")
    emit_safe(f"status: {status}")
    emit_safe(f"elapsed: {elapsed_str}")
    emit_safe(f"session_id: {session_id}")
    emit_safe(f"output_path: {output_path}")
    if response.strip():
        emit_safe("response:")
        emit_safe(truncate_multiline(response, MAX_SUMMARY_LEN))
    if error:
        emit_safe(f"error: {truncate_multiline(str(error), MAX_SUMMARY_LEN)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Display live oil-delegate progress in Herdr")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--runner", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--mode", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("--grace-seconds", type=float, default=5.0)
    parser.add_argument("--poll-interval", type=float, default=0.1)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    run_dir = Path(args.run_dir)
    app = app_name_for_runner(args.runner)
    model_display = args.model.strip() if args.model and args.model.strip() else "cli-default"
    prompt_line = first_non_empty_line(run_dir / "prompt.txt")

    events_tailer = LineTailer(run_dir / "events.jsonl")
    stderr_tailer = LineTailer(run_dir / "stderr.log")
    renderer = EventRenderer(args.runner)
    monitor = ParentMonitor(args.pid)
    result_path = run_dir / "result.json"
    max_wait_deadline = time.monotonic() + max(0.0, args.timeout) + PARENT_WAIT_EXTRA_SECONDS

    emit_osc7501("working", app)
    emit_safe(f"[oil-delegate] runner={args.runner} model={model_display} mode={args.mode}")
    emit_safe(f"workspace: {args.workspace}")
    emit_safe(f"prompt: {prompt_line or '(empty)'}")
    emit_safe("---")

    while True:
        drain_logs(events_tailer, stderr_tailer, renderer, allow_partial=False)

        result = read_result_json(result_path)
        if result is not None:
            drain_logs(events_tailer, stderr_tailer, renderer, allow_partial=True)
            renderer.flush_responses()
            print_result_summary(result)
            final_state = "done" if result.get("status") == "completed" else "error"
            emit_osc7501(final_state, app)
            return 0

        since_exit = monitor.seconds_since_exit()
        if since_exit is not None and since_exit >= args.grace_seconds:
            drain_logs(events_tailer, stderr_tailer, renderer, allow_partial=True)
            renderer.flush_responses()
            emit_safe("---")
            emit_safe(
                f"[oil-delegate] delegate process (pid={args.pid}) exited without writing "
                f"result.json after {args.grace_seconds:.1f}s."
            )
            emit_osc7501("error", app)
            return 0

        if monitor.using_fallback and time.monotonic() >= max_wait_deadline:
            drain_logs(events_tailer, stderr_tailer, renderer, allow_partial=True)
            renderer.flush_responses()
            emit_safe("---")
            emit_safe(
                f"[oil-delegate] timed out waiting for result.json after "
                f"{args.timeout + PARENT_WAIT_EXTRA_SECONDS:.1f}s (fallback monitor)."
            )
            emit_osc7501("error", app)
            return 0

        time.sleep(args.poll_interval)


if __name__ == "__main__":
    sys.exit(main())
