#!/usr/bin/env python3
"""Stream oil-delegate run progress in a Herdr background display terminal."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import select
import subprocess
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
MAX_CMD_OUTPUT_LINES = 5
MAX_DIFF_LINES = 20
GIT_DIFF_TIMEOUT_SECONDS = 5.0

ANSI_RESET = "\x1b[0m"
ANSI_BOLD = "\x1b[1m"
ANSI_RED = "\x1b[31m"
ANSI_BOLD_RED = "\x1b[1;31m"
ANSI_GREEN = "\x1b[32m"
ANSI_BOLD_GREEN = "\x1b[1;32m"
ANSI_YELLOW = "\x1b[33m"
ANSI_CYAN = "\x1b[36m"
ANSI_BOLD_CYAN = "\x1b[1;36m"
ANSI_BOLD_MAGENTA = "\x1b[1;35m"
ANSI_GRAY = "\x1b[90m"
ANSI_DEFAULT_FG = "\x1b[39m"

ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

SHELL_WRAPPER_RE = re.compile(
    r'^\s*(?:"[^"]*(?:pwsh|powershell|cmd|bash|zsh|sh)(?:\.exe)?"|\S*(?:pwsh|powershell|cmd|bash|zsh|sh)(?:\.exe)?)\s+'
    r'(?:(?:-\w+|/\w+)\s+)*?(?:-Command|-c|/c)\s+(.+?)\s*$',
    re.IGNORECASE | re.DOTALL,
)

AGY_CMD_OUTPUT_RE = re.compile(
    r"^Created At:\s*[^\n]*\nCompleted At:\s*[^\n]*\nCommand exited with code (-?\d+)\.\s*\n(?:\n?Command output:\n)?(.*)$",
    re.DOTALL,
)

AGY_FILE_WRITE_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)

AGY_TOOL_VERBS = {
    "read_file": "Read",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "multi_replace_file_content": "Edit",
    "write_file": "Write",
    "write_to_file": "Write",
    "run_command": "Run",
    "grep_search": "Grep",
    "find_by_name": "Find",
    "list_dir": "List",
    "web_search": "Search",
    "search_web": "Search",
    "read_url_content": "Fetch",
    "fetch_url": "Fetch",
    "invoke_subagent": "Subagent",
    "update_steps": "Steps",
}

FILE_PARAM_KEYS = ("Path", "path", "TargetFile", "AbsolutePath", "file_path")

# Windows CP936 characters absent from Python's cp936 / 2-byte gb18030 tables.
_WIN_CP936_EXTRA: dict[str, bytes] = {
    "\u20ac": b"\x80",
    "\ue76c": b"\xa2\xe3",
    "\ue7c8": b"\xa8\xbf",
    "\ue7e7": b"\xa9\x89",
    "\ue7e8": b"\xa9\x8a",
    "\ue7e9": b"\xa9\x8b",
    "\ue7ea": b"\xa9\x8c",
    "\ue7eb": b"\xa9\x8d",
    "\ue7ec": b"\xa9\x8e",
    "\ue7ed": b"\xa9\x8f",
    "\ue7ee": b"\xa9\x90",
    "\ue7ef": b"\xa9\x91",
    "\ue7f0": b"\xa9\x92",
    "\ue7f1": b"\xa9\x93",
    "\ue7f2": b"\xa9\x94",
    "\ue7f3": b"\xa9\x95",
}


def style_text(text: str, color: str) -> str:
    """Wrap already-sanitized text in an ANSI SGR sequence."""
    if not text or not color:
        return text
    return f"{color}{text}{ANSI_RESET}"


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR color sequences from text."""
    return ANSI_SGR_RE.sub("", text)


def normalize_newlines(text: str) -> str:
    """Convert CRLF line endings to LF while leaving standalone CR intact."""
    return text.replace("\r\n", "\n")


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


def emit_styled_line(text: str, color: str = "") -> None:
    """Sanitize untrusted text, apply optional ANSI color, and print a flushed line."""
    safe = sanitize_terminal_text(normalize_newlines(text))
    print(style_text(safe, color), flush=True)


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


def _char_to_cp936_bytes(ch: str) -> bytes | None:
    if ch in _WIN_CP936_EXTRA:
        return _WIN_CP936_EXTRA[ch]
    try:
        return ch.encode("cp936")
    except UnicodeEncodeError:
        if 0xE000 <= ord(ch) <= 0xF8FF:
            try:
                encoded = ch.encode("gb18030")
                if len(encoded) == 2:
                    return encoded
            except UnicodeEncodeError:
                pass
    return None


def _is_cjk_or_punct(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
        or 0x2010 <= code <= 0x2027
    )


def _has_non_gb2312_marker(ch: str) -> bool:
    if ch in _WIN_CP936_EXTRA or 0xE000 <= ord(ch) <= 0xF8FF:
        return True
    encoded = _char_to_cp936_bytes(ch)
    return encoded is not None and len(encoded) == 2 and (encoded[0] < 0xA1 or encoded[1] < 0xA1)


def recover_codex_output(text: str) -> str:
    """Recover UTF-8 text misdecoded as Windows GBK/CP936 across a command output as a whole."""
    if not text or not any(ord(ch) > 127 for ch in text):
        return text

    raw = bytearray()
    non_ascii_in = 0
    markers = 0
    for ch in text:
        code = ord(ch)
        if code < 128:
            raw.append(code)
            continue
        non_ascii_in += 1
        if _has_non_gb2312_marker(ch):
            markers += 1
        encoded = _char_to_cp936_bytes(ch)
        if encoded is None:
            return text
        raw.extend(encoded)

    decoded = raw.decode("utf-8", errors="replace")
    fffd_count = decoded.count("\ufffd")
    cjk_dec = sum(1 for ch in decoded if _is_cjk_or_punct(ch))
    non_ascii_dec = sum(1 for ch in decoded if ord(ch) > 127 and ch != "\ufffd")

    if markers < 2 or cjk_dec < 2 or non_ascii_dec < 2:
        return text
    if fffd_count <= max(1, non_ascii_dec // 3):
        return decoded
    if markers * 2 >= non_ascii_in and fffd_count <= non_ascii_dec:
        return decoded
    return text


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


def format_agy_tool_start(tool_name: str, params: dict[str, Any]) -> tuple[str, str]:
    """Return (verb, detail) for an agy tool call without truncating parameters."""
    verb = AGY_TOOL_VERBS.get(tool_name, tool_name)
    if not params:
        return verb, ""

    if tool_name == "read_file":
        path = next((str(params[k]) for k in FILE_PARAM_KEYS if params.get(k)), "")
        start = params.get("StartLine")
        end = params.get("EndLine")
        if path and (start is not None or end is not None):
            s_str = str(start) if start is not None else "1"
            e_str = str(end) if end is not None else ""
            return verb, f"{path}:{s_str}-{e_str}"
        if path:
            return verb, path

    if tool_name in AGY_FILE_WRITE_TOOLS:
        path = next((str(params[k]) for k in FILE_PARAM_KEYS if params.get(k)), "")
        if path:
            return verb, path

    if tool_name == "run_command":
        cmd = params.get("CommandLine") or params.get("command") or params.get("cmd")
        if cmd:
            return verb, summarize_command(str(cmd))

    if tool_name == "grep_search":
        query = params.get("Query") or params.get("query") or params.get("Pattern") or params.get("pattern")
        where = params.get("SearchPath") or params.get("DirectoryPath") or params.get("Path")
        if query and where:
            return verb, f"{query} in {where}"
        if query:
            return verb, str(query)

    if tool_name == "find_by_name":
        pattern = params.get("Pattern") or params.get("pattern")
        where = params.get("SearchDirectory") or params.get("DirectoryPath") or params.get("Path")
        if pattern and where:
            return verb, f"{pattern} in {where}"
        if pattern:
            return verb, str(pattern)

    return verb, summarize_tool_params(tool_name, params)


def extract_agy_file_paths(tool_name: str, params: dict[str, Any]) -> list[str]:
    if tool_name not in AGY_FILE_WRITE_TOOLS or not params:
        return []
    paths: list[str] = []
    for key in FILE_PARAM_KEYS:
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
            break
    return paths


def extract_codex_item_paths(item: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("path", "file", "target"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    changes = item.get("changes") or item.get("files")
    if isinstance(changes, list):
        for entry in changes:
            if isinstance(entry, dict):
                val = entry.get("path") or entry.get("file") or entry.get("target")
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
            elif isinstance(entry, str) and entry.strip():
                paths.append(entry.strip())
    return paths


def summarize_codex_item(item: dict[str, Any]) -> str:
    return ", ".join(extract_codex_item_paths(item))


def format_duration(seconds: Any) -> str:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return ""
    val = max(0.0, float(seconds))
    if 0.0 < val < 0.1:
        return f"{val:.2f}s"
    return f"{val:.1f}s"


def format_usage_summary(usage: dict[str, Any], duration_seconds: Any = None, *, is_codex: bool = False) -> str:
    parts: list[str] = []
    dur_str = format_duration(duration_seconds)
    if dur_str:
        parts.append(dur_str)

    token_fields: list[str] = []
    if is_codex:
        if "input_tokens" in usage or "output_tokens" in usage:
            token_fields.append(f"in={usage.get('input_tokens', 0)}")
            cached = usage.get("cached_input_tokens")
            if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
                token_fields.append(f"cached={cached}")
            token_fields.append(f"out={usage.get('output_tokens', 0)}")
            reasoning = usage.get("reasoning_output_tokens")
            if isinstance(reasoning, int) and not isinstance(reasoning, bool) and reasoning > 0:
                token_fields.append(f"reasoning={reasoning}")
    else:
        for key, label in (
            ("input_tokens", "in"),
            ("output_tokens", "out"),
            ("thinking_tokens", "think"),
            ("cache_read_tokens", "cache"),
            ("total_tokens", "total"),
        ):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                if key in ("thinking_tokens", "cache_read_tokens") and val == 0:
                    continue
                token_fields.append(f"{label}={val}")

    if token_fields:
        parts.append("tokens: " + " ".join(token_fields))
    return " · ".join(parts)


def extract_error_text(obj: dict[str, Any]) -> str:
    for key in ("error", "message", "reason"):
        val = obj.get(key)
        if val is not None:
            msg = _delegate_error_message(val)
            if msg and msg != "{}":
                return msg
    return "error"


def _strip_blank_edges(lines: list[str]) -> list[str]:
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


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
    """Format codex and antigravity JSONL events into rich terminal output."""

    def __init__(
        self,
        runner: str,
        *,
        mode: str = "read",
        workspace: str | Path | None = None,
    ) -> None:
        self.runner = runner
        self.mode = mode.strip().lower() if mode else "read"
        self.workspace = Path(workspace) if workspace is not None else None
        self.started_tools: set[Any] = set()
        self.finished_tools: set[Any] = set()
        self.reported_steps: set[Any] = self.started_tools
        self.reported_usage: set[Any] = set()
        self.tool_started_at: dict[Any, float] = {}
        self.tool_labels: dict[Any, str] = {}
        self._last_started_key: Any = None
        self._active_response_key: Any = None
        self._in_response_text = False
        self._response_ended_with_nl = True
        self._step_had_text: set[Any] = set()
        self._last_block: str | None = "header"

    def emit_raw(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    def emit_line(self, text: str) -> None:
        self.emit_raw(text + "\n")

    def _emit_colored_line(self, text: str, color: str = "") -> None:
        safe = sanitize_terminal_text(normalize_newlines(text))
        self.emit_line(style_text(safe, color))

    def finish_active_response(self) -> None:
        if self._in_response_text:
            if not self._response_ended_with_nl:
                self.emit_raw("\n")
            self._in_response_text = False
            self._response_ended_with_nl = True
            self._active_response_key = None

    def flush_responses(self) -> None:
        self.finish_active_response()

    def _ensure_blank_before_tool(self) -> None:
        self.finish_active_response()
        if self._last_block in ("response", "checklist"):
            self.emit_line("")

    def _ensure_blank_before_response(self) -> None:
        if self._last_block in ("tool", "checklist"):
            self.emit_line("")

    def _run_git(self, git_args: list[str]) -> subprocess.CompletedProcess[str]:
        assert self.workspace is not None
        return subprocess.run(
            ["git", "--no-optional-locks", "--literal-pathspecs", *git_args],
            cwd=str(self.workspace),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_DIFF_TIMEOUT_SECONDS,
            check=False,
        )

    def _resolve_in_workspace(self, raw_path: str) -> tuple[Path, str] | None:
        if self.workspace is None or not raw_path.strip():
            return None
        try:
            ws_resolved = self.workspace.resolve()
            path_obj = Path(raw_path.strip())
            cand = (path_obj if path_obj.is_absolute() else ws_resolved / path_obj).resolve()
            rel = cand.relative_to(ws_resolved)
        except (OSError, ValueError):
            return None
        if rel == Path("."):
            return None
        return cand, rel.as_posix()

    def _render_single_git_diff(self, abs_path: Path, rel_posix: str) -> None:
        try:
            proc = self._run_git(
                ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "HEAD", "--", rel_posix]
            )
        except subprocess.TimeoutExpired:
            self._emit_colored_line(
                f"    git diff timed out after {int(GIT_DIFF_TIMEOUT_SECONDS)}s ({rel_posix})",
                ANSI_GRAY,
            )
            return
        except OSError as exc:
            self._emit_colored_line(f"    git diff skipped ({rel_posix}): {exc}", ANSI_GRAY)
            return

        if proc.returncode != 0:
            try:
                wt_check = self._run_git(["rev-parse", "--is-inside-work-tree"])
            except (subprocess.TimeoutExpired, OSError) as exc:
                self._emit_colored_line(f"    git diff skipped ({rel_posix}): {exc}", ANSI_GRAY)
                return
            if wt_check.returncode != 0:
                self._emit_colored_line(
                    "    git diff unavailable: workspace is not a git repository",
                    ANSI_GRAY,
                )
                return
            try:
                head_check = self._run_git(["rev-parse", "--verify", "HEAD"])
            except (subprocess.TimeoutExpired, OSError) as exc:
                self._emit_colored_line(f"    git diff skipped ({rel_posix}): {exc}", ANSI_GRAY)
                return
            if head_check.returncode == 0:
                err_line = next(
                    (ln.strip() for ln in split_lines_lf(proc.stderr or "") if ln.strip()),
                    f"exit {proc.returncode}",
                )
                self._emit_colored_line(
                    f"    git diff unavailable ({rel_posix}): {err_line}",
                    ANSI_GRAY,
                )
                return
            # Unborn HEAD: check staged diff first, then fall through to untracked file check.
            try:
                staged = self._run_git(["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--cached", "--", rel_posix])
            except (subprocess.TimeoutExpired, OSError) as exc:
                self._emit_colored_line(f"    git diff skipped ({rel_posix}): {exc}", ANSI_GRAY)
                return
            if staged.returncode == 0 and staged.stdout.strip():
                self._emit_unified_diff(rel_posix, staged.stdout)
                return
            self._render_untracked_file_note(abs_path, rel_posix)
            return

        if proc.stdout.strip():
            self._emit_unified_diff(rel_posix, proc.stdout)
            return

        self._render_untracked_file_note(abs_path, rel_posix)

    def _emit_unified_diff(self, rel_posix: str, diff_text: str) -> None:
        raw_lines = split_lines_lf(normalize_newlines(diff_text))
        added = 0
        removed = 0
        body_lines: list[str] = []
        in_hunk = False
        for line in raw_lines:
            if line.startswith("@@"):
                in_hunk = True
                body_lines.append(line)
                continue
            if in_hunk:
                body_lines.append(line)
                if line.startswith("+"):
                    added += 1
                elif line.startswith("-"):
                    removed += 1
            elif line.startswith(("Binary files ", "GIT binary patch")):
                body_lines.append(line)

        if not body_lines:
            body_lines = [line for line in raw_lines if line.strip()]

        safe_rel = sanitize_terminal_text(rel_posix)
        header = (
            style_text(f"    diff {safe_rel}: ", ANSI_BOLD)
            + style_text(f"+{added}", ANSI_GREEN)
            + " "
            + style_text(f"\u2212{removed}", ANSI_RED)
        )
        self.emit_line(header)

        for line in body_lines[:MAX_DIFF_LINES]:
            safe_line = sanitize_terminal_text(line)
            if line.startswith("@@"):
                color = ANSI_CYAN
            elif line.startswith("+"):
                color = ANSI_GREEN
            elif line.startswith("-"):
                color = ANSI_RED
            else:
                color = ANSI_GRAY
            self.emit_line(style_text(f"    {safe_line}", color))

        if len(body_lines) > MAX_DIFF_LINES:
            extra = len(body_lines) - MAX_DIFF_LINES
            self._emit_colored_line(f"    \u2026 \u53e6\u5916 {extra} \u884c", ANSI_GRAY)

    def _render_untracked_file_note(self, abs_path: Path, rel_posix: str) -> None:
        try:
            ls_proc = self._run_git(
                ["ls-files", "--others", "--exclude-standard", "--", rel_posix]
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            self._emit_colored_line(f"    git diff skipped ({rel_posix}): {exc}", ANSI_GRAY)
            return
        if ls_proc.returncode != 0:
            err_line = next(
                (ln.strip() for ln in split_lines_lf(ls_proc.stderr or "") if ln.strip()),
                f"exit {ls_proc.returncode}",
            )
            self._emit_colored_line(f"    git diff unavailable ({rel_posix}): {err_line}", ANSI_GRAY)
            return
        if not ls_proc.stdout.strip() or not abs_path.is_file():
            return
        try:
            raw_bytes = abs_path.read_bytes()
        except OSError as exc:
            self._emit_colored_line(f"    git diff skipped ({rel_posix}): {exc}", ANSI_GRAY)
            return
        if not raw_bytes:
            line_count = 0
        else:
            decoded = normalize_newlines(raw_bytes.decode("utf-8", errors="replace"))
            line_count = len(split_lines_lf(decoded))
        safe_rel = sanitize_terminal_text(rel_posix)
        self.emit_line(
            style_text(f"    diff {safe_rel}: ", ANSI_BOLD)
            + style_text(f"\u65b0\u6587\u4ef6 {line_count} \u884c", ANSI_GREEN)
        )

    def render_git_diffs(self, raw_paths: list[str]) -> None:
        """Show read-only git diffs for modified files inside workspace in write mode."""
        if self.mode != "write" or self.workspace is None or not raw_paths:
            return
        seen_rel: set[str] = set()
        for raw in raw_paths:
            resolved = self._resolve_in_workspace(raw)
            if resolved is None:
                continue
            abs_path, rel_posix = resolved
            if rel_posix in seen_rel:
                continue
            seen_rel.add(rel_posix)
            self._render_single_git_diff(abs_path, rel_posix)

    def _emit_checklist(self, steps: list[Any]) -> None:
        self._ensure_blank_before_tool()
        valid_steps = [entry for entry in steps if isinstance(entry, dict)]
        done_count = sum(
            1
            for entry in valid_steps
            if str(entry.get("status") or "").strip().lower() in ("done", "completed")
        )
        self.emit_line(
            style_text(f"\u25cf Steps ({done_count}/{len(valid_steps)})", ANSI_BOLD_MAGENTA)
        )
        for entry in valid_steps:
            status = str(entry.get("status") or "pending").strip().lower()
            title = sanitize_terminal_text(str(entry.get("title") or "").strip())
            if status in ("done", "completed"):
                marker, color = "[\u2713]", ANSI_GREEN
            elif status in ("in_progress", "active"):
                marker, color = "[\u25b6]", ANSI_YELLOW
            elif status in ("failed", "error"):
                marker, color = "[!]", ANSI_RED
            elif status == "skipped":
                marker, color = "[-]", ANSI_GRAY
            else:
                marker, color = "[ ]", ANSI_GRAY
            self.emit_line(f"  {style_text(marker, color)} {style_text(title, color)}")
        self._last_block = "checklist"

    def _emit_tool_start(self, key: Any, verb: str, detail: str) -> None:
        self._ensure_blank_before_tool()
        safe_verb = sanitize_terminal_text(verb)
        safe_detail = sanitize_terminal_text(" ".join(detail.split())) if detail else ""
        if safe_detail:
            line = (
                style_text(f"\u25cf {safe_verb}", ANSI_BOLD_CYAN)
                + " "
                + style_text(safe_detail, ANSI_CYAN)
            )
        else:
            line = style_text(f"\u25cf {safe_verb}", ANSI_BOLD_CYAN)
        self.emit_line(line)
        if key is not None:
            self.started_tools.add(key)
            self.tool_labels[key] = safe_verb if not safe_detail else f"{safe_verb} {truncate_text(safe_detail, 48)}"
            self._last_started_key = key
        self._last_block = "tool"

    def _emit_output_lines(self, lines: list[str], *, limit: int = MAX_CMD_OUTPUT_LINES) -> None:
        for line in lines[:limit]:
            self._emit_colored_line(f"    {line}", ANSI_GRAY)
        if len(lines) > limit:
            extra = len(lines) - limit
            self._emit_colored_line(f"    \u2026 \u53e6\u5916 {extra} \u884c", ANSI_GRAY)

    def _emit_agy_tool_finish(
        self,
        key: Any,
        tool_name: str,
        duration_seconds: Any,
        output: str,
    ) -> None:
        dur_str = format_duration(duration_seconds)
        exit_code: int | None = None
        body = normalize_newlines(output)

        if tool_name == "run_command" and body:
            match = AGY_CMD_OUTPUT_RE.match(body)
            if match:
                exit_code = int(match.group(1))
                body = match.group(2)

        lines = _strip_blank_edges(split_lines_lf(body))
        prefix_parts = [style_text("  \u23bf", ANSI_GRAY)]
        if key is not None and self._last_started_key != key and key in self.tool_labels:
            prefix_parts.append(style_text(f"[{self.tool_labels[key]}]", ANSI_GRAY))
        if dur_str:
            prefix_parts.append(style_text(dur_str, ANSI_GRAY))

        if exit_code is not None:
            exit_color = ANSI_GREEN if exit_code == 0 else ANSI_BOLD_RED
            prefix_parts.append(style_text(f"exit={exit_code}", exit_color))
            head = prefix_parts[0] + " " + " \u00b7 ".join(prefix_parts[1:])
            self.emit_line(head)
            if lines:
                self._emit_output_lines(lines)
        elif len(lines) == 1:
            safe_out = sanitize_terminal_text(lines[0].strip())
            prefix_parts.append(style_text(safe_out, ANSI_GREEN))
            head = prefix_parts[0] + " " + " \u00b7 ".join(prefix_parts[1:])
            self.emit_line(head)
        elif len(lines) > 1:
            head = prefix_parts[0] + (" " + " \u00b7 ".join(prefix_parts[1:]) if len(prefix_parts) > 1 else "")
            self.emit_line(head)
            self._emit_output_lines(lines)
        else:
            if len(prefix_parts) == 1:
                prefix_parts.append(style_text("done", ANSI_GREEN))
            head = prefix_parts[0] + " " + " \u00b7 ".join(prefix_parts[1:])
            self.emit_line(head)

        if key is not None:
            self.finished_tools.add(key)

    def _emit_codex_command_finish(
        self,
        key: Any,
        item: dict[str, Any],
    ) -> None:
        exit_code = item.get("exit_code")
        status = str(item.get("status") or "")
        elapsed: Any = item.get("duration_seconds")
        if elapsed is None and isinstance(item.get("duration_ms"), (int, float)) and not isinstance(item.get("duration_ms"), bool):
            elapsed = float(item["duration_ms"]) / 1000.0
        elif elapsed is None and key is not None and key in self.tool_started_at:
            elapsed = time.monotonic() - self.tool_started_at[key]

        prefix_parts = [style_text("  \u23bf", ANSI_GRAY)]
        if key is not None and self._last_started_key != key and key in self.tool_labels:
            prefix_parts.append(style_text(f"[{self.tool_labels[key]}]", ANSI_GRAY))

        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            exit_color = ANSI_GREEN if exit_code == 0 else ANSI_BOLD_RED
            prefix_parts.append(style_text(f"exit={exit_code}", exit_color))
        elif status:
            st_color = ANSI_BOLD_RED if status == "failed" else ANSI_GREEN
            prefix_parts.append(style_text(sanitize_terminal_text(status), st_color))

        dur_str = format_duration(elapsed)
        if dur_str:
            prefix_parts.append(style_text(dur_str, ANSI_GRAY))

        head = prefix_parts[0] + (" " + " \u00b7 ".join(prefix_parts[1:]) if len(prefix_parts) > 1 else "")
        self.emit_line(head)

        raw_output = str(item.get("aggregated_output") or "")
        if raw_output:
            recovered = recover_codex_output(raw_output)
            lines = _strip_blank_edges(split_lines_lf(recovered))
            if lines:
                self._emit_output_lines(lines)

        if key is not None:
            self.finished_tools.add(key)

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
            self.finish_active_response()
            self._emit_colored_line("[event] unknown", ANSI_GRAY)

    def _handle_agy_event(self, obj: dict[str, Any]) -> None:
        ev = obj.get("event")
        if ev == "init":
            self.finish_active_response()
            init = obj.get("init") if isinstance(obj.get("init"), dict) else {}
            model = init.get("model") or ""
            cid = obj.get("conversation_id") or ""
            parts = ["[init]"]
            if model:
                parts.append(f"model={model}")
            if cid:
                parts.append(f"session={cid}")
            self._emit_colored_line(" ".join(parts), ANSI_GRAY)
            self._last_block = "meta"
            return

        if ev == "step_update":
            if "step_update" in obj and not isinstance(obj.get("step_update"), dict):
                self.finish_active_response()
                self._emit_colored_line("[event] step_update", ANSI_GRAY)
                return
            su = obj["step_update"] if isinstance(obj.get("step_update"), dict) else obj
            step_idx = su.get("step_index")
            state = su.get("state")
            step_type = su.get("step_type")

            if step_idx is not None and (isinstance(step_idx, bool) or not isinstance(step_idx, int)):
                self.finish_active_response()
                self._emit_colored_line("[event] step_update", ANSI_GRAY)
                return
            if not isinstance(step_type, str) or (state is not None and not isinstance(state, str)):
                self.finish_active_response()
                label = f"step_update:{step_type}" if isinstance(step_type, str) and step_type else "step_update"
                self._emit_colored_line(f"[event] {label}", ANSI_GRAY)
                return

            if step_type in ("user_input", "system_message"):
                return

            if step_type == "tool":
                self.finish_active_response()
                key = ("agy", step_idx) if step_idx is not None else None
                tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                tool_name = str(su.get("tool_name") or tool_info.get("name") or "tool")
                params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}

                if tool_name == "update_steps" and isinstance(params.get("steps"), list):
                    if key is None or key not in self.started_tools:
                        self._emit_checklist(params["steps"])
                        if key is not None:
                            self.started_tools.add(key)
                            self._last_started_key = key
                    if state == "DONE" and (key is None or key not in self.finished_tools):
                        dur_str = format_duration(su.get("duration_seconds"))
                        if dur_str:
                            self._emit_colored_line(f"  \u23bf {dur_str}", ANSI_GRAY)
                        if key is not None:
                            self.finished_tools.add(key)
                else:
                    if key is None or key not in self.started_tools:
                        verb, detail = format_agy_tool_start(tool_name, params)
                        self._emit_tool_start(key, verb, detail)
                    if state == "DONE" and (key is None or key not in self.finished_tools):
                        output = str(tool_info.get("output") or "")
                        self._emit_agy_tool_finish(key, tool_name, su.get("duration_seconds"), output)
                        file_paths = extract_agy_file_paths(tool_name, params)
                        if file_paths:
                            self.render_git_diffs(file_paths)

                usage = su.get("usage")
                if state == "DONE" and isinstance(usage, dict) and usage:
                    usage_key = ("usage", step_idx) if step_idx is not None else None
                    if usage_key is None or usage_key not in self.reported_usage:
                        if usage_key is not None:
                            self.reported_usage.add(usage_key)
                        summary = format_usage_summary(usage, su.get("duration_seconds"))
                        if summary:
                            self._emit_colored_line(f"  {summary}", ANSI_GRAY)
                return

            if step_type == "agent_response":
                key = step_idx if step_idx is not None else "_default"
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    if self._in_response_text and self._active_response_key != key:
                        self.finish_active_response()
                    if not self._in_response_text:
                        self._ensure_blank_before_response()
                        self._in_response_text = True
                        self._active_response_key = key
                    safe_delta = sanitize_terminal_text(normalize_newlines(delta))
                    if safe_delta == "\n":
                        self.emit_raw("\n")
                    else:
                        self.emit_raw(style_text(safe_delta, ANSI_DEFAULT_FG))
                    self._response_ended_with_nl = safe_delta.endswith("\n")
                    self._step_had_text.add(key)
                    self._last_block = "response"

                if state == "DONE":
                    if self._in_response_text and self._active_response_key == key:
                        self.finish_active_response()
                    usage = su.get("usage")
                    if isinstance(usage, dict) and usage:
                        usage_key = ("usage", step_idx) if step_idx is not None else None
                        if usage_key is None or usage_key not in self.reported_usage:
                            if usage_key is not None:
                                self.reported_usage.add(usage_key)
                            summary = format_usage_summary(usage, su.get("duration_seconds"))
                            if summary:
                                self._emit_colored_line(f"  {summary}", ANSI_GRAY)
                                if key not in self._step_had_text:
                                    self._last_block = "meta"
                return

            self.finish_active_response()
            label = f"step_update:{step_type}" if step_type else "step_update"
            self._emit_colored_line(f"[event] {label}", ANSI_GRAY)
            return

        if ev == "result":
            self.finish_active_response()
            res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
            status = res.get("status") or ""
            color = ANSI_GRAY if not status or status == "SUCCESS" else ANSI_BOLD_RED
            self._emit_colored_line(f"[result] status={status}" if status else "[result]", color)
            self._last_block = "meta"
            return

        self.finish_active_response()
        label = ev if isinstance(ev, str) and ev else "unknown"
        self._emit_colored_line(f"[event] {label}", ANSI_GRAY)

    def _handle_codex_event(self, obj: dict[str, Any]) -> None:
        self.finish_active_response()
        ev_type = obj.get("type")
        if ev_type == "thread.started":
            tid = obj.get("thread_id") or ""
            self._emit_colored_line(f"[thread] {tid}" if tid else "[thread]", ANSI_GRAY)
            self._last_block = "meta"
            return
        if ev_type == "turn.started":
            self._emit_colored_line("[turn] started", ANSI_GRAY)
            self._last_block = "meta"
            return
        if ev_type == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            usage_str = format_usage_summary(usage, is_codex=True) if usage else ""
            if usage_str:
                self._emit_colored_line(f"[turn] completed \u00b7 {usage_str}", ANSI_GRAY)
            else:
                self._emit_colored_line("[turn] completed", ANSI_GRAY)
            self._last_block = "meta"
            return
        if ev_type in ("turn.failed", "error"):
            msg = extract_error_text(obj)
            self._emit_colored_line(f"[error] {msg}", ANSI_BOLD_RED)
            self._last_block = "meta"
            return
        if ev_type in ("item.started", "item.completed"):
            item = obj.get("item")
            if not isinstance(item, dict):
                self._emit_colored_line(f"[event] {ev_type}", ANSI_GRAY)
                return
            item_id = item.get("id")
            if item_id is not None and (isinstance(item_id, bool) or not isinstance(item_id, (str, int))):
                self._emit_colored_line(f"[event] {ev_type}", ANSI_GRAY)
                return
            item_type = item.get("type")
            if not isinstance(item_type, str) or not item_type:
                self._emit_colored_line(f"[event] {ev_type}", ANSI_GRAY)
                return
            key = ("codex", item_id) if item_id is not None else None

            if item_type == "agent_message":
                text = normalize_newlines(str(item.get("text") or "")).strip()
                if text and (key is None or key not in self.started_tools):
                    if key is not None:
                        self.started_tools.add(key)
                        self.finished_tools.add(key)
                    self._ensure_blank_before_response()
                    self._emit_colored_line(text, ANSI_DEFAULT_FG)
                    self._last_block = "response"
                return

            if item_type == "command_execution":
                if key is None or key not in self.started_tools:
                    cmd = summarize_command(str(item.get("command") or ""))
                    if key is not None:
                        self.tool_started_at[key] = time.monotonic()
                    self._emit_tool_start(key, "Run", cmd)
                if ev_type == "item.completed" and (key is None or key not in self.finished_tools):
                    self._emit_codex_command_finish(key, item)
                return

            if item_type in ("file_change", "patch", "apply_patch"):
                verb = "Edit" if item_type == "file_change" else "Patch"
                if key is None or key not in self.started_tools:
                    detail = summarize_codex_item(item)
                    if key is not None:
                        self.tool_started_at[key] = time.monotonic()
                    self._emit_tool_start(key, verb, detail)
                if ev_type == "item.completed" and (key is None or key not in self.finished_tools):
                    status = str(item.get("status") or "completed")
                    elapsed = time.monotonic() - self.tool_started_at[key] if key in self.tool_started_at else None
                    dur_str = format_duration(elapsed)
                    st_color = ANSI_BOLD_RED if status == "failed" else ANSI_GREEN
                    parts = [style_text("  \u23bf", ANSI_GRAY), style_text(sanitize_terminal_text(status), st_color)]
                    if dur_str:
                        parts.append(style_text(dur_str, ANSI_GRAY))
                    self.emit_line(" ".join(parts))
                    if key is not None:
                        self.finished_tools.add(key)
                    paths = extract_codex_item_paths(item)
                    if paths:
                        self.render_git_diffs(paths)
                return

            if item_type == "mcp_tool_call":
                tool = str(item.get("tool") or item.get("name") or "mcp")
                server = str(item.get("server") or "")
                label = f"{server}.{tool}" if server else tool
                if key is None or key not in self.started_tools:
                    args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                    detail = summarize_tool_params(tool, args)
                    if key is not None:
                        self.tool_started_at[key] = time.monotonic()
                    self._emit_tool_start(key, label, detail)
                if ev_type == "item.completed" and (key is None or key not in self.finished_tools):
                    err = item.get("error")
                    status = str(item.get("status") or ("failed" if err else "completed"))
                    st_color = ANSI_BOLD_RED if err or status == "failed" else ANSI_GREEN
                    summary = _delegate_error_message(err) if err else status
                    elapsed = time.monotonic() - self.tool_started_at[key] if key in self.tool_started_at else None
                    dur_str = format_duration(elapsed)
                    parts = [style_text("  \u23bf", ANSI_GRAY)]
                    if dur_str:
                        parts.append(style_text(dur_str, ANSI_GRAY))
                    parts.append(style_text(sanitize_terminal_text(str(summary or "completed")), st_color))
                    self.emit_line(" ".join(parts))
                    if key is not None:
                        self.finished_tools.add(key)
                return

            if item_type == "web_search":
                if key is None or key not in self.started_tools:
                    query = str(item.get("query") or "")
                    self._emit_tool_start(key, "Search", query)
                if ev_type == "item.completed" and (key is None or key not in self.finished_tools):
                    self._emit_colored_line("  \u23bf completed", ANSI_GREEN)
                    if key is not None:
                        self.finished_tools.add(key)
                return

            if item_type == "reasoning":
                if key is None or key not in self.started_tools:
                    if key is not None:
                        self.started_tools.add(key)
                    text = " ".join(str(item.get("text") or "").split())
                    self._emit_colored_line(f"[reasoning] {text}" if text else "[reasoning]", ANSI_GRAY)
                return

            if key is None or key not in self.started_tools:
                if key is not None:
                    self.started_tools.add(key)
                self._emit_colored_line(f"[item] {item_type}", ANSI_GRAY)
            return

        label = ev_type if isinstance(ev_type, str) and ev_type else "unknown"
        self._emit_colored_line(f"[event] {label}", ANSI_GRAY)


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
            renderer.finish_active_response()
            emit_styled_line(f"[stderr] {line}", ANSI_GRAY)


def print_result_summary(result: dict[str, Any]) -> None:
    status = str(result.get("status") or "unknown")
    elapsed = result.get("elapsed_seconds")
    elapsed_str = f"{elapsed}s" if elapsed is not None else "unknown"
    session_id = result.get("session_id") or "(none)"
    output_path = result.get("output_path") or "(none)"
    error = result.get("error")

    status_color = ANSI_BOLD_GREEN if status == "completed" else ANSI_BOLD_RED
    emit_styled_line("---", ANSI_GRAY)
    emit_styled_line(f"status: {status}", status_color)
    emit_styled_line(f"elapsed: {elapsed_str}", ANSI_GRAY)
    emit_styled_line(f"session_id: {session_id}", ANSI_GRAY)
    emit_styled_line(f"output_path: {output_path}", ANSI_GRAY)
    if error:
        emit_styled_line(f"error: {truncate_multiline(str(error), MAX_SUMMARY_LEN)}", ANSI_BOLD_RED)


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
    renderer = EventRenderer(args.runner, mode=args.mode, workspace=args.workspace)
    monitor = ParentMonitor(args.pid)
    result_path = run_dir / "result.json"
    max_wait_deadline = time.monotonic() + max(0.0, args.timeout) + PARENT_WAIT_EXTRA_SECONDS

    emit_osc7501("working", app)
    emit_styled_line(f"[oil-delegate] runner={args.runner} model={model_display} mode={args.mode}", ANSI_BOLD_CYAN)
    emit_styled_line(f"workspace: {args.workspace}", ANSI_GRAY)
    emit_styled_line(f"prompt: {prompt_line or '(empty)'}", ANSI_GRAY)
    emit_styled_line("---", ANSI_GRAY)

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
            emit_styled_line("---", ANSI_GRAY)
            emit_styled_line(
                f"[oil-delegate] delegate process (pid={args.pid}) exited without writing "
                f"result.json after {args.grace_seconds:.1f}s.",
                ANSI_BOLD_RED,
            )
            emit_osc7501("error", app)
            return 0

        if monitor.using_fallback and time.monotonic() >= max_wait_deadline:
            drain_logs(events_tailer, stderr_tailer, renderer, allow_partial=True)
            renderer.flush_responses()
            emit_styled_line("---", ANSI_GRAY)
            emit_styled_line(
                f"[oil-delegate] timed out waiting for result.json after "
                f"{args.timeout + PARENT_WAIT_EXTRA_SECONDS:.1f}s (fallback monitor).",
                ANSI_BOLD_RED,
            )
            emit_osc7501("error", app)
            return 0

        time.sleep(args.poll_interval)


if __name__ == "__main__":
    sys.exit(main())
