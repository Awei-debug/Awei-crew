#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

if sys.version_info < (3, 10):
    sys.stderr.write("[ERROR] oil-delegate requires Python 3.10 or newer.\n")
    sys.exit(1)

SCHEMA_VERSION = 1
SUPPORTED_RUNNERS = (
    "claude",
    "workbuddy",
    "antigravity",
    "codex",
    "opencode",
    "dsh",
    "grok",
    "kimi",
    "cursor",
)
RUNNER_LABELS = {
    "claude": "Claude Code (claude/cc)",
    "workbuddy": "WorkBuddy (codebuddy/cbc/wb)",
    "antigravity": "Antigravity (agy/anti)",
    "codex": "Codex (codex)",
    "opencode": "OpenCode (opencode)",
    "dsh": "DeepSeek Harness (dsh)",
    "grok": "Grok Build (grok)",
    "kimi": "Kimi Code (kimi)",
    "cursor": "Cursor (cursor/cursor-agent)",
}
RUNNER_BINARIES = {
    "claude": ("claude",),
    "workbuddy": ("codebuddy", "cbc"),
    "antigravity": ("agy",),
    "codex": ("codex",),
    "opencode": ("opencode",),
    "dsh": ("dsh",),
    "grok": ("grok",),
    "kimi": ("kimi",),
    "cursor": ("cursor-agent",),
}
RUNNER_ALIASES = {
    "cc": "claude",
    "claude-code": "claude",
    "wb": "workbuddy",
    "codebuddy": "workbuddy",
    "cbc": "workbuddy",
    "agy": "antigravity",
    "anti": "antigravity",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "grok-build": "grok",
    "kimi-code": "kimi",
    "cursor-agent": "cursor",
    "cursor-cli": "cursor",
}
# Bump when the `run --json` result fields change incompatibly.
CONTRACT_VERSION = 1
# Interactive commands that reopen a headless session; {bin} is the detected executable name.
RESUME_TEMPLATES = {
    "claude": ("{bin}", "--resume", "{sid}"),
    "workbuddy": ("{bin}", "--resume", "{sid}"),
    "antigravity": ("{bin}", "--conversation", "{sid}"),
    "codex": ("{bin}", "resume", "{sid}"),
    "opencode": ("{bin}", "--session", "{sid}"),
    "dsh": ("{bin}", "tui", "--resume", "{sid}"),
    "grok": ("{bin}", "--resume", "{sid}"),
    "kimi": ("{bin}", "-S", "{sid}"),
    "cursor": ("{bin}", "--resume", "{sid}"),
}
EXIT_NEEDS_ONBOARDING = 10
EXIT_NEEDS_RUNNER_CHOICE = 11
EXIT_NEEDS_ROLE_CHOICE = 12
EXIT_USE_HOST = 13
# Roles let calling skills say what a task is for; the user's saved preference picks the agent.
# Review-like roles always run read-only, so callers never need to remember --mode read.
ROLE_MODES = {
    "review": "read",
    "critique": "read",
    "diagnose": "read",
    "implement": "write",
}
ROLE_DESCRIPTIONS = {
    "review": "independent code review",
    "critique": "independent critique of a plan before implementation",
    "diagnose": "two independent root-cause analyses of a stuck problem",
    "implement": "implementing an approved plan",
}
ROLE_SLOTS = {"diagnose": 2}
HOST_AGENT = "host"
READ_ONLY_UNSUPPORTED = {"kimi"}
MODEL_UNSUPPORTED = {
    "dsh": (
        "DeepSeek Harness (dsh) headless profile does not accept a CLI --model flag; "
        "configure @deepseek-ai/dsh-agent-default-model in $DSH_HOME/profiles/headless/cordis.patch.yml instead"
    ),
}
EFFORT_UNSUPPORTED = {
    "dsh": (
        "DeepSeek Harness (dsh) headless profile does not accept a CLI --effort flag; "
        "configure reasoningEffort on @deepseek-ai/dsh-agent-default-model in $DSH_HOME/profiles/headless/cordis.patch.yml instead"
    ),
    "kimi": (
        "Kimi Code CLI non-interactive mode does not accept an --effort flag; "
        "thinking effort can only be changed with /effort in the interactive TUI"
    ),
    "cursor": (
        "Cursor CLI (cursor-agent) does not accept an --effort flag; "
        "select a thinking model ID (e.g. sonnet-4-thinking) with --model instead"
    ),
}
RUNNER_DOCS_URLS = {
    "claude": "https://docs.anthropic.com/en/docs/claude-code/cli-usage",
    "workbuddy": "https://www.workbuddy.ai/docs/cli/headless",
    "antigravity": "https://antigravity.google/docs/cli/headless/",
    "codex": "https://github.com/openai/codex",
    "opencode": "https://opencode.ai/docs/cli/",
    "dsh": "https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/bundle/headless/README.md",
    "grok": "https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/14-headless-mode.md",
    "kimi": "https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html",
    "cursor": "https://cursor.com/docs/cli/headless",
}
NATIVE_MODELS_COMMANDS: dict[str, tuple[str, ...]] = {
    "antigravity": ("models",),
    "grok": ("models",),
    "opencode": ("models",),
    "cursor": ("--list-models",),
}
NO_MODEL_LIST_HINTS = {
    "claude": (
        "Claude Code CLI has no 'models' subcommand. Pass an alias (e.g. opus, sonnet, haiku) "
        "or full model ID with --model; check '/model' in interactive claude or the official docs."
    ),
    "workbuddy": (
        "WorkBuddy (codebuddy) CLI has no 'models' subcommand. Pass an exact model ID with --model; "
        "check 'codebuddy --help', '/model' in interactive TUI, or the official docs."
    ),
    "codex": (
        "Codex CLI has no 'models' subcommand. Pass an exact model ID with --model; "
        "check '/model' in interactive codex or the official docs."
    ),
    "kimi": (
        "Kimi Code CLI has no 'models' subcommand. Pass a configured model alias with --model; "
        "check '/model' in interactive kimi or the official docs."
    ),
}
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
DEFAULT_RUN_TIMEOUT = 3600
HC_DISPLAY_SCRIPT = Path(__file__).resolve().with_name("hc_display.py")
HC_DISPLAY_RUNNERS = {"codex", "antigravity"}
HC_LAUNCH_TIMEOUT_SECONDS = 10
HC_DISPLAY_NAME_RE = re.compile(r"[a-z0-9_-]{1,27}")
PIPE_DRAIN_GRACE_SECONDS = 5.0
LIVE_WRITER_STOP_TIMEOUT_SECONDS = 2.0
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class DelegateError(Exception):
    pass


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def default_config() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "onboarded": False,
        "enabled_runners": [],
        "default_runner": None,
        "runner_paths": {},
        "runner_models": {},
        "runner_efforts": {},
        "roles": {},
    }


def resolve_state_dir(explicit: str | None = None) -> Path:
    value = explicit or os.environ.get("OIL_DELEGATE_HOME")
    if value:
        return Path(value).expanduser().resolve()
    return (Path.home() / ".oil-delegate").resolve()


def load_config(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "config.json"
    if not path.exists():
        return default_config()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DelegateError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise DelegateError(f"Config must be a JSON object: {path}")
    merged = {**default_config(), **loaded}
    if not isinstance(merged.get("enabled_runners"), list):
        raise DelegateError("config.enabled_runners must be a list")
    if not isinstance(merged.get("runner_paths"), dict):
        raise DelegateError("config.runner_paths must be an object")
    if not isinstance(merged.get("runner_models"), dict):
        raise DelegateError("config.runner_models must be an object")
    if not isinstance(merged.get("runner_efforts"), dict):
        raise DelegateError("config.runner_efforts must be an object")
    if not isinstance(merged.get("roles"), dict):
        raise DelegateError("config.roles must be an object")
    return merged


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def save_config(state_dir: Path, config: dict[str, Any]) -> None:
    atomic_write_json(state_dir / "config.json", config)


def canonical_runner(value: str) -> str:
    runner = value.strip().lower()
    runner = RUNNER_ALIASES.get(runner, runner)
    if runner not in SUPPORTED_RUNNERS:
        raise DelegateError(
            f"Unsupported runner '{value}'. Choose from: {', '.join(SUPPORTED_RUNNERS)}"
        )
    return runner


def parse_runner_list(raw: str) -> list[str]:
    result: list[str] = []
    for item in raw.replace(";", ",").replace(" ", ",").split(","):
        if not item.strip():
            continue
        runner = canonical_runner(item)
        if runner not in result:
            result.append(runner)
    return result


def is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def chatgpt_codex_candidates() -> tuple[Path, ...]:
    rel = Path("ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
    return (
        Path("/Applications") / rel,
        Path.home() / "Applications" / rel,
    )


def detect_binary(runner: str, config: dict[str, Any]) -> dict[str, Any]:
    env_key = f"OIL_DELEGATE_{runner.upper()}_BIN"
    configured = os.environ.get(env_key) or config.get("runner_paths", {}).get(runner)
    source = "environment" if os.environ.get(env_key) else "config"
    if configured:
        path = Path(configured).expanduser().resolve()
        return {
            "installed": is_executable(path),
            "path": str(path),
            "source": source,
            "error": None if is_executable(path) else f"{env_key} or configured path is not executable",
        }

    if runner == "codex" and sys.platform == "darwin":
        for candidate in chatgpt_codex_candidates():
            if is_executable(candidate):
                return {
                    "installed": True,
                    "path": str(candidate),
                    "source": "chatgpt-app",
                    "error": None,
                }

    for binary in RUNNER_BINARIES[runner]:
        found = shutil.which(binary)
        if found and is_executable(Path(found)):
            return {"installed": True, "path": found, "source": "PATH", "error": None}

    home = Path.home()
    fallback_dirs = [
        home / ".local" / "bin",
        home / ".kimi-code" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ]
    if os.environ.get("LOCALAPPDATA"):
        fallback_dirs.append(Path(os.environ["LOCALAPPDATA"]) / "cursor-agent")
    for directory in fallback_dirs:
        for binary in RUNNER_BINARIES[runner]:
            candidate = directory / binary
            if is_executable(candidate):
                return {
                    "installed": True,
                    "path": str(candidate.resolve()),
                    "source": "known-path",
                    "error": None,
                }
            if os.name == "nt" and directory.is_dir():
                win_found = shutil.which(binary, path=str(directory))
                if win_found and is_executable(Path(win_found)):
                    return {
                        "installed": True,
                        "path": str(Path(win_found).resolve()),
                        "source": "known-path",
                        "error": None,
                    }

    if runner == "workbuddy" and sys.platform == "darwin":
        candidate = Path(
            "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"
        )
        if is_executable(candidate):
            return {
                "installed": True,
                "path": str(candidate),
                "source": "workbuddy-app",
                "error": None,
            }

    return {
        "installed": False,
        "path": None,
        "source": None,
        "error": f"Command not found: {' or '.join(RUNNER_BINARIES[runner])}",
    }


def probe_version(path: str) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"version": None, "probe_error": str(exc)}
    output = (proc.stdout or proc.stderr or "").strip()
    return {
        "version": output.splitlines()[0][:200] if output else None,
        "probe_error": None if proc.returncode == 0 else f"--version exited {proc.returncode}",
    }


def probe_dsh_capabilities(path: str) -> dict[str, bool | str | None]:
    try:
        proc = subprocess.run(
            [path, "--profile", "headless", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "json": False,
            "resume": False,
            "permission_flag": False,
            "approval_flag": False,
            "probe_error": str(exc),
        }
    text = f"{proc.stdout}\n{proc.stderr}"
    return {
        "json": "--json" in text,
        "resume": "--session-id" in text,
        "permission_flag": "--permission-mode" in text,
        "approval_flag": "--approval-policy" in text,
        "probe_error": None if proc.returncode == 0 else f"headless --help exited {proc.returncode}",
    }


def scan_runners(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    enabled = config.get("enabled_runners", [])
    default_runner = config.get("default_runner")
    result: dict[str, dict[str, Any]] = {}
    for runner in SUPPORTED_RUNNERS:
        info = {
            "runner": runner,
            "label": RUNNER_LABELS[runner],
            "aliases": sorted(
                alias for alias, target in RUNNER_ALIASES.items() if target == runner
            ),
            **detect_binary(runner, config),
            "enabled": runner in enabled,
            "is_default": runner == default_runner,
            "version": None,
            "probe_error": None,
        }
        if info["installed"]:
            info.update(probe_version(info["path"]))
            if runner == "dsh":
                info["capabilities"] = probe_dsh_capabilities(info["path"])
        result[runner] = info
    return result


def onboarding_payload(state_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    detected = scan_runners(config)
    onboarded = bool(config.get("onboarded") and config.get("enabled_runners"))
    return {
        "status": "ONBOARDED" if onboarded else "NEEDS_ONBOARDING",
        "onboarded": onboarded,
        "state_dir": str(state_dir),
        "enabled_runners": config.get("enabled_runners", []),
        "default_runner": config.get("default_runner"),
        "runner_models": config.get("runner_models", {}),
        "runner_efforts": config.get("runner_efforts", {}),
        "roles": config.get("roles", {}),
        "installed_runners": [name for name, info in detected.items() if info["installed"]],
        "detected_runners": detected,
        "next_step_hint": (
            "Onboarding complete; delegate with run."
            if onboarded
            else "Show detected runners, ask which to enable and whether to set a default, then rerun onboard with --enable and --default-runner."
        ),
    }


def validate_installed(runners: list[str], config: dict[str, Any]) -> None:
    missing = [runner for runner in runners if not detect_binary(runner, config)["installed"]]
    if missing:
        raise DelegateError(
            f"Cannot enable missing or non-executable runners: {', '.join(missing)}. "
            "Install them or configure an executable path first."
        )


def apply_enabled_runners(config: dict[str, Any], raw: str) -> None:
    enabled = parse_runner_list(raw)
    validate_installed(enabled, config)
    config["enabled_runners"] = enabled
    config["onboarded"] = bool(enabled)
    if config.get("default_runner") not in enabled:
        config["default_runner"] = None
    # A role that points at a runner the user just disabled falls back to asking again.
    config["roles"] = {
        role: choices
        for role, choices in config.get("roles", {}).items()
        if all(choice == HOST_AGENT or choice in enabled for choice in choices)
    }


def apply_default_runner(config: dict[str, Any], raw: str) -> None:
    value = raw.strip().lower()
    if value in ("ask", "none", "null", ""):
        config["default_runner"] = None
        return
    runner = canonical_runner(value)
    validate_installed([runner], config)
    enabled = list(config.get("enabled_runners", []))
    if runner not in enabled:
        enabled.append(runner)
    config["enabled_runners"] = enabled
    config["default_runner"] = runner
    config["onboarded"] = True


def canonical_role(value: str) -> str:
    role = value.strip().lower()
    if role not in ROLE_MODES:
        raise DelegateError(f"Unknown role '{value}'. Choose from: {', '.join(ROLE_MODES)}")
    return role


def apply_role(config: dict[str, Any], assignment: str) -> list[str]:
    """Save ROLE=<runner|host|ask>; diagnose takes two comma-separated choices. Returns warnings."""
    if "=" not in assignment:
        raise DelegateError("--set-role expects ROLE=<runner|host|ask>, e.g. review=codex")
    role_raw, value_raw = assignment.split("=", 1)
    role = canonical_role(role_raw)
    roles = dict(config.get("roles", {}))
    value = value_raw.strip().lower()
    if value in ("ask", "none", "null", ""):
        roles.pop(role, None)
        config["roles"] = roles
        return []

    slots = ROLE_SLOTS.get(role, 1)
    choices: list[str] = []
    for item in value.replace(";", ",").split(","):
        if item.strip():
            choices.append(HOST_AGENT if item.strip() == HOST_AGENT else canonical_runner(item))
    if len(choices) != slots or len(set(choices)) != slots:
        need = f"{slots} different choices" if slots > 1 else "exactly one choice"
        raise DelegateError(f"Role '{role}' needs {need}; got: {value_raw.strip()}")
    runners = [choice for choice in choices if choice != HOST_AGENT]
    if ROLE_MODES[role] == "read":
        blocked = [runner for runner in runners if runner in READ_ONLY_UNSUPPORTED]
        if blocked:
            raise DelegateError(
                f"Role '{role}' runs read-only, which {', '.join(blocked)} cannot guarantee; choose another runner or host"
            )
    validate_installed(runners, config)
    if runners:
        enabled = list(config.get("enabled_runners", []))
        enabled.extend(runner for runner in runners if runner not in enabled)
        config["enabled_runners"] = enabled
        config["onboarded"] = True
    roles[role] = choices
    config["roles"] = roles
    return role_warnings(roles)


def role_warnings(roles: dict[str, list[str]]) -> list[str]:
    warnings: list[str] = []
    implementer = (roles.get("implement") or [None])[0]
    if implementer and implementer != HOST_AGENT:
        for role in ("review", "critique"):
            if (roles.get(role) or [None])[0] == implementer:
                warnings.append(
                    f"'{role}' uses the same runner as 'implement' ({implementer}); "
                    "an independent review works best with a different agent"
                )
    return warnings


def resolve_role(args: argparse.Namespace, config: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """Fill args.runner and args.mode from a role. Returns (exit_code, payload) when the caller must act first."""
    role = canonical_role(args.role)
    mode = ROLE_MODES[role]
    if args.mode and args.mode != mode:
        raise DelegateError(f"Role '{role}' always runs in {mode} mode; drop --mode {args.mode}")
    args.mode = mode
    slots = ROLE_SLOTS.get(role, 1)
    if not 1 <= args.role_slot <= slots:
        raise DelegateError(f"--role-slot for '{role}' must be between 1 and {slots}")
    args.resolved_role = role

    if not args.runner:
        choices = config.get("roles", {}).get(role) or []
        if len(choices) != slots:
            onboarded = bool(config.get("onboarded") and config.get("enabled_runners"))
            pool = (
                config.get("enabled_runners", [])
                if onboarded
                else [r for r in SUPPORTED_RUNNERS if detect_binary(r, config)["installed"]]
            )
            candidates = [HOST_AGENT] + [
                r for r in pool if not (mode == "read" and r in READ_ONLY_UNSUPPORTED)
            ]
            return EXIT_NEEDS_ROLE_CHOICE, {
                "status": "NEEDS_ROLE_CHOICE",
                "role": role,
                "role_description": ROLE_DESCRIPTIONS[role],
                "mode": mode,
                "slots": slots,
                "candidates": candidates,
                "message": (
                    "Ask the user once which agent should handle this role "
                    f"({HOST_AGENT} = the current agent's own fresh subagent). Save it with "
                    f"config --set-role {role}=<choice>, or pass --runner for this run only."
                ),
            }
        choice = choices[args.role_slot - 1]
        if choice == HOST_AGENT:
            return EXIT_USE_HOST, {
                "status": "USE_HOST",
                "role": role,
                "role_description": ROLE_DESCRIPTIONS[role],
                "mode": mode,
                "role_slot": args.role_slot,
                "message": (
                    "The user prefers the host agent for this role: run it in a fresh subagent "
                    f"of the current agent ({mode} only) instead of an external CLI."
                ),
            }
        args.runner = choice

    if mode == "read" and canonical_runner(args.runner) in READ_ONLY_UNSUPPORTED:
        raise DelegateError(f"Role '{role}' runs read-only, which {args.runner} cannot guarantee")
    return None


def config_view_payload(state_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    onboarded = bool(config.get("onboarded") and config.get("enabled_runners"))
    return {
        "status": "ONBOARDED" if onboarded else "NEEDS_ONBOARDING",
        "onboarded": onboarded,
        "state_dir": str(state_dir),
        "enabled_runners": config.get("enabled_runners", []),
        "default_runner": config.get("default_runner"),
        "runner_paths": config.get("runner_paths", {}),
        "runner_models": config.get("runner_models", {}),
        "runner_efforts": config.get("runner_efforts", {}),
        "roles": config.get("roles", {}),
        "role_names": list(ROLE_MODES),
    }


def cmd_onboard(args: argparse.Namespace, state_dir: Path) -> int:
    config = load_config(state_dir)
    changed = args.enable is not None or args.default_runner is not None
    if args.scan and changed:
        raise DelegateError("--scan is read-only and cannot be combined with configuration changes")
    if args.enable is not None:
        apply_enabled_runners(config, args.enable)
    if args.default_runner is not None:
        apply_default_runner(config, args.default_runner)
    if changed:
        save_config(state_dir, config)
    print(json.dumps(onboarding_payload(state_dir, config), ensure_ascii=False, indent=2))
    return 0


def parse_bin_assignment(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise DelegateError("--set-bin expects RUNNER=/path/to/executable")
    runner_raw, path = value.split("=", 1)
    runner = canonical_runner(runner_raw)
    if not path.strip():
        raise DelegateError("--set-bin requires a non-empty path")
    return runner, path.strip()


def apply_runner_setting(
    config: dict[str, Any],
    assignment: str,
    *,
    config_key: str,
    flag_name: str,
    unsupported_map: dict[str, str],
) -> None:
    if "=" not in assignment:
        raise DelegateError(f"{flag_name} expects RUNNER=<value|default>")
    runner_raw, raw_value = assignment.split("=", 1)
    runner = canonical_runner(runner_raw)
    value = raw_value.strip()
    if not value:
        raise DelegateError(f"{flag_name} requires a non-empty value, or 'default' to clear")
    stored = dict(config.get(config_key, {}))
    if value.lower() == "default":
        stored.pop(runner, None)
        config[config_key] = stored
        return
    if runner in unsupported_map:
        raise DelegateError(unsupported_map[runner])
    stored[runner] = value
    config[config_key] = stored


def cmd_config(args: argparse.Namespace, state_dir: Path) -> int:
    config = load_config(state_dir)
    changed = any(
        (
            args.set_enabled_runners is not None,
            args.set_default_runner is not None,
            bool(args.set_bin),
            bool(args.clear_bin),
            bool(args.set_model),
            bool(args.set_effort),
            bool(args.set_role),
        )
    )

    for assignment in args.set_bin or []:
        runner, raw_path = parse_bin_assignment(assignment)
        path = Path(raw_path).expanduser().resolve()
        if not is_executable(path):
            raise DelegateError(f"Not executable: {path}")
        paths = dict(config.get("runner_paths", {}))
        paths[runner] = str(path)
        config["runner_paths"] = paths

    for runner_raw in args.clear_bin or []:
        runner = canonical_runner(runner_raw)
        paths = dict(config.get("runner_paths", {}))
        if runner in paths:
            del paths[runner]
            config["runner_paths"] = paths

    for assignment in args.set_model or []:
        apply_runner_setting(
            config,
            assignment,
            config_key="runner_models",
            flag_name="--set-model",
            unsupported_map=MODEL_UNSUPPORTED,
        )

    for assignment in args.set_effort or []:
        apply_runner_setting(
            config,
            assignment,
            config_key="runner_efforts",
            flag_name="--set-effort",
            unsupported_map=EFFORT_UNSUPPORTED,
        )

    if args.set_enabled_runners is not None:
        apply_enabled_runners(config, args.set_enabled_runners)
    if args.set_default_runner is not None:
        apply_default_runner(config, args.set_default_runner)
    warnings: list[str] = []
    for assignment in args.set_role or []:
        warnings = apply_role(config, assignment)

    if changed:
        save_config(state_dir, config)
        payload = onboarding_payload(state_dir, config)
    else:
        payload = config_view_payload(state_dir, config)
    if warnings:
        payload["warnings"] = warnings
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def resolve_runner_setting(
    runner: str,
    explicit: str | None,
    configured_map: dict[str, Any],
    unsupported_map: dict[str, str],
    flag_name: str,
) -> tuple[str | None, str]:
    if explicit is not None:
        value = explicit.strip()
        if not value:
            raise DelegateError(f"{flag_name} requires a non-empty value")
        source = "flag"
    else:
        raw_cfg = configured_map.get(runner)
        value = raw_cfg.strip() if isinstance(raw_cfg, str) and raw_cfg.strip() else None
        source = "config" if value else "cli-default"
    if value is not None and runner in unsupported_map:
        raise DelegateError(unsupported_map[runner])
    return value, source


def parse_models_output(runner: str, stdout: str) -> tuple[list[dict[str, Any]], str | None, str | None]:
    models: list[dict[str, Any]] = []
    cli_default: str | None = None
    notes: list[str] = []

    for raw_line in stdout.splitlines():
        clean = ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not clean:
            continue
        lower = clean.lower()
        default_match = re.match(r"^default\s+model:\s*(\S+)\s*$", clean, re.IGNORECASE)
        if default_match:
            cli_default = default_match.group(1)
            continue
        if lower.startswith(("fetching ", "loading ")) or clean.endswith(":"):
            continue
        if lower.startswith(("no models available", "you are not authenticated", "not authenticated", "not logged in")):
            notes.append(clean)
            continue

        if runner in ("antigravity", "opencode"):
            if "\t" in clean:
                mid, label = clean.split("\t", 1)
            else:
                parts = re.split(r"\s{2,}", clean, maxsplit=1)
                mid = parts[0]
                label = parts[1] if len(parts) > 1 else None
            mid = mid.strip()
            if mid and not any(ch.isspace() for ch in mid):
                models.append({"id": mid, "label": label.strip() if label and label.strip() else None})
            continue

        bullet_match = re.match(r"^([*-])\s+(.+)$", clean)
        bullet = bullet_match.group(1) if bullet_match else None
        body = bullet_match.group(2).strip() if bullet_match else clean
        stripped = re.sub(r"\s*[\(\[]default[\)\]]\s*$", "", body, flags=re.IGNORECASE).strip()
        is_default = (stripped != body) or (bullet == "*")
        body = stripped

        if "\t" in body:
            mid, label = body.split("\t", 1)
        elif " - " in body:
            mid, label = body.split(" - ", 1)
        else:
            parts = re.split(r"\s{2,}", body, maxsplit=1)
            mid = parts[0]
            label = parts[1] if len(parts) > 1 else None

        mid = mid.strip()
        if not mid or any(ch.isspace() for ch in mid) or mid.endswith("."):
            continue
        if is_default and not cli_default:
            cli_default = mid
        entry: dict[str, Any] = {
            "id": mid,
            "label": label.strip() if label and label.strip() else None,
        }
        if is_default or (cli_default and mid == cli_default):
            entry["is_default"] = True
        models.append(entry)

    note = "; ".join(notes) if notes else None
    if not models and not note:
        note = f"CLI returned no models; verify authentication or check {RUNNER_DOCS_URLS[runner]}"
    return models, cli_default, note


def cmd_models(args: argparse.Namespace, state_dir: Path) -> int:
    config = load_config(state_dir)
    runner = canonical_runner(args.runner)
    configured_raw = (config.get("runner_models") or {}).get(runner)
    configured_model = configured_raw.strip() if isinstance(configured_raw, str) and configured_raw.strip() else None

    if runner in MODEL_UNSUPPORTED:
        payload: dict[str, Any] = {
            "status": "MODEL_FLAG_UNSUPPORTED",
            "runner": runner,
            "supports_model_flag": False,
            "list_supported": False,
            "configured_model": None,
            "cli_default_model": None,
            "command": None,
            "models": [],
            "docs_url": RUNNER_DOCS_URLS[runner],
            "hint": MODEL_UNSUPPORTED[runner],
        }
    elif runner not in NATIVE_MODELS_COMMANDS:
        payload = {
            "status": "NO_MODEL_LIST_COMMAND",
            "runner": runner,
            "supports_model_flag": True,
            "list_supported": False,
            "configured_model": configured_model,
            "cli_default_model": None,
            "command": None,
            "models": [],
            "docs_url": RUNNER_DOCS_URLS[runner],
            "hint": NO_MODEL_LIST_HINTS[runner],
        }
    else:
        binary_info = detect_binary(runner, config)
        if not binary_info["installed"]:
            raise DelegateError(binary_info["error"] or f"Runner not installed: {runner}")
        command = [binary_info["path"], *NATIVE_MODELS_COMMANDS[runner]]
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DelegateError(f"Failed to list models for '{runner}': {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-1000:]
            suffix = f": {detail}" if detail else ""
            raise DelegateError(
                f"Model list command for '{runner}' exited with code {proc.returncode}{suffix}"
            )
        models, cli_default, note = parse_models_output(runner, proc.stdout or "")
        payload = {
            "status": "OK",
            "runner": runner,
            "supports_model_flag": True,
            "list_supported": True,
            "configured_model": configured_model,
            "cli_default_model": cli_default,
            "command": command,
            "models": models,
            "docs_url": RUNNER_DOCS_URLS[runner],
        }
        if note:
            payload["note"] = note

    if args.json:
        emit(payload)
        return 0

    print(f"status={payload['status']}")
    print(f"runner={runner}")
    print(f"supports_model_flag={str(payload['supports_model_flag']).lower()}")
    print(f"list_supported={str(payload['list_supported']).lower()}")
    print(f"configured_model={payload['configured_model'] or ''}")
    if payload.get("cli_default_model"):
        print(f"cli_default_model={payload['cli_default_model']}")
    print(f"docs_url={payload['docs_url']}")
    if payload.get("hint"):
        print(f"hint={payload['hint']}")
    if payload.get("note"):
        print(f"note={payload['note']}")
    for item in payload["models"]:
        suffix = f"\t{item['label']}" if item.get("label") else ""
        print(f"model={item['id']}{suffix}")
    return 0


def resolve_workspace(raw: str) -> Path:
    workspace = Path(raw).expanduser().resolve()
    if not workspace.is_dir():
        raise DelegateError(f"Workspace is not a directory: {workspace}")
    return workspace


def compose_prompt(prompt: str, workspace: Path, mode: str, files: list[str]) -> str:
    resolved_files: list[str] = []
    for raw in files:
        path = Path(raw).expanduser()
        resolved = path.resolve() if path.is_absolute() else (workspace / path).resolve()
        if not resolved.is_file():
            raise DelegateError(f"Entry file does not exist: {resolved}")
        resolved_files.append(str(resolved))
    lines = [
        prompt.strip(),
        "",
        "[oil-delegate runtime context]",
        f"Workspace: {workspace}",
        f"Mode: {mode}",
    ]
    if resolved_files:
        lines.append("Entry files to inspect first: " + ", ".join(resolved_files))
    if mode == "read":
        lines.append("Read only: do not create, edit, delete, or otherwise modify files; avoid side-effecting commands.")
    else:
        lines.append("Keep all changes inside the workspace and within the requested scope.")
    lines.extend(
        [
            "Final report: summarize changes or findings, list files involved, give exact verification commands and results, and identify anything blocked or unverified.",
        ]
    )
    return "\n".join(lines)


def build_invocation(
    runner: str,
    binary: str,
    workspace: Path,
    prompt: str,
    session_id: str | None,
    mode: str,
    dsh_capabilities: dict[str, Any] | None,
    model: str | None = None,
    effort: str | None = None,
) -> tuple[list[str], str | None, dict[str, str]]:
    env: dict[str, str] = {}
    stdin_input: str | None = None
    if model is not None and runner in MODEL_UNSUPPORTED:
        raise DelegateError(MODEL_UNSUPPORTED[runner])
    if effort is not None and runner in EFFORT_UNSUPPORTED:
        raise DelegateError(EFFORT_UNSUPPORTED[runner])

    if runner == "claude":
        cmd = [binary]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(
            ["--permission-mode", "plan", "--permission-prompts", "none"]
            if mode == "read"
            else ["--dangerously-skip-permissions"]
        )
        return cmd, stdin_input, env

    if runner == "workbuddy":
        cmd = [binary]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(
            ["--permission-mode", "plan", "-y"]
            if mode == "read"
            else ["--permission-mode", "bypassPermissions", "-y"]
        )
        env["CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        if mode == "write":
            env["CODEBUDDY_IS_SANDBOX"] = "1"
        return cmd, stdin_input, env

    if runner == "antigravity":
        cmd = [binary]
        if session_id:
            cmd.extend(["--conversation", session_id])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        cmd.extend(["-p", prompt, "--output-format", "stream-json"])
        cmd.extend(["--mode", "plan"] if mode == "read" else ["--dangerously-skip-permissions"])
        return cmd, stdin_input, env

    if runner == "codex":
        model_args = ["--model", model] if model else []
        effort_args = ["-c", f"model_reasoning_effort={json.dumps(effort)}"] if effort else []
        if mode == "read":
            permission = ["-c", 'sandbox_mode="read-only"'] if session_id else ["--sandbox", "read-only"]
        else:
            permission = ["--dangerously-bypass-approvals-and-sandbox"]
        if session_id:
            cmd = [
                binary,
                "--no-daemon",
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                *model_args,
                *effort_args,
                *permission,
                session_id,
                "-",
            ]
        else:
            cmd = [
                binary,
                "--no-daemon",
                "exec",
                "--cd",
                str(workspace),
                "--json",
                "--skip-git-repo-check",
                *model_args,
                *effort_args,
                *permission,
                "-",
            ]
        return cmd, prompt, env

    if runner == "grok":
        cmd = [binary, "--cwd", str(workspace)]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(["--permission-mode", "plan"] if mode == "read" else ["--always-approve"])
        return cmd, stdin_input, env

    if runner == "kimi":
        if mode == "read":
            raise DelegateError(
                "Kimi Code non-interactive mode uses auto permissions and cannot guarantee read-only"
            )
        cmd = [binary]
        if session_id:
            cmd.extend(["-S", session_id])
        if model:
            cmd.extend(["--model", model])
        cmd.extend(["-p", prompt, "--output-format", "stream-json"])
        return cmd, stdin_input, env

    if runner == "opencode":
        cmd = [binary, "run", "--format", "json", "--dir", str(workspace)]
        if session_id:
            cmd.extend(["--session", session_id])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--variant", effort])
        if mode == "read":
            cmd.extend(["--agent", "plan"])
        cmd.append(prompt)
        permission = {
            "*": "allow",
            "edit": "deny" if mode == "read" else "allow",
            "bash": "deny" if mode == "read" else "allow",
            "external_directory": "deny" if mode == "read" else "allow",
            "question": "deny",
        }
        env["OPENCODE_PERMISSION"] = json.dumps(permission, separators=(",", ":"))
        return cmd, stdin_input, env

    if runner == "dsh":
        capabilities = dsh_capabilities or {}
        if not capabilities.get("json"):
            raise DelegateError("This DSH headless installation lacks --json; upgrade DSH to use oil-delegate")
        if session_id and not capabilities.get("resume"):
            raise DelegateError("This DSH headless installation lacks --session-id; upgrade DSH to resume sessions")
        cmd = [binary, "--profile", "headless"]
        permission = "read-only" if mode == "read" else "danger-full-access"
        if capabilities.get("permission_flag"):
            cmd.extend(["--permission-mode", permission])
        else:
            env["DSH_PERMISSION_MODE"] = permission
        if capabilities.get("approval_flag"):
            cmd.extend(["--approval-policy", "never"])
        if session_id:
            cmd.extend(["--session-id", session_id])
        cmd.extend(["--json", "-"])
        return cmd, prompt, env

    if runner == "cursor":
        cmd = [binary, "-p", "--output-format", "json", "--workspace", str(workspace), "--trust"]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        cmd.extend(["--mode", "plan"] if mode == "read" else ["--force"])
        return cmd, prompt, env

    raise DelegateError(f"Unsupported runner: {runner}")


def resume_command(
    runner: str,
    binary: str,
    session_id: str | None,
    source: str | None = None,
) -> str | None:
    if not session_id:
        return None
    # Standard executable names stay short unless resolved from an app bundle or custom path.
    use_short = source not in ("chatgpt-app", "workbuddy-app") and Path(binary).name in RUNNER_BINARIES[runner]
    name = Path(binary).name if use_short else binary
    return shlex.join(part.format(bin=name, sid=session_id) for part in RESUME_TEMPLATES[runner])


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps({"contract_version": CONTRACT_VERSION, **payload}, ensure_ascii=False, indent=2))


def redact_command(command: list[str], prompt: str) -> list[str]:
    return ["<prompt>" if part == prompt else part for part in command]


def split_lines_lf(text: str) -> list[str]:
    if not text:
        return []
    if text.endswith("\n"):
        text = text[:-1]
    return [line.rstrip("\r") for line in text.split("\n")]


def json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    for line in reversed(split_lines_lf(stripped)):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def json_events(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in split_lines_lf(text):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def nested_session_id(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    for key in ("sessionID", "sessionId", "session_id", "conversation_id", "thread_id"):
        item = value.get(key)
        if isinstance(item, str) and item:
            return item
    for key in ("part", "session", "final", "result", "init"):
        nested = nested_session_id(value.get(key))
        if nested:
            return nested
    return None


def error_message(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "error", "reason", "content"):
            found = error_message(value.get(key))
            if found:
                return found
        for key in ("data", "error"):
            found = error_message(value.get(key))
            if found:
                return found
    return str(value)


def parse_antigravity_output(
    raw_out: str,
    previous_session: str | None,
) -> tuple[str | None, str, str | None, bool]:
    session_id = previous_session
    stream_session_id: str | None = None
    result_obj: dict[str, Any] | None = None
    saw_stream_event = False

    for event in json_events(raw_out):
        ev_name = event.get("event")
        if ev_name in ("init", "step_update", "result"):
            saw_stream_event = True
        if ev_name in ("init", "step_update"):
            cid = event.get("conversation_id")
            if isinstance(cid, str) and cid:
                stream_session_id = cid
            nested = event.get(ev_name)
            if isinstance(nested, dict):
                nested_cid = nested.get("conversation_id")
                if isinstance(nested_cid, str) and nested_cid:
                    stream_session_id = nested_cid
        elif ev_name == "result" and isinstance(event.get("result"), dict):
            result_obj = event["result"]

    if result_obj is not None:
        obj: dict[str, Any] | None = result_obj
    elif saw_stream_event:
        obj = None
    else:
        obj = json_object(raw_out)
        if isinstance(obj, dict) and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            obj = obj["result"]
        elif isinstance(obj, dict) and obj.get("event") in ("init", "step_update"):
            cid = obj.get("conversation_id") or nested_session_id(obj)
            if isinstance(cid, str) and cid:
                stream_session_id = cid
            obj = None

    if not obj:
        return stream_session_id or session_id, "", "CLI did not return a JSON result", False

    session_id = obj.get("conversation_id") or stream_session_id or session_id
    response = str(obj.get("response") or "")
    error = None
    if obj.get("status") != "SUCCESS":
        error = error_message(obj.get("error") or obj.get("status")) or "Antigravity did not report SUCCESS"
    return session_id, response, error, True


def parse_runner_output(
    runner: str,
    raw_out: str,
    raw_err: str,
    exit_code: int,
    previous_session: str | None,
) -> dict[str, Any]:
    session_id = previous_session
    response = ""
    error: str | None = None
    protocol_ok = True

    if runner == "antigravity":
        session_id, response, error, protocol_ok = parse_antigravity_output(raw_out, previous_session)

    elif runner in ("claude", "workbuddy", "cursor"):
        obj = json_object(raw_out)
        if not obj:
            protocol_ok = False
            error = "CLI did not return a JSON result"
        else:
            session_id = obj.get("session_id") or nested_session_id(obj) or session_id
            response = str(obj.get("result") or "")
            if obj.get("is_error") or (
                runner == "cursor" and obj.get("subtype") not in (None, "success")
            ):
                error = (
                    error_message(obj.get("error") or response or obj.get("subtype"))
                    or "CLI reported an error"
                )

    elif runner == "grok":
        obj = json_object(raw_out)
        if not obj:
            protocol_ok = False
            error = "CLI did not return a JSON result"
        else:
            session_id = obj.get("sessionId") or nested_session_id(obj) or session_id
            response = str(obj.get("text") or "")
            if obj.get("type") == "error":
                error = error_message(obj.get("message") or obj)
            elif obj.get("stopReason") in ("cancelled", "refusal", "error", "error_during_execution"):
                error = error_message(obj.get("message") or obj.get("stopReason"))
            protocol_ok = bool(session_id and (response or error))

    elif runner == "kimi":
        chunks: list[str] = []
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            if event.get("type") == "session.resume_hint" and event.get("session_id"):
                session_id = str(event["session_id"])
            if event.get("role") == "assistant" and event.get("content"):
                content = event["content"]
                if isinstance(content, str):
                    chunks.append(content)
                elif isinstance(content, list):
                    chunks.extend(
                        str(block["text"])
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
                    )
            elif event.get("type") == "error" or event.get("role") == "error":
                error = error_message(event.get("content") or event.get("message") or event)
        response = "\n".join(chunks).strip()
        protocol_ok = bool(session_id and (chunks or error))

    elif runner == "codex":
        messages: list[str] = []
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            event_type = event.get("type")
            if event_type == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    messages.append(str(item["text"]))
            elif event_type in ("turn.failed", "error"):
                error = error_message(event.get("error") or event.get("message")) or "Codex turn failed"
        response = messages[-1] if messages else ""
        protocol_ok = bool(session_id and (messages or error))

    elif runner == "opencode":
        chunks: list[str] = []
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            event_type = event.get("type")
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            if event_type == "text" and part.get("text"):
                chunks.append(str(part["text"]))
            elif event_type == "error":
                error = error_message(event.get("error") or event.get("message") or event)
        response = "".join(chunks)
        protocol_ok = bool(session_id and (chunks or error))

    elif runner == "dsh":
        chunks: list[str] = []
        final: dict[str, Any] | None = None
        turn_reason: Any = None
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            event_type = event.get("type")
            if event_type == "text" and event.get("text"):
                chunks.append(str(event["text"]))
            elif event_type == "status" and event.get("phase") == "turn_end":
                turn_reason = event.get("reason")
            elif event_type == "final":
                final = event
            elif event_type == "error":
                error = error_message(event.get("message") or event.get("error") or event)
        if final:
            response = str(final.get("text") or "")
            reason = final.get("reason") or turn_reason
            if reason is not None and (
                not isinstance(reason, dict) or reason.get("kind") != "completed"
            ):
                error = error_message(reason) or "DSH final reason is not completed"
            elif reason is None and exit_code != 0 and not error:
                error = "DSH run did not complete"
        else:
            response = "".join(chunks)
            if not error:
                error = "DSH stream ended without a final event"
        protocol_ok = bool(session_id and final and not error)

    status = (
        "completed"
        if exit_code == 0 and protocol_ok and not error and session_id and response.strip()
        else "failed"
    )
    if status == "failed":
        if not error:
            if not protocol_ok:
                error = "Runner returned an invalid or incomplete response"
            elif not session_id:
                error = "Runner did not return a session ID"
            elif not response.strip():
                error = "Runner returned an empty response"
            elif exit_code != 0:
                error = f"Runner exited with code {exit_code}"
            else:
                error = "Runner failed"
        stderr_detail = raw_err.strip()[-2000:]
        if stderr_detail and (not error or error not in stderr_detail):
            error = f"{error}\n{stderr_detail}" if error else stderr_detail
    return {
        "status": status,
        "session_id": session_id,
        "response": response,
        "error": error,
    }


def windows_system_directory() -> Path:
    if os.name != "nt":
        raise OSError("GetSystemDirectoryW is only available on Windows")
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    kernel32.GetSystemDirectoryW.restype = wintypes.UINT
    buf_len = kernel32.GetSystemDirectoryW(None, 0)
    if buf_len <= 0:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_unicode_buffer(buf_len)
    written = kernel32.GetSystemDirectoryW(buf, buf_len)
    if written <= 0 or written >= buf_len:
        raise ctypes.WinError(ctypes.get_last_error())
    return Path(buf.value)


class ProcessTreeGuard:
    """Contain a spawned CLI and its descendants via Windows Job Object or POSIX process group."""

    def __init__(self) -> None:
        self._job_handle: int | None = None
        self._kernel32: Any = None
        self.job_active = False

    def create(self) -> bool:
        if os.name != "nt":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            class _LARGE_INTEGER(ctypes.Structure):
                _fields_ = [("QuadPart", ctypes.c_longlong)]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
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
                return False
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                kernel32.CloseHandle(handle)
                return False
            self._kernel32 = kernel32
            self._job_handle = handle
            return True
        except Exception:
            return False

    def assign(self, proc: subprocess.Popen[str]) -> bool:
        if os.name != "nt" or not self._job_handle or self._kernel32 is None:
            return False
        try:
            proc_handle = getattr(proc, "_handle", None)
            if not proc_handle:
                return False
            ok = bool(self._kernel32.AssignProcessToJobObject(self._job_handle, int(proc_handle)))
            self.job_active = ok
            return ok
        except Exception:
            self.job_active = False
            return False

    def kill_tree(self, proc: subprocess.Popen[str], *, exit_code: int = 1) -> None:
        if os.name == "nt":
            if self.job_active and self._job_handle and self._kernel32 is not None:
                try:
                    self._kernel32.TerminateJobObject(self._job_handle, exit_code)
                except Exception:
                    pass
                self.close()
                try:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                return
            self.close()
            terminate_process(proc)
            return

        terminate_process(proc)

    def close(self) -> None:
        if self._job_handle and self._kernel32 is not None:
            handle = self._job_handle
            self._job_handle = None
            self.job_active = False
            try:
                self._kernel32.CloseHandle(handle)
            except Exception:
                pass


def terminate_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
            return
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return

    taskkill_failed = False
    try:
        sys_dir = windows_system_directory()
        taskkill: Path | None = sys_dir / "taskkill.exe"
    except OSError:
        sys_dir = None
        taskkill = None
    if taskkill is not None and taskkill.is_file() and sys_dir is not None:
        taskkill_env = os.environ.copy()
        win_dir = str(sys_dir.parent)
        taskkill_env["SystemRoot"] = win_dir
        taskkill_env["WINDIR"] = win_dir
        try:
            res = subprocess.run(
                [str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=taskkill_env,
                timeout=10,
                check=False,
            )
            if res.returncode != 0:
                taskkill_failed = True
        except (OSError, subprocess.TimeoutExpired):
            taskkill_failed = True
    else:
        taskkill_failed = True
    try:
        if taskkill_failed or proc.poll() is None:
            if proc.poll() is None:
                proc.kill()
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        pass


def resolve_hc_mode() -> str:
    raw = os.environ.get("OIL_DELEGATE_HC")
    if raw is None or raw == "":
        return "auto"
    value = raw.strip().lower()
    if value not in ("auto", "off"):
        raise DelegateError(
            f"Invalid OIL_DELEGATE_HC value '{raw}'; expected 'auto' or 'off'"
        )
    return value


def resolve_hc_binary() -> tuple[str | None, str | None]:
    try:
        configured = os.environ.get("OIL_DELEGATE_HC_BIN", "").strip()
        if configured:
            expanded = Path(configured).expanduser()
            if expanded.is_file():
                return str(expanded.resolve()), None
            found = shutil.which(configured)
            if found:
                return str(Path(found).resolve()), None
            return None, f"OIL_DELEGATE_HC_BIN not found: {configured}"
        found = shutil.which("hc")
        if found:
            return str(Path(found).resolve()), None
        return None, "hc not found in PATH"
    except Exception as exc:
        return None, f"hc path resolution failed: {exc}"


def should_open_hc_display(runner: str, hc_mode: str) -> bool:
    return (
        bool(os.environ.get("HC_TERMINAL_ID", "").strip())
        and runner in HC_DISPLAY_RUNNERS
        and hc_mode != "off"
    )


def write_hc_display_log(run_dir: Path, reason: str) -> None:
    one_line = " ".join(str(reason).split()) or "failed to open hc display terminal"
    (run_dir / "hc-display.log").write_text(one_line + "\n", encoding="utf-8")


def build_hc_display_command(
    hc_bin: str,
    name: str,
    workspace: Path,
    run_dir: Path,
    runner: str,
    model: str | None,
    mode: str,
    pid: int,
    timeout: int = DEFAULT_RUN_TIMEOUT,
) -> list[str]:
    return [
        hc_bin,
        "run",
        "--bg",
        "--no-notify",
        "--name",
        name,
        "--cwd",
        str(workspace),
        "--",
        sys.executable,
        "-X",
        "utf8",
        str(HC_DISPLAY_SCRIPT),
        "--run-dir",
        str(run_dir),
        "--runner",
        runner,
        "--model",
        model or "",
        "--mode",
        mode,
        "--workspace",
        str(workspace),
        "--pid",
        str(pid),
        "--timeout",
        str(timeout),
    ]


def _run_hc_once(cmd: list[str], workspace: Path) -> tuple[bool, bool, str]:
    """Run hc once with timeout. Returns (succeeded, allow_retry, reason)."""
    popen_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    elif hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
        out, err = proc.communicate(timeout=HC_LAUNCH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                terminate_process(proc)
            except Exception:
                pass
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
        return False, False, f"hc timed out after {HC_LAUNCH_TIMEOUT_SECONDS}s"
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            try:
                terminate_process(proc)
            except Exception:
                pass
        return False, True, f"hc launch error: {exc}"
    if proc.returncode == 0:
        return True, False, ""
    detail = " ".join((err or out or "").split())[:300]
    reason = f"hc exited {proc.returncode}: {detail}" if detail else f"hc exited {proc.returncode}"
    return False, True, reason


def resolve_hc_display_name(runner: str) -> str:
    """Return validated OIL_DELEGATE_HC_NAME (1-27 chars of [a-z0-9_-]) or v1 fallback."""
    raw = os.environ.get("OIL_DELEGATE_HC_NAME")
    if raw is not None:
        candidate = raw.strip().lower()
        if HC_DISPLAY_NAME_RE.fullmatch(candidate):
            return candidate
    app_prefix = "agy" if runner == "antigravity" else "codex"
    return f"{app_prefix}-{dt.datetime.now().strftime('%H%M%S')}"


def launch_hc_display(
    *,
    runner: str,
    model: str | None,
    mode: str,
    workspace: Path,
    run_dir: Path,
    run_id: str,
    timeout: int = DEFAULT_RUN_TIMEOUT,
) -> bool:
    try:
        if not HC_DISPLAY_SCRIPT.is_file():
            write_hc_display_log(run_dir, f"hc_display.py not found: {HC_DISPLAY_SCRIPT}")
            return False
        hc_bin, missing_reason = resolve_hc_binary()
        if not hc_bin:
            write_hc_display_log(run_dir, missing_reason or "hc not found")
            return False

        base_name = resolve_hc_display_name(runner)
        pid = os.getpid()

        first_cmd = build_hc_display_command(
            hc_bin, base_name, workspace, run_dir, runner, model, mode, pid, timeout=timeout
        )
        ok, allow_retry, reason = _run_hc_once(first_cmd, workspace)
        if ok:
            return True
        if allow_retry:
            retry_name = f"{base_name}-{run_id[-4:]}"
            retry_cmd = build_hc_display_command(
                hc_bin, retry_name, workspace, run_dir, runner, model, mode, pid, timeout=timeout
            )
            ok, _, reason = _run_hc_once(retry_cmd, workspace)
            if ok:
                return True

        write_hc_display_log(run_dir, reason)
        return False
    except Exception as exc:
        write_hc_display_log(run_dir, f"hc display failed: {exc}")
        return False


def _write_stdin(pipe: Any, data: str) -> None:
    try:
        pipe.write(data)
        pipe.flush()
    except OSError:
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _append_live_line(log_path: Path, line: str) -> None:
    with open(log_path, "a", encoding="utf-8", errors="replace") as handle:
        handle.write(line)
        handle.flush()


def _pump_reader(
    stream: Any,
    log_path: Path | None,
    chunks: list[str],
    live_queue: queue.SimpleQueue[tuple[Path, str] | None] | None,
) -> None:
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            chunks.append(line)
            if live_queue is not None and log_path is not None:
                live_queue.put((log_path, line))
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _live_writer_worker(
    live_queue: queue.SimpleQueue[tuple[Path, str] | None],
    stop_event: threading.Event,
) -> None:
    disabled_paths: set[Path] = set()
    while not stop_event.is_set():
        try:
            item = live_queue.get(timeout=0.1)
        except queue.Empty:
            continue
        if item is None:
            break
        log_path, line = item
        if log_path in disabled_paths:
            continue
        try:
            _append_live_line(log_path, line)
        except OSError:
            disabled_paths.add(log_path)


def execute_run(
    args: argparse.Namespace,
    state_dir: Path,
    config: dict[str, Any],
    *,
    require_enabled: bool = True,
) -> int:
    hc_mode = resolve_hc_mode()
    runner = canonical_runner(args.runner)
    if require_enabled and runner not in config.get("enabled_runners", []):
        raise DelegateError(f"Runner '{runner}' is not enabled; enable it with onboard or config")
    workspace = resolve_workspace(args.workspace)
    if args.timeout <= 0:
        raise DelegateError("--timeout must be greater than zero")
    model, model_source = resolve_runner_setting(
        runner,
        getattr(args, "model", None),
        config.get("runner_models") or {},
        MODEL_UNSUPPORTED,
        "--model",
    )
    effort, effort_source = resolve_runner_setting(
        runner,
        getattr(args, "effort", None),
        config.get("runner_efforts") or {},
        EFFORT_UNSUPPORTED,
        "--effort",
    )
    prompt = compose_prompt(args.prompt, workspace, args.mode, args.file or [])
    binary_info = detect_binary(runner, config)
    if not binary_info["installed"]:
        raise DelegateError(binary_info["error"] or f"Runner not installed: {runner}")
    capabilities = probe_dsh_capabilities(binary_info["path"]) if runner == "dsh" else None
    command, stdin_input, env_updates = build_invocation(
        runner,
        binary_info["path"],
        workspace,
        prompt,
        args.session,
        args.mode,
        capabilities,
        model=model,
        effort=effort,
    )
    safe_command = redact_command(command, prompt)

    if args.dry_run:
        payload = {
            "status": "DRY_RUN",
            "runner": runner,
            "role": getattr(args, "resolved_role", None),
            "model": model,
            "model_source": model_source,
            "effort": effort,
            "effort_source": effort_source,
            "workspace": str(workspace),
            "mode": args.mode,
            "session_id": args.session,
            "command": safe_command,
            "stdin": stdin_input is not None,
            "environment_overrides": env_updates,
        }
        emit(payload)
        return 0

    run_id = f"{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:10]}"
    run_dir = state_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    paths = {
        "prompt": run_dir / "prompt.txt",
        "stderr": run_dir / "stderr.log",
        "events": run_dir / "events.jsonl",
        "output": run_dir / "output.md",
        "result": run_dir / "result.json",
    }
    paths["prompt"].write_text(prompt, encoding="utf-8")
    display_active = False
    if should_open_hc_display(runner, hc_mode):
        display_active = launch_hc_display(
            runner=runner,
            model=model,
            mode=args.mode,
            workspace=workspace,
            run_dir=run_dir,
            run_id=run_id,
            timeout=args.timeout,
        )
    started_at = now_iso()
    raw_out = ""
    raw_err = ""
    exit_code = 1
    env = os.environ.copy()
    env.update(env_updates)
    if runner == "codex":
        codex_extra_path = Path(binary_info["path"]).parent.parent / "codex-path"
        if codex_extra_path.is_dir():
            current_path = env.get("PATH", "")
            env["PATH"] = f"{current_path}{os.pathsep}{codex_extra_path}" if current_path else str(codex_extra_path)

    popen_args: dict[str, Any] = {}
    if os.name == "posix":
        popen_args["start_new_session"] = True
    elif hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        popen_args["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    started = time.monotonic()
    run_deadline = started + args.timeout
    tree_guard = ProcessTreeGuard()
    tree_guard.create()
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(workspace),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            **popen_args,
        )
        tree_guard.assign(proc)
        out_chunks: list[str] = []
        err_chunks: list[str] = []
        live_queue: queue.SimpleQueue[tuple[Path, str] | None] | None = None
        live_stop: threading.Event | None = None
        live_writer_thread: threading.Thread | None = None
        if display_active:
            live_queue = queue.SimpleQueue()
            live_stop = threading.Event()
            live_writer_thread = threading.Thread(
                target=_live_writer_worker,
                args=(live_queue, live_stop),
                daemon=True,
            )
            live_writer_thread.start()

        stdin_thread: threading.Thread | None = None
        if stdin_input is not None:
            stdin_thread = threading.Thread(
                target=_write_stdin, args=(proc.stdin, stdin_input), daemon=True
            )
            stdin_thread.start()
        elif proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        out_thread = threading.Thread(
            target=_pump_reader,
            args=(proc.stdout, paths["events"] if display_active else None, out_chunks, live_queue),
            daemon=True,
        )
        err_thread = threading.Thread(
            target=_pump_reader,
            args=(proc.stderr, paths["stderr"] if display_active else None, err_chunks, live_queue),
            daemon=True,
        )
        out_thread.start()
        err_thread.start()

        timed_out = False
        remaining = max(0.0, run_deadline - time.monotonic())
        try:
            exit_code = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124

        if timed_out:
            tree_guard.kill_tree(proc, exit_code=124)
            drain_deadline = time.monotonic() + PIPE_DRAIN_GRACE_SECONDS
            out_thread.join(timeout=max(0.0, drain_deadline - time.monotonic()))
            err_thread.join(timeout=max(0.0, drain_deadline - time.monotonic()))
        else:
            remaining_after = max(0.0, run_deadline - time.monotonic())
            drain_deadline = time.monotonic() + min(PIPE_DRAIN_GRACE_SECONDS, remaining_after)
            out_thread.join(timeout=max(0.0, drain_deadline - time.monotonic()))
            err_thread.join(timeout=max(0.0, drain_deadline - time.monotonic()))
            if tree_guard.job_active:
                tree_guard.kill_tree(proc, exit_code=exit_code)
                if out_thread.is_alive() or err_thread.is_alive():
                    post_kill_deadline = time.monotonic() + PIPE_DRAIN_GRACE_SECONDS
                    out_thread.join(timeout=max(0.0, post_kill_deadline - time.monotonic()))
                    err_thread.join(timeout=max(0.0, post_kill_deadline - time.monotonic()))

        if stdin_thread is not None:
            stdin_thread.join(timeout=0.2)

        if live_writer_thread is not None and live_queue is not None and live_stop is not None:
            live_queue.put(None)
            live_writer_thread.join(timeout=LIVE_WRITER_STOP_TIMEOUT_SECONDS)
            live_stop.set()

        raw_out = "".join(out_chunks)
        raw_err = "".join(err_chunks)
        if timed_out:
            raw_err = f"{raw_err}\nTimeout expired after {args.timeout}s".strip()
    except OSError as exc:
        raw_err = str(exc)
        exit_code = 127
    finally:
        tree_guard.close()

    raw_out = raw_out or ""
    raw_err = raw_err or ""
    paths["stderr"].write_text(raw_err, encoding="utf-8")
    paths["events"].write_text(raw_out, encoding="utf-8")
    parsed = parse_runner_output(runner, raw_out, raw_err, exit_code, args.session)
    elapsed = time.monotonic() - started
    finished_at = now_iso()

    markdown = f"## Summary ({runner})\n\n{parsed['response']}\n"
    if parsed["error"]:
        markdown += f"\n## Error\n\n```text\n{parsed['error']}\n```\n"
    paths["output"].write_text(markdown, encoding="utf-8")
    result = {
        **parsed,
        "exit_code": exit_code,
        "runner": runner,
        "role": getattr(args, "resolved_role", None),
        "model": model,
        "model_source": model_source,
        "effort": effort,
        "effort_source": effort_source,
        "workspace": str(workspace),
        "mode": args.mode,
        "resume_command": resume_command(
            runner,
            binary_info["path"],
            parsed["session_id"],
            source=binary_info.get("source"),
        ),
        "command": safe_command,
        "environment_overrides": env_updates,
        "output_path": str(paths["output"]),
        "result_path": str(paths["result"]),
        "events_path": str(paths["events"]),
        "raw_stdout_path": str(paths["events"]),
        "stderr_path": str(paths["stderr"]),
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_seconds": round(elapsed, 3),
    }
    atomic_write_json(paths["result"], result)

    if parsed["status"] == "completed":
        return_code = 0
    else:
        return_code = exit_code if 0 < exit_code < 256 else 1
    if args.json:
        emit(result)
        return return_code
    print(f"status={parsed['status']}")
    print(f"session_id={parsed['session_id'] or ''}")
    print(f"runner={runner}")
    print(f"model={model or ''}")
    print(f"model_source={model_source}")
    print(f"effort={effort or ''}")
    print(f"effort_source={effort_source}")
    print(f"output_path={paths['output']}")
    print(f"result_path={paths['result']}")
    print(f"events_path={paths['events']}")
    print(f"elapsed={elapsed:.1f}s")
    return return_code


def cmd_run(args: argparse.Namespace, state_dir: Path) -> int:
    config = load_config(state_dir)
    if args.role:
        pending = resolve_role(args, config)
        if pending:
            exit_code, payload = pending
            emit(payload)
            return exit_code
    args.mode = args.mode or "write"
    if not (config.get("onboarded") and config.get("enabled_runners")):
        if args.runner:
            return execute_run(args, state_dir, config, require_enabled=False)
        payload = onboarding_payload(state_dir, config)
        payload["how_to_onboard"] = (
            "delegate.py onboard --enable <runners> --default-runner <runner|ask>"
        )
        emit(payload)
        return EXIT_NEEDS_ONBOARDING

    if not args.runner and not config.get("default_runner"):
        payload = {
            "status": "NEEDS_RUNNER_CHOICE",
            "enabled_runners": config.get("enabled_runners", []),
            "available_runners": {
                runner: detect_binary(runner, config)
                for runner in config.get("enabled_runners", [])
            },
            "message": "Choose a runner for this task or configure a default runner.",
        }
        emit(payload)
        return EXIT_NEEDS_RUNNER_CHOICE

    if not args.runner:
        args.runner = config["default_runner"]
    return execute_run(args, state_dir, config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Delegate one task to an external CLI agent")
    parser.add_argument("--home", help="Override the oil-delegate state directory")
    sub = parser.add_subparsers(dest="command", required=True)

    onboard = sub.add_parser("onboard", help="Scan and configure external CLI runners")
    onboard.add_argument("--scan", action="store_true", help="Read-only environment scan")
    onboard.add_argument("--enable", help="Comma-separated runner names or aliases")
    onboard.add_argument("--default-runner", help="Default runner, or ask")

    config = sub.add_parser("config", help="Read or update runner configuration")
    config.add_argument("--set-enabled-runners")
    config.add_argument("--set-default-runner")
    config.add_argument("--set-bin", action="append", help="RUNNER=/path/to/executable")
    config.add_argument("--clear-bin", action="append", help="Runner whose configured path should be cleared")
    config.add_argument(
        "--set-model",
        action="append",
        help="RUNNER=<model|default>; save default model for a runner, or 'default' to clear",
    )
    config.add_argument(
        "--set-effort",
        action="append",
        help="RUNNER=<effort|default>; save default reasoning effort for a runner, or 'default' to clear",
    )
    config.add_argument(
        "--set-role",
        action="append",
        help="ROLE=<runner|host|ask>; roles: review, critique, diagnose (two choices), implement",
    )

    models = sub.add_parser("models", help="List available model IDs for a runner")
    models.add_argument("--runner", required=True, help="Runner name or alias")
    models.add_argument(
        "--json",
        action="store_true",
        help="Print one JSON object instead of key=value lines",
    )

    run = sub.add_parser("run", help="Run or resume one delegated task")
    run.add_argument("--prompt", required=True)
    run.add_argument("--runner")
    run.add_argument("--model", help="Model ID or alias for this run; overrides saved runner default")
    run.add_argument("--effort", help="Reasoning effort or variant for this run; overrides saved runner default")
    run.add_argument("--workspace", default=os.getcwd())
    run.add_argument("--mode", choices=("read", "write"), help="Defaults to write, or to the role's mode")
    run.add_argument("--role", help="review, critique, diagnose or implement; picks the saved agent and mode")
    run.add_argument("--role-slot", type=int, default=1, help="Which saved choice to use for diagnose (1 or 2)")
    run.add_argument("--file", action="append")
    run.add_argument("--session")
    run.add_argument("--timeout", type=int, default=DEFAULT_RUN_TIMEOUT)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument(
        "--json",
        action="store_true",
        help="Print one JSON object (result, status payload or error) instead of key=value lines",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_dir = resolve_state_dir(args.home)
    try:
        resolve_hc_mode()
        if args.command == "onboard":
            return cmd_onboard(args, state_dir)
        if args.command == "config":
            return cmd_config(args, state_dir)
        if args.command == "models":
            return cmd_models(args, state_dir)
        if args.command == "run":
            return cmd_run(args, state_dir)
        raise DelegateError(f"Unknown command: {args.command}")
    except DelegateError as exc:
        if getattr(args, "json", False):
            emit({"status": "ERROR", "error": str(exc)})
        else:
            sys.stderr.write(f"[ERROR] {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
