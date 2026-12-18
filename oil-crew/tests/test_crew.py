from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
TEMPLATES_DIR = SKILL_DIR / "templates"
REFERENCES_DIR = SKILL_DIR / "references"
TASK_PS1 = SCRIPTS_DIR / "task.ps1"
INIT_PS1 = SCRIPTS_DIR / "init.ps1"
RUN_DELEGATE_PS1 = SCRIPTS_DIR / "run-delegate.ps1"
TRACKED_PROCESS_CS = SCRIPTS_DIR / "TrackedProcess.cs"
PARSE_RUN_PY = SCRIPTS_DIR / "parse_run.py"


def _rmtree_onerror(func, path, _exc_info):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _clean_env(home_dir: Path, extra: dict[str, str] | None = None, path_override: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env.keys()):
        if key.upper().startswith("GIT_"):
            env.pop(key, None)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "HC_TERMINAL_ID",
        "OIL_DELEGATE_HC",
        "OIL_DELEGATE_HC_BIN",
        "OIL_DELEGATE_HC_NAME",
        "OIL_CREW_LOCK_WAIT_MS",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    ):
        env.pop(key, None)
    home_dir.mkdir(parents=True, exist_ok=True)
    empty_gitconfig = home_dir / ".gitconfig_empty"
    if not empty_gitconfig.exists():
        empty_gitconfig.write_bytes(b"")
    env["USERPROFILE"] = str(home_dir)
    env["HOME"] = str(home_dir)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(empty_gitconfig)
    if path_override is not None:
        env["PATH"] = path_override
    if extra:
        env.update(extra)
    return env


def _run(cmd: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _run_pwsh(script: Path, args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run(["pwsh", "-NoProfile", "-File", str(script), *args], cwd=cwd, env=env)


def _git(repo: Path, args: list[str], env: dict[str, str]) -> str:
    res = _run(["git", "-C", str(repo), *args], cwd=repo, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({res.returncode}): {res.stdout}\n{res.stderr}")
    return res.stdout.strip()


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


FAKE_DELEGATE_PS1 = r"""param(
    [Parameter(Mandatory)][ValidateSet('agy', 'codex')][string]$Runner,
    [Parameter(Mandatory)][string]$Workspace,
    [Parameter(Mandatory)][string]$PromptFile,
    [ValidateSet('write', 'read')][string]$Mode = 'write',
    [string]$Session = '',
    [int]$GuardMinutes = 60,
    [string]$Root = (Get-Location).Path
)
$ErrorActionPreference = 'Stop'
$cfgPath = Join-Path $Root 'oil-delegate\config.json'
$cfg = Get-Content -LiteralPath $cfgPath -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
$canonical = if ($Runner -eq 'agy') { 'antigravity' } else { 'codex' }
$model = [string]$cfg.runner_models[$canonical]
$effort = if ($cfg.runner_efforts -and $cfg.runner_efforts.ContainsKey($canonical)) { $cfg.runner_efforts[$canonical] } else { $null }

$runId = [guid]::NewGuid().ToString('N').Substring(0, 12)
$runDir = Join-Path $Root "oil-delegate\runs\$runId"
New-Item -ItemType Directory -Force -Path $runDir | Out-Null

if ($env:FAKE_DELEGATE_ACTION -eq 'agy_r1') {
    $appFile = Join-Path $Workspace 'src\app.py'
    $testFile = Join-Path $Workspace 'tests\test_app.py'
    [IO.File]::WriteAllText($appFile, "def add(a, b):`n    return a + b`n", [Text.UTF8Encoding]::new($false))
    $testBody = @"
import unittest
from src.app import add


class TestApp(unittest.TestCase):
    def test_smoke(self):
        self.assertEqual(1 + 1, 2)

    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"@
    [IO.File]::WriteAllText($testFile, ($testBody -replace "`r`n", "`n") + "`n", [Text.UTF8Encoding]::new($false))
    $sid = 'agy-sess-1'
    $outText = "Implemented add() and test_add.`n"
} elseif ($env:FAKE_DELEGATE_ACTION -eq 'agy_r2') {
    if ($Session -ne 'agy-sess-1') { throw "Expected session agy-sess-1, got '$Session'" }
    $appFile = Join-Path $Workspace 'src\app.py'
    [IO.File]::WriteAllText($appFile, "def add(a, b):`n    return int(a) + int(b)`n", [Text.UTF8Encoding]::new($false))
    $sid = 'agy-sess-1'
    $outText = "Fixed add() coercion.`n"
} elseif ($env:FAKE_DELEGATE_ACTION -eq 'codex_r1') {
    $sid = 'codex-sess-1'
    $outText = "F1 P1 src/app.py:1 add needs int coercion.`nNEEDS_CHANGES`n"
} elseif ($env:FAKE_DELEGATE_ACTION -eq 'codex_r2') {
    if ($Session -ne 'codex-sess-1') { throw "Expected session codex-sess-1, got '$Session'" }
    $sid = 'codex-sess-1'
    $outText = "F1 已关闭。`nPASS`n"
} else {
    $sid = "$Runner-sess-default"
    $outText = if ($Runner -eq 'codex') { "PASS`n" } else { "Done.`n" }
}

$stderrPath = Join-Path $runDir 'stderr.log'
$outputPath = Join-Path $runDir 'output.md'
$resultPath = Join-Path $runDir 'result.json'
[IO.File]::WriteAllText($stderrPath, "", [Text.UTF8Encoding]::new($false))
[IO.File]::WriteAllText($outputPath, ($outText -replace "`r`n", "`n"), [Text.UTF8Encoding]::new($false))

$resObj = [ordered]@{
    status          = 'completed'
    exit_code       = 0
    error           = $null
    runner          = $canonical
    mode            = $Mode
    session_id      = $sid
    model           = $model
    model_source    = 'config'
    effort          = $effort
    effort_source   = if ($null -ne $effort) { 'config' } else { 'none' }
    elapsed_seconds = 1
    started_at      = '2026-12-03T00:00:00Z'
    finished_at     = '2026-12-03T00:00:01Z'
    output_path     = $outputPath
    stderr_path     = $stderrPath
}
[IO.File]::WriteAllText($resultPath, ($resObj | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
@{ result_path = $resultPath } | ConvertTo-Json -Compress
"""


FAKE_ORCA_PS1 = r"""$ErrorActionPreference = 'Stop'
$all = @($args)
$dir = $env:FAKE_ORCA_DIR
Add-Content -LiteralPath (Join-Path $dir 'calls.log') -Value ($all -join ' ') -Encoding utf8
function Get-Arg([string]$Flag) { $i = [Array]::IndexOf($all, $Flag); if ($i -ge 0) { $all[$i + 1] } else { '' } }
switch ($all[1]) {
    'worker-start' {
        if ($env:FAKE_ORCA_FAIL) {
            '{"ok":false,"error":{"code":"selector_not_found","message":"No workspace matches"}}'
            exit 1
        }
        @{ ok = $true; result = @{ dispatchId = "ctx_$(Get-Arg '--agent')"; runId = 'run_1'; state = 'ready' } } | ConvertTo-Json -Compress
    }
    'send' {
        $to = (Get-Arg '--to').Substring(9)
        [IO.File]::Copy((Get-Arg '--body-file'), (Join-Path $dir 'sent.md'), $true)
        @{ ok = $true; result = @{ delivery = 'follow_up'; followUpOf = $to; dispatchId = "${to}_f"; runId = 'run_1' } } | ConvertTo-Json -Compress
    }
    'inbox' {
        $f = Join-Path $dir 'inbox.json'
        if (Test-Path -LiteralPath $f) { Get-Content -LiteralPath $f -Raw -Encoding utf8 } else { '{"ok":true,"result":{"messages":[]}}' }
    }
    'worker-read' {
        $seqFile = Join-Path $dir 'worker-read-seq.json'
        if (Test-Path -LiteralPath $seqFile) {
            $plan = @(Get-Content -LiteralPath $seqFile -Raw -Encoding utf8 | ConvertFrom-Json)
            $idxFile = Join-Path $dir 'worker-read-idx.txt'
            $idx = if (Test-Path -LiteralPath $idxFile) { [int](Get-Content -LiteralPath $idxFile -Raw).Trim() } else { 0 }
            if ($idx -ge $plan.Count) {
                '{"ok":false,"error":{"code":"unexpected_call","message":"worker-read called too many times"}}'
                exit 1
            }
            $step = $plan[$idx]
            [IO.File]::WriteAllText($idxFile, [string]($idx + 1), [Text.UTF8Encoding]::new($false))
            [string]$step.raw
            exit ([int]$step.code)
        }
        $cursor = Get-Arg '--cursor'
        $f = if ($cursor) { Join-Path $dir "transcript.$cursor.json" } else { Join-Path $dir 'transcript.json' }
        if (-not (Test-Path -LiteralPath $f)) {
            '{"ok":false,"error":{"code":"not_found","message":"missing transcript page"}}'
            exit 1
        }
        Get-Content -LiteralPath $f -Raw -Encoding utf8
    }
    default { exit 3 }
}
"""


def _now_ms(offset_ms: int = 0) -> int:
    return int(time.time() * 1000) + offset_ms


def _write_inbox(orca_dir: Path, messages: list[tuple[str, str, str, str]], outcome: str | None = "succeeded") -> None:
    # (type, dispatchId, subject, body)；--full 视图里 payload 是 JSON 字符串
    rows = [
        {
            "type": t,
            "subject": subj,
            "body": body,
            "sequence": i + 1,
            "created_at": "2099-01-01T00:00:00Z",
            "payload": json.dumps(
                {"dispatchId": d, **({"outcome": outcome} if outcome is not None else {})}
                if t == "worker_done"
                else {"dispatchId": d}
            ),
        }
        for i, (t, d, subj, body) in enumerate(messages)
    ]
    _write_lf(orca_dir / "inbox.json", json.dumps({"ok": True, "result": {"messages": rows}}, ensure_ascii=False))


STATUS_ROUNDS_HEADER = "| 卡 | 轮次 | 快照 | 开发（模型，运行号，秒） | 检查和测试 | 审查（模型，运行号，秒）和结论 |"


def _status_template_table_header() -> str:
    return STATUS_ROUNDS_HEADER


class CrewTests(unittest.TestCase):
    def make_temp_dir(self) -> Path:
        d = Path(tempfile.mkdtemp(prefix="oil_crew_test_"))
        self.addCleanup(lambda: shutil.rmtree(d, onerror=_rmtree_onerror) if d.exists() else None)
        return d

    def init_git_repo(self, repo: Path, branch: str = "master", env: dict[str, str] | None = None) -> None:
        env = env or _clean_env(repo.parent / "home")
        repo.mkdir(parents=True, exist_ok=True)
        _run(["git", "init", "-b", branch, str(repo)], cwd=repo, env=env)
        _git(repo, ["config", "user.name", "Test User"], env)
        _git(repo, ["config", "user.email", "test@example.com"], env)
        _git(repo, ["config", "core.autocrlf", "false"], env)
        _write_lf(repo / ".gitignore", "__pycache__/\n*.py[cod]\n")
        _write_lf(repo / "AGENTS.md", "# Project Rules\n\nFollow tests.\n")
        _write_lf(repo / "src" / "__init__.py", "")
        _write_lf(repo / "src" / "app.py", "def ok():\n    return True\n")
        _write_lf(
            repo / "tests" / "test_app.py",
            "import unittest\n\n\nclass TestApp(unittest.TestCase):\n    def test_smoke(self):\n        self.assertEqual(1 + 1, 2)\n",
        )
        _git(repo, ["add", "-A"], env)
        _git(repo, ["commit", "-m", "init"], env)

    @staticmethod
    def _write_init_configs(tool_dir: Path, repo: Path, python_exe: str | None = None) -> None:
        py_val = (python_exe or sys.executable).strip()
        repo_abs = os.path.abspath(str(repo))
        for sub in ("tasks", "wt", "oil-delegate"):
            (tool_dir / sub).mkdir(parents=True, exist_ok=True)
        crew_obj = {
            "schema_version": 1,
            "repo": repo_abs,
            "main_branch": "master",
            "python": py_val,
            "test_command": '& "{{PYTHON}}" -X utf8 -m unittest discover -s tests',
            "test_timeout_seconds": 1200,
            "rules": "工作树里的 `{{WT}}\\AGENTS.md`",
            "test_rules": {
                "file_pattern": r"(^|/)tests/[^/]+\.py$",
                "name_pattern": r"^\s*def (test\w*)\s*\(",
                "assert_pattern": r"(self\.assert\w*\s*\(|^\s*assert\s)",
            },
        }
        delegate_cfg = {
            "schema_version": 1,
            "onboarded": True,
            "enabled_runners": ["antigravity", "codex"],
            "default_runner": None,
            "runner_paths": {},
            "runner_models": {
                "antigravity": "gemini-4-hydrogen-xhigh",
                "codex": "gpt-6.2-sol",
            },
            "runner_efforts": {
                "codex": "xhigh",
            },
            "roles": {
                "implement": ["antigravity"],
                "review": ["codex"],
                "critique": ["codex"],
                "diagnose": ["codex", "host"],
            },
        }
        _write_lf(tool_dir / "crew.json", json.dumps(crew_obj, indent=2, ensure_ascii=False) + "\n")
        _write_lf(
            tool_dir / "oil-delegate" / "config.json",
            json.dumps(delegate_cfg, indent=2, ensure_ascii=False) + "\n",
        )

    def _seed_gate_passed(
        self,
        tool_dir: Path,
        task_id: str = "T01",
        env: dict[str, str] | None = None,
        test_name: str = "gate_test",
        review_name: str = "gate_review",
        seed_test: bool = True,
        seed_review: bool = True,
    ) -> None:
        env = env or _clean_env(tool_dir.parent / "home")
        wt = tool_dir / "wt" / task_id
        task_dir = tool_dir / "tasks" / task_id
        state_path = task_dir / "state.json"
        crew = json.loads((tool_dir / "crew.json").read_text(encoding="utf-8"))
        state = json.loads(state_path.read_text(encoding="utf-8"))

        head_sha = _git(wt, ["rev-parse", "HEAD"], env)
        head_tree = _git(wt, ["rev-parse", "HEAD^{tree}"], env)
        test_cmd = str(crew.get("test_command") or "")
        py_path = str(crew.get("python") or "")
        cmd_hash = hashlib.sha256(f"{test_cmd}\0{py_path}".encode("utf-8")).hexdigest()

        max_dt = datetime.now(timezone.utc)
        for container in (state.get("orca", {}).get("runs", {}), state.get("runs", {})):
            if isinstance(container, dict):
                for rec in container.values():
                    raw_ts = rec.get("started") if isinstance(rec, dict) else None
                    if isinstance(raw_ts, str) and raw_ts:
                        try:
                            parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                            if parsed.tzinfo is None:
                                parsed = parsed.replace(tzinfo=timezone.utc)
                            if parsed > max_dt:
                                max_dt = parsed
                        except ValueError:
                            pass
        ts_dt = max_dt + timedelta(seconds=5)
        started_iso = ts_dt.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        ended_iso = ts_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        if seed_test:
            tests = state.setdefault("tests", {})
            tests[test_name] = {
                "passed": True,
                "result": "passed",
                "summary": "TEST_OK exit=0 wall=0s",
                "seconds": 0,
                "commit": head_sha,
                "tree": head_tree,
                "command_hash": cmd_hash,
                "pid": os.getpid(),
                "pid_started": started_iso,
                "started": started_iso,
                "ended": ended_iso,
                "clean_before": True,
                "clean": True,
                "dirty_files": [],
            }

        if seed_review:
            cfg_path = tool_dir / "oil-delegate" / "config.json"
            model = "gpt-6.2-sol"
            effort = "xhigh"
            if cfg_path.is_file():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                model = str((cfg.get("runner_models") or {}).get("codex") or model).strip()
                raw_effort = (cfg.get("runner_efforts") or {}).get("codex")
                effort = str(raw_effort).strip().lower() if raw_effort is not None else ""

            orca = state.setdefault("orca", {})
            last = orca.setdefault("last", {})
            runs = orca.setdefault("runs", {})
            dispatch_id = "ctx_codex"
            last["codex"] = dispatch_id
            runs[review_name] = {
                "runner": "codex",
                "role": "review",
                "dispatch": dispatch_id,
                "run": "run_1",
                "head": head_sha,
                "tree": head_tree,
                "started": started_iso,
                "model": model,
                "effort": effort,
                "ended": ended_iso,
                "seconds": 0,
                "outcome": "succeeded",
                "verdict": "PASS",
                "check": "CHECK_OK",
                "collected_ok": True,
            }

        _write_lf(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")

    def make_orca_fixture(self):
        base = self.make_temp_dir()
        repo = base / "repo"
        tool_dir = base / "crew with space"
        orca_dir = base / "orca"
        orca_dir.mkdir()
        env = _clean_env(base / "home", extra={"FAKE_ORCA_DIR": str(orca_dir), "FAKE_ORCA_FAIL": ""})
        self.init_git_repo(repo, env=env)
        fake_orca = base / "fake-orca.ps1"
        _write_lf(fake_orca, FAKE_ORCA_PS1)
        self._write_init_configs(tool_dir, repo, sys.executable)

        def task(*args: str, task_id: str = "T01", extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            return _run_pwsh(
                TASK_PS1, [*args, "-Task", task_id, "-Root", str(tool_dir), "-Orca", str(fake_orca)],
                base, dict(env, **(extra_env or {})),
            )

        return tool_dir, orca_dir, task

    def test_python_fixture_matches_init_output(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)

        py_root = base / "crew_py"
        ps_root = base / "crew_ps"
        self._write_init_configs(py_root, repo, sys.executable)
        init_res = _run_pwsh(INIT_PS1, ["-Root", str(ps_root), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)

        py_rel = {str(p.relative_to(py_root)) for p in py_root.rglob("*")}
        ps_rel = {str(p.relative_to(ps_root)) for p in ps_root.rglob("*")}
        self.assertEqual(py_rel, ps_rel)

        for rel in ("crew.json", os.path.join("oil-delegate", "config.json")):
            py_bytes = (py_root / rel).read_bytes()
            ps_bytes = (ps_root / rel).read_bytes()
            self.assertFalse(py_bytes.startswith(b"\xef\xbb\xbf"), rel)
            self.assertFalse(ps_bytes.startswith(b"\xef\xbb\xbf"), rel)
            self.assertNotIn(b"\r\n", py_bytes, rel)
            self.assertNotIn(b"\r\n", ps_bytes, rel)
            py_obj = json.loads(py_bytes.decode("utf-8"))
            ps_obj = json.loads(ps_bytes.decode("utf-8"))
            self.assertEqual(py_obj, ps_obj, rel)
            self.assertEqual(list(py_obj.keys()), list(ps_obj.keys()), rel)

    def test_seed_gate_passed_matches_real_command_fields(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        for tid in ("T01", "T02"):
            self.assertEqual(task("start", task_id=tid).returncode, 0)
            wt = tool_dir / "wt" / tid
            tdir = tool_dir / "tasks" / tid
            card = tdir / "card.md"
            _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
            _write_lf(wt / "src" / "app.py", "def ok():\n    return 77\n")
            self.assertEqual(task("snapshot", "-Name", "r1", task_id=tid).returncode, 0)

        self.assertEqual(task("test", "-Name", "real_t", task_id="T01").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "real_rev", task_id="T01").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "real_rev", task_id="T01").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "PASS"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")])
        self.assertEqual(task("collect", "-Name", "real_rev", task_id="T01").returncode, 0)

        self._seed_gate_passed(tool_dir, "T02", env=env, test_name="seed_t", review_name="seed_rev")

        st1 = json.loads((tool_dir / "tasks" / "T01" / "state.json").read_text(encoding="utf-8"))
        st2 = json.loads((tool_dir / "tasks" / "T02" / "state.json").read_text(encoding="utf-8"))

        real_test = st1["tests"]["real_t"]
        seed_test = st2["tests"]["seed_t"]
        self.assertEqual(set(seed_test.keys()), set(real_test.keys()))
        for k in real_test:
            self.assertIs(type(seed_test[k]), type(real_test[k]), k)
        for k in ("passed", "result", "tree", "command_hash", "clean_before", "clean", "dirty_files"):
            self.assertEqual(seed_test[k], real_test[k], k)
        self.assertEqual(seed_test["commit"], st2["head"])
        self.assertTrue(seed_test["summary"].startswith("TEST_OK "))

        real_rev = st1["orca"]["runs"]["real_rev"]
        seed_rev = st2["orca"]["runs"]["seed_rev"]
        self.assertEqual(set(seed_rev.keys()), set(real_rev.keys()))
        for k in real_rev:
            self.assertIs(type(seed_rev[k]), type(real_rev[k]), k)
        for k in ("runner", "role", "tree", "model", "effort", "outcome", "verdict", "check", "collected_ok"):
            self.assertEqual(seed_rev[k], real_rev[k], k)
        self.assertEqual(seed_rev["head"], st2["head"])
        self.assertEqual(st2["orca"]["last"].get("codex"), seed_rev["dispatch"])

        msg_file = tool_dir / "tasks" / "T02" / "sq.txt"
        _write_lf(msg_file, "T02: seeded gate squash\n")
        r_sq = task("squash", "-MessageFile", str(msg_file), task_id="T02")
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
        self.assertIn("GATE_OK seed_rev PASS", r_sq.stdout)
        self.assertIn("SQUASHED", r_sq.stdout)

    def test_init_dry_run_writes_nothing(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)

        tool_dir = base / "nonexistent_tool_dir"
        res = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable, "-DryRun"], base, env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(tool_dir.exists(), "DryRun must not create tool_dir")
        self.assertIn("WOULD_CREATE", res.stdout)
        self.assertIn("WOULD_WRITE", res.stdout)
        self.assertIn("crew.json", res.stdout)
        self.assertIn("config.json", res.stdout)

    def test_init_creates_structure_and_does_not_overwrite_on_rerun(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        agents_before = (repo / "AGENTS.md").read_bytes()

        tool_dir = base / "crew"
        res1 = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
        for sub in ("tasks", "wt", "oil-delegate"):
            self.assertTrue((tool_dir / sub).is_dir(), f"missing dir {sub}")
        crew_file = tool_dir / "crew.json"
        cfg_file = tool_dir / "oil-delegate" / "config.json"
        self.assertTrue(crew_file.is_file())
        self.assertTrue(cfg_file.is_file())
        self.assertEqual((repo / "AGENTS.md").read_bytes(), agents_before)

        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(cfg["enabled_runners"], ["antigravity", "codex"])
        self.assertEqual(cfg["runner_models"], {"antigravity": "gemini-4-hydrogen-xhigh", "codex": "gpt-6.2-sol"})
        self.assertEqual(cfg["runner_efforts"], {"codex": "xhigh"})
        self.assertEqual(
            cfg["roles"],
            {"implement": ["antigravity"], "review": ["codex"], "critique": ["codex"], "diagnose": ["codex", "host"]},
        )

        # Customize crew.json and remove config.json + tasks dir; re-running init.ps1 must only restore missing items.
        custom_crew = {"schema_version": 1, "repo": str(repo), "main_branch": "master", "python": sys.executable, "custom": "keep-me"}
        custom_bytes = (json.dumps(custom_crew, indent=2) + "\n").encode("utf-8")
        crew_file.write_bytes(custom_bytes)
        cfg_file.unlink()
        (tool_dir / "tasks").rmdir()

        res2 = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(crew_file.read_bytes(), custom_bytes)
        self.assertTrue((tool_dir / "tasks").is_dir())
        self.assertTrue(cfg_file.is_file())
        self.assertIn("EXISTS file", res2.stdout)

        # Customize oil-delegate\config.json as well; re-running init.ps1 must keep its exact bytes.
        custom_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        custom_cfg["runner_models"]["antigravity"] = "keep-this-custom-model"
        custom_cfg_bytes = (json.dumps(custom_cfg, indent=2) + "\n").encode("utf-8")
        cfg_file.write_bytes(custom_cfg_bytes)
        res3 = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(res3.returncode, 0, res3.stdout + res3.stderr)
        self.assertEqual(crew_file.read_bytes(), custom_bytes)
        self.assertEqual(cfg_file.read_bytes(), custom_cfg_bytes)

        # Auto-detect main_branch=main and python from PATH when omitted.
        repo_main = base / "repo_main"
        self.init_git_repo(repo_main, branch="main", env=env)
        tool_auto = base / "crew_auto"
        py_dir = str(Path(sys.executable).parent)
        env_with_py = _clean_env(home, path_override=os.pathsep.join([py_dir, env.get("PATH", "")]))
        res_auto = _run_pwsh(INIT_PS1, ["-Root", str(tool_auto), "-Repo", str(repo_main)], base, env_with_py)
        self.assertEqual(res_auto.returncode, 0, res_auto.stdout + res_auto.stderr)
        crew_auto = json.loads((tool_auto / "crew.json").read_text(encoding="utf-8"))
        self.assertEqual(crew_auto["main_branch"], "main")
        self.assertEqual(Path(crew_auto["python"]).resolve(), Path(sys.executable).resolve())

    def test_init_prerequisite_checks(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        non_git = base / "not_a_repo"
        non_git.mkdir()
        tool_dir = base / "crew_missing"

        # Restrict PATH to only pwsh + git dirs so agy/codex are absent.
        pwsh_dir = str(Path(shutil.which("pwsh")).parent)
        git_dir = str(Path(shutil.which("git")).parent)
        restricted_path = os.pathsep.join([pwsh_dir, git_dir])
        env_missing = _clean_env(home, path_override=restricted_path)

        res_miss = _run_pwsh(
            INIT_PS1,
            ["-Root", str(tool_dir), "-Repo", str(non_git), "-Python", str(base / "no_python.exe"), "-DryRun"],
            base,
            env_missing,
        )
        self.assertEqual(res_miss.returncode, 0, res_miss.stdout + res_miss.stderr)
        for tag in ("MISSING python", "MISSING repo_git", "MISSING oil-delegate", "MISSING oil-code-review", "MISSING agy", "MISSING codex"):
            self.assertIn(tag, res_miss.stdout)
        self.assertIn("找不到 " + str(home / ".claude" / "skills" / "oil-code-review"), res_miss.stdout)
        self.assertIn("缺少 references\\standard.md", res_miss.stdout)

        # Now provide isolated oil-delegate, git repo, and dummy agy/codex shims on PATH (never invoked).
        repo = base / "real_repo"
        self.init_git_repo(repo, env=env_missing)
        dlg_script = home / ".claude" / "skills" / "oil-delegate" / "scripts" / "delegate.py"
        _write_lf(dlg_script, "# stub\n")
        # oil-delegate alone is not enough: oil-code-review is reported on its own, in the same shape.
        res_no_review = _run_pwsh(
            INIT_PS1,
            ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable, "-DryRun"],
            base,
            env_missing,
        )
        self.assertIn("MISSING oil-code-review", res_no_review.stdout)
        self.assertNotIn("MISSING oil-delegate", res_no_review.stdout)
        _write_lf(home / ".claude" / "skills" / "oil-code-review" / "references" / "standard.md", "# stub\n")
        shims = base / "shims"
        shims.mkdir()
        _write_lf(shims / "agy.cmd", "@echo off\nexit /b 99\n")
        _write_lf(shims / "codex.cmd", "@echo off\nexit /b 99\n")
        env_ok = _clean_env(home, path_override=os.pathsep.join([str(shims), pwsh_dir, git_dir]))

        res_ok = _run_pwsh(
            INIT_PS1,
            ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable, "-DryRun"],
            base,
            env_ok,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertIn("PREREQ_OK", res_ok.stdout)
        self.assertNotIn("MISSING ", res_ok.stdout)

    def test_init_python_version_310_and_isolated_probe(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        pwsh_dir = str(Path(shutil.which("pwsh")).parent)
        git_dir = str(Path(shutil.which("git")).parent)
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)

        dlg_script = home / ".claude" / "skills" / "oil-delegate" / "scripts" / "delegate.py"
        _write_lf(dlg_script, "# stub\n")
        _write_lf(home / ".claude" / "skills" / "oil-code-review" / "references" / "standard.md", "# stub\n")
        shims = base / "shims"
        shims.mkdir()
        _write_lf(shims / "agy.cmd", "@echo off\nexit /b 99\n")
        _write_lf(shims / "codex.cmd", "@echo off\nexit /b 99\n")

        # Fake python < 3.10 shim that logs invoked args and returns 0 (version check failed).
        old_py_dir = base / "py39"
        old_py_dir.mkdir()
        probe_log = old_py_dir / "py_probe.log"
        (old_py_dir / "python.cmd").write_bytes(
            b"@echo off\r\necho %*>> \"%~dp0py_probe.log\"\r\necho 0\r\nexit /b 0\r\n"
        )

        # Only Python < 3.10 on PATH -> reports MISSING python and verifies -I was passed.
        env_only_old = _clean_env(home, path_override=os.pathsep.join([str(old_py_dir), str(shims), pwsh_dir, git_dir]))
        res_only_old = _run_pwsh(INIT_PS1, ["-Root", str(base / "crew_old"), "-Repo", str(repo), "-DryRun"], base, env_only_old)
        self.assertEqual(res_only_old.returncode, 0, res_only_old.stdout + res_only_old.stderr)
        self.assertIn("MISSING python", res_only_old.stdout)
        self.assertIn("-I", probe_log.read_text(encoding="utf-8"))

        # Python < 3.10 followed by real Python 3.11 -> skips < 3.10 and selects real Python.
        real_py_dir = str(Path(sys.executable).parent)
        env_fallback = _clean_env(home, path_override=os.pathsep.join([str(old_py_dir), real_py_dir, str(shims), pwsh_dir, git_dir]))
        tool_ok = base / "crew_ok"
        res_fallback = _run_pwsh(INIT_PS1, ["-Root", str(tool_ok), "-Repo", str(repo)], base, env_fallback)
        self.assertEqual(res_fallback.returncode, 0, res_fallback.stdout + res_fallback.stderr)
        self.assertIn("PREREQ_OK", res_fallback.stdout)
        crew_data = json.loads((tool_ok / "crew.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(crew_data["python"]).resolve(), Path(sys.executable).resolve())

    def test_missing_crew_json_exits_2(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        empty_root = base / "empty_root"
        empty_root.mkdir()
        env = _clean_env(home)

        res_explicit = _run_pwsh(TASK_PS1, ["start", "-Task", "T01", "-Root", str(empty_root)], base, env)
        self.assertEqual(res_explicit.returncode, 2, res_explicit.stdout + res_explicit.stderr)
        self.assertIn("crew.json", res_explicit.stdout)

        res_cwd = _run_pwsh(TASK_PS1, ["start", "-Task", "T01"], empty_root, env)
        self.assertEqual(res_cwd.returncode, 2, res_cwd.stdout + res_cwd.stderr)
        self.assertIn("crew.json", res_cwd.stdout)

    def test_full_workflow_start_to_squash_with_init(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo"
        tool_dir = base / "crew"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)

        fake_delegate = base / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)

        init_res = _run_pwsh(
            INIT_PS1,
            ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable],
            base,
            env,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)

        # 1. start
        r_start = _run_pwsh(TASK_PS1, ["start", "-Task", "T01", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_start.returncode, 0, r_start.stdout + r_start.stderr)
        self.assertIn("STARTED T01", r_start.stdout)

        wt = tool_dir / "wt" / "T01"
        task_dir = tool_dir / "tasks" / "T01"
        card = task_dir / "card.md"
        card_text = card.read_text(encoding="utf-8")
        self.assertNotIn("D:\\AgnetWorkbench", card_text)
        self.assertNotIn("D:\\Python311", card_text)
        card_text = card_text.replace("```allow\n```", "```allow\nsrc/*\ntests/*\n```")
        _write_lf(card, card_text)

        # 2. test baseline
        r_base = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "base", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_base.returncode, 0, r_base.stdout + r_base.stderr)
        self.assertIn("TEST_OK", r_base.stdout)

        # 3. prompt & run r1-dev
        r_p1 = _run_pwsh(
            TASK_PS1,
            ["prompt", "-Task", "T01", "-Template", "dev", "-Name", "r1-dev", "-Root", str(tool_dir)],
            base,
            env,
        )
        self.assertEqual(r_p1.returncode, 0, r_p1.stdout + r_p1.stderr)
        p1_text = (task_dir / "prompts" / "r1-dev.md").read_text(encoding="utf-8")
        self.assertIn("AGENTS.md", p1_text)
        self.assertIn(str(wt), p1_text)
        self.assertNotRegex(p1_text, r"\{\{[A-Z_]+\}\}")

        env_agy1 = dict(env, FAKE_DELEGATE_ACTION="agy_r1")
        r_run1 = _run_pwsh(
            TASK_PS1,
            ["run", "-Task", "T01", "-Runner", "agy", "-Name", "r1-dev", "-Root", str(tool_dir), "-Delegate", str(fake_delegate)],
            base,
            env_agy1,
        )
        self.assertEqual(r_run1.returncode, 0, r_run1.stdout + r_run1.stderr)
        self.assertIn("RUN_OK agy", r_run1.stdout)
        self.assertIn("CHECK_OK r1-dev", r_run1.stdout)

        # 4. snapshot r1 + test r1
        r_s1 = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T01", "-Name", "r1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_s1.returncode, 0, r_s1.stdout + r_s1.stderr)
        self.assertIn("SNAPSHOT r1", r_s1.stdout)

        r_t1 = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "r1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_t1.returncode, 0, r_t1.stdout + r_t1.stderr)
        self.assertIn("TEST_OK", r_t1.stdout)

        # 5. review (codex)
        r_pr1 = _run_pwsh(
            TASK_PS1,
            ["prompt", "-Task", "T01", "-Template", "review", "-Name", "r1-review", "-Root", str(tool_dir)],
            base,
            env,
        )
        self.assertEqual(r_pr1.returncode, 0, r_pr1.stdout + r_pr1.stderr)
        pr1_text = (task_dir / "prompts" / "r1-review.md").read_text(encoding="utf-8")
        self.assertNotIn("result.json", pr1_text)
        self.assertNotIn("Herdr", pr1_text)
        # 临时目录名带随机后缀，可能碰巧含 hc；先去掉临时目录本身再查
        base_lower = str(base).lower()
        scan = pr1_text.lower().replace(base_lower, "").replace(base_lower.replace("\\", "/"), "")
        self.assertNotIn("hc", scan)
        self.assertNotIn("master", scan)

        env_cdx1 = dict(env, FAKE_DELEGATE_ACTION="codex_r1")
        r_rr1 = _run_pwsh(
            TASK_PS1,
            ["run", "-Task", "T01", "-Runner", "codex", "-Name", "r1-review", "-Root", str(tool_dir), "-Delegate", str(fake_delegate)],
            base,
            env_cdx1,
        )
        self.assertEqual(r_rr1.returncode, 0, r_rr1.stdout + r_rr1.stderr)
        self.assertIn("review=NEEDS_CHANGES", r_rr1.stdout)
        self.assertIn("CHECK_OK r1-review", r_rr1.stdout)

        # 6. fix round (r2) with -Resume
        items_file = task_dir / "fix-r1-items.md"
        _write_lf(items_file, "- F1: coerce inputs to int in add()\n")
        r_p2 = _run_pwsh(
            TASK_PS1,
            [
                "prompt",
                "-Task",
                "T01",
                "-Template",
                "fix",
                "-Name",
                "r2-fix",
                "-Round",
                "2",
                "-Items",
                str(items_file),
                "-Root",
                str(tool_dir),
            ],
            base,
            env,
        )
        self.assertEqual(r_p2.returncode, 0, r_p2.stdout + r_p2.stderr)

        env_agy2 = dict(env, FAKE_DELEGATE_ACTION="agy_r2")
        r_run2 = _run_pwsh(
            TASK_PS1,
            ["run", "-Task", "T01", "-Runner", "agy", "-Name", "r2-fix", "-Resume", "-Root", str(tool_dir), "-Delegate", str(fake_delegate)],
            base,
            env_agy2,
        )
        self.assertEqual(r_run2.returncode, 0, r_run2.stdout + r_run2.stderr)
        self.assertIn("RUN_OK agy", r_run2.stdout)

        r_s2 = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T01", "-Name", "r2", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_s2.returncode, 0, r_s2.stdout + r_s2.stderr)
        r_t2 = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "r2", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_t2.returncode, 0, r_t2.stdout + r_t2.stderr)

        # 7. rereview with -Resume and verify PREV equals r1 snapshot sha
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        r_pr2 = _run_pwsh(
            TASK_PS1,
            [
                "prompt",
                "-Task",
                "T01",
                "-Template",
                "rereview",
                "-Name",
                "r2-rereview",
                "-Round",
                "2",
                "-Ids",
                "F1",
                "-Extra",
                "已核实",
                "-Root",
                str(tool_dir),
            ],
            base,
            env,
        )
        self.assertEqual(r_pr2.returncode, 0, r_pr2.stdout + r_pr2.stderr)
        pr2_text = (task_dir / "prompts" / "r2-rereview.md").read_text(encoding="utf-8")
        self.assertIn(state["snapshots"][0]["sha"], pr2_text)

        env_cdx2 = dict(env, FAKE_DELEGATE_ACTION="codex_r2")
        r_rr2 = _run_pwsh(
            TASK_PS1,
            ["run", "-Task", "T01", "-Runner", "codex", "-Name", "r2-rereview", "-Resume", "-Root", str(tool_dir), "-Delegate", str(fake_delegate)],
            base,
            env_cdx2,
        )
        self.assertEqual(r_rr2.returncode, 0, r_rr2.stdout + r_rr2.stderr)
        self.assertIn("review=PASS", r_rr2.stdout)

        # 8. coordinator check / snapshot -Force / test + rereview on final tree / squash
        _write_lf(wt / "AGENTS.md", "# Project Rules\n\nUpdated docs.\n")
        r_chk_fail = _run_pwsh(TASK_PS1, ["check", "-Task", "T01", "-Name", "doc-scope", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_chk_fail.returncode, 1)
        self.assertIn("OUT_OF_SCOPE AGENTS.md", r_chk_fail.stdout)

        r_sf = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T01", "-Name", "agents-md", "-Force", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sf.returncode, 0, r_sf.stdout + r_sf.stderr)

        r_t3 = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "r3", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_t3.returncode, 0, r_t3.stdout + r_t3.stderr)
        r_pr3 = _run_pwsh(
            TASK_PS1,
            ["prompt", "-Task", "T01", "-Template", "rereview", "-Name", "r3-rereview", "-Round", "3", "-Ids", "AGENTS", "-Extra", "已核实", "-Root", str(tool_dir)],
            base,
            env,
        )
        self.assertEqual(r_pr3.returncode, 0, r_pr3.stdout + r_pr3.stderr)
        r_rr3 = _run_pwsh(
            TASK_PS1,
            ["run", "-Task", "T01", "-Runner", "codex", "-Name", "r3-rereview", "-Resume", "-Root", str(tool_dir), "-Delegate", str(fake_delegate)],
            base,
            env_cdx2,
        )
        self.assertEqual(r_rr3.returncode, 0, r_rr3.stdout + r_rr3.stderr)
        self.assertIn("review=PASS", r_rr3.stdout)

        msg_file = task_dir / "squash-msg.txt"
        _write_lf(msg_file, "T01: complete workflow\n")
        pre_tree = _git(wt, ["rev-parse", "HEAD^{tree}"], env)
        r_sq = _run_pwsh(TASK_PS1, ["squash", "-Task", "T01", "-MessageFile", str(msg_file), "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
        self.assertIn("GATE_OK r3-rereview PASS", r_sq.stdout)
        self.assertIn("SQUASHED", r_sq.stdout)
        self.assertIn("backup=agent/T01-wip", r_sq.stdout)

        final_state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        squashed_sha = final_state["squashed"]
        self.assertEqual(_git(wt, ["rev-parse", "HEAD^{tree}"], env), pre_tree)
        _git(repo, ["merge", "--ff-only", squashed_sha], env)
        self.assertEqual(_git(repo, ["rev-parse", "refs/heads/master"], env), squashed_sha)

    def test_orca_dispatch_and_collect(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()

        def calls() -> list[str]:
            return (orca_dir / "calls.log").read_text(encoding="utf-8-sig").splitlines()

        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        task_dir = tool_dir / "tasks" / "T01"
        card = task_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        self.assertEqual(task("prompt", "-Template", "dev", "-Name", "r1-dev").returncode, 0)

        # 首次派开发：worker-start，工作树路径写正斜杠，dispatch id 记进 state.json
        r = task("dispatch", "-Runner", "agy", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DISPATCHED r1-dev agy dispatch=ctx_antigravity run=run_1", r.stdout)
        call = calls()[-1]
        self.assertIn("worker-start --environment local --spec-file", call)
        self.assertIn(str(task_dir / "prompts" / "r1-dev.md"), call)
        self.assertIn("--worktree path:" + str(wt).replace("\\", "/"), call)
        self.assertIn("--agent antigravity --task-title T01-r1-dev", call)
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["orca"]["last"]["agy"], "ctx_antigravity")
        self.assertEqual(state["orca"]["runs"]["r1-dev"]["model"], "gemini-4-hydrogen-xhigh")
        self.assertEqual(state["orca"]["runs"]["r1-dev"]["effort"], "")
        self.assertTrue((task_dir / "logs" / "r1-dev.dispatch.json").exists())

        # 同名不能再派
        r = task("dispatch", "-Runner", "agy", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

        # 还没有 worker_done
        r = task("collect", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("COLLECT_PENDING r1-dev", r.stdout)

        # 开发交回：报告取 worker_done 正文，自动按任务卡范围检查
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 1\n")
        _write_inbox(orca_dir, [("worker_done", "ctx_other", "x", "别人的"), ("worker_done", "ctx_antigravity", "T01 done", "改了 src/app.py，快测 1/1")])
        r = task("collect", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COLLECT_OK r1-dev agy dispatch=ctx_antigravity outcome=succeeded", r.stdout)
        self.assertIn("CHECK_OK r1-dev", r.stdout)
        report = (task_dir / "logs" / "r1-dev.md").read_text(encoding="utf-8")
        self.assertIn("Subject: T01 done", report)
        self.assertIn("改了 src/app.py，快测 1/1", report)
        self.assertNotIn("别人的", report)

        # 有未提交的改动时不派
        r = task("dispatch", "-Runner", "codex", "-Name", "r1-review", "-PromptFile", str(task_dir / "prompts" / "r1-dev.md"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("先 snapshot", r.stdout)
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)

        # 审查：报告取 transcript 里时间最晚的 assistant 文本，读结论行，只读检查
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        r = task("dispatch", "-Runner", "codex", "-Name", "r1-review")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--agent codex", calls()[-1])
        t_rev = _now_ms(10)
        transcript = {
            "ok": True,
            "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_rev + 30, "blocks": [{"type": "text", "text": "**F1 · P1** 问题\n\nNEEDS_CHANGES"}]},
                {"role": "user", "timestamp": t_rev + 10, "blocks": [{"type": "text", "text": "审查"}]},
                {"role": "assistant", "timestamp": t_rev + 20, "blocks": [{"type": "tool_use"}, {"type": "text", "text": "先看 diff"}]},
            ]}},
        }
        _write_lf(orca_dir / "transcript.json", json.dumps(transcript, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "T01 审查", "摘要")])
        r = task("collect", "-Name", "r1-review")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("review=NEEDS_CHANGES", r.stdout)
        self.assertIn("CHECK_OK r1-review", r.stdout)
        self.assertEqual((task_dir / "logs" / "r1-review.md").read_text(encoding="utf-8").strip(), "**F1 · P1** 问题\n\nNEEDS_CHANGES")

        # 审查员改了文件：只读检查不过
        app_file = wt / "src" / "app.py"
        app_before = app_file.read_bytes()
        _write_lf(app_file, "def ok():\n    return 2\n")
        r = task("collect", "-Name", "r1-review")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("CHANGED src/app.py", r.stdout)
        app_file.write_bytes(app_before)

        # 返修续接：对上一次 agy 的 dispatch 用 send，记下新的 dispatch id
        r = task("dispatch", "-Runner", "agy", "-Name", "r2-fix", "-Resume", "-PromptFile", str(task_dir / "prompts" / "r1-dev.md"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dispatch=ctx_antigravity_f", r.stdout)
        self.assertIn("resumed_from=ctx_antigravity", r.stdout)
        self.assertIn("send --to dispatch:ctx_antigravity --subject T01-r2-fix --body-file", calls()[-1])
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["orca"]["last"]["agy"], "ctx_antigravity_f")
        self.assertEqual(state["orca"]["runs"]["r2-fix"]["dispatch"], "ctx_antigravity_f")
        resumed = state["orca"]["runs"]["r2-fix"]
        self.assertEqual(resumed["resumed_from"], "T01")
        self.assertEqual(resumed["model"], "gemini-4-hydrogen-xhigh")
        self.assertEqual(resumed["effort"], "")
        self.assertNotIn("old_worktree", resumed)
        self.assertEqual((orca_dir / "sent.md").read_bytes(), (task_dir / "prompts" / "r1-dev.md").read_bytes())
        self.assertFalse((task_dir / "logs" / "r2-fix.sent.md").exists())

        # 派发失败：打印 Orca 的错误和登记提示，不记 dispatch
        r = task("dispatch", "-Runner", "codex", "-Name", "r2-review", "-PromptFile", str(task_dir / "prompts" / "r1-review.md"), extra_env={"FAKE_ORCA_FAIL": "1"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("DISPATCH_FAILED r2-review codex selector_not_found", r.stdout)
        self.assertIn("references/orca.md", r.stdout)
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("r2-review", state["orca"]["runs"])

    def test_orca_swapped_roles_codex_dev_agy_review(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        cfg_path = tool_dir / "oil-delegate" / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["runner_models"]["antigravity"] = "gemini-4-neon-xhigh"
        _write_lf(cfg_path, json.dumps(cfg, indent=2))

        def calls() -> list[str]:
            return (orca_dir / "calls.log").read_text(encoding="utf-8-sig").splitlines()

        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        task_dir = tool_dir / "tasks" / "T01"
        card = task_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        self.assertEqual(task("prompt", "-Template", "dev", "-Name", "r1-dev").returncode, 0)

        # codex 当开发：派发带上固定的模型和推理强度，按任务卡范围检查（不是只读检查）
        r = task("dispatch", "-Runner", "codex", "-Role", "dev", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--agent codex", calls()[-1])
        self.assertIn("--model gpt-6.2-sol --effort xhigh", calls()[-1])
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["orca"]["runs"]["r1-dev"]["role"], "dev")
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 1\n")
        t_dev = _now_ms(10)
        transcript = {"ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
            {"role": "assistant", "timestamp": t_dev + 10, "blocks": [{"type": "text", "text": "改了 src/app.py，快测通过"}]},
        ]}}}
        _write_lf(orca_dir / "transcript.json", json.dumps(transcript, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "T01 done", "摘要")])
        r = task("collect", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COLLECT_OK r1-dev codex", r.stdout)
        self.assertNotIn("review=", r.stdout)
        self.assertNotIn("REVIEW_VERDICT_MISSING", r.stdout)
        self.assertIn("CHECK_OK r1-dev", r.stdout)
        self.assertEqual((task_dir / "logs" / "r1-dev.md").read_text(encoding="utf-8").strip(), "改了 src/app.py，快测通过")

        # 续接的会话：完整报告在 worker_done 正文，transcript 最后只有一句还没写完的短话，取长的
        long_body = "- 改了 src/app.py\n- 快测 3 项通过\n- 没照搬的地方：无"
        transcript["result"]["transcript"]["messages"].append(
            {"role": "assistant", "timestamp": t_dev + 20, "blocks": [{"type": "text", "text": "T01"}]})
        _write_lf(orca_dir / "transcript.json", json.dumps(transcript, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "T01 done", long_body)])
        r = task("collect", "-Name", "r1-dev")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("存的是 worker_done 的正文", r.stdout)
        self.assertEqual((task_dir / "logs" / "r1-dev.md").read_text(encoding="utf-8").strip(), long_body)
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)

        # agy 当审查：只带模型（配置里没有 agy 的推理强度），读 worker_done 正文最后一行的结论，只读检查
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        r = task("dispatch", "-Runner", "agy", "-Role", "review", "-Name", "r1-review")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--agent antigravity", calls()[-1])
        self.assertIn("--model gemini-4-neon-xhigh", calls()[-1])
        self.assertNotIn("--effort", calls()[-1])
        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "T01 审查", f"{tool_dir}\n**F1 · P2** 小问题\n\nPASS")])
        r = task("collect", "-Name", "r1-review")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COLLECT_OK r1-review agy", r.stdout)
        self.assertIn("review=PASS", r.stdout)
        self.assertIn("CHECK_OK r1-review", r.stdout)
        self.assertNotIn("WRONG_GIT_ROOT", r.stdout)

        # 审查员 agy 改了文件：只读检查不过
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 2\n")
        r = task("collect", "-Name", "r1-review")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("CHANGED src/app.py", r.stdout)

    def test_orca_resume_refuses_incompatible_or_missing_runs(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        for task_id in ("T01", "T02"):
            r = task("start", task_id=task_id)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        prompt = tool_dir / "prompt.md"
        _write_lf(prompt, "开发提示词\n")
        r_rev_p = task("prompt", "-Template", "review", "-Name", "codex", task_id="T01")
        self.assertEqual(r_rev_p.returncode, 0, r_rev_p.stdout + r_rev_p.stderr)
        r = task("dispatch", "-Name", "codex", "-Runner", "codex")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = task("dispatch", "-Name", "agy", "-Runner", "agy", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        source_state = tool_dir / "tasks" / "T01" / "state.json"
        target_state = tool_dir / "tasks" / "T02" / "state.json"
        calls = orca_dir / "calls.log"

        def refused(*args: str, task_id: str = "T02") -> str:
            files = (source_state, target_state, calls)
            before = [path.read_bytes() if path.exists() else None for path in files]
            r = task("dispatch", "-Name", "refused", "-PromptFile", str(prompt), *args, task_id=task_id)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertTrue(r.stdout.startswith("RESUME_REFUSED "), r.stdout)
            self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout)
            self.assertIn("开新会话：去掉 -Resume/-ResumeFrom", r.stdout)
            self.assertEqual([path.read_bytes() if path.exists() else None for path in files], before)
            self.assertFalse(list((tool_dir / "tasks" / task_id / "logs").glob("refused.*")))
            return r.stdout

        self.assertIn("role 来源='review' 本次='dev'", refused("-Runner", "codex", "-Role", "dev", "-ResumeFrom", "T01"))
        self.assertIn("跨卡续接只用于开发", refused("-Runner", "codex", "-ResumeFrom", "T01"))

        cfg_path = tool_dir / "oil-delegate" / "config.json"
        cfg_bytes = cfg_path.read_bytes()
        cfg = json.loads(cfg_bytes)
        cfg["runner_models"]["antigravity"] = "gemini-4-neon-xhigh"
        _write_lf(cfg_path, json.dumps(cfg))
        output = refused("-ResumeFrom", "T01")
        self.assertIn("model 来源='gemini-4-hydrogen-xhigh' 本次='gemini-4-neon-xhigh'", output)
        self.assertIn("可加 -Model 'gemini-4-hydrogen-xhigh'", output)
        cfg_path.write_bytes(cfg_bytes)

        output = refused("-Resume", "-Model", "gemini-4-neon-xhigh", task_id="T01")
        self.assertIn("model 来源='gemini-4-hydrogen-xhigh' 本次='gemini-4-neon-xhigh'", output)
        output = refused("-Resume", "-Model", "gemini-4-neon-xhigh", "-Effort", "low", task_id="T01")
        self.assertIn("effort 来源='' 本次='low'", output)
        self.assertNotIn("可加 -Model", output)

        source = json.loads(source_state.read_bytes())
        del source["orca"]["runs"]["agy"]["model"]
        del source["orca"]["runs"]["agy"]["effort"]
        _write_lf(source_state, json.dumps(source))
        output = refused("-ResumeFrom", "T01")
        self.assertIn("model 来源=<缺字段>", output)
        self.assertIn("effort 来源=<缺字段>", output)
        del source["orca"]["runs"]["agy"]
        _write_lf(source_state, json.dumps(source))
        self.assertIn("找不到派发记录", refused("-ResumeFrom", "T01"))
        self.assertIn("找不到派发记录", refused("-ResumeFrom", "T99"))
        target_state.unlink()
        self.assertIn("找不到派发记录", refused("-Resume"))

    def test_orca_cross_task_resume_and_collect(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        for task_id in ("T01", "T02"):
            r = task("start", task_id=task_id)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        src = tool_dir / "tasks" / "T01"
        dst = tool_dir / "tasks" / "T02"
        card = dst / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        prompt = dst / "prompts" / "r1-dev.md"
        _write_lf(prompt, "本卡原提示词\n\n测试中文")
        original = prompt.read_bytes()
        r = task("dispatch", "-Name", "original", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = task("dispatch", "-Name", "follow-up", "-Resume", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        source_before = (src / "state.json").read_bytes()

        r = task("dispatch", "-Name", "r1-dev", "-ResumeFrom", "T01", task_id="T02")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = (orca_dir / "calls.log").read_text(encoding="utf-8").splitlines()
        sent = dst / "logs" / "r1-dev.sent.md"
        self.assertIn(f"send --to dispatch:ctx_antigravity_f --subject T02-r1-dev --body-file {sent}", calls[-1])
        self.assertNotIn("--model", calls[-1])
        self.assertNotIn("--effort", calls[-1])
        old_wt, new_wt = (tool_dir / "wt" / task_id for task_id in ("T01", "T02"))
        actual = (orca_dir / "sent.md").read_bytes()
        self.assertEqual(sent.read_bytes(), actual)
        intro, body = actual.split(b"\n\n", 1)
        self.assertTrue(intro.decode().startswith(f"跨卡续接：先 cd 到新工作树 {new_wt}"))
        self.assertIn(f"旧工作树 {old_wt} 已作废，禁止再修改", intro.decode())
        self.assertIn("行号可能漂移", intro.decode())
        self.assertEqual(body, original)
        self.assertEqual(prompt.read_bytes(), original)
        self.assertEqual((src / "state.json").read_bytes(), source_before)
        state = json.loads((dst / "state.json").read_bytes())
        record = state["orca"]["runs"]["r1-dev"]
        self.assertEqual(record["resumed_from"], "T01")
        self.assertEqual(record["old_worktree"], str(old_wt))
        self.assertEqual(record["model"], "gemini-4-hydrogen-xhigh")
        self.assertEqual(record["effort"], "")

        def collect(report: str, name: str = "r1-dev") -> subprocess.CompletedProcess[str]:
            dispatch_id = json.loads((dst / "state.json").read_bytes())["orca"]["runs"][name]["dispatch"]
            _write_inbox(orca_dir, [("worker_done", dispatch_id, "标题", report)])
            return task("collect", "-Name", name, task_id="T02")

        r = collect(f"{old_wt}\n改动报告")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("COLLECT_FAILED", r.stdout)
        self.assertIn("WRONG_GIT_ROOT", r.stdout)
        self.assertNotIn("OLD_WORKTREE_CHANGED", r.stdout)

        normalized = new_wt.as_posix().swapcase() + "/"
        report = f"\n\n- **Git 根目录**：`{normalized}`\n报告正文"
        r = collect(report)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COLLECT_OK", r.stdout)
        self.assertNotIn("没有 Git 根目录", r.stdout)

        r = collect("报告开头没有路径")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COLLECT_OK", r.stdout)
        self.assertIn("NOTE 跨卡续接的开发报告开头没有 Git 根目录", r.stdout)

        for case, first_line in {
            "文件修改说明": f"{old_wt / 'src' / 'app.py'}：修了 F1",
            "测试命令": f"{tool_dir / 'python.exe'} -X utf8 -m unittest discover -s tests",
            "带引号的测试命令": f'"{tool_dir / "python.exe"}" -X utf8 -m unittest discover -s tests',
            "路径在第二行": f"返修报告\n{old_wt}",
        }.items():
            with self.subTest(case=case):
                r = collect(first_line)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("COLLECT_OK", r.stdout)
                self.assertIn("NOTE 跨卡续接的开发报告开头没有 Git 根目录", r.stdout)
                self.assertNotIn("WRONG_GIT_ROOT", r.stdout)

        for case, first_line in {
            "中文句号": f"{normalized}。",
            "中文括号附注": f"Git 根：{normalized}（本卡目录）。",
            "英文括号附注": f"Git root: {normalized} (this worktree)",
            "第二个反引号片段": f"Git root: `{normalized}`，分支 `agent/T02`",
            "附注中的测试命令": f"Git root: `{normalized}`，测试 `{tool_dir / 'python.exe'} -X utf8`",
            "双引号后的附注": f'- **当前 Git 根目录：** "{normalized}"（本卡目录）',
            "单引号后的附注": f"Git 根：'{normalized}'（本卡目录）",
            "中文引号后的附注": f"Git 根：\u201c{normalized}\u201d（本卡目录）",
        }.items():
            with self.subTest(case=case):
                r = collect(first_line)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("COLLECT_OK", r.stdout)
                self.assertNotIn("没有 Git 根目录", r.stdout)

        wrong_root = (tool_dir / "其他 工作树" / "T03").as_posix()
        with self.subTest(case="当前的 Git 根目录标签"):
            r = collect(f"当前的 Git 根目录：{wrong_root}")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn(f"WRONG_GIT_ROOT 报告是 {wrong_root}，", r.stdout)

        _write_lf(old_wt / "src" / "app.py", "def ok():\n    return False\n")
        r = collect(report)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("COLLECT_FAILED", r.stdout)
        self.assertIn(f"OLD_WORKTREE_CHANGED {old_wt}", r.stdout)
        self.assertNotIn("WRONG_GIT_ROOT", r.stdout)

        with self.subTest(case="同卡返修沿用旧工作树"):
            r = task("dispatch", "-Name", "r2-fix", "-Resume", "-PromptFile", str(prompt), task_id="T02")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = collect("返修报告没有写 Git 根目录", name="r2-fix")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("COLLECT_FAILED", r.stdout)
            self.assertIn(f"OLD_WORKTREE_CHANGED {old_wt}", r.stdout)
            self.assertNotIn("NOTE 跨卡续接的开发报告开头没有 Git 根目录", r.stdout)
            follow_up = json.loads((dst / "state.json").read_bytes())["orca"]["runs"]["r2-fix"]
            self.assertEqual(follow_up["old_worktree"], str(old_wt))
            self.assertEqual(follow_up["resumed_from"], "T02")
            self.assertFalse((dst / "logs" / "r2-fix.sent.md").exists())
            self.assertEqual((orca_dir / "sent.md").read_bytes(), original)

        with self.subTest(case="旧目录已不是 Git 工作树"):
            (old_wt / ".git").unlink()
            r = collect(report)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("COLLECT_OK", r.stdout)
            self.assertIn("CHECK_OK", r.stdout)
            self.assertIn(f"NOTE 无法确认旧工作树 {old_wt} 为 Git 工作树根目录", r.stdout)
            self.assertNotIn("OLD_WORKTREE_CHANGED", r.stdout)

    def test_orca_dispatch_model_and_effort_overrides(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        r = task("start")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        prompt = tool_dir / "prompt.md"
        _write_lf(prompt, "测试模型覆盖\n")
        fake_delegate = tool_dir / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)
        crew_path = tool_dir / "crew.json"
        cfg_path = tool_dir / "oil-delegate" / "config.json"
        crew = json.loads(crew_path.read_bytes())
        crew["models"] = {"agy": ["gemini-4-neon-xhigh"], "codex": ["gpt-test"]}
        _write_lf(crew_path, json.dumps(crew))
        config_before = (crew_path.read_bytes(), cfg_path.read_bytes())

        r = task("dispatch", "-Name", "custom", "-Model", "gemini-4-neon-xhigh", "-Effort", "high", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = orca_dir / "calls.log"
        self.assertIn("worker-start", calls.read_text(encoding="utf-8"))
        self.assertIn("--model gemini-4-neon-xhigh --effort high", calls.read_text(encoding="utf-8"))
        state_path = tool_dir / "tasks" / "T01" / "state.json"
        record = json.loads(state_path.read_bytes())["orca"]["runs"]["custom"]
        self.assertEqual(record["model"], "gemini-4-neon-xhigh")
        self.assertEqual(record["effort"], "high")

        r = task("dispatch", "-Name", "resumed", "-Resume", "-Model", "gemini-4-neon-xhigh", "-Effort", "high", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        last_call = calls.read_text(encoding="utf-8").splitlines()[-1]
        self.assertIn("send --to dispatch:", last_call)
        self.assertNotIn("--model", last_call)
        self.assertNotIn("--effort", last_call)
        record = json.loads(state_path.read_bytes())["orca"]["runs"]["resumed"]
        self.assertEqual((record["model"], record["effort"]), ("gemini-4-neon-xhigh", "high"))

        self.assertEqual(task("prompt", "-Template", "review", "-Name", "pinned").returncode, 0)
        r = task("dispatch", "-Runner", "codex", "-Name", "pinned", "-Model", "gpt-6.2-sol")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--model gpt-6.2-sol --effort xhigh", calls.read_text(encoding="utf-8").splitlines()[-1])

        before = (state_path.read_bytes(), calls.read_bytes())
        r = task("dispatch", "-Name", "unregistered", "-Model", "gpt-test", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("未在", r.stdout)
        self.assertIn("models.agy", r.stdout)
        r = task("run", "-Name", "rejected", "-Model", "gemini-4-neon-xhigh", "-PromptFile", str(prompt), "-Delegate", str(fake_delegate))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("-Model 和 -Effort 只用于 dispatch", r.stdout)
        r = task("run", "-Name", "rejected-effort", "-Effort", "high", "-PromptFile", str(prompt), "-Delegate", str(fake_delegate))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("-Model 和 -Effort 只用于 dispatch", r.stdout)
        self.assertEqual((state_path.read_bytes(), calls.read_bytes()), before)
        self.assertEqual((crew_path.read_bytes(), cfg_path.read_bytes()), config_before)

        cfg = json.loads(cfg_path.read_bytes())
        cfg["runner_models"]["codex"] = "gpt-test"
        _write_lf(cfg_path, json.dumps(cfg))
        r = task("dispatch", "-Runner", "codex", "-Name", "pinned-resume", "-Resume", "-Model", "gpt-6.2-sol", "-PromptFile", str(tool_dir / "tasks" / "T01" / "prompts" / "pinned.md"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("send --to dispatch:ctx_codex", calls.read_text(encoding="utf-8").splitlines()[-1])
        record = json.loads(state_path.read_bytes())["orca"]["runs"]["pinned-resume"]
        self.assertEqual(record["model"], "gpt-6.2-sol")

    def test_tools_documents_distinct_resume_keys(self):
        lines = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8").splitlines()
        roles = next(line for line in lines if line.startswith("- `run`、`dispatch` 可加"))
        self.assertIn("`dispatch` 按 `orca.last[执行器]` 续接", roles)
        self.assertIn("`run` 按 `sessions[执行器]` 续接", roles)

    def test_tools_documents_test_rules_and_rename_notes(self):
        text = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8")
        lines = text.splitlines()
        assert_row = next(line for line in lines if line.startswith("| `test_rules.assert_pattern`"))
        self.assertIn("旧版没有任何匹配 `assert_pattern` 的断言行时判 `TEST_REMOVED`", assert_row)
        self.assertIn("选行时不区分大小写", assert_row)
        self.assertIn("只有旧断言行确实消失时", text)

    def test_parse_run_reads_verdict_by_mode_not_runner(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        env = _clean_env(home)
        cfg_path = base / "config.json"
        _write_lf(cfg_path, json.dumps({"runner_models": {"antigravity": "gemini-4-neon-xhigh", "codex": "gpt-6.2-sol"},
                                        "runner_efforts": {"codex": "xhigh"}}))
        stderr_p = base / "stderr.log"
        output_p = base / "output.md"
        result_p = base / "result.json"
        log_p = base / "run.log"
        exit_p = base / "run.exit"
        _write_lf(stderr_p, "")
        _write_lf(log_p, json.dumps({"result_path": str(result_p)}) + "\n")
        _write_lf(exit_p, "exit=0 seconds=3\n")

        def parse(runner: str, mode: str, model: str, effort: str | None, output: str) -> list[str]:
            _write_lf(output_p, output)
            result_runner = {"agy": "antigravity"}.get(runner, runner)
            _write_lf(result_p, json.dumps({"status": "completed", "exit_code": 0, "error": None, "runner": result_runner,
                                            "mode": mode, "session_id": "s1", "model": model, "effort": effort,
                                            "output_path": str(output_p), "stderr_path": str(stderr_p)}))
            r = _run([sys.executable, "-I", "-X", "utf8", str(PARSE_RUN_PY), "--log", str(log_p), "--exit-file", str(exit_p),
                      "--runner", runner, "--mode", mode, "--config", str(cfg_path)], cwd=base, env=env)
            return r.stdout.strip().splitlines()

        # agy 只读（审查）：最后一行是结论
        out = parse("agy", "read", "gemini-4-neon-xhigh", None, "看完了\nNEEDS_CHANGES\n")
        self.assertEqual(out[-1], "RUN_OK", out)
        self.assertIn("review_verdict=NEEDS_CHANGES", out)
        # agy 只读但没有结论行：要人看
        out = parse("agy", "read", "gemini-4-neon-xhigh", None, "看完了\n")
        self.assertEqual(out[-1], "CHECK_BY_HAND")
        # codex 写（开发）：不要求结论行
        out = parse("codex", "write", "gpt-6.2-sol", "xhigh", "改完了，快测通过\n")
        self.assertEqual(out[-1], "RUN_OK")
        self.assertFalse(any(x.startswith("review_verdict=") for x in out))

    def test_default_root_cwd_repo_override_and_custom_main_branch(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo_main"
        tool_dir = base / "crew"
        tool_dir.mkdir()
        env = _clean_env(home)
        self.init_git_repo(repo, branch="main", env=env)

        crew = {
            "schema_version": 1,
            "repo": str(base / "wrong_repo_path"),
            "main_branch": "main",
            "python": sys.executable,
            "test_command": f'& "{sys.executable}" -X utf8 -m unittest discover -s tests',
            "rules": "AGENTS.md",
            "test_rules": None,
        }
        _write_lf(tool_dir / "crew.json", json.dumps(crew, indent=2))

        # Run from inside tool_dir without -Root, overriding -Repo.
        r_start = _run_pwsh(TASK_PS1, ["start", "-Task", "T02", "-Repo", str(repo)], tool_dir, env)
        self.assertEqual(r_start.returncode, 0, r_start.stdout + r_start.stderr)
        self.assertIn("STARTED T02", r_start.stdout)

        wt = tool_dir / "wt" / "T02"
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 42\n")
        card = tool_dir / "tasks" / "T02" / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        r_snap = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T02", "-Name", "s1", "-Repo", str(repo)], tool_dir, env)
        self.assertEqual(r_snap.returncode, 0, r_snap.stdout + r_snap.stderr)

        self._seed_gate_passed(tool_dir, "T02", env=env)

        msg = tool_dir / "msg.txt"
        _write_lf(msg, "T02 on main\n")
        r_sq = _run_pwsh(TASK_PS1, ["squash", "-Task", "T02", "-MessageFile", str(msg), "-Repo", str(repo)], tool_dir, env)
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
        self.assertIn("SQUASHED", r_sq.stdout)

    def test_squash_printable_commands_spaces_chinese_and_non_master_branch(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "带空格 $env'x" / "my$repo'1"
        tool_dir = base / "工具 $dir'y" / "my'crew"
        tool_dir.mkdir(parents=True)
        main_branch = "main$x'1"
        hint_prefix = "提示（"
        env = _clean_env(home)
        self.init_git_repo(repo, branch=main_branch, env=env)

        _run_pwsh(
            INIT_PS1,
            ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable, "-MainBranch", main_branch],
            base,
            env,
        )

        # Case A: repo currently checked out on another branch ("other$b'2", not main_branch).
        other_branch = "other$b'2"
        _git(repo, ["checkout", "-b", other_branch], env)
        _run_pwsh(TASK_PS1, ["start", "-Task", "T08", "-Root", str(tool_dir)], base, env)
        wt = tool_dir / "wt" / "T08"
        card = tool_dir / "tasks" / "T08" / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 99\n")
        r_snap = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T08", "-Name", "s1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_snap.returncode, 0, r_snap.stdout + r_snap.stderr)
        self._seed_gate_passed(tool_dir, "T08", env=env)

        msg = tool_dir / "msg.txt"
        _write_lf(msg, "T08 on main with spaces, dollar, apostrophe\n")
        r_sq = _run_pwsh(TASK_PS1, ["squash", "-Task", "T08", "-MessageFile", str(msg), "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
        self.assertEqual(_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], env), other_branch)

        lines = r_sq.stdout.splitlines()
        hint_line = next((ln for ln in lines if ln.startswith(hint_prefix) and main_branch in ln), None)
        merge_line = next((ln for ln in lines if ln.startswith(f"合并到主分支 {main_branch}")), None)
        clean_line = next((ln for ln in lines if ln.startswith("清理：")), None)
        self.assertIsNotNone(hint_line, r_sq.stdout)
        self.assertIsNotNone(merge_line, r_sq.stdout)
        self.assertIsNotNone(clean_line, r_sq.stdout)

        squashed_sha = json.loads((tool_dir / "tasks" / "T08" / "state.json").read_text(encoding="utf-8"))["squashed"]
        for cmd_line in (hint_line, merge_line, clean_line):
            cmd_str = cmd_line.split("：", 1)[1]
            res = _run(["pwsh", "-NoProfile", "-Command", cmd_str], cwd=base, env=env)
            self.assertEqual(res.returncode, 0, f"cmd failed: {cmd_str}\n{res.stdout}\n{res.stderr}")
        self.assertEqual(_git(repo, ["rev-parse", f"refs/heads/{main_branch}"], env), squashed_sha)
        self.assertFalse(wt.exists())

        # Case B: repo already on main_branch -> no checkout hint line, printed merge+cleanup work directly.
        _run_pwsh(TASK_PS1, ["start", "-Task", "T09", "-Root", str(tool_dir)], base, env)
        wt2 = tool_dir / "wt" / "T09"
        card2 = tool_dir / "tasks" / "T09" / "card.md"
        _write_lf(card2, card2.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt2 / "src" / "app.py", "def ok():\n    return 100\n")
        _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T09", "-Name", "s1", "-Root", str(tool_dir)], base, env)
        self._seed_gate_passed(tool_dir, "T09", env=env)
        r_sq2 = _run_pwsh(TASK_PS1, ["squash", "-Task", "T09", "-MessageFile", str(msg), "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sq2.returncode, 0, r_sq2.stdout + r_sq2.stderr)
        lines2 = r_sq2.stdout.splitlines()
        self.assertFalse(any(ln.startswith(hint_prefix) for ln in lines2), r_sq2.stdout)
        merge2 = next(ln for ln in lines2 if ln.startswith(f"合并到主分支 {main_branch}")).split("：", 1)[1]
        clean2 = next(ln for ln in lines2 if ln.startswith("清理：")).split("：", 1)[1]
        for cmd_str in (merge2, clean2):
            res = _run(["pwsh", "-NoProfile", "-Command", cmd_str], cwd=base, env=env)
            self.assertEqual(res.returncode, 0, f"cmd failed: {cmd_str}\n{res.stdout}\n{res.stderr}")
        squashed2 = json.loads((tool_dir / "tasks" / "T09" / "state.json").read_text(encoding="utf-8"))["squashed"]
        self.assertEqual(_git(repo, ["rev-parse", f"refs/heads/{main_branch}"], env), squashed2)

    def test_command_exit_code_and_suite_lines(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo"
        tool_dir = base / "工具 dir'1’" / "my'crew"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)

        _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        _run_pwsh(TASK_PS1, ["start", "-Task", "T03", "-Root", str(tool_dir)], base, env)
        crew_file = tool_dir / "crew.json"

        def set_test_cmd(cmd: str) -> None:
            data = json.loads(crew_file.read_text(encoding="utf-8"))
            data["test_command"] = cmd
            _write_lf(crew_file, json.dumps(data, indent=2))

        # 1. Failing exit code without SUITE lines -> TEST_FAILED, exit 1
        set_test_cmd(f'& "{sys.executable}" -X utf8 -c "import sys; print(\'boom 失败日志中文\'); sys.exit(1)"')
        r_fail = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "fail1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_fail.returncode, 1, r_fail.stdout + r_fail.stderr)
        self.assertIn("TEST_FAILED exit=1", r_fail.stdout)
        fail_log = (tool_dir / "tasks" / "T03" / "logs" / "fail1.log").read_text(encoding="utf-8")
        self.assertIn("boom", fail_log)
        self.assertIn("失败日志中文", fail_log)
        fail_entry = json.loads((tool_dir / "tasks" / "T03" / "state.json").read_text(encoding="utf-8"))["tests"]["fail1"]
        self.assertIs(fail_entry["passed"], False)
        self.assertEqual(fail_entry["result"], "failed")

        # 2. Passing exit code with {{WT}} substitution -> TEST_OK, exit 0
        set_test_cmd(f'& "{sys.executable}" -X utf8 -c "import sys; print(sys.argv[1])" "{{{{WT}}}}"')
        r_pass = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "ok1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_pass.returncode, 0, r_pass.stdout + r_pass.stderr)
        self.assertIn("TEST_OK exit=0", r_pass.stdout)
        log_ok = (tool_dir / "tasks" / "T03" / "logs" / "ok1.log").read_text(encoding="utf-8")
        self.assertIn(str(tool_dir / "wt" / "T03"), log_ok)
        ok_entry = json.loads((tool_dir / "tasks" / "T03" / "state.json").read_text(encoding="utf-8"))["tests"]["ok1"]
        self.assertIs(ok_entry["passed"], True)
        self.assertEqual(ok_entry["result"], "passed")

        # 2b. Array test_command is rejected (only string supported), exit 2
        data = json.loads(crew_file.read_text(encoding="utf-8"))
        data["test_command"] = ["{{PYTHON}}", "-X", "utf8", "-c", "print('x')"]
        _write_lf(crew_file, json.dumps(data, indent=2))
        r_arr = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "arr_bad", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_arr.returncode, 2, r_arr.stdout + r_arr.stderr)
        self.assertIn("test_command", r_arr.stdout)

        # 2c. .ps1 test script: normal return -> PASS; exit 1 -> FAIL; throw -> FAIL
        wt3 = tool_dir / "wt" / "T03"
        card3 = tool_dir / "tasks" / "T03" / "card.md"
        _write_lf(card3, card3.read_text(encoding="utf-8").replace("```allow\n```", "```allow\n*.ps1\n```"))
        _write_lf(wt3 / "run_ok.ps1", "Write-Output 'ps1_passed'\n")
        _write_lf(wt3 / "run_exit1.ps1", "Write-Output 'ps1_exit1'\nexit 1\n")
        _write_lf(wt3 / "run_throw.ps1", "Write-Output 'ps1_throw'\nthrow 'ps1_boom'\n")
        self.assertEqual(_run_pwsh(TASK_PS1, ["snapshot", "-Task", "T03", "-Name", "ps1scripts", "-Root", str(tool_dir)], base, env).returncode, 0)

        set_test_cmd('& ".\\run_ok.ps1"')
        r_ps1_ok = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "ps1ok", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_ps1_ok.returncode, 0, r_ps1_ok.stdout + r_ps1_ok.stderr)
        self.assertIn("TEST_OK exit=0", r_ps1_ok.stdout)

        set_test_cmd('& ".\\run_exit1.ps1"')
        r_ps1_e1 = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "ps1e1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_ps1_e1.returncode, 1, r_ps1_e1.stdout + r_ps1_e1.stderr)
        self.assertIn("TEST_FAILED exit=1", r_ps1_e1.stdout)

        set_test_cmd('& ".\\run_throw.ps1"')
        r_ps1_th = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "ps1th", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_ps1_th.returncode, 1, r_ps1_th.stdout + r_ps1_th.stderr)
        self.assertIn("TEST_FAILED exit=1", r_ps1_th.stdout)

        # 3. SUITE lines: summary keeps per-suite format, verdict follows exit code only
        set_test_cmd(
            "Write-Output '中文输出行'; "
            f'& "{sys.executable}" -X utf8 -c "print(\'测试中文SUITE\'); '
            f'print(\'SUITE alpha ran=3 failed=0 skipped=0 seconds=0.4 OK\'); '
            f'print(\'SUITE beta ran=2 failed=0 skipped=1 seconds=0.2 OK\')"'
        )
        r_suite_ok = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "suiteok", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_suite_ok.returncode, 0, r_suite_ok.stdout + r_suite_ok.stderr)
        self.assertRegex(r_suite_ok.stdout.strip(), r"^TEST_OK 5/5 skipped=1 wall=\d+s \| alpha 3 0\.4s \| beta 2 0\.2s$")
        suite_log_bytes = (tool_dir / "tasks" / "T03" / "logs" / "suiteok.log").read_bytes()
        self.assertFalse(suite_log_bytes.startswith(b"\xef\xbb\xbf"))
        suite_log_text = suite_log_bytes.decode("utf-8")
        self.assertIn("中文输出行", suite_log_text)
        self.assertIn("测试中文SUITE", suite_log_text)

        set_test_cmd(
            f'& "{sys.executable}" -c "import sys; print(\'SUITE alpha ran=3 failed=1 skipped=0 seconds=0.4 FAILED\'); sys.exit(0)"'
        )
        r_suite_zero = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "suitezero", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_suite_zero.returncode, 0, r_suite_zero.stdout + r_suite_zero.stderr)
        self.assertIn("TEST_OK 2/3 skipped=0", r_suite_zero.stdout)
        self.assertIn("alpha 3 0.4s FAILED", r_suite_zero.stdout)

        set_test_cmd(
            f'& "{sys.executable}" -c "import sys; print(\'SUITE alpha ran=3 failed=1 skipped=0 seconds=0.4 FAILED\'); sys.exit(1)"'
        )
        r_suite_fail = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "suitefail", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_suite_fail.returncode, 1, r_suite_fail.stdout + r_suite_fail.stderr)
        self.assertIn("TEST_FAILED 2/3 skipped=0", r_suite_fail.stdout)
        self.assertIn("alpha 3 0.4s FAILED", r_suite_fail.stdout)

    def test_check_custom_test_rules_and_skipped_when_unconfigured(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        _write_lf(repo / "spec" / "app.spec.js", "it('keeps_one', () => {});\nit('removes_two', () => {});\n")
        _git(repo, ["add", "-A"], env)
        _git(repo, ["commit", "-m", "add js spec"], env)

        # Case A: custom test_rules blocks removing a test.
        tool_a = base / "crew_a"
        _run_pwsh(
            INIT_PS1,
            [
                "-Root",
                str(tool_a),
                "-Repo",
                str(repo),
                "-Python",
                sys.executable,
                "-TestFilePattern",
                "^spec/.*\\.spec\\.js$",
                "-TestNamePattern",
                "^\\s*it\\('([^']+)'",
                "-AssertPattern",
                "",
            ],
            base,
            env,
        )
        _run_pwsh(TASK_PS1, ["start", "-Task", "T04", "-Root", str(tool_a)], base, env)
        card_a = tool_a / "tasks" / "T04" / "card.md"
        _write_lf(card_a, card_a.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nspec/*\ntests/*\n```"))
        _write_lf(tool_a / "wt" / "T04" / "spec" / "app.spec.js", "it('keeps_one', () => {});\n")

        r_a = _run_pwsh(TASK_PS1, ["check", "-Task", "T04", "-Name", "del-js", "-Root", str(tool_a)], base, env)
        self.assertEqual(r_a.returncode, 1, r_a.stdout + r_a.stderr)
        self.assertIn("TEST_REMOVED spec/app.spec.js：removes_two", r_a.stdout)
        self.assertIn("没配 assert_pattern，认不出改名", r_a.stdout)

        # Case B: no test_rules configured -> skips check and notes it in conclusion.
        tool_b = base / "crew_b"
        _run_pwsh(
            INIT_PS1,
            ["-Root", str(tool_b), "-Repo", str(repo), "-Python", sys.executable, "-NoTestRules"],
            base,
            env,
        )
        _run_pwsh(TASK_PS1, ["start", "-Task", "T05", "-Root", str(tool_b)], base, env)
        card_b = tool_b / "tasks" / "T05" / "card.md"
        _write_lf(card_b, card_b.read_text(encoding="utf-8").replace("```allow\n```", "```allow\ntests/*\n```"))
        _write_lf(tool_b / "wt" / "T05" / "tests" / "test_app.py", "# all tests removed\n")

        r_b = _run_pwsh(TASK_PS1, ["check", "-Task", "T05", "-Name", "no-rules", "-Root", str(tool_b)], base, env)
        self.assertEqual(r_b.returncode, 0, r_b.stdout + r_b.stderr)
        self.assertIn("CHECK_OK", r_b.stdout)
        self.assertIn("跳过删测试检查", r_b.stdout)
        chk_file = (tool_b / "tasks" / "T05" / "checks" / "no-rules.txt").read_text(encoding="utf-8")
        self.assertIn("跳过删测试检查", chk_file)

    def test_check_duplicate_test_names_and_case_sensitivity(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        _write_lf(
            repo / "tests" / "test_dup.py",
            (
                "import unittest\n\n"
                "class TestDup(unittest.TestCase):\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_Case(self):\n        self.assertTrue(True)\n"
            ),
        )
        _git(repo, ["add", "-A"], env)
        _git(repo, ["commit", "-m", "add duplicate and mixed-case tests"], env)

        tool_dir = base / "crew"
        _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        _run_pwsh(TASK_PS1, ["start", "-Task", "T06", "-Root", str(tool_dir)], base, env)
        card = tool_dir / "tasks" / "T06" / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\ntests/*\n```"))
        dup_file = tool_dir / "wt" / "T06" / "tests" / "test_dup.py"

        # Removing one of two duplicate-named tests in the same file must be caught.
        _write_lf(
            dup_file,
            (
                "import unittest\n\n"
                "class TestDup(unittest.TestCase):\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_Case(self):\n        self.assertTrue(True)\n"
            ),
        )
        r_dup = _run_pwsh(TASK_PS1, ["check", "-Task", "T06", "-Name", "dup1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_dup.returncode, 1, r_dup.stdout + r_dup.stderr)
        self.assertIn("TEST_REMOVED tests/test_dup.py：test_dup(x1)", r_dup.stdout)

        # Changing only case of a test name with assertions preserved reports case-sensitive rename;
        # dropping an assertion alongside the case-only rename triggers TEST_REMOVED on test_Case.
        _write_lf(
            dup_file,
            (
                "import unittest\n\n"
                "class TestDup(unittest.TestCase):\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_case(self):\n        self.assertTrue(True)\n"
            ),
        )
        r_case_ok = _run_pwsh(TASK_PS1, ["check", "-Task", "T06", "-Name", "case-ok", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_case_ok.returncode, 0, r_case_ok.stdout + r_case_ok.stderr)
        self.assertIn("TEST_RENAMED tests/test_dup.py：去掉 test_Case；新增 test_case；旧断言 3 行都在", r_case_ok.stdout)

        _write_lf(
            dup_file,
            (
                "import unittest\n\n"
                "class TestDup(unittest.TestCase):\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_dup(self):\n        self.assertTrue(True)\n"
                "    def test_case(self):\n        pass\n"
            ),
        )
        r_case = _run_pwsh(TASK_PS1, ["check", "-Task", "T06", "-Name", "case1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_case.returncode, 1, r_case.stdout + r_case.stderr)
        self.assertIn("TEST_REMOVED tests/test_dup.py：test_Case", r_case.stdout)
        self.assertIn("少了 1 行旧断言", r_case.stdout)

    def test_check_rename_merge_weakening_and_prompts(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        _write_lf(
            repo / "tests" / "test_app.py",
            (
                "import unittest\n\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_alpha(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
                "        self.assertTrue(True)\n"
                "    def test_beta(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
        )
        _write_lf(
            repo / "tests" / "test_helper.py",
            (
                "import unittest\n\n"
                "def helper_check():\n"
                "    return True\n\n"
                "class TestHelper(unittest.TestCase):\n"
                "    def test_helper_only(self):\n"
                "        helper_check()\n"
            ),
        )
        _write_lf(
            repo / "tests" / "test_plain.py",
            (
                "import unittest\n\n"
                "class TestPlain(unittest.TestCase):\n"
                "    def test_plain(self):\n"
                "        self.assertEqual('Foo', 'Foo')\n"
                "    def test_dup_a(self):\n"
                "        self.assertIsNotNone(1)\n"
                "    def test_dup_b(self):\n"
                "        self.assertIsNotNone(1)\n"
            ),
        )
        _git(repo, ["add", "-A"], env)
        _git(repo, ["commit", "-m", "add test suites"], env)

        tool_dir = base / "crew"
        init_res = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        self.assertEqual(_run_pwsh(TASK_PS1, ["start", "-Task", "T10", "-Root", str(tool_dir)], base, env).returncode, 0)

        wt = tool_dir / "wt" / "T10"
        task_dir = tool_dir / "tasks" / "T10"
        card = task_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\ntests/*\n```"))

        def task(*args: str) -> subprocess.CompletedProcess[str]:
            return _run_pwsh(TASK_PS1, [*args, "-Task", "T10", "-Root", str(tool_dir)], base, env)

        test_app = wt / "tests" / "test_app.py"
        test_helper = wt / "tests" / "test_helper.py"
        test_plain = wt / "tests" / "test_plain.py"
        app_orig = test_app.read_text(encoding="utf-8")
        helper_orig = test_helper.read_text(encoding="utf-8")
        plain_orig = test_plain.read_text(encoding="utf-8")

        # 1. No renames: review prompt omits the renamed-tests section.
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 1\n")
        r_s0 = task("snapshot", "-Name", "s0_src")
        self.assertEqual(r_s0.returncode, 0, r_s0.stdout + r_s0.stderr)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "rev0").returncode, 0)
        rev0_text = (task_dir / "prompts" / "rev0.md").read_text(encoding="utf-8")
        self.assertNotIn("测试改名", rev0_text)
        self.assertNotIn("TEST_RENAMED", rev0_text)
        self.assertNotRegex(rev0_text, r"\{\{[A-Z_]+\}\}")
        s0_state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("renamed", s0_state["snapshots"][0])

        # 2. Weakening & deletion anti-bypass cases -> TEST_REMOVED, returncode 1.
        # 2a. Rename + drop one assertion line.
        _write_lf(
            test_app,
            app_orig.replace("def test_alpha(self):", "def test_alpha2(self):").replace("        self.assertTrue(True)\n", ""),
        )
        r_weak = task("check", "-Name", "weak")
        self.assertEqual(r_weak.returncode, 1, r_weak.stdout + r_weak.stderr)
        self.assertIn("TEST_REMOVED tests/test_app.py：test_alpha", r_weak.stdout)
        self.assertIn("少了 1 行旧断言", r_weak.stdout)

        # 2b. Rename + swap assertion (same total count, different assertion) -> still TEST_REMOVED.
        _write_lf(
            test_app,
            app_orig.replace("def test_alpha(self):", "def test_alpha2(self):").replace(
                "self.assertTrue(True)", "self.assertFalse(False)"
            ),
        )
        r_swap = task("check", "-Name", "swap")
        self.assertEqual(r_swap.returncode, 1, r_swap.stdout + r_swap.stderr)
        self.assertIn("TEST_REMOVED tests/test_app.py：test_alpha", r_swap.stdout)
        self.assertIn("少了 1 行旧断言", r_swap.stdout)

        # 2c. Delete helper-only test in a file with 0 matched assertions in HEAD -> TEST_REMOVED, not passed as rename.
        _write_lf(
            test_helper,
            helper_orig.replace("    def test_helper_only(self):\n        helper_check()\n", ""),
        )
        r_zero_assert = task("check", "-Name", "zero-assert")
        self.assertEqual(r_zero_assert.returncode, 1, r_zero_assert.stdout + r_zero_assert.stderr)
        self.assertIn("TEST_REMOVED tests/test_helper.py：test_helper_only", r_zero_assert.stdout)
        self.assertNotIn("TEST_RENAMED", r_zero_assert.stdout)
        _write_lf(test_helper, helper_orig)
        _write_lf(test_app, app_orig)

        # 2d. Case-only difference in assertion literal while renaming -> TEST_REMOVED.
        _write_lf(
            test_plain,
            plain_orig.replace("def test_plain(self):", "def test_plain2(self):").replace("'Foo'", "'foo'"),
        )
        r_case_assert = task("check", "-Name", "case-assert")
        self.assertEqual(r_case_assert.returncode, 1, r_case_assert.stdout + r_case_assert.stderr)
        self.assertIn("TEST_REMOVED tests/test_plain.py：test_plain", r_case_assert.stdout)

        # 2e. Duplicate assertion multiset check: removing one duplicate test + its assertion -> TEST_REMOVED.
        _write_lf(
            test_plain,
            plain_orig.replace("    def test_dup_b(self):\n        self.assertIsNotNone(1)\n", ""),
        )
        r_dup_assert = task("check", "-Name", "dup-assert")
        self.assertEqual(r_dup_assert.returncode, 1, r_dup_assert.stdout + r_dup_assert.stderr)
        self.assertIn("TEST_REMOVED tests/test_plain.py：test_dup_b", r_dup_assert.stdout)

        # 3. Assertion-only modification (names unchanged, same line count) -> NOTE only, CHECK_OK.
        _write_lf(test_plain, plain_orig.replace("'Foo'", "'Bar'"))
        r_mod = task("check", "-Name", "mod-assert")
        self.assertEqual(r_mod.returncode, 0, r_mod.stdout + r_mod.stderr)
        self.assertIn("CHECK_OK", r_mod.stdout)
        self.assertIn("NOTE tests/test_plain.py 少了 1 行旧断言", r_mod.stdout)
        _write_lf(test_plain, plain_orig)

        # 4. Pure rename with different indentation -> CHECK_OK, TEST_RENAMED, snapshot without -Force.
        renamed_app = (
            "import unittest\n\n"
            "class TestApp(unittest.TestCase):\n"
            "    def test_alpha_renamed(self):\n"
            "        if True:\n"
            "            self.assertEqual(1 + 1, 2)\n"
            "            self.assertTrue(True)\n"
            "    def test_beta(self):\n"
            "        self.assertEqual(2 + 2, 4)\n"
        )
        _write_lf(test_app, renamed_app)
        r_ren = task("check", "-Name", "ren1")
        self.assertEqual(r_ren.returncode, 0, r_ren.stdout + r_ren.stderr)
        self.assertIn("CHECK_OK", r_ren.stdout)
        expected_ren1 = "TEST_RENAMED tests/test_app.py：去掉 test_alpha；新增 test_alpha_renamed；旧断言 3 行都在"
        self.assertIn(expected_ren1, r_ren.stdout)
        r_s1 = task("snapshot", "-Name", "s1")
        self.assertEqual(r_s1.returncode, 0, r_s1.stdout + r_s1.stderr)

        # 5. Merge two tests into one new test with all assertions preserved -> CHECK_OK, snapshot without -Force.
        merged_app = (
            "import unittest\n\n"
            "class TestApp(unittest.TestCase):\n"
            "    def test_combined(self):\n"
            "        self.assertEqual(1 + 1, 2)\n"
            "        self.assertTrue(True)\n"
            "        self.assertEqual(2 + 2, 4)\n"
        )
        _write_lf(test_app, merged_app)
        r_mrg = task("check", "-Name", "mrg1")
        self.assertEqual(r_mrg.returncode, 0, r_mrg.stdout + r_mrg.stderr)
        self.assertIn("CHECK_OK", r_mrg.stdout)
        expected_ren2 = "TEST_RENAMED tests/test_app.py：去掉 test_alpha_renamed, test_beta；新增 test_combined；旧断言 3 行都在"
        self.assertIn(expected_ren2, r_mrg.stdout)
        r_s2 = task("snapshot", "-Name", "s2")
        self.assertEqual(r_s2.returncode, 0, r_s2.stdout + r_s2.stderr)

        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["snapshots"][1]["renamed"], [expected_ren1])
        self.assertEqual(state["snapshots"][2]["renamed"], [expected_ren2])

        # 6. review prompt carries all TEST_RENAMED lines from base with per-case review instructions.
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "rev1").returncode, 0)
        rev1_text = (task_dir / "prompts" / "rev1.md").read_text(encoding="utf-8")
        self.assertIn("【测试改名（仅核对文件内旧断言行未丢失；请逐个核对去掉的用例名", rev1_text)
        self.assertIn("「新增 无」的要特别查是不是真删", rev1_text)
        self.assertIn(expected_ren1, rev1_text)
        self.assertIn(expected_ren2, rev1_text)
        self.assertNotRegex(rev1_text, r"\{\{[A-Z_]+\}\}")

        # 7. rereview after a non-rename snapshot omits the renamed-tests section.
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 2\n")
        self.assertEqual(task("snapshot", "-Name", "s3").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "rereview", "-Name", "rerv_none", "-Round", "2", "-Ids", "F1", "-Extra", "无补充").returncode, 0)
        rerv_none = (task_dir / "prompts" / "rerv_none.md").read_text(encoding="utf-8")
        self.assertNotIn("测试改名", rerv_none)
        self.assertNotIn("TEST_RENAMED", rerv_none)
        self.assertNotRegex(rerv_none, r"\{\{[A-Z_]+\}\}")

        # 8. Merge two tests into an existing test name (added = 无) -> rereview carries only this round's rename.
        _write_lf(
            test_plain,
            (
                "import unittest\n\n"
                "class TestPlain(unittest.TestCase):\n"
                "    def test_plain(self):\n"
                "        self.assertEqual('Foo', 'Foo')\n"
                "    def test_dup_a(self):\n"
                "        self.assertIsNotNone(1)\n"
                "        self.assertIsNotNone(1)\n"
            ),
        )
        r_s4 = task("snapshot", "-Name", "s4")
        self.assertEqual(r_s4.returncode, 0, r_s4.stdout + r_s4.stderr)
        expected_ren4 = "TEST_RENAMED tests/test_plain.py：去掉 test_dup_b；新增 无；旧断言 3 行都在"
        self.assertIn(expected_ren4, r_s4.stdout)
        self.assertEqual(task("prompt", "-Template", "rereview", "-Name", "rerv_has", "-Round", "3", "-Ids", "F2", "-Extra", "无补充").returncode, 0)
        rerv_has = (task_dir / "prompts" / "rerv_has.md").read_text(encoding="utf-8")
        self.assertIn("【测试改名（仅核对文件内旧断言行未丢失；请逐个核对去掉的用例名", rerv_has)
        self.assertIn(expected_ren4, rerv_has)
        self.assertNotIn(expected_ren1, rerv_has)
        self.assertNotIn(expected_ren2, rerv_has)

        # 9. snapshot -Force still collects TEST_RENAMED from clean file while bypassing gate on skipped file.
        _write_lf(
            test_app,
            (
                "import unittest\n\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_combined_v2(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
                "        self.assertTrue(True)\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
        )
        _write_lf(
            test_plain,
            (
                "import unittest\n\n"
                "class TestPlain(unittest.TestCase):\n"
                "    @unittest." + "skip('verified')\n"
                "    def test_plain(self):\n"
                "        self.assertEqual('Foo', 'Foo')\n"
                "    def test_dup_a(self):\n"
                "        self.assertIsNotNone(1)\n"
                "        self.assertIsNotNone(1)\n"
            ),
        )
        r_chk_skip = task("check", "-Name", "pre-force")
        self.assertEqual(r_chk_skip.returncode, 1, r_chk_skip.stdout + r_chk_skip.stderr)
        self.assertIn("TEST_SKIPPED tests/test_plain.py：新增 1 处", r_chk_skip.stdout)

        r_s5 = task("snapshot", "-Name", "s5_force", "-Force")
        self.assertEqual(r_s5.returncode, 0, r_s5.stdout + r_s5.stderr)
        expected_ren5 = "TEST_RENAMED tests/test_app.py：去掉 test_combined；新增 test_combined_v2；旧断言 3 行都在"
        self.assertIn(expected_ren5, r_s5.stdout)
        state_after_force = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state_after_force["snapshots"][-1]["renamed"], [expected_ren5])
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "rev_force").returncode, 0)
        rev_force = (task_dir / "prompts" / "rev_force.md").read_text(encoding="utf-8")
        self.assertIn(expected_ren5, rev_force)

    def test_check_skip_detection_builtin_and_custom_skip_pattern(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        _write_lf(
            repo / "tests" / "test_py.py",
            (
                "import unittest\n\n"
                "class TestPy(unittest.TestCase):\n"
                "    def test_one(self):\n"
                "        self.assertEqual(1, 1)\n"
                "    def test_two(self):\n"
                "        self.assertEqual(2, 2)\n"
            ),
        )
        _write_lf(
            repo / "tests" / "test_pytest.py",
            "def test_p1():\n    assert 1 == 1\n\ndef test_p2():\n    assert 2 == 2\n",
        )
        _write_lf(
            repo / "spec" / "app.test.ts",
            (
                "describe('suite', () => {\n"
                "  it('works', () => { expect(1).toBe(1); });\n"
                "  test('runs', () => { expect(2).toBe(2); });\n"
                "  describe('nested', () => {\n"
                "    it('deep', () => { expect(3).toBe(3); });\n"
                "  });\n"
                "});\n"
            ),
        )
        _git(repo, ["add", "-A"], env)
        _git(repo, ["commit", "-m", "add py and ts tests"], env)

        tool_dir = base / "crew"
        init_res = _run_pwsh(
            INIT_PS1,
            [
                "-Root",
                str(tool_dir),
                "-Repo",
                str(repo),
                "-Python",
                sys.executable,
                "-TestFilePattern",
                "(^|/)(tests/test_.*\\.py|spec/.*\\.test\\.ts)$",
                "-TestNamePattern",
                "^\\s*(?:def (test\\w*)\\s*\\(|it\\('([^']+)')",
                "-AssertPattern",
                "(self\\.assert\\w*\\s*\\(|^\\s*assert\\s|expect\\()",
            ],
            base,
            env,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        self.assertEqual(_run_pwsh(TASK_PS1, ["start", "-Task", "T11", "-Root", str(tool_dir)], base, env).returncode, 0)

        wt = tool_dir / "wt" / "T11"
        card = tool_dir / "tasks" / "T11" / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\ntests/*\nspec/*\n```"))

        def task(*args: str) -> subprocess.CompletedProcess[str]:
            return _run_pwsh(TASK_PS1, [*args, "-Task", "T11", "-Root", str(tool_dir)], base, env)

        py_file = wt / "tests" / "test_py.py"
        pytest_file = wt / "tests" / "test_pytest.py"
        ts_file = wt / "spec" / "app.test.ts"
        py_orig = py_file.read_text(encoding="utf-8")
        pytest_orig = pytest_file.read_text(encoding="utf-8")
        ts_orig = ts_file.read_text(encoding="utf-8")

        # 1. Built-in unittest & pytest skips -> TEST_SKIPPED, returncode 1.
        _write_lf(
            py_file,
            py_orig.replace("    def test_one(self):\n", "    @unittest." + "skip('wip')\n    def test_one(self):\n")
            .replace("        self.assertEqual(2, 2)\n", "        self." + "skipTest('later')\n        self.assertEqual(2, 2)\n"),
        )
        _write_lf(
            pytest_file,
            "import pytest\n\n@pytest.mark." + "skip(reason='wip')\n" + pytest_orig.replace(
                "    assert 2 == 2\n", "    pytest." + "skip('later')\n    assert 2 == 2\n"
            ),
        )
        r_py = task("check", "-Name", "py-skip")
        self.assertEqual(r_py.returncode, 1, r_py.stdout + r_py.stderr)
        self.assertIn("TEST_SKIPPED tests/test_py.py：新增 2 处", r_py.stdout)
        self.assertIn("TEST_SKIPPED tests/test_pytest.py：新增 2 处", r_py.stdout)
        _write_lf(py_file, py_orig)
        _write_lf(pytest_file, pytest_orig)

        # 1b. pytestmark list with skip not first + bare @skip/@skipIf/@skipUnless from unittest.
        _write_lf(
            pytest_file,
            "import pytest\n\npytestmark = [pytest.mark.slow, pytest.mark." + "skip(reason='wip')]\n\n" + pytest_orig,
        )
        _write_lf(
            py_file,
            "from unittest import skip, skipIf, skipUnless\n"
            + py_orig.replace("    def test_one(self):\n", "    @skip" + "('wip')\n    def test_one(self):\n")
            .replace(
                "    def test_two(self):\n",
                "    @skipIf" + "(True, 'wip')\n    @skipUnless" + "(False, 'wip')\n    def test_two(self):\n",
            ),
        )
        r_py_extra = task("check", "-Name", "py-skip-extra")
        self.assertEqual(r_py_extra.returncode, 1, r_py_extra.stdout + r_py_extra.stderr)
        self.assertIn("TEST_SKIPPED tests/test_pytest.py：新增 1 处", r_py_extra.stdout)
        self.assertIn("TEST_SKIPPED tests/test_py.py：新增 3 处", r_py_extra.stdout)
        _write_lf(py_file, py_orig)
        _write_lf(pytest_file, pytest_orig)

        # 2. TS: changing it( to it.skip( -> TEST_SKIPPED, returncode 1, and not misreported as TEST_RENAMED.
        _write_lf(ts_file, ts_orig.replace("  it('works'", "  it." + "skip('works'"))
        r_ts_it = task("check", "-Name", "ts-it-skip")
        self.assertEqual(r_ts_it.returncode, 1, r_ts_it.stdout + r_ts_it.stderr)
        self.assertIn("TEST_SKIPPED spec/app.test.ts：新增 1 处", r_ts_it.stdout)
        self.assertNotIn("TEST_RENAMED", r_ts_it.stdout)

        # 3. TS: test.skip(, describe.skip(, xit( -> TEST_SKIPPED.
        _write_lf(
            ts_file,
            ts_orig.replace("  test('runs'", "  test." + "skip('runs'")
            .replace("  describe('nested'", "  describe." + "skip('nested'")
            .replace("    it('deep'", "    x" + "it('deep'"),
        )
        r_ts_all = task("check", "-Name", "ts-more-skip")
        self.assertEqual(r_ts_all.returncode, 1, r_ts_all.stdout + r_ts_all.stderr)
        self.assertIn("TEST_SKIPPED spec/app.test.ts：新增 3 处", r_ts_all.stdout)
        _write_lf(ts_file, ts_orig)

        # 4. Untracked test file with skip is ignored.
        untracked = wt / "tests" / "test_untracked.py"
        _write_lf(untracked, "import unittest\nclass U(unittest.TestCase):\n    @unittest." + "skip('new')\n    def test_u(self):\n        pass\n")
        r_untracked = task("check", "-Name", "untracked-skip")
        self.assertEqual(r_untracked.returncode, 0, r_untracked.stdout + r_untracked.stderr)
        untracked.unlink()

        # 5. Custom skip_pattern overrides built-in skip detection.
        crew_path = tool_dir / "crew.json"
        crew = json.loads(crew_path.read_text(encoding="utf-8"))
        crew["test_rules"]["skip_pattern"] = "^\\s*@custom_skip\\b"
        _write_lf(crew_path, json.dumps(crew, indent=2))

        _write_lf(py_file, py_orig.replace("    def test_one(self):\n", "    @unittest." + "skip('ignored')\n    def test_one(self):\n"))
        r_override_ok = task("check", "-Name", "custom-ignore")
        self.assertEqual(r_override_ok.returncode, 0, r_override_ok.stdout + r_override_ok.stderr)
        self.assertNotIn("TEST_SKIPPED", r_override_ok.stdout)

        _write_lf(py_file, py_orig.replace("    def test_one(self):\n", "    @custom_skip\n    def test_one(self):\n"))
        r_custom_hit = task("check", "-Name", "custom-hit")
        self.assertEqual(r_custom_hit.returncode, 1, r_custom_hit.stdout + r_custom_hit.stderr)
        self.assertIn("TEST_SKIPPED tests/test_py.py：新增 1 处", r_custom_hit.stdout)

        # 6. Invalid skip_pattern regex exits 2.
        crew["test_rules"]["skip_pattern"] = "[invalid("
        _write_lf(crew_path, json.dumps(crew, indent=2))
        r_bad_re = task("check", "-Name", "bad-skip-re")
        self.assertEqual(r_bad_re.returncode, 2, r_bad_re.stdout + r_bad_re.stderr)
        self.assertIn("test_rules 正则表达式无效", r_bad_re.stdout)

    def test_prompt_renamed_token_literal_and_case_insensitive_assert_pattern(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        spec_orig = (
            "describe('tokens', () => {\n"
            "  it('handles {{OLD_TOKEN}}', () => {\n"
            "    ASSERT_EQ(1, 1);\n"
            "    ASSERT_EQ('Foo', 'Foo');\n"
            "  });\n"
            "});\n"
        )
        _write_lf(repo / "spec" / "token.test.ts", spec_orig)
        _git(repo, ["add", "-A"], env)
        _git(repo, ["commit", "-m", "add token ts test"], env)

        tool_dir = base / "crew"
        init_res = _run_pwsh(
            INIT_PS1,
            [
                "-Root",
                str(tool_dir),
                "-Repo",
                str(repo),
                "-Python",
                sys.executable,
                "-TestFilePattern",
                "^spec/.*\\.test\\.ts$",
                "-TestNamePattern",
                "^\\s*it\\('([^']+)'",
                "-AssertPattern",
                "assert_eq\\(",
            ],
            base,
            env,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        self.assertEqual(_run_pwsh(TASK_PS1, ["start", "-Task", "T12", "-Root", str(tool_dir)], base, env).returncode, 0)

        wt = tool_dir / "wt" / "T12"
        task_dir = tool_dir / "tasks" / "T12"
        card = task_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nspec/*\n```"))
        spec_file = wt / "spec" / "token.test.ts"

        def task(*args: str) -> subprocess.CompletedProcess[str]:
            return _run_pwsh(TASK_PS1, [*args, "-Task", "T12", "-Root", str(tool_dir)], base, env)

        # F6: lowercase assert_pattern selects uppercase ASSERT_EQ, while trimmed content comparison stays case-sensitive.
        _write_lf(spec_file, spec_orig.replace("    ASSERT_EQ(1, 1);\n", "").replace("'Foo'", "'foo'"))
        r_case_diff = task("check", "-Name", "case-diff")
        self.assertEqual(r_case_diff.returncode, 0, r_case_diff.stdout + r_case_diff.stderr)
        self.assertIn("NOTE spec/token.test.ts 少了 2 行旧断言", r_case_diff.stdout)

        _write_lf(
            spec_file,
            spec_orig.replace("handles {{OLD_TOKEN}}", "handles {{NEW_TOKEN}}").replace("    ASSERT_EQ(1, 1);\n", ""),
        )
        r_drop_macro = task("check", "-Name", "drop-macro")
        self.assertEqual(r_drop_macro.returncode, 1, r_drop_macro.stdout + r_drop_macro.stderr)
        self.assertIn("TEST_REMOVED spec/token.test.ts：handles {{OLD_TOKEN}}（少了 1 行旧断言）", r_drop_macro.stdout)

        # F5: test names containing {{UPPER_TOKEN}} literals pass check/snapshot and prompt without triggering unknown-placeholder error.
        _write_lf(spec_file, spec_orig.replace("handles {{OLD_TOKEN}}", "handles {{NEW_TOKEN}}"))
        r_ok = task("check", "-Name", "tok-rename")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("TEST_RENAMED spec/token.test.ts：去掉 handles {{OLD_TOKEN}}；新增 handles {{NEW_TOKEN}}；旧断言 2 行都在", r_ok.stdout)
        r_snap = task("snapshot", "-Name", "s1")
        self.assertEqual(r_snap.returncode, 0, r_snap.stdout + r_snap.stderr)

        r_rev = task("prompt", "-Template", "review", "-Name", "rev-tok")
        self.assertEqual(r_rev.returncode, 0, r_rev.stdout + r_rev.stderr)
        rev_text = (task_dir / "prompts" / "rev-tok.md").read_text(encoding="utf-8")
        self.assertIn("handles {{OLD_TOKEN}}", rev_text)
        self.assertIn("handles {{NEW_TOKEN}}", rev_text)

        r_rerv = task("prompt", "-Template", "rereview", "-Name", "rerv-tok", "-Round", "2", "-Ids", "F1", "-Extra", "无补充")
        self.assertEqual(r_rerv.returncode, 0, r_rerv.stdout + r_rerv.stderr)
        rerv_text = (task_dir / "prompts" / "rerv-tok.md").read_text(encoding="utf-8")
        self.assertIn("handles {{NEW_TOKEN}}", rerv_text)

    def test_collect_and_test_writeback(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        task_dir = tool_dir / "tasks" / "T01"
        card = task_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        self.assertEqual(task("prompt", "-Template", "dev", "-Name", "r1-dev").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "agy", "-Name", "r1-dev").returncode, 0)

        # COLLECT_PENDING must not write result fields
        pending_before = (task_dir / "state.json").read_bytes()
        r_pend = task("collect", "-Name", "r1-dev")
        self.assertEqual(r_pend.returncode, 1, r_pend.stdout + r_pend.stderr)
        self.assertIn("COLLECT_PENDING r1-dev", r_pend.stdout)
        self.assertEqual((task_dir / "state.json").read_bytes(), pending_before)

        # Dev collect writes ended, seconds, outcome, check (no verdict)
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        state["orca"]["runs"]["r1-dev"]["started"] = "2099-01-01T00:00:00Z"
        _write_lf(task_dir / "state.json", json.dumps(state, indent=2))
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 1\n")
        _write_lf(orca_dir / "inbox.json", json.dumps({"ok": True, "result": {"messages": [
            {"type": "worker_done", "subject": "T01 done", "body": "改了 src/app.py", "sequence": 1,
             "created_at": "2099-01-01T00:00:42Z", "payload": json.dumps({"dispatchId": "ctx_antigravity", "outcome": "succeeded"})}
        ]}}, ensure_ascii=False))
        r_dev = task("collect", "-Name", "r1-dev")
        self.assertEqual(r_dev.returncode, 0, r_dev.stdout + r_dev.stderr)
        run_dev = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-dev"]
        self.assertEqual(run_dev["ended"], "2099-01-01T00:00:42Z")
        self.assertEqual(run_dev["seconds"], 42)
        self.assertEqual(run_dev["outcome"], "succeeded")
        self.assertEqual(run_dev["check"], "CHECK_OK")
        self.assertNotIn("verdict", run_dev)

        # Snapshot before running tests on clean last snapshot
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)

        # Failing and passing tests write state["tests"][name]
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = f'& "{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(1)"'
        _write_lf(crew_file, json.dumps(crew, indent=2))
        r_fail = task("test", "-Name", "fail1")
        self.assertEqual(r_fail.returncode, 1, r_fail.stdout + r_fail.stderr)
        t_fail = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))["tests"]["fail1"]
        self.assertIs(t_fail["passed"], False)
        self.assertIsInstance(t_fail["seconds"], int)
        self.assertEqual(t_fail["summary"], r_fail.stdout.strip())
        self.assertTrue(t_fail["ended"])

        crew["test_command"] = f'& "{sys.executable}" -c "print(\'SUITE core ran=3 failed=0 skipped=0 seconds=0.2 OK\')"'
        _write_lf(crew_file, json.dumps(crew, indent=2))
        r_pass = task("test", "-Name", "r1")
        self.assertEqual(r_pass.returncode, 0, r_pass.stdout + r_pass.stderr)
        t_pass = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))["tests"]["r1"]
        self.assertIs(t_pass["passed"], True)
        self.assertIsInstance(t_pass["seconds"], int)
        self.assertEqual(t_pass["summary"], r_pass.stdout.strip())
        self.assertTrue(t_pass["ended"])

        # Review collect writes verdict too
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)
        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        state["orca"]["runs"]["r1-review"]["started"] = "2099-01-01T01:00:00Z"
        _write_lf(task_dir / "state.json", json.dumps(state, indent=2))
        transcript = {
            "ok": True,
            "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": "2099-01-01T01:01:00Z", "blocks": [{"type": "text", "text": "**F1** bug\n\nNEEDS_CHANGES"}]}
            ]}},
        }
        _write_lf(orca_dir / "transcript.json", json.dumps(transcript, ensure_ascii=False))
        _write_lf(orca_dir / "inbox.json", json.dumps({"ok": True, "result": {"messages": [
            {"type": "worker_done", "subject": "T01 review", "body": "done", "sequence": 1,
             "created_at": "2099-01-01T01:02:05Z", "payload": json.dumps({"dispatchId": "ctx_codex", "outcome": "succeeded"})}
        ]}}, ensure_ascii=False))
        r_rev = task("collect", "-Name", "r1-review")
        self.assertEqual(r_rev.returncode, 0, r_rev.stdout + r_rev.stderr)
        run_rev = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertEqual(run_rev["ended"], "2099-01-01T01:02:05Z")
        self.assertEqual(run_rev["seconds"], 125)
        self.assertEqual(run_rev["outcome"], "succeeded")
        self.assertEqual(run_rev["verdict"], "NEEDS_CHANGES")
        self.assertEqual(run_rev["check"], "CHECK_OK")

        # Re-collecting the same name overwrites previous values (including CHECK_FAILED <count>)
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 2\n")
        transcript["result"]["transcript"]["messages"][0]["blocks"][0]["text"] = "PASS"
        _write_lf(orca_dir / "transcript.json", json.dumps(transcript, ensure_ascii=False))
        rows = [{"type": "worker_done", "subject": "recheck", "body": "done", "sequence": 2,
                 "created_at": "2099-01-01T01:05:10Z", "payload": json.dumps({"dispatchId": "ctx_codex", "outcome": "failed"})}]
        _write_lf(orca_dir / "inbox.json", json.dumps({"ok": True, "result": {"messages": rows}}, ensure_ascii=False))
        r_rev2 = task("collect", "-Name", "r1-review")
        self.assertEqual(r_rev2.returncode, 1, r_rev2.stdout + r_rev2.stderr)
        run_rev2 = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertEqual(run_rev2["ended"], "2099-01-01T01:05:10Z")
        self.assertEqual(run_rev2["seconds"], 310)
        self.assertEqual(run_rev2["outcome"], "failed")
        self.assertEqual(run_rev2["verdict"], "PASS")
        self.assertEqual(run_rev2["check"], "CHECK_FAILED 1")

        # F1: status draft review cell shows CHECK_FAILED when review readonly check fails despite PASS verdict
        r_status_fail = task("status")
        self.assertEqual(r_status_fail.returncode, 0, r_status_fail.stdout + r_status_fail.stderr)
        r1_row = next(line for line in r_status_fail.stdout.splitlines() if line.startswith("| T01 | r1 |"))
        cells_f1 = [c.strip() for c in r1_row.strip().strip("|").split("|")]
        self.assertIn("PASS", cells_f1[5])
        self.assertIn("CHECK_FAILED 1", cells_f1[5])

    def test_status_prints_facts_draft_and_is_readonly(self):
        import time

        tool_dir, orca_dir, task = self.make_orca_fixture()
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["models"] = {"agy": ["gemini-4-neon-xhigh"], "codex": ["gpt-6.2-sol"]}
        crew["test_command"] = (
            f'& "{sys.executable}" -c "print(\'SUITE alpha ran=3 failed=0 skipped=0 seconds=0.4 OK\'); '
            f'print(\'SUITE beta ran=2 failed=0 skipped=0 seconds=0.2 OK\')"'
        )
        _write_lf(crew_file, json.dumps(crew, indent=2))

        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        task_dir = tool_dir / "tasks" / "T01"
        card = task_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        self.assertEqual(task("test", "-Name", "base").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "dev", "-Name", "r1-dev").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "agy", "-Name", "r1-dev", "-Model", "gemini-4-neon-xhigh").returncode, 0)
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 42\n")
        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "done", "ok")])
        self.assertEqual(task("collect", "-Name", "r1-dev").returncode, 0)
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1").returncode, 0)

        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)
        transcript = {"ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
            {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "**F1** issue\n\nNEEDS_CHANGES"}]}
        ]}}}
        _write_lf(orca_dir / "transcript.json", json.dumps(transcript, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "summary")])
        self.assertEqual(task("collect", "-Name", "r1-review").returncode, 0)

        # Uncollected r2-fix, dot-named r3.dev + r3.test (F3), and non-r<N> dispatch
        self.assertEqual(task("dispatch", "-Runner", "agy", "-Name", "r2-fix", "-Resume", "-Model", "gemini-4-neon-xhigh", "-PromptFile", str(task_dir / "prompts" / "r1-dev.md")).returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "agy", "-Name", "r3.dev", "-Resume", "-Model", "gemini-4-neon-xhigh", "-PromptFile", str(task_dir / "prompts" / "r1-dev.md")).returncode, 0)
        self.assertEqual(task("test", "-Name", "r3.test").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "audit", "-PromptFile", str(task_dir / "prompts" / "r1-review.md")).returncode, 0)

        # F4: two untracked files in a new directory count as 2 uncommitted files
        new_dir = wt / "new_untracked_dir"
        _write_lf(new_dir / "a.py", "a = 1\n")
        _write_lf(new_dir / "b.py", "b = 2\n")
        r_untracked = task("status")
        self.assertEqual(r_untracked.returncode, 0, r_untracked.stdout + r_untracked.stderr)
        self.assertIn("工作树=在 未提交=2", r_untracked.stdout.splitlines()[0])
        shutil.rmtree(new_dir)

        # Dirty worktree file
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 43\n")

        def snapshot_tree(root: Path) -> dict[str, tuple[bytes, int]]:
            snap: dict[str, tuple[bytes, int]] = {}
            for p in sorted(root.rglob("*")):
                rel = str(p.relative_to(root))
                st = p.stat()
                snap[rel] = (p.read_bytes() if p.is_file() else b"<dir>", st.st_mtime_ns)
            return snap

        calls_before = (orca_dir / "calls.log").read_bytes()
        task_before = snapshot_tree(task_dir)
        wt_before = snapshot_tree(wt)
        time.sleep(0.05)

        r_status = task("status")
        self.assertEqual(r_status.returncode, 0, r_status.stdout + r_status.stderr)

        # Strictly read-only: no files created/modified/touched in task_dir or wt, no orca call
        self.assertEqual(snapshot_tree(task_dir), task_before)
        self.assertEqual(snapshot_tree(wt), wt_before)
        self.assertEqual((orca_dir / "calls.log").read_bytes(), calls_before)

        state = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
        lines = r_status.stdout.strip().splitlines()
        head_line = lines[0]
        self.assertIn(f"STATUS T01 base={state['base'][:7]} head={state['head'][:7]} squashed=- master=未动 工作树=在 未提交=1", head_line)

        run_lines = {line.split()[1]: line for line in lines if line.startswith("RUN ")}
        self.assertEqual(set(run_lines), {"r1-dev", "r1-review", "r2-fix", "r3.dev", "audit"})
        self.assertIn("runner=agy role=dev model=gemini-4-neon-xhigh effort=- dispatch=ctx_antigravity", run_lines["r1-dev"])
        self.assertIn(f"seconds={state['orca']['runs']['r1-dev']['seconds']}s outcome=succeeded verdict=- check=CHECK_OK logs\\r1-dev.md=在", run_lines["r1-dev"])
        self.assertNotIn("未 collect", run_lines["r1-dev"])
        self.assertIn("runner=codex role=review model=gpt-6.2-sol effort=xhigh dispatch=ctx_codex", run_lines["r1-review"])
        self.assertIn("verdict=NEEDS_CHANGES check=CHECK_OK logs\\r1-review.md=在", run_lines["r1-review"])
        self.assertNotIn("未 collect", run_lines["r1-review"])
        self.assertIn("seconds=- outcome=- verdict=- check=- logs\\r2-fix.md=不在 未 collect", run_lines["r2-fix"])
        self.assertIn("logs\\r3.dev.md=不在 未 collect", run_lines["r3.dev"])
        self.assertIn("logs\\audit.md=不在 未 collect", run_lines["audit"])

        test_lines = {line.split()[1]: line for line in lines if line.startswith("TEST ")}
        self.assertEqual(set(test_lines), {"base", "r1", "r3.test"})
        self.assertIn(f"passed=true seconds={state['tests']['r1']['seconds']}s ended={state['tests']['r1']['ended']}", test_lines["r1"])
        self.assertIn(f"ended={state['tests']['base']['ended']}", test_lines["base"])
        self.assertIn(state["tests"]["r1"]["summary"], test_lines["r1"])

        # Rounds table has 6 columns (no 对照/分诊) and preserves columns despite SUITE '|'
        table_header = _status_template_table_header()
        self.assertNotIn("对照", table_header)
        self.assertNotIn("分诊", table_header)
        self.assertIn("各轮记录：", lines)
        self.assertNotIn("各轮记录草稿：", lines)
        self.assertIn(table_header, lines)
        r1_row = next(line for line in lines if line.startswith("| T01 | r1 |"))
        cells = [c.strip() for c in r1_row.strip().strip("|").split("|")]
        self.assertEqual(len(cells), 6, r1_row)
        self.assertEqual(cells[0], "T01")
        self.assertEqual(cells[1], "r1")
        self.assertEqual(cells[2], f"`{state['snapshots'][0]['sha'][:7]}`")
        self.assertEqual(cells[3], f"gemini-4-neon-xhigh，`ctx_antigravity`，{state['orca']['runs']['r1-dev']['seconds']}")
        self.assertRegex(cells[4], r"^CHECK_OK；5/5，\d+s$")
        self.assertEqual(cells[5], f"gpt-6.2-sol xhigh，`ctx_codex`，{state['orca']['runs']['r1-review']['seconds']}：NEEDS_CHANGES")

        r2_row = next(line for line in lines if line.startswith("| T01 | r2 |"))
        cells_r2 = [c.strip() for c in r2_row.strip().strip("|").split("|")]
        self.assertEqual(len(cells_r2), 6, r2_row)
        self.assertEqual(cells_r2[2], "-")
        self.assertEqual(cells_r2[3], "gemini-4-neon-xhigh，`ctx_antigravity_f`，未 collect")
        self.assertEqual(cells_r2[4], "-")
        self.assertEqual(cells_r2[5], "-")

        idx_extra = lines.index("非 r<N> 派发：")
        extra_lines = lines[idx_extra + 1:]
        self.assertTrue(any("audit" in l and "未 collect" in l for l in extra_lines))
        self.assertFalse(any("r3.dev" in l for l in extra_lines))
        r3_row = next(line for line in lines if line.startswith("| T01 | r3 |"))
        cells_r3 = [c.strip() for c in r3_row.strip().strip("|").split("|")]
        self.assertEqual(len(cells_r3), 6, r3_row)
        self.assertEqual(cells_r3[2], "-")
        self.assertIn("未 collect", cells_r3[3])
        self.assertRegex(cells_r3[4], r"^-；5/5，\d+s$")
        self.assertEqual(cells_r3[5], "-")

        # After master moves, squash completes, and worktree is removed
        self.assertEqual(task("snapshot", "-Name", "r2").returncode, 0)
        env = _clean_env(tool_dir.parent / "home")
        self._seed_gate_passed(tool_dir, "T01", env=env, test_name="r2", review_name="r2-review")
        msg_file = task_dir / "squash.txt"
        _write_lf(msg_file, "squash T01\n")
        self.assertEqual(task("squash", "-MessageFile", str(msg_file)).returncode, 0)
        sq_sha = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))["squashed"]
        repo = tool_dir.parent / "repo"
        _write_lf(repo / "README.md", "master moved\n")
        _git(repo, ["add", "README.md"], env)
        _git(repo, ["commit", "-m", "advance master"], env)
        new_master = _git(repo, ["rev-parse", "refs/heads/master"], env)
        _git(repo, ["worktree", "remove", str(wt)], env)

        r_after = task("status")
        self.assertEqual(r_after.returncode, 0, r_after.stdout + r_after.stderr)
        first_after = r_after.stdout.splitlines()[0]
        self.assertIn(f"squashed={sq_sha[:7]} master=已动({new_master[:7]}) 工作树=不在 未提交=-", first_after)

    def test_status_legacy_state_compatibility(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        repo = base / "repo"
        tool_dir = base / "crew"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        base_sha = _git(repo, ["rev-parse", "HEAD"], env)

        # Missing state.json exits 2 like other commands
        r_missing = _run_pwsh(TASK_PS1, ["status", "-Task", "T99", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_missing.returncode, 2, r_missing.stdout + r_missing.stderr)

        # Legacy state.json with only sessions (run fallback path)
        t1_dir = tool_dir / "tasks" / "T01"
        _write_lf(t1_dir / "state.json", json.dumps({
            "task": "T01",
            "base": base_sha,
            "head": base_sha,
            "snapshots": [],
            "sessions": {"agy": "agy-legacy-1", "codex": "codex-legacy-2"},
        }))
        r_sess = _run_pwsh(TASK_PS1, ["status", "-Task", "T01", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sess.returncode, 0, r_sess.stdout + r_sess.stderr)
        self.assertIn(f"STATUS T01 base={base_sha[:7]} head={base_sha[:7]} squashed=- master=未动 工作树=不在 未提交=-", r_sess.stdout)
        self.assertIn("SESSIONS agy=agy-legacy-1 codex=codex-legacy-2", r_sess.stdout)

        # Legacy state.json with orca.runs missing new/optional fields
        t2_dir = tool_dir / "tasks" / "T02"
        _write_lf(t2_dir / "logs" / "r1-dev.md", "legacy dev report\n")
        _write_lf(t2_dir / "state.json", json.dumps({
            "task": "T02",
            "base": base_sha,
            "head": base_sha,
            "snapshots": [],
            "orca": {
                "last": {"agy": "d1", "codex": "d2"},
                "runs": {
                    "r1-dev": {"runner": "agy", "dispatch": "d1", "started": "2026-01-01T00:00:00Z"},
                    "r1-review": {"runner": "codex", "dispatch": "d2"},
                },
            },
        }))
        r_leg = _run_pwsh(TASK_PS1, ["status", "-Task", "T02", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_leg.returncode, 0, r_leg.stdout + r_leg.stderr)
        leg_lines = r_leg.stdout.splitlines()
        run_dev_line = next(l for l in leg_lines if l.startswith("RUN r1-dev "))
        self.assertIn("runner=agy role=- model=- effort=- dispatch=d1 seconds=- outcome=- verdict=- check=- logs\\r1-dev.md=在", run_dev_line)
        self.assertNotIn("未 collect", run_dev_line)
        run_rev_line = next(l for l in leg_lines if l.startswith("RUN r1-review "))
        self.assertIn("runner=codex role=- model=- effort=- dispatch=d2 seconds=- outcome=- verdict=- check=- logs\\r1-review.md=不在 未 collect", run_rev_line)
        row = next(l for l in leg_lines if l.startswith("| T02 | r1 |"))
        cells = [c.strip() for c in row.strip().strip("|").split("|")]
        self.assertEqual(cells, ["T02", "r1", "-", "-，`d1`，-", "-", "-，`d2`，未 collect：-"])

        # F3: r<N> prefix boundary (r1b -> r1, r12 -> r12, review -> non-r<N>)
        t3_dir = tool_dir / "tasks" / "T03"
        _write_lf(t3_dir / "state.json", json.dumps({
            "task": "T03",
            "base": base_sha,
            "head": base_sha,
            "snapshots": [],
            "orca": {"runs": {
                "r1b": {"runner": "agy", "role": "dev", "dispatch": "d1b"},
                "r12": {"runner": "agy", "role": "dev", "dispatch": "d12"},
                "review": {"runner": "codex", "role": "review", "dispatch": "drev"},
            }},
            "tests": {"r12.smoke": {"passed": True, "seconds": 1, "summary": "TEST_OK exit=0 wall=1s"}},
        }))
        r_pfx = _run_pwsh(TASK_PS1, ["status", "-Task", "T03", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_pfx.returncode, 0, r_pfx.stdout + r_pfx.stderr)
        pfx_lines = r_pfx.stdout.splitlines()
        self.assertTrue(any(l.startswith("| T03 | r1 |") and "`d1b`" in l for l in pfx_lines))
        self.assertTrue(any(l.startswith("| T03 | r12 |") and "`d12`" in l and "TEST_OK exit=0，1s" in l for l in pfx_lines))
        idx_non = pfx_lines.index("非 r<N> 派发：")
        self.assertTrue(any("review" in l for l in pfx_lines[idx_non + 1:]))
        self.assertFalse(any("r1b" in l or "r12" in l for l in pfx_lines[idx_non + 1:]))

    def test_tools_workflow_and_status_template_sync(self):
        tools = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8")
        self.assertRegex(tools, r"(?m)^\| `status` \|")

        wf = (REFERENCES_DIR / "workflow.md").read_text(encoding="utf-8")
        self.assertNotIn("从 `status` 的草稿抄一行", wf)
        self.assertIn("task.ps1 status -Task '<卡1>,<卡2>,...'", wf)
        self.assertIn("决定和例外", wf)
        self.assertIn("rounds.md", wf)
        self.assertIn("先跑 `task.ps1 status`", wf)
        for token in ("BASE_TESTED", "BASE_UNTESTED", "PROMPT_STALE", "GATE_REFUSED", "accept", "收尾卡", "轻量核验"):
            self.assertIn(token, wf)
        old_flow = "PASS →（合并前" + "门禁）→（有新模块或新约定时同步 AGENTS.md）"
        self.assertNotIn(old_flow, wf)
        # F1 & F4: same-snapshot redispatch reuses original prompt; escalation is not an exception retry
        self.assertIn("-Role review -Name <新名> -PromptFile <原提示词>", wf)
        self.assertNotIn("不写进 `AGENTS.md` 等规则文档", wf)
        self.assertNotIn("结论冲突、升级、额度用完", wf)
        # 「任务」表两行以 round.ps1 review 为主流程（先派审查、测试完再收集由 test_round_ 证明）
        for row_prefix in ("| 测试与审查 |", "| 测试与复审 |"):
            row = next(ln for ln in wf.splitlines() if ln.startswith(row_prefix))
            self.assertIn("round.ps1 review", row, row_prefix)
        # F3: recovery step 4 waits for same-snapshot test before collecting review
        rec_step4 = next(ln for ln in wf.splitlines() if ln.startswith("4. 对没 `collect` 的派发"))
        self.assertIn("test", rec_step4)
        # F5: AGENTS.md wrap-up card scoped to non-record part consistently in workflow.md & setup.md
        self.assertIn("`AGENTS.md` 里没声明为记录的", wf)

        orca = (REFERENCES_DIR / "orca.md").read_text(encoding="utf-8")
        self.assertIn("-PromptFile <原提示词>", orca)
        self.assertNotIn("重新生成审查提示词（`task.ps1 prompt`），用新 `-Name` 另派一次审查", orca)
        collect_line = next(ln for ln in orca.splitlines() if ln.startswith("3. **收到 `worker_done`：**"))
        self.assertIn("round.ps1 review", collect_line)

        tpl = (TEMPLATES_DIR / "status.md").read_text(encoding="utf-8")
        self.assertIn("task.ps1 status", tpl)
        self.assertNotIn("## 各轮记录", tpl)
        self.assertIn("## 决定和例外", tpl)
        self.assertNotIn("- 各卡：", tpl)
        self.assertNotIn("- Orca run：", tpl)
        self.assertIn("对照", tpl)
        self.assertIn("分诊", tpl)
        self.assertIn("`accept` 记录", tpl)
        self.assertNotIn("默认续接", wf)
        self.assertIn("开发和审查都可以主动开新会话", wf)
        self.assertIn("批内改范围（含把开发途中的新需求并入原卡", wf)
        self.assertNotIn("涨三成", tpl)

        triage = (REFERENCES_DIR / "triage.md").read_text(encoding="utf-8")
        self.assertIn("accept", triage)
        self.assertIn("返修改动以外的新发现，除非是 P0，只记录、不影响结论", triage)
        self.assertNotIn("复审要求升级" + "为深审时", triage)

        setup = (REFERENCES_DIR / "setup.md").read_text(encoding="utf-8")
        self.assertIn("记录文件：<路径或章节>，或写无", setup)
        self.assertIn("`AGENTS.md` 里没声明为记录的", setup)

        skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        gate_line = next(ln for ln in skill.splitlines() if ln.startswith("2. **质量门禁：**"))
        self.assertIn("accept", gate_line)
        self.assertIn("squash", gate_line)
        self.assertIn("开发收集和快照时必须过 `check`", gate_line)
        self.assertIn("测试和审查记录由 `squash` 核对", gate_line)
        settle_line = next(ln for ln in skill.splitlines() if ln.startswith("- **沉淀：**"))
        self.assertIn("收尾卡", settle_line)

        old_tested_phrase = "完整测试" + "已通过"
        for doc in (SKILL_DIR / "SKILL.md", *sorted(REFERENCES_DIR.rglob("*.md")), *sorted(TEMPLATES_DIR.glob("*.md"))):
            self.assertNotIn(old_tested_phrase, doc.read_text(encoding="utf-8"), str(doc))

    def test_parse_run_reads_config_and_flags_model_mismatch(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        env = _clean_env(home)

        tool_dir = base / "crew"
        cfg_path = tool_dir / "oil-delegate" / "config.json"
        cfg = {
            "schema_version": 1,
            "enabled_runners": ["antigravity", "codex"],
            "runner_models": {"antigravity": "custom-agy-v2", "codex": "custom-codex-v9"},
            "runner_efforts": {"codex": "high"},
        }
        _write_lf(cfg_path, json.dumps(cfg, indent=2))

        run_dir = tool_dir / "oil-delegate" / "runs" / "r1"
        run_dir.mkdir(parents=True)
        stderr_p = run_dir / "stderr.log"
        output_p = run_dir / "output.md"
        result_p = run_dir / "result.json"
        log_p = base / "run.log"
        exit_p = base / "run.exit"
        _write_lf(stderr_p, "")
        _write_lf(output_p, "Review complete.\nPASS\n")
        _write_lf(log_p, json.dumps({"result_path": str(result_p)}) + "\n")
        _write_lf(exit_p, "exit=0 seconds=3\n")

        def write_result(runner: str, mode: str, model: str, effort: str | None) -> None:
            _write_lf(
                result_p,
                json.dumps(
                    {
                        "status": "completed",
                        "exit_code": 0,
                        "error": None,
                        "runner": runner,
                        "mode": mode,
                        "session_id": "s1",
                        "model": model,
                        "effort": effort,
                        "output_path": str(output_p),
                        "stderr_path": str(stderr_p),
                    }
                ),
            )

        # Matching custom codex model & effort (also verify default CWD config lookup).
        write_result("codex", "read", "custom-codex-v9", "high")
        ok = _run(
            [sys.executable, "-I", "-X", "utf8", str(PARSE_RUN_PY), "--log", str(log_p), "--exit-file", str(exit_p), "--runner", "codex", "--mode", "read"],
            cwd=tool_dir,
            env=env,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(ok.stdout.strip().splitlines()[-1], "RUN_OK")

        # Mismatched model -> MODEL_MISMATCH.
        write_result("codex", "read", "gpt-6.2-sol", "high")
        bad_model = _run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(PARSE_RUN_PY),
                "--log",
                str(log_p),
                "--exit-file",
                str(exit_p),
                "--runner",
                "codex",
                "--mode",
                "read",
                "--config",
                str(cfg_path),
            ],
            cwd=base,
            env=env,
        )
        self.assertEqual(bad_model.returncode, 1, bad_model.stdout + bad_model.stderr)
        self.assertEqual(bad_model.stdout.strip().splitlines()[-1], "MODEL_MISMATCH")

        # Mismatched effort -> MODEL_MISMATCH.
        write_result("codex", "read", "custom-codex-v9", "low")
        bad_effort = _run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(PARSE_RUN_PY),
                "--log",
                str(log_p),
                "--exit-file",
                str(exit_p),
                "--runner",
                "codex",
                "--mode",
                "read",
                "--config",
                str(cfg_path),
            ],
            cwd=base,
            env=env,
        )
        self.assertEqual(bad_effort.returncode, 1, bad_effort.stdout + bad_effort.stderr)
        self.assertEqual(bad_effort.stdout.strip().splitlines()[-1], "MODEL_MISMATCH")

        # Matching agy model -> RUN_OK; mismatched agy model -> MODEL_MISMATCH.
        write_result("antigravity", "write", "custom-agy-v2", None)
        ok_agy = _run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(PARSE_RUN_PY),
                "--log",
                str(log_p),
                "--exit-file",
                str(exit_p),
                "--runner",
                "agy",
                "--mode",
                "write",
                "--config",
                str(cfg_path),
            ],
            cwd=base,
            env=env,
        )
        self.assertEqual(ok_agy.returncode, 0, ok_agy.stdout + ok_agy.stderr)
        self.assertEqual(ok_agy.stdout.strip().splitlines()[-1], "RUN_OK")

        write_result("antigravity", "write", "wrong-agy-model", None)
        bad_agy = _run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(PARSE_RUN_PY),
                "--log",
                str(log_p),
                "--exit-file",
                str(exit_p),
                "--runner",
                "agy",
                "--mode",
                "write",
                "--config",
                str(cfg_path),
            ],
            cwd=base,
            env=env,
        )
        self.assertEqual(bad_agy.returncode, 1, bad_agy.stdout + bad_agy.stderr)
        self.assertEqual(bad_agy.stdout.strip().splitlines()[-1], "MODEL_MISMATCH")

        # Missing config -> CHECK_BY_HAND
        missing_cfg = _run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(PARSE_RUN_PY),
                "--log",
                str(log_p),
                "--exit-file",
                str(exit_p),
                "--runner",
                "agy",
                "--mode",
                "write",
                "--config",
                str(base / "missing-config.json"),
            ],
            cwd=base,
            env=env,
        )
        self.assertEqual(missing_cfg.returncode, 1, missing_cfg.stdout + missing_cfg.stderr)
        self.assertEqual(missing_cfg.stdout.strip().splitlines()[-1], "CHECK_BY_HAND")

    def test_run_delegate_uses_crew_python_and_tool_home(self):
        base = self.make_temp_dir()
        home = base / "home"
        tool_dir = base / "crew"
        ws = tool_dir / "wt" / "T09"
        prompt = tool_dir / "tasks" / "T09" / "prompts" / "r1-dev.md"
        ws.mkdir(parents=True)
        _write_lf(prompt, "hello prompt")

        captured = base / "captured.json"
        dlg_py = home / ".claude" / "skills" / "oil-delegate" / "scripts" / "delegate.py"
        _write_lf(
            dlg_py,
            (
                "import json, os, sys\n"
                "from pathlib import Path\n"
                f"Path({str(captured)!r}).write_text(json.dumps({{\n"
                "  'exe': sys.executable,\n"
                "  'argv': sys.argv[1:],\n"
                "  'http_proxy': os.environ.get('HTTP_PROXY'),\n"
                "  'https_proxy': os.environ.get('HTTPS_PROXY'),\n"
                "  'hc_name': os.environ.get('OIL_DELEGATE_HC_NAME'),\n"
                "}), encoding='utf-8')\n"
                "print('{\"result_path\": \"ok\"}')\n"
            ),
        )
        _write_lf(
            tool_dir / "crew.json",
            json.dumps({"schema_version": 1, "repo": str(base), "python": sys.executable, "test_command": "echo ok"}),
        )

        env = _clean_env(home, extra={"HTTP_PROXY": "http://127.0.0.1:9999", "HTTPS_PROXY": "http://127.0.0.1:9999"})
        res = _run_pwsh(
            RUN_DELEGATE_PS1,
            ["-Runner", "agy", "-Workspace", str(ws), "-PromptFile", str(prompt), "-Mode", "write", "-Root", str(tool_dir)],
            base,
            env,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(captured.read_text(encoding="utf-8"))
        self.assertEqual(Path(data["exe"]).resolve(), Path(sys.executable).resolve())
        self.assertEqual(data["argv"][data["argv"].index("--home") + 1], str(tool_dir / "oil-delegate"))
        self.assertIsNone(data["http_proxy"])
        self.assertIsNone(data["https_proxy"])
        self.assertEqual(data["hc_name"], "T09-r1-dev-agy")

        empty_dir = base / "no_crew"
        empty_dir.mkdir()
        res_missing = _run_pwsh(
            RUN_DELEGATE_PS1,
            ["-Runner", "agy", "-Workspace", str(ws), "-PromptFile", str(prompt), "-Root", str(empty_dir)],
            base,
            env,
        )
        self.assertEqual(res_missing.returncode, 2)
        self.assertIn("crew.json", res_missing.stderr)

    def test_scripts_and_docs_encoding_and_no_forbidden_refs(self):
        skill_md = SKILL_DIR / "SKILL.md"
        self.assertTrue(skill_md.is_file(), f"missing {skill_md}")
        ref_docs = sorted(REFERENCES_DIR.rglob("*.md"))
        self.assertTrue(ref_docs, f"no markdown files found under {REFERENCES_DIR}")
        checked = [
            *SCRIPTS_DIR.glob("*"),
            *TEMPLATES_DIR.glob("*.md"),
            skill_md,
            *ref_docs,
        ]
        for path in checked:
            if not path.is_file():
                continue
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path}")
            text = raw.decode("utf-8")
            self.assertNotIn("AgnetWorkbench", text, f"AgnetWorkbench hardcoded in {path}")
            self.assertNotIn("Python311", text, f"D:\\Python311 hardcoded in {path}")
            self.assertNotIn("oil-test.ps1", text, f"oil-test.ps1 hardcoded in {path}")
            self.assertNotIn("herdr", text.lower(), f"Herdr referenced in {path}")
            # Allow only OIL_DELEGATE_HC_NAME in run-delegate.ps1
            stripped = text.replace("OIL_DELEGATE_HC_NAME", "")
            self.assertNotRegex(stripped, r"\bhc\b", f"hc referenced in {path}")

    def test_check_scope_gates_master_head_branch_deleted_bom_and_crlf(self):
        tool_dir, _, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        card = tool_dir / "tasks" / "T01" / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        app = wt / "src" / "app.py"
        app_orig = app.read_bytes()
        base_sha = _git(wt, ["rev-parse", "HEAD"], env)

        # CRLF only -> NOTE CRLF, CHECK_OK (exit 0)
        app.write_bytes(b"def ok():\r\n    return True\r\n")
        r_crlf = task("check", "-Name", "crlf-only")
        self.assertEqual(r_crlf.returncode, 0, r_crlf.stdout + r_crlf.stderr)
        self.assertIn("CHECK_OK", r_crlf.stdout)
        self.assertIn("NOTE CRLF src/app.py", r_crlf.stdout)
        self.assertNotIn("BOM ", r_crlf.stdout)

        # BOM -> CHECK_FAILED 1, BOM <file>
        app.write_bytes(b"\xef\xbb\xbf" + app_orig)
        r_bom = task("check", "-Name", "bom-fail")
        self.assertEqual(r_bom.returncode, 1, r_bom.stdout + r_bom.stderr)
        self.assertIn("CHECK_FAILED 1", r_bom.stdout)
        self.assertIn("BOM src/app.py", r_bom.stdout)
        self.assertNotIn("NOTE CRLF", r_bom.stdout)

        # DELETED -> CHECK_FAILED 1, DELETED <file>
        app.unlink()
        r_del = task("check", "-Name", "deleted-fail")
        self.assertEqual(r_del.returncode, 1, r_del.stdout + r_del.stderr)
        self.assertIn("CHECK_FAILED 1", r_del.stdout)
        self.assertIn("DELETED src/app.py", r_del.stdout)
        app.write_bytes(app_orig)

        # WRONG_BRANCH (still on base_sha) -> CHECK_FAILED 1, WRONG_BRANCH
        _git(wt, ["checkout", "-b", "wrong-branch"], env)
        r_branch = task("check", "-Name", "branch-fail")
        self.assertEqual(r_branch.returncode, 1, r_branch.stdout + r_branch.stderr)
        self.assertIn("CHECK_FAILED 1", r_branch.stdout)
        self.assertIn("WRONG_BRANCH 当前是 wrong-branch，应当是 agent/T01", r_branch.stdout)
        _git(wt, ["checkout", "agent/T01"], env)

        # HEAD_MOVED (still on agent/T01, clean worktree) -> CHECK_FAILED 1, HEAD_MOVED
        _write_lf(app, "def ok():\n    return False\n")
        _git(wt, ["commit", "-am", "move head"], env)
        r_head = task("check", "-Name", "head-fail")
        self.assertEqual(r_head.returncode, 1, r_head.stdout + r_head.stderr)
        self.assertIn("CHECK_FAILED 1", r_head.stdout)
        self.assertIn("HEAD_MOVED HEAD 是 ", r_head.stdout)
        _git(wt, ["reset", "--hard", base_sha], env)

        # MASTER_MOVED -> CHECK_FAILED 1, MASTER_MOVED
        _write_lf(repo / "README.md", "master moved\n")
        _git(repo, ["add", "README.md"], env)
        _git(repo, ["commit", "-m", "move master"], env)
        r_master = task("check", "-Name", "master-fail")
        self.assertEqual(r_master.returncode, 1, r_master.stdout + r_master.stderr)
        self.assertIn("CHECK_FAILED 1", r_master.stdout)
        self.assertIn("MASTER_MOVED master 现在是 ", r_master.stdout)

    def test_orca_collect_failures_and_codex_pagination(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        self.assertEqual(task("start", task_id="T01").returncode, 0)
        t1_dir = tool_dir / "tasks" / "T01"
        card1 = t1_dir / "card.md"
        _write_lf(card1, card1.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        prompt = tool_dir / "prompt.md"
        _write_lf(prompt, "任务提示\n")

        # 1. No worker_done yet (only escalation for this dispatch + worker_done for another) -> COLLECT_PENDING, state untouched
        self.assertEqual(task("dispatch", "-Runner", "agy", "-Name", "r1-dev", "-PromptFile", str(prompt), task_id="T01").returncode, 0)
        state_before = (t1_dir / "state.json").read_bytes()
        _write_inbox(orca_dir, [("worker_done", "ctx_other", "other", "PASS"), ("escalation", "ctx_antigravity", "卡住了", "缺字段")])
        r_pend = task("collect", "-Name", "r1-dev", task_id="T01")
        self.assertEqual(r_pend.returncode, 1, r_pend.stdout + r_pend.stderr)
        self.assertIn("COLLECT_PENDING r1-dev dispatch=ctx_antigravity 还没有 worker_done", r_pend.stdout)
        self.assertIn("收到 escalation", r_pend.stdout)
        self.assertEqual((t1_dir / "state.json").read_bytes(), state_before)
        self.assertFalse((t1_dir / "logs" / "r1-dev.md").exists())

        # 2. Clean worktree with non-succeeded outcome -> WORKER_OUTCOME, COLLECT_FAILED
        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "T01 failed", "没有改动，执行失败")], outcome="failed")
        r_out = task("collect", "-Name", "r1-dev", task_id="T01")
        self.assertEqual(r_out.returncode, 1, r_out.stdout + r_out.stderr)
        self.assertIn("COLLECT_FAILED r1-dev agy dispatch=ctx_antigravity outcome=failed", r_out.stdout)
        self.assertIn("WORKER_OUTCOME failed", r_out.stdout)
        self.assertIn("CHECK_OK r1-dev", r_out.stdout)
        self.assertEqual(json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-dev"]["outcome"], "failed")

        # 3. Codex review: 2-page transcript via --cursor takes the final assistant report on page 2
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T01").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review", task_id="T01").returncode, 0)
        t_page = _now_ms(10)
        page1 = {
            "ok": True,
            "result": {"transcript": {"nextCursor": "p2", "messages": [
                {"role": "assistant", "timestamp": t_page + 10, "blocks": [{"type": "text", "text": "第一页早期过程输出"}]},
            ]}},
        }
        page2 = {
            "ok": True,
            "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_page + 20, "blocks": [{"type": "text", "text": "第二页最终审查报告\n\nPASS"}]},
            ]}},
        }
        _write_lf(orca_dir / "transcript.json", json.dumps(page1, ensure_ascii=False))
        _write_lf(orca_dir / "transcript.p2.json", json.dumps(page2, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "T01 审查", "ok")])
        calls_before = len((orca_dir / "calls.log").read_text(encoding="utf-8").splitlines())
        r_page = task("collect", "-Name", "r1-review", task_id="T01")
        self.assertEqual(r_page.returncode, 0, r_page.stdout + r_page.stderr)
        self.assertIn("COLLECT_OK r1-review codex", r_page.stdout)
        self.assertIn("review=PASS", r_page.stdout)
        report_page = (t1_dir / "logs" / "r1-review.md").read_text(encoding="utf-8").strip()
        self.assertEqual(report_page, "第二页最终审查报告\n\nPASS")
        self.assertNotIn("第一页早期过程输出", report_page)
        new_calls = (orca_dir / "calls.log").read_text(encoding="utf-8").splitlines()[calls_before:]
        self.assertTrue(any("--cursor p2" in c for c in new_calls), new_calls)

        # 4. Review report missing PASS/NEEDS_CHANGES on last line -> REVIEW_VERDICT_MISSING, COLLECT_FAILED, clears stale verdict
        no_verdict = {
            "ok": True,
            "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_page + 30, "blocks": [{"type": "text", "text": "已核对 diff。\nPASS\n不过最后一行只是普通说明，并非结论。"}]},
            ]}},
        }
        _write_lf(orca_dir / "transcript.json", json.dumps(no_verdict, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "T01 审查", "短")])
        r_miss = task("collect", "-Name", "r1-review", task_id="T01")
        self.assertEqual(r_miss.returncode, 1, r_miss.stdout + r_miss.stderr)
        self.assertIn("COLLECT_FAILED r1-review codex", r_miss.stdout)
        self.assertIn("REVIEW_VERDICT_MISSING", r_miss.stdout)
        self.assertIn("CHECK_OK r1-review", r_miss.stdout)
        self.assertNotIn("verdict", json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"])

        # 5. Empty codex transcript -> falls back to worker_done body
        _write_lf(orca_dir / "transcript.json", json.dumps({"ok": True, "result": {"transcript": {"nextCursor": None, "messages": []}}}))
        fallback_body = "**F1** transcript 为空时的完整正文\n\nNEEDS_CHANGES"
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "T01 审查", fallback_body)])
        r_empty = task("collect", "-Name", "r1-review", task_id="T01")
        self.assertEqual(r_empty.returncode, 0, r_empty.stdout + r_empty.stderr)
        self.assertIn("COLLECT_OK r1-review codex", r_empty.stdout)
        self.assertIn("review=NEEDS_CHANGES", r_empty.stdout)
        self.assertIn("NOTE transcript 里没有正文，存的是 worker_done 的正文", r_empty.stdout)
        self.assertEqual((t1_dir / "logs" / "r1-review.md").read_text(encoding="utf-8").strip(), fallback_body)

        # 6. Codex as dev, cross-task resumed, leading Git root points to old worktree -> WRONG_GIT_ROOT
        self.assertEqual(task("start", task_id="T02").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Role", "dev", "-Name", "d1", "-PromptFile", str(prompt), task_id="T02").returncode, 0)
        self.assertEqual(task("start", task_id="T03").returncode, 0)
        card3 = tool_dir / "tasks" / "T03" / "card.md"
        _write_lf(card3, card3.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Role", "dev", "-Name", "r1-dev", "-ResumeFrom", "T02", "-PromptFile", str(prompt), task_id="T03").returncode, 0)
        old_wt = tool_dir / "wt" / "T02"
        new_wt = tool_dir / "wt" / "T03"
        codex_report = f"{old_wt}\n改了 src/app.py，自测全部通过，没有遗留问题。"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True,
            "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": codex_report}]},
            ]}},
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex_f", "T03 done", f"{new_wt}\n摘要")])
        r_wrong_root = task("collect", "-Name", "r1-dev", task_id="T03")
        self.assertEqual(r_wrong_root.returncode, 1, r_wrong_root.stdout + r_wrong_root.stderr)
        self.assertIn("COLLECT_FAILED r1-dev codex", r_wrong_root.stdout)
        self.assertIn("WRONG_GIT_ROOT", r_wrong_root.stdout)
        self.assertIn("CHECK_OK r1-dev", r_wrong_root.stdout)
        self.assertNotIn("OLD_WORKTREE_CHANGED", r_wrong_root.stdout)

    def test_orca_collect_conflict_truncation_source_changed_and_f13(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = f'& "{sys.executable}" -c "print(\'ok\')"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        _write_lf(wt / "src" / "app.py", "def ok():\n    return 88\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        self._seed_gate_passed(tool_dir, "T01", env=env, test_name="r1", seed_review=False)
        head_sha = _git(wt, ["rev-parse", "HEAD"], env)
        rev_prompt = t1_dir / "prompts" / "r1-review.md"
        _write_lf(rev_prompt, f"审查 {head_sha}\n")
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)

        msg = t1_dir / "sq.txt"
        _write_lf(msg, "T01: collect closure\n")
        t_msg = _now_ms(10)
        logs_dir = t1_dir / "logs"
        seq_file = orca_dir / "worker-read-seq.json"
        idx_file = orca_dir / "worker-read-idx.txt"

        def write_read_seq(steps: list[tuple[int, dict]]) -> None:
            idx_file.unlink(missing_ok=True)
            payload = [{"code": c, "raw": json.dumps(body, ensure_ascii=False)} for c, body in steps]
            _write_lf(seq_file, json.dumps(payload, ensure_ascii=False))

        # 1. source_changed twice after reading page 1 -> errors out, no infinite retry, state not written
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")])
        write_read_seq([
            (0, {"ok": True, "result": {"transcript": {"nextCursor": "p2", "messages": [
                {"role": "assistant", "timestamp": t_msg + 10, "blocks": [{"type": "text", "text": "旧分页"}]}
            ]}}}),
            (1, {"ok": False, "error": {"code": "source_changed", "message": "changed 1"}}),
            (1, {"ok": False, "error": {"code": "source_changed", "message": "changed 2"}}),
        ])
        calls_before = len((orca_dir / "calls.log").read_text(encoding="utf-8").splitlines())
        r_sc2 = task("collect", "-Name", "r1-review")
        self.assertEqual(r_sc2.returncode, 2, r_sc2.stdout + r_sc2.stderr)
        self.assertIn("读不了 transcript：source_changed", r_sc2.stdout)
        self.assertFalse((logs_dir / "r1-review.md").exists())
        sc2_state = json.loads(state_path.read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertNotIn("collected_ok", sc2_state)
        self.assertNotIn("verdict", sc2_state)
        self.assertNotIn("ended", sc2_state)
        sc2_calls = [ln for ln in (orca_dir / "calls.log").read_text(encoding="utf-8").splitlines()[calls_before:]
                     if "worker-read" in ln]
        self.assertEqual(len(sc2_calls), 3, sc2_calls)

        # 2. source_changed after reading page 1, fresh 2-page retry succeeds without old cursor or concatenated pages
        write_read_seq([
            (0, {"ok": True, "result": {"transcript": {"nextCursor": "p2", "messages": [
                {"role": "assistant", "timestamp": t_msg + 9000, "blocks": [{"type": "text", "text": "旧第一页残留\n\nNEEDS_CHANGES"}]}
            ]}}}),
            (1, {"ok": False, "error": {"code": "source_changed", "message": "changed once"}}),
            (0, {"ok": True, "result": {"transcript": {"nextCursor": "p2_new", "messages": [
                {"role": "assistant", "timestamp": t_msg + 10, "blocks": [{"type": "text", "text": "重读第一页过程输出"}]}
            ]}}}),
            (0, {"ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_msg + 20, "blocks": [{"type": "text", "text": "重读第二页完整\n\nPASS"}]}
            ]}}}),
        ])
        calls_before = len((orca_dir / "calls.log").read_text(encoding="utf-8").splitlines())
        r_sc1 = task("collect", "-Name", "r1-review")
        self.assertEqual(r_sc1.returncode, 0, r_sc1.stdout + r_sc1.stderr)
        self.assertIn("COLLECT_OK r1-review codex", r_sc1.stdout)
        self.assertIn("review=PASS", r_sc1.stdout)
        report_sc1 = (logs_dir / "r1-review.md").read_text(encoding="utf-8").strip()
        self.assertEqual(report_sc1, "重读第二页完整\n\nPASS")
        self.assertNotIn("旧第一页残留", report_sc1)
        self.assertNotIn("重读第一页过程输出", report_sc1)
        sc1_calls = [ln for ln in (orca_dir / "calls.log").read_text(encoding="utf-8").splitlines()[calls_before:]
                     if "worker-read" in ln]
        self.assertEqual(len(sc1_calls), 4, sc1_calls)
        self.assertNotIn("--cursor", sc1_calls[0])
        self.assertIn("--cursor p2", sc1_calls[1])
        self.assertNotIn("--cursor", sc1_calls[2])
        self.assertIn("--cursor p2_new", sc1_calls[3])
        seq_file.unlink(missing_ok=True)
        idx_file.unlink(missing_ok=True)

        # 3. F12 conflict in both directions (all other gate conditions pass -> squash refuses naming r1-review)
        tr_file = logs_dir / "r1-review.transcript.md"
        wd_file = logs_dir / "r1-review.worker_done.md"
        for idx_conf, (tr_text, wd_text, tr_v, wd_v) in enumerate((
            ("详细检查没有问题，结论如下：\n\nPASS", "阻塞问题\n\nNEEDS_CHANGES", "PASS", "NEEDS_CHANGES"),
            ("发现问题\n\nNEEDS_CHANGES", ("很长的总结说明，比上面那段长得多\n" * 4) + "\nPASS", "NEEDS_CHANGES", "PASS"),
        )):
            with self.subTest(conflict=(tr_v, wd_v)):
                _write_lf(orca_dir / "transcript.json", json.dumps({
                    "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                        {"role": "assistant", "timestamp": t_msg + 30, "blocks": [{"type": "text", "text": tr_text}]}
                    ]}}
                }, ensure_ascii=False))
                _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", wd_text)])
                r_conf = task("collect", "-Name", "r1-review")
                self.assertEqual(r_conf.returncode, 1, r_conf.stdout + r_conf.stderr)
                self.assertIn("COLLECT_FAILED r1-review codex", r_conf.stdout)
                self.assertIn("REVIEW_VERDICT_CONFLICT", r_conf.stdout)
                self.assertIn(f"transcript={tr_v}", r_conf.stdout)
                self.assertIn(f"worker_done={wd_v}", r_conf.stdout)
                self.assertIn(str(tr_file), r_conf.stdout)
                self.assertIn(str(wd_file), r_conf.stdout)
                self.assertEqual(tr_file.read_text(encoding="utf-8").strip(), tr_text.strip())
                self.assertEqual(wd_file.read_text(encoding="utf-8").strip(), wd_text.strip())
                self.assertFalse((logs_dir / "r1-review.md").exists())
                st_conf = json.loads(state_path.read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
                self.assertIs(st_conf["collected_ok"], False)
                self.assertNotIn("verdict", st_conf)

                if idx_conf == 0:
                    r_sq_conf = task("squash", "-MessageFile", str(msg))
                    self.assertEqual(r_sq_conf.returncode, 1, r_sq_conf.stdout + r_sq_conf.stderr)
                    self.assertEqual(
                        [ln for ln in r_sq_conf.stdout.splitlines() if ln.startswith("GATE_REFUSED ")],
                        ["GATE_REFUSED 最后一次审查 r1-review 收集未成功（outcome=succeeded check=CHECK_OK）"],
                    )
                    self.assertEqual(_git(repo, ["branch", "--list", "agent/T01-wip"], env), "")

        # 4. Same verdict on both -> keeps longer one and preserves existing output
        longer_tr = "很长的 transcript 审查正文\n详情如下\n\nPASS"
        shorter_wd = "简短 PASS\nPASS"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_msg + 40, "blocks": [{"type": "text", "text": longer_tr}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", shorter_wd)])
        r_same_tr = task("collect", "-Name", "r1-review")
        self.assertEqual(r_same_tr.returncode, 0, r_same_tr.stdout + r_same_tr.stderr)
        self.assertIn("review=PASS", r_same_tr.stdout)
        self.assertNotIn("NOTE", r_same_tr.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), longer_tr)

        shorter_tr = "PASS"
        longer_wd = "worker_done 正文更长且同样是 PASS\n\nPASS"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_msg + 40, "blocks": [{"type": "text", "text": shorter_tr}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", longer_wd)])
        r_same_wd = task("collect", "-Name", "r1-review")
        self.assertEqual(r_same_wd.returncode, 0, r_same_wd.stdout + r_same_wd.stderr)
        self.assertIn("review=PASS", r_same_wd.stdout)
        self.assertIn("NOTE worker_done 正文比 transcript 最后一段长，存的是 worker_done 的正文", r_same_wd.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), longer_wd)

        mixed_tr = "详细评审通过\n\nPASS"
        lower_wd = "pass"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_msg + 45, "blocks": [{"type": "text", "text": mixed_tr}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", lower_wd)])
        r_same_case = task("collect", "-Name", "r1-review")
        self.assertEqual(r_same_case.returncode, 0, r_same_case.stdout + r_same_case.stderr)
        self.assertIn("review=PASS", r_same_case.stdout)
        self.assertNotIn("REVIEW_VERDICT_CONFLICT", r_same_case.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), mixed_tr)

        # 5. Only one side has a valid verdict (both directions) -> picks the one with verdict even if shorter
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_msg + 50, "blocks": [{"type": "text", "text": "简短结论\nPASS"}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "这是一段比 transcript 长得多的摘要说明，但结尾没有任何审查结论。")])
        r_only_tr = task("collect", "-Name", "r1-review")
        self.assertEqual(r_only_tr.returncode, 0, r_only_tr.stdout + r_only_tr.stderr)
        self.assertIn("review=PASS", r_only_tr.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), "简短结论\nPASS")

        long_no_verdict_tr = "这是一段很长的审查草稿，展开讲了很多细节，但末尾没有写结论行。"
        short_verdict_wd = "最终结论\nNEEDS_CHANGES"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": t_msg + 55, "blocks": [{"type": "text", "text": long_no_verdict_tr}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", short_verdict_wd)])
        r_only_wd = task("collect", "-Name", "r1-review")
        self.assertEqual(r_only_wd.returncode, 0, r_only_wd.stdout + r_only_wd.stderr)
        self.assertIn("review=NEEDS_CHANGES", r_only_wd.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), short_verdict_wd)

        # 6. Truncated transcript block: selected block ends with … (truncated) -> uses worker_done + NOTE;
        #    if worker_done also lacks verdict -> REVIEW_VERDICT_MISSING + NOTE pointing to codex session log;
        #    if page warnings exist & earlier block truncated but selected block complete -> uses selected block.
        clipped_text = ("过长的内容被截断...\n" * 6) + "… (truncated)"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True,
            "result": {
                "warnings": ["Oversized transcript text was clipped."],
                "transcript": {"nextCursor": None, "messages": [
                    {"role": "assistant", "timestamp": t_msg + 60, "blocks": [{"type": "text", "text": clipped_text}]}
                ]},
            },
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "完整审查意见\nNEEDS_CHANGES")])
        r_trunc_ok = task("collect", "-Name", "r1-review")
        self.assertEqual(r_trunc_ok.returncode, 0, r_trunc_ok.stdout + r_trunc_ok.stderr)
        self.assertIn("review=NEEDS_CHANGES", r_trunc_ok.stdout)
        self.assertTrue(any(ln.startswith("NOTE ") and "截断" in ln for ln in r_trunc_ok.stdout.splitlines()), r_trunc_ok.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), "完整审查意见\nNEEDS_CHANGES")

        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True,
            "result": {
                "warnings": ["Oversized transcript text was clipped."],
                "transcript": {"nextCursor": None, "messages": [
                    {"role": "assistant", "timestamp": t_msg + 65, "blocks": [{"type": "text", "text": clipped_text + "\n"}]}
                ]},
            },
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "摘要")])
        r_trunc_miss = task("collect", "-Name", "r1-review")
        self.assertEqual(r_trunc_miss.returncode, 1, r_trunc_miss.stdout + r_trunc_miss.stderr)
        self.assertIn("REVIEW_VERDICT_MISSING", r_trunc_miss.stdout)
        self.assertTrue(
            any(ln.startswith("NOTE ") and "截断" in ln and "rollout-*.jsonl" in ln for ln in r_trunc_miss.stdout.splitlines()),
            r_trunc_miss.stdout,
        )
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), "摘要")

        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True,
            "result": {
                "warnings": ["Oversized transcript text was clipped."],
                "transcript": {"nextCursor": None, "messages": [
                    {"role": "assistant", "timestamp": t_msg + 70, "blocks": [{"type": "text", "text": clipped_text}]},
                    {"role": "assistant", "timestamp": t_msg + 75, "blocks": [{"type": "text", "text": "完整最终审查\n\nPASS"}]},
                ]},
            },
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "摘要")])
        r_warn_ok = task("collect", "-Name", "r1-review")
        self.assertEqual(r_warn_ok.returncode, 0, r_warn_ok.stdout + r_warn_ok.stderr)
        self.assertIn("review=PASS", r_warn_ok.stdout)
        self.assertNotIn("截断", r_warn_ok.stdout)
        self.assertEqual((logs_dir / "r1-review.md").read_text(encoding="utf-8").strip(), "完整最终审查\n\nPASS")

        # Dev role keeps taking the longer text even if transcript ends with … (truncated)
        st_dev = json.loads(state_path.read_text(encoding="utf-8"))
        dev_base = dict(st_dev["orca"]["runs"]["r1-review"])
        dev_base.pop("verdict", None)
        dev_base["role"] = "dev"
        dev_base["dispatch"] = "ctx_codex_dev"
        dev_base["started"] = "2020-01-01T00:00:00Z"
        st_dev["orca"]["runs"]["r1-dev-codex"] = dev_base
        _write_lf(state_path, json.dumps(st_dev, ensure_ascii=False, indent=2) + "\n")
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": clipped_text}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex_dev", "dev", "短摘要")])
        r_dev_trunc = task("collect", "-Name", "r1-dev-codex")
        self.assertEqual(r_dev_trunc.returncode, 0, r_dev_trunc.stdout + r_dev_trunc.stderr)
        self.assertNotIn("截断", r_dev_trunc.stdout)
        self.assertEqual((logs_dir / "r1-dev-codex.md").read_text(encoding="utf-8").strip(), clipped_text)

        # 7. F13: Orca review earlier, run review later on the same tree -> gate uses the later run record
        st_f13 = json.loads(state_path.read_text(encoding="utf-8"))
        orca_rev = st_f13["orca"]["runs"]["r1-review"]
        orca_dt = datetime.fromisoformat(orca_rev["started"].replace("Z", "+00:00"))
        later_dt = (orca_dt + timedelta(seconds=10)).isoformat()
        run_rev_base = {
            "runner": "codex",
            "role": "review",
            "head": orca_rev["head"],
            "tree": orca_rev["tree"],
            "started": later_dt,
            "ended": later_dt,
            "seconds": 3,
            "collected_ok": True,
            "check": "CHECK_OK",
        }
        st_f13["orca"]["runs"]["r1-review"]["verdict"] = "PASS"
        st_f13["runs"] = {"r2-run-review": dict(run_rev_base, verdict="NEEDS_CHANGES")}
        _write_lf(state_path, json.dumps(st_f13, ensure_ascii=False, indent=2) + "\n")
        r_sq_f13_nc = task("squash", "-MessageFile", str(msg))
        self.assertEqual(r_sq_f13_nc.returncode, 1, r_sq_f13_nc.stdout + r_sq_f13_nc.stderr)
        self.assertEqual(
            [ln for ln in r_sq_f13_nc.stdout.splitlines() if ln.startswith("GATE_REFUSED ")],
            ["GATE_REFUSED 最后一次审查 r2-run-review 结论为 NEEDS_CHANGES（需要 PASS 或主控 accept）"],
        )

        st_f13["orca"]["runs"]["r1-review"]["verdict"] = "NEEDS_CHANGES"
        st_f13["runs"]["r2-run-review"]["verdict"] = "PASS"
        _write_lf(state_path, json.dumps(st_f13, ensure_ascii=False, indent=2) + "\n")
        r_sq_f13_ok = task("squash", "-MessageFile", str(msg))
        self.assertEqual(r_sq_f13_ok.returncode, 0, r_sq_f13_ok.stdout + r_sq_f13_ok.stderr)
        self.assertIn("GATE_OK r2-run-review PASS", r_sq_f13_ok.stdout)

    def test_docs_cross_check_commands_and_status_header(self):
        task_src = TASK_PS1.read_text(encoding="utf-8")
        m = re.search(r"\[ValidateSet\(([^)]+)\)\]\[string\]\$Command\b", task_src)
        self.assertIsNotNone(m, "Command ValidateSet not found in task.ps1")
        validate_cmds = re.findall(r"'([^']+)'", m.group(1))
        self.assertGreaterEqual(len(validate_cmds), 10)

        tools_lines = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8").splitlines()
        start_idx = next(i for i, ln in enumerate(tools_lines) if ln.strip() == "| 命令 | 做什么 |")
        self.assertTrue(tools_lines[start_idx + 1].startswith("|---"))
        table_cmds = []
        for ln in tools_lines[start_idx + 2:]:
            if not ln.startswith("|"):
                break
            cell = ln.split("|")[1].strip()
            cmd_match = re.fullmatch(r"`([^`]+)`", cell)
            self.assertIsNotNone(cmd_match, f"unexpected command cell format: {ln}")
            table_cmds.append(cmd_match.group(1))
        self.assertEqual(len(table_cmds), len(set(table_cmds)))
        self.assertEqual(set(validate_cmds), set(table_cmds))

    def test_docs_cross_template_paths_exist(self):
        skills_dir = SKILL_DIR.parent
        docs = [SKILL_DIR / "SKILL.md", *sorted(REFERENCES_DIR.rglob("*.md"))]
        found = 0
        for doc in docs:
            text = doc.read_text(encoding="utf-8")
            for m in re.finditer(r"`((?:oil-[a-z-]+[\\/])?templates[\\/][\w.-]+\.md)`", text):
                path = m.group(1).replace("\\", "/")
                target = skills_dir / path if path.startswith("oil-") else SKILL_DIR / path
                self.assertTrue(target.is_file(), f"{doc.name} 提到的模板 {m.group(1)} 不存在：{target}")
                found += 1
        self.assertGreaterEqual(found, 4)
        # templates.md 的「全部模板」表每个模板一行；表里的模板要能在某个技能的 templates\ 下找到，且只在一处
        names = []
        in_table = False
        for ln in (REFERENCES_DIR / "templates.md").read_text(encoding="utf-8").splitlines():
            if ln.strip() == "| 模板 | 用途 | 阶段 |":
                in_table = True
                continue
            if not in_table:
                continue
            if not ln.startswith("|"):
                break
            cell = ln.split("|")[1].strip()
            if set(cell) == {"-"}:
                continue
            table_match = re.fullmatch(r"`([\w.-]+\.md)`", cell)
            self.assertIsNotNone(table_match, f"templates.md 的模板表每行第一列只写模板名：{ln}")
            names.append(table_match.group(1))
        # 每个模板只占一行，不能靠重复行凑数
        self.assertEqual(len(names), len(set(names)), f"templates.md 的模板表有重复行：{names}")
        names = set(names)
        self.assertGreaterEqual(len(names), 7)
        for name in sorted(names):
            hits = list(skills_dir.glob(f"oil-*/templates/{name}"))
            self.assertEqual(len(hits), 1, f"模板 {name} 应只在一个技能的 templates 下，实际：{hits}")
        # 表里覆盖本技能的模板和表里点名的两个兄弟技能模板：新增或移走的模板都要在这一处体现
        expected = {p.name for p in TEMPLATES_DIR.glob("*.md")} | {"critique.md", "arch-review.md"}
        self.assertEqual(names, expected)
        # 两个移走的模板不再留在 oil-crew 里
        self.assertFalse((TEMPLATES_DIR / "arch-review.md").exists())
        self.assertFalse((TEMPLATES_DIR / "critique.md").exists())
        self.assertTrue((skills_dir / "oil-code-review" / "templates" / "arch-review.md").is_file())
        self.assertTrue((skills_dir / "oil-plan" / "templates" / "critique.md").is_file())
        self.assertTrue((skills_dir / "oil-code-review" / "references" / "standard.md").is_file())

    def test_docs_cross_review_standard_single_source(self):
        skills = SKILL_DIR.parent
        standard = skills / "oil-code-review" / "references" / "standard.md"
        standard_text = standard.read_text(encoding="utf-8")
        self.assertIn("P0–P3 是唯一的级别体系", standard_text)
        self.assertIn("会破坏数据或用户环境、改了冻结的接口、越界修改", standard_text)
        self.assertIn("P2、P3 合计最多 8 条（默认值，编排者可以改）", standard_text)

        # 定级只在标准里写一份：分诊和 oil-code-review 都指向它，不复制级别定义
        triage_text = (REFERENCES_DIR / "triage.md").read_text(encoding="utf-8")
        self.assertIn("`oil-code-review\\references\\standard.md`", triage_text)
        self.assertNotIn("会破坏数据或用户环境", triage_text)
        for rel in ("SKILL.md", "references/review-playbook.md"):
            text = (skills / "oil-code-review" / rel).read_text(encoding="utf-8")
            self.assertIn("standard.md", text, rel)
            self.assertNotIn("会破坏数据或用户环境", text, rel)

        # 现行规则和模板里没有旧的分级标签，不写死平台，不再声称已提供专业规则
        docs = [SKILL_DIR / "SKILL.md", *sorted(REFERENCES_DIR.glob("*.md")), *sorted(TEMPLATES_DIR.glob("*.md"))]
        docs += [skills / "oil-code-review" / "SKILL.md"]
        docs += sorted((skills / "oil-code-review" / "references").glob("*.md"))
        docs += sorted((skills / "oil-code-review" / "templates").glob("*.md"))
        for doc in docs:
            text = doc.read_text(encoding="utf-8")
            legacy = ("Must" + " Fix", "Should" + " Fix", "只看" + " Windows", "提示词已提供本任务所需的专业规则")
            for word in legacy:
                self.assertNotIn(word, text, f"{doc} 里还有 {word}")

        # 首审、复审模板不再自称分级以本提示词为准；两个手工模板的声明写明规则来源
        for name in ("dev", "fix", "review", "rereview"):
            self.assertNotIn("分级和报告格式以本提示词为准", (TEMPLATES_DIR / f"{name}.md").read_text(encoding="utf-8"))
        for rel in ("oil-code-review/templates/arch-review.md", "oil-plan/templates/critique.md"):
            self.assertIn("规则以本提示词写明的来源为准", (skills / rel).read_text(encoding="utf-8"), rel)

        # 单独深审没有方案和任务卡时，逐条核对按用户给的验收项，再没有就标不适用
        playbook = (skills / "oil-code-review" / "references" / "review-playbook.md").read_text(encoding="utf-8")
        self.assertIn("行为、验收和约定的证据：", playbook)
        self.assertIn("无契约，逐条核对不适用", playbook)

        # 第 5 个方面保留原有的独立判断点
        for point in ("升级中途失败会不会留下半新半旧的数据", "关闭 TLS 校验", "不安全的反序列化", "版本是否锁定", "文件权限"):
            self.assertIn(point, standard_text, point)

        # 复审开新会话时改用 review 模板，重新拿到任务卡和规则
        self.assertIn("复审要开新会话", triage_text)
        self.assertIn("改用 `review` 模板", triage_text)

        # 两个手工模板的开头写明两条路径的派发办法，旧的 L3 限制和「方案挑刺」指向已移除
        arch_text = (skills / "oil-code-review" / "templates" / "arch-review.md").read_text(encoding="utf-8")
        arch_head = arch_text.splitlines()[0]
        self.assertIn("oil-crew 编排时", arch_head)
        self.assertIn("oil-code-review", arch_head)
        self.assertIn("oil-crew\\references\\workflow.md", arch_head)
        self.assertIn("里程碑架构审查", arch_head)
        self.assertIn("怎么跑", arch_head)
        self.assertNotIn("只用于 L3", arch_head)
        self.assertNotIn("方案挑刺", arch_head)
        critique_text = (skills / "oil-plan" / "templates" / "critique.md").read_text(encoding="utf-8")
        critique_head = critique_text.splitlines()[0]
        self.assertIn("oil-plan 或 oil-crew 编排时", critique_head)
        self.assertIn("oil-plan 的挑刺步骤", critique_head)
        self.assertIn("oil-crew\\references\\orca.md", critique_head)
        self.assertIn("oil-crew\\references\\tools.md", critique_head)
        self.assertNotIn("只用于 L3", critique_head)
        self.assertNotIn("方案挑刺", critique_head)
        self.assertNotIn("templates.md", critique_head)

        # 挑刺模板报告开头先给五个维度和一行成本判断；oil-crew 才用的附加项写清楚
        for dim in ("技术正确性", "任务粒度", "人员分工", "测试经济性", "实施顺序"):
            self.assertIn(dim, critique_text, dim)
        self.assertIn("对方案成本的判断", critique_text)
        self.assertIn("由 oil-crew 填写时的附加项", critique_text)
        # 缺材料时的口径：不适用就标明，证据不足不硬判；只有关键材料缺失才要求补充
        self.assertIn("不适用的维度或核对项直接标记「不适用」", critique_text)
        self.assertIn("证据不足不硬判", critique_text)
        self.assertIn("非关键材料缺失不阻断审查", critique_text)
        self.assertIn("关键材料缺失导致方案可行性、正确性或硬性约束无法判断时，应明确要求补充", critique_text)

        # F1：L2 方案在对话里，模板不能只认规格和任务卡
        self.assertIn("方案定稿、给用户看之前", critique_head)
        self.assertNotIn("规格和全部任务卡写好后", critique_head)
        self.assertIn("方案：<方案正文或规格路径>", critique_text)
        self.assertIn("规格：<规格路径，没有或与方案重复则删掉>", critique_text)
        self.assertIn("任务卡：<各卡路径，没有则删掉>", critique_text)
        self.assertNotIn("复核里程碑 <里程碑> 的规格和任务卡", critique_text)

        # F6：成本判断先看整份方案，再说偏重的卡
        self.assertIn("整份方案的成本", critique_text)
        self.assertIn("主要成本来自哪里", critique_text)

        # F2：架构审查模板不再给相对路径，改为让填写方给绝对路径或原文；单独使用指向 SKILL.md 第 3 节
        self.assertIn("`standard.md` 的绝对路径", arch_text)
        self.assertNotIn("`references/standard.md`「首审」，这里不重复", arch_text)
        self.assertIn("SKILL.md` 第 3 节", arch_head)
        self.assertIn("oil-delegate --role review", arch_head)
        self.assertIn("workflow.md", arch_head)

        # F3、F5：独立深审提示词点名深度；方案范围的证据有地方填
        self.assertIn("深度：深审（定义见随附审查标准的【审查深度】）", playbook)
        self.assertIn("行为、验收和约定的证据", playbook)
        self.assertNotIn("- 行为和验收：", playbook)

        # F4：测试副作用改回读写；第 4 个方面按【测试的定义】看
        self.assertIn("测试读写用户目录或真实配置、数据", standard_text)
        self.assertIn("测试副作用按【测试的定义】看", standard_text)
        self.assertNotIn("按第 1 个方面的定义看", standard_text)

        # 测试口径和两档只在 standard.md 定义，另外两份引用它；卡模板引用两档定义
        self.assertIn("【审查深度】", standard_text)
        self.assertIn("反事实问法", standard_text)
        self.assertIn("测试经济性", standard_text)
        self.assertIn("任务卡「交付证据」", standard_text)
        self.assertIn("「普通」只在编排方", (skills / "oil-code-review" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIn("standard.md", (TEMPLATES_DIR / "task-card.md").read_text(encoding="utf-8"))
        # 架构审查一段不再指向已移走的「方案挑刺」
        self.assertNotIn("跑法同方案挑刺", (REFERENCES_DIR / "templates.md").read_text(encoding="utf-8"))
        for rel in ("references/review-playbook.md", "templates/arch-review.md"):
            text = (skills / "oil-code-review" / rel).read_text(encoding="utf-8")
            self.assertIn("standard.md", text, rel)
            self.assertNotIn("断言的是 mock 自己返回的东西", text, rel)
            self.assertNotIn("抢焦点", text, rel)

    def test_status_draft_test_cell_failed_and_multiple_runs(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        tool_dir = base / "crew"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        base_sha = _git(repo, ["rev-parse", "HEAD"], env)

        _write_lf(
            tool_dir / "crew.json",
            json.dumps({"schema_version": 1, "repo": str(repo), "main_branch": "master", "python": sys.executable, "test_command": "echo ok"}),
        )
        _write_lf(
            tool_dir / "tasks" / "T01" / "state.json",
            json.dumps(
                {
                    "task": "T01",
                    "base": base_sha,
                    "head": base_sha,
                    "snapshots": [],
                    "orca": {"runs": {"r1-dev": {"runner": "agy", "role": "dev", "dispatch": "d1", "check": "CHECK_OK"}}},
                    "tests": {
                        "r1": {"passed": False, "seconds": 4, "summary": "TEST_FAILED 2/3 skipped=0 wall=4s | alpha 3 0.4s FAILED（日志 r1.log）"},
                        "r1.rerun": {"passed": True, "seconds": 3, "summary": "TEST_OK 3/3 skipped=0 wall=3s | alpha 3 0.3s"},
                        "r2": {"passed": False, "seconds": 2, "summary": "TEST_FAILED exit=1 wall=2s（日志 r2.log）"},
                        "r2.retry": {"passed": True, "seconds": 1, "summary": "TEST_OK exit=0 wall=1s"},
                    },
                },
                ensure_ascii=False,
            ),
        )

        r = _run_pwsh(TASK_PS1, ["status", "-Task", "T01", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertIn(_status_template_table_header(), lines)

        r1_row = next(ln for ln in lines if ln.startswith("| T01 | r1 |"))
        cells_r1 = [c.strip() for c in r1_row.strip().strip("|").split("|")]
        parts_r1 = [p.strip() for p in cells_r1[4].split("；")]
        self.assertEqual(parts_r1[0], "CHECK_OK")
        self.assertEqual(set(parts_r1[1:]), {"TEST_FAILED 2/3，4s", "r1.rerun 3/3，3s"})

        r2_row = next(ln for ln in lines if ln.startswith("| T01 | r2 |"))
        cells_r2 = [c.strip() for c in r2_row.strip().strip("|").split("|")]
        parts_r2 = [p.strip() for p in cells_r2[4].split("；")]
        self.assertEqual(parts_r2[0], "-")
        self.assertEqual(set(parts_r2[1:]), {"TEST_FAILED exit=1，2s", "r2.retry TEST_OK exit=0，1s"})

    def test_parse_run_failure_verdicts(self):
        base = self.make_temp_dir()
        home = base / "home"
        home.mkdir()
        env = _clean_env(home)
        cfg_path = base / "config.json"
        _write_lf(
            cfg_path,
            json.dumps({"runner_models": {"antigravity": "gemini-4-neon-xhigh", "codex": "gpt-6.2-sol"}, "runner_efforts": {"codex": "xhigh"}}),
        )
        stderr_p = base / "stderr.log"
        output_p = base / "output.md"
        result_p = base / "result.json"
        log_p = base / "run.log"
        exit_p = base / "run.exit"

        def run_parse(
            *,
            exit_text: str = "exit=0 seconds=5\n",
            log_text: str | None = None,
            status: str = "completed",
            exit_code: int = 0,
            error: str | None = None,
            session_id: str = "sess-1",
            stderr_text: str = "",
            output_text: str = "Done.\n",
            resume_session: str | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _write_lf(stderr_p, stderr_text)
            _write_lf(output_p, output_text)
            _write_lf(
                result_p,
                json.dumps(
                    {
                        "status": status,
                        "exit_code": exit_code,
                        "error": error,
                        "runner": "antigravity",
                        "mode": "write",
                        "session_id": session_id,
                        "model": "gemini-4-neon-xhigh",
                        "effort": None,
                        "output_path": str(output_p),
                        "stderr_path": str(stderr_p),
                    }
                ),
            )
            _write_lf(log_p, (json.dumps({"result_path": str(result_p)}) + "\n") if log_text is None else log_text)
            _write_lf(exit_p, exit_text)
            cmd = [
                sys.executable, "-I", "-X", "utf8", str(PARSE_RUN_PY),
                "--log", str(log_p), "--exit-file", str(exit_p),
                "--runner", "agy", "--mode", "write", "--config", str(cfg_path),
            ]
            if resume_session is not None:
                cmd.extend(["--session", resume_session])
            return _run(cmd, cwd=base, env=env)

        # GUARD_TIMEOUT via exit=124 and via guard_timeout= line
        r_gt_exit = run_parse(exit_text="exit=124 seconds=3600\n", log_text="delegate_pid=10\n")
        self.assertEqual(r_gt_exit.returncode, 1)
        self.assertEqual(r_gt_exit.stdout.strip().splitlines()[-1], "GUARD_TIMEOUT")

        r_gt_line = run_parse(exit_text="exit=1 seconds=3600\n", log_text="delegate_pid=10\nguard_timeout=3600\n")
        self.assertEqual(r_gt_line.returncode, 1)
        self.assertEqual(r_gt_line.stdout.strip().splitlines()[-1], "GUARD_TIMEOUT")

        # LAUNCH_FAILED when no result JSON starts a line
        r_launch = run_parse(exit_text="exit=1 seconds=2\n", log_text="failed to start delegate\n")
        self.assertEqual(r_launch.returncode, 1)
        self.assertEqual(r_launch.stdout.strip().splitlines()[-1], "LAUNCH_FAILED")

        # RUN_FAILED on CLI failure (including exit_code=0 with status=failed) + known-model hint
        r_fail = run_parse(exit_text="exit=1 seconds=4\n", status="failed", exit_code=0, error=None)
        self.assertEqual(r_fail.returncode, 1)
        self.assertEqual(r_fail.stdout.strip().splitlines()[-1], "RUN_FAILED")

        r_hint = run_parse(exit_text="exit=1 seconds=4\n", status="failed", exit_code=1, error="x is not recognized as a known model")
        self.assertEqual(r_hint.returncode, 1)
        self.assertEqual(r_hint.stdout.strip().splitlines()[-1], "RUN_FAILED")
        self.assertIn("hint: agy did not get its model list at startup", r_hint.stdout)

        # stderr auth/quota keywords -> CHECK_BY_HAND (auth-only, quota-only without status code, and quota+429)
        for stderr_line in (
            "Error: not logged in\n",
            "Error: quota exceeded\n",
            "Error: quota exceeded (429)\n",
        ):
            with self.subTest(stderr_line=stderr_line.strip()):
                r_kw = run_parse(stderr_text=stderr_line)
                self.assertEqual(r_kw.returncode, 1)
                self.assertEqual(r_kw.stdout.strip().splitlines()[-1], "CHECK_BY_HAND")
                self.assertIn("keyword_hits=1", r_kw.stdout)
                self.assertIn("stderr mentions auth, quota or permission", r_kw.stdout)

        # Resumed session_id mismatch -> CHECK_BY_HAND; matching session_id -> RUN_OK
        r_sess_bad = run_parse(session_id="sess-other", resume_session="sess-expected")
        self.assertEqual(r_sess_bad.returncode, 1)
        self.assertEqual(r_sess_bad.stdout.strip().splitlines()[-1], "CHECK_BY_HAND")
        self.assertIn("resumed run reports session 'sess-other', asked to resume 'sess-expected'", r_sess_bad.stdout)

        r_sess_ok = run_parse(session_id="sess-expected", resume_session="sess-expected")
        self.assertEqual(r_sess_ok.returncode, 0, r_sess_ok.stdout + r_sess_ok.stderr)
        self.assertEqual(r_sess_ok.stdout.strip().splitlines()[-1], "RUN_OK")

    GOLDEN_SHAS = {
        "base": "0123456789abcdef0123456789abcdef01234567",
        "r1": "1111111111111111111111111111111111111111",
        "r2": "2222222222222222222222222222222222222222",
        "r3": "3333333333333333333333333333333333333333",
    }
    GOLDEN_ROOT_TOKEN = "<TOOL_ROOT>"

    def make_prompt_fixture(self) -> tuple[Path, Path, dict[str, str]]:
        """固定数据的工具目录：只有 crew.json、state.json、card.md，prompt 不碰 git，所以不建仓库。"""
        base = self.make_temp_dir()
        tool_dir = base / "crew"
        t1_dir = tool_dir / "tasks" / "T01"
        shas = self.GOLDEN_SHAS
        _write_lf(
            tool_dir / "crew.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "repo": str(base / "repo"),
                    "main_branch": "master",
                    "python": sys.executable,
                    "test_command": "echo ok",
                    "rules": "工作树里的 `{{WT}}\\AGENTS.md`",
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        state = {
            "task": "T01",
            "base": shas["base"],
            "head": shas["r3"],
            "snapshots": [
                {"name": "r1", "sha": shas["r1"], "renamed": ["TEST_RENAMED tests/a.py：去掉 test_old_a；新增 test_new_a；旧断言 3 行都在"]},
                {"name": "r2", "sha": shas["r2"], "renamed": ["TEST_RENAMED tests/b.py：去掉 test_old_b；新增 无；旧断言 2 行都在"]},
                {"name": "r3", "sha": shas["r3"], "renamed": ["TEST_RENAMED tests/c.py：去掉 {{OLD_C}}；新增 test_new_c；旧断言 1 行都在"]},
            ],
            "sessions": {},
        }
        _write_lf(t1_dir / "state.json", json.dumps(state, ensure_ascii=False, indent=2))
        (t1_dir / "prompts").mkdir()
        _write_lf(
            t1_dir / "card.md",
            "# T01：固定卡\n\n字面量：{{WT}} {{CARD}} $1 $& `$HOME`\n\n- 第一条行为\n- 第二条行为\n\n```allow\nsrc/*\n```\n",
        )
        return base, tool_dir, _clean_env(base / "home")

    def render_prompt_golden(self) -> dict[str, bytes]:
        """生成首审和复审提示词。工作树路径里有每次不同的临时工具目录，比对前只把它换成固定记号，其余字节原样。"""
        base, tool_dir, env = self.make_prompt_fixture()
        t1_dir = tool_dir / "tasks" / "T01"
        extra = "主控已核对：{{HEAD}} $1 $& `x`"
        cases = {
            "review": ["-Extra", extra],
            "rereview": ["-Round", "2", "-Ids", "F1,F3", "-Extra", extra],
        }
        root = str(tool_dir).encode("utf-8")
        rendered: dict[str, bytes] = {}
        for tpl, args in cases.items():
            res = _run_pwsh(
                TASK_PS1,
                ["prompt", "-Task", "T01", "-Root", str(tool_dir), "-Template", tpl, "-Name", f"golden-{tpl}", *args],
                base, env,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            raw = (t1_dir / "prompts" / f"golden-{tpl}.md").read_bytes()
            self.assertIn(root, raw, tpl)
            rendered[tpl] = raw.replace(root, self.GOLDEN_ROOT_TOKEN.encode("utf-8"))
            self.assertNotIn(str(base).encode("utf-8"), rendered[tpl], tpl)
        return rendered

    def test_prompt_golden_review_and_rereview_bytes(self):
        # 标准答案是搬家前生成的；改审查标准后它们的 diff 就是提示词到底改了什么，有意改动时重新生成这两个文件。
        rendered = self.render_prompt_golden()
        for tpl in ("review", "rereview"):
            golden = (SKILL_DIR / "tests" / f"prompt_golden_{tpl}.md").read_bytes()
            self.assertEqual(rendered[tpl].decode("utf-8"), golden.decode("utf-8"), tpl)
            self.assertEqual(rendered[tpl], golden, tpl)

    def test_prompt_standard_missing_file_section_and_literal_text(self):
        base, tool_dir, env = self.make_prompt_fixture()
        t1_dir = tool_dir / "tasks" / "T01"
        skills = base / "skills"
        (skills / "oil-crew" / "scripts").mkdir(parents=True)
        (skills / "oil-crew" / "templates").mkdir(parents=True)
        task_ps1 = skills / "oil-crew" / "scripts" / "task.ps1"
        shutil.copy2(TASK_PS1, task_ps1)
        for tpl in ("review", "rereview"):
            shutil.copy2(TEMPLATES_DIR / f"{tpl}.md", skills / "oil-crew" / "templates" / f"{tpl}.md")
        standard = skills / "oil-code-review" / "references" / "standard.md"

        def prompt(tpl: str, name: str) -> subprocess.CompletedProcess[str]:
            extra = ["-Round", "2", "-Ids", "F1", "-Extra", "无补充"] if tpl == "rereview" else []
            return _run_pwsh(
                task_ps1, ["prompt", "-Task", "T01", "-Root", str(tool_dir), "-Template", tpl, "-Name", name, *extra], base, env,
            )

        # 找不到 standard.md：报错并点名这个文件，不写提示词
        r_none = prompt("review", "m1")
        self.assertNotEqual(r_none.returncode, 0, r_none.stdout + r_none.stderr)
        self.assertIn(str(standard), r_none.stdout + r_none.stderr)
        self.assertFalse((t1_dir / "prompts" / "m1.md").exists())

        # 文件在但缺对应的一节：同样点名文件和节，不写提示词
        _write_lf(standard, "# 审查标准\n\n## 复审\n\n只有复审。\n")
        r_sec = prompt("review", "m2")
        self.assertNotEqual(r_sec.returncode, 0, r_sec.stdout + r_sec.stderr)
        self.assertIn(str(standard), r_sec.stdout + r_sec.stderr)
        self.assertIn("首审", r_sec.stdout + r_sec.stderr)
        self.assertFalse((t1_dir / "prompts" / "m2.md").exists())

        # 标准里的 {{...}}、$ 开头的字符都按字面量原样进入提示词，节内容首尾的空行不进提示词
        first = "【标准】字面量 {{WT}} {{CARD}} {{UNKNOWN}} $1 $& $$ `n\n\n第二段 ${x}"
        second = "复审字面量 {{N}} {{IDS}} $1 $&"
        _write_lf(standard, f"# 审查标准\n\n简介\n\n## 首审\n\n{first}\n\n## 复审\n\n{second}\n")
        for tpl, section in (("review", first), ("rereview", second)):
            res = prompt(tpl, f"lit-{tpl}")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            text = (t1_dir / "prompts" / f"lit-{tpl}.md").read_text(encoding="utf-8")
            self.assertIn(section + "要用 `worker_done`", text, tpl)

    def test_prompt_single_pass_and_validation_errors(self):
        tool_dir, _, task = self.make_orca_fixture()
        base = tool_dir.parent
        env = _clean_env(base / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        crew_path = tool_dir / "crew.json"
        crew = json.loads(crew_path.read_text(encoding="utf-8"))
        crew["rules"] = "先读 `{{WT}}\\AGENTS.md`，保留字面量 {{RULES_LITERAL}}"
        _write_lf(crew_path, json.dumps(crew, ensure_ascii=False, indent=2))

        card_path = t1_dir / "card.md"
        card_literal = (
            "# T01\n\n"
            "字面量：{{WT}} {{CARD}} {{ITEMS}} {{RENAMED_TESTS}} {{CARD_UNKNOWN}} $1\n\n"
            "```allow\nsrc/*\n```\n"
        )
        _write_lf(card_path, card_literal)

        # Single-pass replacement on dev: expands {{WT}} in rules, preserves literals in rules/card/-Extra verbatim.
        extra_literal = "补充 {{EXTRA}} {{CARD}} {{ITEMS}} {{EXTRA_UNKNOWN}} $1"
        r_dev = task("prompt", "-Template", "dev", "-Name", "r1-dev", "-Extra", extra_literal)
        self.assertEqual(r_dev.returncode, 0, r_dev.stdout + r_dev.stderr)
        dev_prompt = (t1_dir / "prompts" / "r1-dev.md").read_text(encoding="utf-8")
        self.assertIn(f"先读 `{wt}\\AGENTS.md`，保留字面量 {{{{RULES_LITERAL}}}}", dev_prompt)
        self.assertIn("字面量：{{WT}} {{CARD}} {{ITEMS}} {{RENAMED_TESTS}} {{CARD_UNKNOWN}} $1", dev_prompt)
        self.assertIn(extra_literal, dev_prompt)
        self.assertIn(f"工作树 `{wt}`（分支 `agent/T01`）", dev_prompt)

        # Single-pass replacement on fix: preserves literals in fix items and -Extra verbatim.
        items_path = t1_dir / "fix-r1-items.md"
        items_literal = "- F1: 字面量 {{ITEMS}} {{HEAD}} {{CARD}} {{ITEMS_UNKNOWN}} $1\n"
        _write_lf(items_path, items_literal)
        r_fix = task(
            "prompt", "-Template", "fix", "-Name", "r2-fix", "-Round", "2",
            "-Items", str(items_path), "-Extra", extra_literal,
        )
        self.assertEqual(r_fix.returncode, 0, r_fix.stdout + r_fix.stderr)
        fix_prompt = (t1_dir / "prompts" / "r2-fix.md").read_text(encoding="utf-8")
        self.assertIn(items_literal.strip(), fix_prompt)
        self.assertIn(extra_literal, fix_prompt)
        self.assertIn("第 2 轮返修", fix_prompt)

        # Single-pass replacement on review/rereview with renamed tests containing {{...}} and empty EXTRA/RENAMED_TESTS.
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        state["snapshots"] = [{"name": "r1", "sha": state["head"], "renamed": ["TEST_RENAMED tests/a.py：去掉 {{OLD_NAME}}"]}]
        _write_lf(t1_dir / "state.json", json.dumps(state, ensure_ascii=False, indent=2))
        r_rev = task("prompt", "-Template", "review", "-Name", "r1-review")
        self.assertEqual(r_rev.returncode, 0, r_rev.stdout + r_rev.stderr)
        rev_prompt = (t1_dir / "prompts" / "r1-review.md").read_text(encoding="utf-8")
        self.assertIn("去掉 {{OLD_NAME}}", rev_prompt)
        self.assertIn("完整测试由主控负责，你不用跑", rev_prompt)
        self.assertNotIn("完整测试" + "已通过", rev_prompt)

        state["snapshots"].append({"name": "r2", "sha": state["head"]})
        _write_lf(t1_dir / "state.json", json.dumps(state, ensure_ascii=False, indent=2))
        r_rerv = task("prompt", "-Template", "rereview", "-Name", "r2-rereview", "-Round", "2", "-Ids", "F1", "-Extra", "无补充")
        self.assertEqual(r_rerv.returncode, 0, r_rerv.stdout + r_rerv.stderr)
        rerv_prompt = (t1_dir / "prompts" / "r2-rereview.md").read_text(encoding="utf-8")
        self.assertNotIn("TEST_RENAMED", rerv_prompt)
        self.assertNotRegex(rerv_prompt, r"\{\{[A-Z_]+\}\}")
        self.assertIn("完整测试由主控负责，你不用跑", rerv_prompt)
        self.assertNotIn("完整测试" + "已通过", rerv_prompt)
        self.assertIn("返修改动以外的新发现，除非是 P0，只记录、不影响结论", rerv_prompt)

        # 4 prompt validation errors:
        # (a) unknown placeholder in template (isolated temp copy of skill templates)
        temp_skill = base / "temp_skill"
        (temp_skill / "scripts").mkdir(parents=True)
        (temp_skill / "templates").mkdir(parents=True)
        shutil.copy2(TASK_PS1, temp_skill / "scripts" / "task.ps1")
        _write_lf(temp_skill / "templates" / "bad_tpl.md", "任务 {{TASK}} {{UNKNOWN_PLACEHOLDER}}\n")
        r_unk = _run_pwsh(
            temp_skill / "scripts" / "task.ps1",
            ["prompt", "-Task", "T01", "-Template", "bad_tpl", "-Name", "e1", "-Root", str(tool_dir)],
            base, env,
        )
        self.assertEqual(r_unk.returncode, 2, r_unk.stdout + r_unk.stderr)
        self.assertIn("不认识的占位符：{{UNKNOWN_PLACEHOLDER}}", r_unk.stdout)

        # (b) required placeholder missing value (-Round omitted for fix -> {{N}} empty)
        r_missing_n = task("prompt", "-Template", "fix", "-Name", "e2", "-Items", str(items_path))
        self.assertEqual(r_missing_n.returncode, 2, r_missing_n.stdout + r_missing_n.stderr)
        self.assertIn("模板里的 {{N}} 没有给值", r_missing_n.stdout)

        # (c) -Extra passed to template without {{EXTRA}}
        r_no_extra = task("prompt", "-Template", "status", "-Name", "e3", "-Extra", "不应接受")
        self.assertEqual(r_no_extra.returncode, 2, r_no_extra.stdout + r_no_extra.stderr)
        self.assertIn("没有 {{EXTRA}} 占位", r_no_extra.stdout)

        # (d) rendered prompt >= 30000 chars
        r_too_long = task("prompt", "-Template", "dev", "-Name", "e4", "-Extra", "x" * 30000)
        self.assertEqual(r_too_long.returncode, 2, r_too_long.stdout + r_too_long.stderr)
        self.assertIn("超过 30000", r_too_long.stdout)

    def test_dispatch_rejects_empty_or_corrupt_model_and_lowercases_effort(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        self.assertEqual(task("start").returncode, 0)
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        cfg_path = tool_dir / "oil-delegate" / "config.json"
        crew_path = tool_dir / "crew.json"
        calls_path = orca_dir / "calls.log"
        prompt = tool_dir / "prompt.md"
        _write_lf(prompt, "测试派发\n")

        def calls_bytes() -> bytes:
            return calls_path.read_bytes() if calls_path.exists() else b""

        # 1. Missing config.json without -Model -> refused, Orca not called, state & receipt untouched
        cfg_bytes = cfg_path.read_bytes()
        cfg_path.unlink()
        state_before = state_path.read_bytes()
        calls_before = calls_bytes()
        r_no_cfg = task("dispatch", "-Name", "no-cfg", "-PromptFile", str(prompt))
        self.assertEqual(r_no_cfg.returncode, 2, r_no_cfg.stdout + r_no_cfg.stderr)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(calls_bytes(), calls_before)
        self.assertFalse((t1_dir / "logs" / "no-cfg.dispatch.json").exists())

        # 2. Missing config.json WITH registered -Model -> succeeds
        crew = json.loads(crew_path.read_text(encoding="utf-8"))
        crew["models"] = {"agy": ["gemini-4-neon-xhigh"]}
        _write_lf(crew_path, json.dumps(crew, indent=2))
        r_override = task("dispatch", "-Name", "override-ok", "-Model", "gemini-4-neon-xhigh", "-PromptFile", str(prompt))
        self.assertEqual(r_override.returncode, 0, r_override.stdout + r_override.stderr)
        self.assertIn("--model gemini-4-neon-xhigh", calls_path.read_text(encoding="utf-8").splitlines()[-1])

        # 3. Corrupted config.json -> error names config.json path, Orca not called
        _write_lf(cfg_path, "{not-valid-json")
        calls_before = calls_bytes()
        state_before = state_path.read_bytes()
        r_corrupt = task("dispatch", "-Name", "corrupt-cfg", "-PromptFile", str(prompt))
        self.assertEqual(r_corrupt.returncode, 2, r_corrupt.stdout + r_corrupt.stderr)
        self.assertIn(str(cfg_path), r_corrupt.stdout)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(calls_bytes(), calls_before)
        self.assertFalse((t1_dir / "logs" / "corrupt-cfg.dispatch.json").exists())

        # 4. Empty pinned model in config.json without -Model -> refused, Orca not called
        _write_lf(cfg_path, json.dumps({"runner_models": {"antigravity": "  ", "codex": "gpt-6.2-sol"}}))
        calls_before = calls_bytes()
        state_before = state_path.read_bytes()
        r_empty_pin = task("dispatch", "-Name", "empty-pin", "-PromptFile", str(prompt))
        self.assertEqual(r_empty_pin.returncode, 2, r_empty_pin.stdout + r_empty_pin.stderr)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(calls_bytes(), calls_before)
        self.assertFalse((t1_dir / "logs" / "empty-pin.dispatch.json").exists())

        # 5. Resume from source run with empty model -> refused, Orca not called
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["orca"]["last"]["agy"] = "ctx_empty"
        state["orca"]["runs"]["legacy-empty"] = {"runner": "agy", "role": "dev", "dispatch": "ctx_empty", "model": "", "effort": ""}
        _write_lf(state_path, json.dumps(state, indent=2))
        state_before = state_path.read_bytes()
        calls_before = calls_bytes()
        r_resume_empty = task("dispatch", "-Name", "resume-empty", "-Resume", "-PromptFile", str(prompt))
        self.assertEqual(r_resume_empty.returncode, 2, r_resume_empty.stdout + r_resume_empty.stderr)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(calls_bytes(), calls_before)
        self.assertFalse((t1_dir / "logs" / "resume-empty.dispatch.json").exists())

        # 6. Uppercase pinned runner_efforts -> lowercased in Orca call, state.json, and -Resume check
        cfg = json.loads(cfg_bytes)
        cfg["runner_efforts"]["codex"] = "XHIGH"
        _write_lf(cfg_path, json.dumps(cfg, indent=2))
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        r_rev = task("dispatch", "-Runner", "codex", "-Name", "r1-review")
        self.assertEqual(r_rev.returncode, 0, r_rev.stdout + r_rev.stderr)
        self.assertIn("--effort xhigh", calls_path.read_text(encoding="utf-8").splitlines()[-1])
        run_rec = json.loads(state_path.read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertEqual(run_rec["effort"], "xhigh")

        r_rerev = task("dispatch", "-Runner", "codex", "-Name", "r2-rereview", "-Resume", "-PromptFile", str(t1_dir / "prompts" / "r1-review.md"))
        self.assertEqual(r_rerev.returncode, 0, r_rerev.stdout + r_rerev.stderr)
        rerev_rec = json.loads(state_path.read_text(encoding="utf-8"))["orca"]["runs"]["r2-rereview"]
        self.assertEqual(rerev_rec["effort"], "xhigh")

    def test_non_dispatch_rejects_resumefrom_and_build_removed(self):
        tool_dir, _, task = self.make_orca_fixture()
        self.assertEqual(task("start").returncode, 0)
        t1_dir = tool_dir / "tasks" / "T01"
        prompt = tool_dir / "prompt.md"
        _write_lf(prompt, "测试参数拦截\n")
        fake_delegate = tool_dir / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)
        state_before = (t1_dir / "state.json").read_bytes()

        r_run = task("run", "-Name", "r1", "-ResumeFrom", "T00", "-PromptFile", str(prompt), "-Delegate", str(fake_delegate))
        self.assertEqual(r_run.returncode, 2, r_run.stdout + r_run.stderr)
        self.assertIn("-ResumeFrom 只用于 dispatch", r_run.stdout)
        self.assertFalse((t1_dir / "logs" / "r1.log").exists())

        r_run_empty = task("run", "-Name", "r1-empty", "-ResumeFrom", "", "-PromptFile", str(prompt), "-Delegate", str(fake_delegate))
        self.assertEqual(r_run_empty.returncode, 2, r_run_empty.stdout + r_run_empty.stderr)
        self.assertIn("-ResumeFrom 只用于 dispatch", r_run_empty.stdout)
        self.assertFalse((t1_dir / "logs" / "r1-empty.log").exists())

        r_status = task("status", "-ResumeFrom", "T00")
        self.assertEqual(r_status.returncode, 2, r_status.stdout + r_status.stderr)
        self.assertIn("-ResumeFrom 只用于 dispatch", r_status.stdout)

        r_build = task("test", "-Name", "t1", "-Build", str(fake_delegate))
        self.assertNotEqual(r_build.returncode, 0)
        self.assertFalse((t1_dir / "logs" / "t1.log").exists())
        self.assertEqual((t1_dir / "state.json").read_bytes(), state_before)

    def test_status_merged_outcome_and_extra_runs_no_duplicate(self):
        tool_dir, _, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 123\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        self._seed_gate_passed(tool_dir, "T01", env=env, test_name="r1", review_name="r1-review")
        msg_file = t1_dir / "squash.txt"
        _write_lf(msg_file, "T01: merged check\n")
        self.assertEqual(task("squash", "-MessageFile", str(msg_file)).returncode, 0)
        sq_sha = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))["squashed"]

        # Merge squashed commit into master -> master=已合并(<master[:7]>)
        _git(repo, ["merge", "--ff-only", sq_sha], env)
        r_merged_exact = task("status")
        self.assertEqual(r_merged_exact.returncode, 0, r_merged_exact.stdout + r_merged_exact.stderr)
        self.assertIn(f"master=已合并({sq_sha[:7]})", r_merged_exact.stdout.splitlines()[0])

        # Advance master further -> squashed is strict ancestor -> master=已合并(<new_master[:7]>)
        _write_lf(repo / "README.md", "later commit\n")
        _git(repo, ["add", "README.md"], env)
        _git(repo, ["commit", "-m", "after merge"], env)
        new_master = _git(repo, ["rev-parse", "refs/heads/master"], env)

        # Populate outcome!=succeeded, outcome==succeeded, and non-r<N> extra runs in state.json
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        state["orca"] = {
            "runs": {
                "r1-dev": {
                    "runner": "agy", "role": "dev", "dispatch": "d1",
                    "ended": "2099-01-01T00:00:10Z", "seconds": 10, "outcome": "failed", "check": "CHECK_OK",
                },
                "r1-review": {
                    "runner": "codex", "role": "review", "dispatch": "d2",
                    "ended": "2099-01-01T00:00:20Z", "seconds": 20, "outcome": "cancelled", "verdict": "NEEDS_CHANGES", "check": "CHECK_OK",
                },
                "r2-fix": {
                    "runner": "agy", "role": "dev", "dispatch": "d3",
                    "ended": "2099-01-01T00:01:00Z", "seconds": 8, "outcome": "succeeded", "check": "CHECK_OK",
                },
                "r2-rereview": {
                    "runner": "codex", "role": "review", "dispatch": "d4",
                    "ended": "2099-01-01T00:01:15Z", "seconds": 9, "outcome": "succeeded", "verdict": "PASS", "check": "CHECK_OK",
                },
                "audit-pend": {"runner": "codex", "role": "review", "dispatch": "d_pend"},
                "audit-chkfail": {
                    "runner": "codex", "role": "review", "dispatch": "d_chkfail",
                    "ended": "2099-01-01T00:02:00Z", "seconds": 12, "outcome": "failed", "verdict": "PASS", "check": "CHECK_FAILED 1",
                },
                "audit-chkok": {
                    "runner": "codex", "role": "review", "dispatch": "d_chkok",
                    "ended": "2099-01-01T00:02:20Z", "seconds": 6, "outcome": "succeeded", "verdict": "PASS", "check": "CHECK_OK",
                },
            }
        }
        _write_lf(t1_dir / "state.json", json.dumps(state, ensure_ascii=False, indent=2))

        r_st = task("status")
        self.assertEqual(r_st.returncode, 0, r_st.stdout + r_st.stderr)
        lines = r_st.stdout.splitlines()
        self.assertIn(f"master=已合并({new_master[:7]})", lines[0])

        r1_row = next(ln for ln in lines if ln.startswith("| T01 | r1 |"))
        cells_r1 = [c.strip() for c in r1_row.strip().strip("|").split("|")]
        self.assertIn("outcome=failed", cells_r1[3])
        self.assertIn("outcome=cancelled", cells_r1[5])
        self.assertIn("NEEDS_CHANGES", cells_r1[5])

        r2_row = next(ln for ln in lines if ln.startswith("| T01 | r2 |"))
        cells_r2 = [c.strip() for c in r2_row.strip().strip("|").split("|")]
        self.assertNotIn("outcome=", cells_r2[3])
        self.assertNotIn("outcome=", cells_r2[5])

        idx_non = lines.index("非 r<N> 派发：")
        extra_lines = {ln.split("（", 1)[0][2:]: ln for ln in lines[idx_non + 1:] if ln.startswith("- ")}
        self.assertEqual(extra_lines["audit-pend"].count("未 collect"), 1, extra_lines["audit-pend"])
        self.assertEqual(extra_lines["audit-chkfail"].count("CHECK_FAILED 1"), 1, extra_lines["audit-chkfail"])
        self.assertIn("只读检查 CHECK_FAILED 1", extra_lines["audit-chkfail"])
        self.assertIn("outcome=failed", extra_lines["audit-chkfail"])
        self.assertNotIn("check=CHECK_FAILED", extra_lines["audit-chkfail"])
        self.assertEqual(extra_lines["audit-chkok"].count("CHECK_OK"), 1, extra_lines["audit-chkok"])
        self.assertNotIn("outcome=", extra_lines["audit-chkok"])

    def test_status_multi_task_isolation_uncollected_and_last_orca_run(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        base_sha = _git(repo, ["rev-parse", "refs/heads/master"], env)

        # Create T01 commit merged into master (worktree deleted) and T02 branch commit (worktree present)
        _write_lf(repo / "src" / "t01.py", "x = 1\n")
        _git(repo, ["add", "src/t01.py"], env)
        _git(repo, ["commit", "-m", "T01 merged"], env)
        t01_sha = _git(repo, ["rev-parse", "HEAD"], env)
        t01_tree = _git(repo, ["rev-parse", f"{t01_sha}^{{tree}}"], env)

        t02_wt = tool_dir / "wt" / "T02"
        _git(repo, ["worktree", "add", "-b", "agent/T02", str(t02_wt), t01_sha], env)
        _write_lf(t02_wt / "src" / "t02.py", "y = 2\n")
        _git(t02_wt, ["add", "src/t02.py"], env)
        _git(t02_wt, ["commit", "-m", "T02 r1"], env)
        t02_sha = _git(t02_wt, ["rev-parse", "HEAD"], env)
        t02_tree = _git(t02_wt, ["rev-parse", f"{t02_sha}^{{tree}}"], env)

        crew = json.loads((tool_dir / "crew.json").read_text(encoding="utf-8"))
        cmd_hash = hashlib.sha256(f"{crew['test_command']}\0{crew['python']}".encode("utf-8")).hexdigest()

        t01_dir = tool_dir / "tasks" / "T01"
        _write_lf(t01_dir / "triage-t01.md", "T01 accept reason\n")
        _write_lf(t01_dir / "state.json", json.dumps({
            "task": "T01",
            "base": base_sha,
            "head": t01_sha,
            "squashed": t01_sha,
            "snapshots": [{"name": "r1", "sha": t01_sha}],
            "orca": {"runs": {
                "r1-dev": {
                    "runner": "agy", "role": "dev", "model": "model-t01-dev", "effort": "high",
                    "dispatch": "disp-t01-dev", "run": "run-t01-dev",
                    "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:01:00Z",
                    "seconds": 60, "outcome": "succeeded", "check": "CHECK_OK", "collected_ok": True,
                },
                "r1-review": {
                    "runner": "codex", "role": "review", "model": "model-t01-rev", "effort": "xhigh",
                    "dispatch": "disp-t01-rev", "run": "run-t01-last",
                    "head": t01_sha, "tree": t01_tree,
                    "started": "2026-01-01T00:02:00Z", "ended": "2026-01-01T00:03:00Z",
                    "seconds": 60, "outcome": "succeeded", "verdict": "NEEDS_CHANGES",
                    "check": "CHECK_OK", "collected_ok": True,
                    "accepted_at": "2026-01-01T00:04:00Z", "accepted_items": "triage-t01.md",
                },
                "audit-t01": {
                    "runner": "codex", "role": "review", "dispatch": "disp-t01-audit", "run": "run-t01-old",
                    "started": "2026-01-01T00:01:30Z",
                },
            }},
            "tests": {
                "r1": {
                    "passed": True, "result": "passed", "clean": True, "seconds": 11,
                    "tree": t01_tree, "command_hash": cmd_hash, "summary": "TEST_OK 1/1 skipped=0 wall=11s",
                },
            },
        }, ensure_ascii=False))

        t02_dir = tool_dir / "tasks" / "T02"
        _write_lf(t02_dir / "triage-t02.md", "T02 accept reason\n")
        _write_lf(t02_dir / "logs" / "r2-saved.md", "report saved without state update\n")
        _write_lf(t02_dir / "state.json", json.dumps({
            "task": "T02",
            "base": t01_sha,
            "head": t02_sha,
            "snapshots": [{"name": "r1", "sha": t02_sha}],
            "orca": {"runs": {
                "r1-dev": {
                    "runner": "agy", "role": "dev", "model": "model-t02-dev", "effort": "medium",
                    "dispatch": "disp-t02-dev", "run": "run-t02",
                    "started": "2026-01-02T00:00:00Z", "ended": "2026-01-02T00:00:25Z",
                    "seconds": 25, "outcome": "succeeded", "check": "CHECK_OK", "collected_ok": True,
                },
                "r1-review": {
                    "runner": "codex", "role": "review", "model": "model-t02-rev", "effort": "high",
                    "dispatch": "disp-t02-rev", "run": "run-t02",
                    "head": t02_sha, "tree": t02_tree,
                    "started": "2026-01-02T00:01:00Z", "ended": "2026-01-02T00:01:30Z",
                    "seconds": 30, "outcome": "succeeded", "verdict": "NEEDS_CHANGES",
                    "check": "CHECK_OK", "collected_ok": True,
                    "accepted_at": "2026-01-02T00:02:00Z", "accepted_items": "triage-t02.md",
                },
                "r2-fix": {
                    "runner": "agy", "role": "dev", "model": "model-t02-dev", "effort": "medium",
                    "dispatch": "disp-t02-r2-fix", "run": "run-t02-r2",
                    "started": "2026-01-02T00:03:00Z",
                },
                "r2-saved": {
                    "runner": "agy", "role": "dev", "model": "model-t02-dev", "effort": "medium",
                    "dispatch": "disp-t02-r2-saved", "run": "run-t02-saved",
                    "started": "2026-01-02T00:04:00Z",
                },
                "audit-t02": {
                    "runner": "codex", "role": "review", "dispatch": "disp-t02-audit", "run": "run-t02-audit",
                    "started": "2026-01-02T00:00:30Z", "ended": "2026-01-02T00:00:40Z",
                    "seconds": 10, "outcome": "succeeded", "verdict": "PASS", "check": "CHECK_OK",
                },
            }},
            "runs": {
                "local-dev": {
                    "runner": "agy", "role": "dev", "started": "2026-01-02T00:05:00Z",
                },
            },
            "tests": {
                "base": {
                    "passed": True, "result": "passed", "clean": True, "seconds": 5,
                    "tree": t01_tree, "command_hash": cmd_hash, "summary": "TEST_OK base wall=5s",
                },
                "r1": {
                    "passed": True, "result": "passed", "clean": True, "seconds": 22,
                    "tree": t02_tree, "command_hash": cmd_hash, "summary": "TEST_OK 2/2 skipped=0 wall=22s",
                },
            },
        }, ensure_ascii=False))

        calls_file = orca_dir / "calls.log"
        calls_before = calls_file.read_bytes() if calls_file.exists() else b""
        t1_before = (t01_dir / "state.json").read_bytes()
        t2_before = (t02_dir / "state.json").read_bytes()

        r_multi = task("status", task_id="T01,T02,T03")
        self.assertEqual(r_multi.returncode, 0, r_multi.stdout + r_multi.stderr)
        self.assertEqual(calls_file.read_bytes() if calls_file.exists() else b"", calls_before)
        self.assertEqual((t01_dir / "state.json").read_bytes(), t1_before)
        self.assertEqual((t02_dir / "state.json").read_bytes(), t2_before)

        lines = r_multi.stdout.splitlines()
        self.assertIn(f"STATUS T01 base={base_sha[:7]} head={t01_sha[:7]} squashed={t01_sha[:7]} master=已合并({t01_sha[:7]}) 工作树=不在 未提交=-", lines)
        self.assertIn(f"STATUS T02 base={t01_sha[:7]} head={t02_sha[:7]} squashed=- master=未动 工作树=在 未提交=0", lines)
        self.assertIn("STATUS T03 未开工", lines)

        # Merged T01 must not print gate or uncollected lines; T02 prints gate (from its own triage file) and uncollected/unfinished runs
        t01_idx = next(i for i, ln in enumerate(lines) if ln.startswith("STATUS T01 "))
        t02_idx = next(i for i, ln in enumerate(lines) if ln.startswith("STATUS T02 "))
        t03_idx = next(i for i, ln in enumerate(lines) if ln.startswith("STATUS T03 "))
        t01_block = lines[t01_idx + 1 : t02_idx]
        t02_block = lines[t02_idx + 1 : t03_idx]
        self.assertEqual(t01_block, [], t01_block)
        self.assertTrue(any(ln.startswith("门禁：可合并（主控接受 r1-review） | 命令哈希=") for ln in t02_block), t02_block)
        uncol_fix = next(ln for ln in t02_block if ln.startswith("未收集 ") and "r2-fix" in ln)
        self.assertIn("disp-t02-r2-fix", uncol_fix)
        self.assertIn("run-t02-r2", uncol_fix)
        self.assertIn("2026-01-02T00:03:00Z", uncol_fix)
        uncol_saved = next(ln for ln in t02_block if ln.startswith("未收集 ") and "r2-saved" in ln)
        self.assertIn("disp-t02-r2-saved", uncol_saved)
        self.assertIn("run-t02-saved", uncol_saved)
        self.assertIn("collect -Name r2-saved", uncol_saved)
        unfin_local = next(ln for ln in t02_block if "local-dev" in ln)
        self.assertTrue(unfin_local.startswith("未结束 local-dev source=run "), unfin_local)
        self.assertIn("不用 collect", unfin_local)
        self.assertIn("等命令自己结束", unfin_local)
        self.assertFalse(any(ln.startswith("未收集 ") and "local-dev" in ln for ln in t02_block), t02_block)
        self.assertFalse(any("TEST base " in ln or "wall=5s" in ln for ln in lines))

        # Combined 6-column table keeps T01 and T02 strictly isolated (including accept triage files)
        self.assertIn("各轮记录：", lines)
        self.assertIn(STATUS_ROUNDS_HEADER, lines)
        row_lines = [ln for ln in lines if re.match(r"^\| T0[12] \| r\d+ \|", ln)]
        self.assertEqual([ln.split("|")[1].strip() + ":" + ln.split("|")[2].strip() for ln in row_lines], ["T01:r1", "T02:r1", "T02:r2"])
        cells_t01_r1 = [c.strip() for c in row_lines[0].strip().strip("|").split("|")]
        cells_t02_r1 = [c.strip() for c in row_lines[1].strip().strip("|").split("|")]
        cells_t02_r2 = [c.strip() for c in row_lines[2].strip().strip("|").split("|")]
        self.assertEqual(len(cells_t01_r1), 6)
        self.assertIn("model-t01-dev", cells_t01_r1[3])
        self.assertIn("11s", cells_t01_r1[4])
        self.assertIn("已接受（triage-t01.md）", cells_t01_r1[5])
        self.assertNotIn("triage-t02.md", row_lines[0])
        self.assertIn("model-t02-dev", cells_t02_r1[3])
        self.assertIn("22s", cells_t02_r1[4])
        self.assertIn("已接受（triage-t02.md）", cells_t02_r1[5])
        self.assertNotIn("triage-t01.md", row_lines[1])
        self.assertIn("未 collect", cells_t02_r2[3])
        self.assertEqual(cells_t02_r2[5], "-")

        # Non-r<N> entries identify which card they belong to
        idx_non = lines.index("非 r<N> 派发：")
        non_lines = [ln for ln in lines[idx_non + 1 :] if ln.startswith("- ")]
        self.assertTrue(any(ln.startswith("- T01 audit-t01（review）：") for ln in non_lines), non_lines)
        self.assertTrue(any(ln.startswith("- T02 audit-t02（review）：") for ln in non_lines), non_lines)
        self.assertEqual(lines[-1], "最近 Orca run：run-t02-saved（T02 r2-saved）")

        # Merged card + unstarted card still surfaces latest Orca run for session recovery
        r_merged_unstarted = task("status", task_id="T01,T03")
        self.assertEqual(r_merged_unstarted.returncode, 0, r_merged_unstarted.stdout + r_merged_unstarted.stderr)
        self.assertEqual(calls_file.read_bytes() if calls_file.exists() else b"", calls_before)
        self.assertEqual(r_merged_unstarted.stdout.splitlines()[-1], "最近 Orca run：run-t01-last（T01 r1-review）")

    def test_status_multi_task_rejected_by_mutating_commands(self):
        base = self.make_temp_dir()
        tool_dir = base / "crew"
        env = _clean_env(base / "home")
        _write_lf(tool_dir / "crew.json", json.dumps({"schema_version": 1, "repo": str(base / "repo"), "python": sys.executable, "test_command": "echo ok"}))
        s1 = tool_dir / "tasks" / "T01" / "state.json"
        s2 = tool_dir / "tasks" / "T02" / "state.json"
        _write_lf(s1, json.dumps({"task": "T01", "base": "a" * 40, "head": "a" * 40, "snapshots": []}))
        _write_lf(s2, json.dumps({"task": "T02", "base": "b" * 40, "head": "b" * 40, "snapshots": []}))
        s1_before, s2_before = s1.read_bytes(), s2.read_bytes()

        for cmd_args in (
            ["start"],
            ["snapshot", "-Name", "r1"],
            ["accept", "-Name", "r1-review", "-Items", "tasks/T01/fix.md"],
            ["test", "-Name", "r1"],
        ):
            r = _run_pwsh(TASK_PS1, [*cmd_args, "-Task", "T01,T02", "-Root", str(tool_dir)], tool_dir, env)
            self.assertEqual(r.returncode, 2, (cmd_args, r.stdout, r.stderr))
            self.assertIn("单个任务号", r.stdout)

        self.assertEqual(s1.read_bytes(), s1_before)
        self.assertEqual(s2.read_bytes(), s2_before)
        self.assertFalse((tool_dir / "tasks" / "T01,T02").exists())

    def test_check_assert_diff_details_and_limits(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        base_sha = _git(repo, ["rev-parse", "refs/heads/master"], env)
        _git(repo, ["worktree", "add", "-b", "agent/T01", str(wt), base_sha], env)
        _write_lf(t1_dir / "card.md", "```allow\ntests/*\n```\n")
        (t1_dir / "logs").mkdir(parents=True, exist_ok=True)
        (t1_dir / "prompts").mkdir(parents=True, exist_ok=True)

        long_body = "a" * 240
        base_lines = [
            "import unittest",
            "class TestMore(unittest.TestCase):",
            "    def test_drop(self):",
            "        self.assertEqual('dup', 'dup')",
            "        self.assertEqual('dup', 'dup')",
            f"        self.assertEqual('{long_body}', 'v0')",
            f"        self.assertEqual('{long_body}', 'v0')",
        ] + [f"        self.assertEqual('old_{i:02d}', {i})" for i in range(11)] + ["        self.assertEqual('old_10', 10)"]
        test_file = wt / "tests" / "test_app.py"
        _write_lf(test_file, "\n".join(base_lines) + "\n")
        _git(wt, ["add", "tests/test_app.py"], env)
        _git(wt, ["commit", "-m", "base tests"], env)
        head_sha = _git(wt, ["rev-parse", "HEAD"], env)
        st_path = t1_dir / "state.json"
        _write_lf(st_path, json.dumps({"task": "T01", "base": base_sha, "head": head_sha, "snapshots": [{"name": "base-tests", "sha": head_sha}]}))

        # Case 1: NOTE (test names unchanged) with >10 missing/added, duplicate counts, and >200-char line
        mod_lines = [
            "import unittest",
            "class TestMore(unittest.TestCase):",
            "    def test_drop(self):",
            "        self.assertEqual('dup', 'dup')",
        ] + [f"        self.assertEqual('new_{i:02d}', {i})" for i in range(12)] + ["        self.assertEqual('new_11', 11)"]
        _write_lf(test_file, "\n".join(mod_lines) + "\n")
        r_note = task("check", "-Name", "note-diff")
        self.assertEqual(r_note.returncode, 0, r_note.stdout + r_note.stderr)
        self.assertIn("CHECK_OK", r_note.stdout)
        self.assertIn("NOTE tests/test_app.py 少了 15 行旧断言", r_note.stdout)
        note_chk = (t1_dir / "checks" / "note-diff.txt").read_text(encoding="utf-8")
        for out in (r_note.stdout, note_chk):
            out_lines = out.splitlines()
            removed_lines = [ln for ln in out_lines if ln.startswith("  - ")]
            added_lines = [ln for ln in out_lines if ln.startswith("  + ")]
            self.assertEqual(len(removed_lines), 10, out)
            self.assertEqual(len(added_lines), 10, out)
            self.assertIn("  - self.assertEqual('dup', 'dup')(x1)", removed_lines)
            long_line = next(ln for ln in removed_lines if "aaaa" in ln)
            self.assertLessEqual(len(long_line), 200, long_line)
            self.assertTrue(long_line.endswith("…(x2)"), long_line)
            # Duplicate assertions beyond the 10th distinct line count by occurrence:
            # old: old_08(1) + old_09(1) + old_10(2) = 4; new: new_10(1) + new_11(2) = 3
            self.assertEqual(out_lines.count("  ……还有 4 行"), 1, out)
            self.assertEqual(out_lines.count("  ……还有 3 行"), 1, out)

        # Case 2: TEST_REMOVED checked via check, snapshot, and collect (problem count stays 1)
        rem_lines = [
            "import unittest",
            "class TestMore(unittest.TestCase):",
            "    def test_kept(self):",
            "        self.assertEqual('replacement', 1)",
        ]
        _write_lf(test_file, "\n".join(rem_lines) + "\n")
        r_rem = task("check", "-Name", "rem-diff")
        self.assertEqual(r_rem.returncode, 1, r_rem.stdout + r_rem.stderr)
        self.assertIn("CHECK_FAILED 1 ", r_rem.stdout)
        self.assertIn("TEST_REMOVED tests/test_app.py：test_drop（少了 16 行旧断言）", r_rem.stdout)
        rem_lines_out = r_rem.stdout.splitlines()
        idx_rem = next(i for i, ln in enumerate(rem_lines_out) if ln.startswith("TEST_REMOVED "))
        self.assertEqual(rem_lines_out[idx_rem + 1], "  消失的旧断言：")
        self.assertIn("  + self.assertEqual('replacement', 1)", rem_lines_out)

        r_snap = task("snapshot", "-Name", "r1-fail")
        self.assertEqual(r_snap.returncode, 1, r_snap.stdout + r_snap.stderr)
        self.assertIn("  消失的旧断言：", r_snap.stdout)
        self.assertIn("  + self.assertEqual('replacement', 1)", r_snap.stdout)
        self.assertIn("  消失的旧断言：", (t1_dir / "checks" / "r1-fail-snapshot.txt").read_text(encoding="utf-8"))

        st = json.loads(st_path.read_text(encoding="utf-8"))
        st["orca"] = {"runs": {"r1-dev": {
            "runner": "agy", "role": "dev", "dispatch": "ctx_antigravity", "run": "run1",
            "head": st["head"], "started": "2026-01-01T00:00:00Z",
        }}}
        _write_lf(st_path, json.dumps(st))
        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "done", "ok")])
        r_col = task("collect", "-Name", "r1-dev")
        self.assertEqual(r_col.returncode, 1, r_col.stdout + r_col.stderr)
        self.assertIn("  消失的旧断言：", r_col.stdout)
        self.assertIn("  + self.assertEqual('replacement', 1)", r_col.stdout)
        self.assertIn("  消失的旧断言：", (t1_dir / "checks" / "r1-dev.txt").read_text(encoding="utf-8"))

    def test_check_and_cli_actionable_hints_deduped(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        base_sha = _git(repo, ["rev-parse", "refs/heads/master"], env)
        _git(repo, ["worktree", "add", "-b", "agent/T01", str(wt), base_sha], env)
        _write_lf(t1_dir / "card.md", "```allow\ntests/*\n```\n")
        (t1_dir / "logs").mkdir(parents=True, exist_ok=True)
        (t1_dir / "prompts").mkdir(parents=True, exist_ok=True)
        _write_lf(wt / "src" / "extra1.py", "a = 1\n")
        _write_lf(wt / "src" / "extra2.py", "b = 2\n")
        _git(wt, ["add", "src/extra1.py", "src/extra2.py"], env)
        _git(wt, ["commit", "-m", "add extras"], env)
        head_sha = _git(wt, ["rev-parse", "HEAD"], env)
        state_path = t1_dir / "state.json"
        st = {"task": "T01", "base": base_sha, "head": head_sha, "snapshots": []}
        _write_lf(state_path, json.dumps(st))

        # Trigger 2 OUT_OF_SCOPE + 2 DELETED + 1 TEST_REMOVED + 1 TEST_SKIPPED in one check
        _write_lf(wt / "outside1.py", "1\n")
        _write_lf(wt / "outside2.py", "2\n")
        (wt / "src" / "extra1.py").unlink()
        (wt / "src" / "extra2.py").unlink()
        _write_lf(wt / "tests" / "test_app.py", "import unittest\n@unittest.skip('x')\nclass TestApp(unittest.TestCase):\n    pass\n")
        r_chk = task("check", "-Name", "all-hints")
        self.assertEqual(r_chk.returncode, 1, r_chk.stdout + r_chk.stderr)
        self.assertIn("CHECK_FAILED 8 ", r_chk.stdout)
        lines = r_chk.stdout.splitlines()
        self.assertEqual(sum(1 for ln in lines if "改卡的 allow" in ln), 1, r_chk.stdout)
        self.assertEqual(sum(1 for ln in lines if "要求删除或移动" in ln), 1, r_chk.stdout)
        self.assertEqual(sum(1 for ln in lines if "核实测试覆盖还在" in ln), 1, r_chk.stdout)

        # Missing prompt file hint includes -Name
        r_no_prompt = task("dispatch", "-Runner", "agy", "-Name", "missing-p")
        self.assertEqual(r_no_prompt.returncode, 2, r_no_prompt.stdout + r_no_prompt.stderr)
        self.assertIn("没有提示词文件", r_no_prompt.stdout)
        self.assertIn("prompt", r_no_prompt.stdout)
        self.assertIn("-Name missing-p", r_no_prompt.stdout)

        # Missing {{N}} and {{IDS}} hints
        items_ok = t1_dir / "items.md"
        _write_lf(items_ok, "F1: fix\n")
        r_no_n = task("prompt", "-Template", "fix", "-Name", "p-no-n", "-Items", str(items_ok))
        self.assertEqual(r_no_n.returncode, 2, r_no_n.stdout + r_no_n.stderr)
        self.assertIn("模板里的 {{N}} 没有给值", r_no_n.stdout)
        self.assertIn("-Round", r_no_n.stdout)

        r_no_ids = task("prompt", "-Template", "rereview", "-Name", "p-no-ids", "-Round", "2", "-Extra", "无补充")
        self.assertEqual(r_no_ids.returncode, 2, r_no_ids.stdout + r_no_ids.stderr)
        self.assertIn("模板里的 {{IDS}} 没有给值", r_no_ids.stdout)
        self.assertIn("-Ids", r_no_ids.stdout)

        # Missing -Items file hint in prompt and accept
        r_bad_items_p = task("prompt", "-Template", "fix", "-Name", "p-bad-items", "-Round", "2", "-Items", "nope.md")
        self.assertEqual(r_bad_items_p.returncode, 2, r_bad_items_p.stdout + r_bad_items_p.stderr)
        err_first_line = r_bad_items_p.stdout.splitlines()[0]
        self.assertRegex(err_first_line, r"(Cannot find path|找不到路径)")
        self.assertIn("nope.md", err_first_line)
        self.assertNotIn("找不到 -Items 文件", err_first_line)
        self.assertIn("tasks\\T01\\<文件>", r_bad_items_p.stdout)
        self.assertLess(r_bad_items_p.stdout.index(err_first_line), r_bad_items_p.stdout.index("处理："))

        cur_head = st["head"]
        cur_tree = _git(wt, ["rev-parse", f"{cur_head}^{{tree}}"], _clean_env(tool_dir.parent / "home"))
        st["orca"] = {"runs": {
            "r1-review": {
                "runner": "codex", "role": "review", "dispatch": "ctx_codex", "run": "run1",
                "head": cur_head, "tree": cur_tree, "started": "2026-01-01T00:00:00Z",
                "ended": "2026-01-01T00:01:00Z", "outcome": "succeeded",
                "verdict": "NEEDS_CHANGES", "check": "CHECK_OK", "collected_ok": True,
            },
        }}
        _write_lf(state_path, json.dumps(st))
        r_bad_items_a = task("accept", "-Name", "r1-review", "-Items", "nope.md")
        self.assertEqual(r_bad_items_a.returncode, 1, r_bad_items_a.stdout + r_bad_items_a.stderr)
        self.assertIn("ACCEPT_REFUSED", r_bad_items_a.stdout)
        self.assertIn("tasks\\T01\\<文件>", r_bad_items_a.stdout)

        # REVIEW_VERDICT_MISSING hint points to orca.md sections
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "no verdict here"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "still no verdict")])
        r_miss = task("collect", "-Name", "r1-review")
        self.assertEqual(r_miss.returncode, 1, r_miss.stdout + r_miss.stderr)
        self.assertIn("REVIEW_VERDICT_MISSING", r_miss.stdout)
        self.assertIn("references/orca.md", r_miss.stdout)
        self.assertIn("dispatch 和 collect", r_miss.stdout)
        self.assertIn("取报告", r_miss.stdout)

    def test_squash_rejects_multiline_message_without_blank_second_line(self):
        tool_dir, _, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 7\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        self._seed_gate_passed(tool_dir, "T01", env=env, test_name="r1", review_name="r1-review")

        head_before = _git(wt, ["rev-parse", "HEAD"], env)
        state_before = (t1_dir / "state.json").read_bytes()
        bad_msg = t1_dir / "bad-msg.txt"
        _write_lf(bad_msg, "T01: summary line\nsecond line without blank separator\n")

        r_bad = task("squash", "-MessageFile", str(bad_msg))
        self.assertEqual(r_bad.returncode, 2, r_bad.stdout + r_bad.stderr)
        self.assertIn("第二行必须是空行", r_bad.stdout)
        self.assertEqual(_git(wt, ["rev-parse", "HEAD"], env), head_before)
        self.assertEqual((t1_dir / "state.json").read_bytes(), state_before)
        self.assertEqual(_git(repo, ["branch", "--list", "agent/T01-wip"], env), "")

        good_msg = t1_dir / "good-msg.txt"
        _write_lf(good_msg, "T01: summary line\n\nDetailed body line.\n")
        r_good = task("squash", "-MessageFile", str(good_msg))
        self.assertEqual(r_good.returncode, 0, r_good.stdout + r_good.stderr)
        self.assertIn("SQUASHED", r_good.stdout)
        self.assertEqual(_git(wt, ["log", "-1", "--format=%B"], env).strip(), "T01: summary line\n\nDetailed body line.")

    _LOCK_HELPER_CODE = r"""
import ctypes, json, os, sys
from pathlib import Path

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.argtypes = [
    ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
]
k32.CreateFileW.restype = ctypes.c_void_p
k32.CloseHandle.argtypes = [ctypes.c_void_p]
k32.CloseHandle.restype = ctypes.c_int

target_path = sys.argv[1]
mode = sys.argv[2]
Path(target_path).parent.mkdir(parents=True, exist_ok=True)
if mode == "hold_state_read":
    h = k32.CreateFileW(target_path, 0x80000000, 1, None, 3, 0x80, None)
else:
    h = k32.CreateFileW(target_path, 0xC0000000, 0, None, 4, 0x80, None)

invalid = ctypes.c_void_p(-1).value
if not h or h == invalid:
    sys.stderr.write(f"CreateFileW failed: {ctypes.get_last_error()}\n")
    sys.exit(2)

sys.stdout.write("LOCKED\n")
sys.stdout.flush()

try:
    for line in sys.stdin:
        cmd = line.strip()
        if cmd.startswith("WRITE_STATE:"):
            payload = json.loads(cmd[len("WRITE_STATE:"):])
            sp = Path(payload["state_path"])
            data = json.loads(sp.read_text(encoding="utf-8"))
            data[payload["key"]] = payload["value"]
            tmp = sp.with_name("state.json.helper.tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, sp)
            sys.stdout.write("WRITTEN\n")
            sys.stdout.flush()
        elif cmd == "RELEASE":
            break
finally:
    k32.CloseHandle(h)
sys.stdout.write("RELEASED\n")
sys.stdout.flush()
"""

    def _start_lock_holder(self, target_path: Path, env: dict[str, str], mode: str = "hold_lock") -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c", self._LOCK_HELPER_CODE, str(target_path), mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )

        def _cleanup_proc():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        self.addCleanup(_cleanup_proc)
        ready = proc.stdout.readline().strip()
        if ready != "LOCKED":
            stderr = proc.stderr.read()
            self.fail(f"lock holder failed to start ({ready!r}): {stderr}")
        return proc

    def _release_lock_holder(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            proc.stdin.write("RELEASE\n")
            proc.stdin.flush()
            out = proc.stdout.readline().strip()
            self.assertEqual(out, "RELEASED")
            proc.wait(timeout=5)

    def _wait_flag(self, flag: Path, timeout: float, message: str) -> None:
        deadline = time.monotonic() + timeout
        while not flag.exists():
            if time.monotonic() > deadline:
                self.fail(message)
            time.sleep(0.02)

    @contextlib.contextmanager
    def _start_paused_test(
        self, tool_dir: Path, t1_dir: Path, env: dict[str, str], test_name: str, prefix: str
    ):
        started_flag = tool_dir / f"{prefix}_started.flag"
        go_flag = tool_dir / f"{prefix}_go.flag"
        done_flag = tool_dir / f"{prefix}_done.flag"
        hook_py = t1_dir / f"{prefix}_hook.py"
        _write_lf(
            hook_py,
            (
                "import time\nfrom pathlib import Path\n"
                f"Path({str(started_flag)!r}).write_text('started', encoding='utf-8')\n"
                "dl = time.monotonic() + 15.0\n"
                f"while not Path({str(go_flag)!r}).exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.02)\n"
                f"Path({str(done_flag)!r}).write_text('ok', encoding='utf-8')\n"
            ),
        )
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = f'& "{sys.executable}" "{hook_py}"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        task_proc = subprocess.Popen(
            ["pwsh", "-NoProfile", "-File", str(TASK_PS1), "test", "-Task", "T01", "-Name", test_name, "-Root", str(tool_dir)],
            cwd=str(tool_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            self._wait_flag(started_flag, 10.0, "test_command did not start before deadline")

            def resume_test(settle_seconds: float = 0.15) -> None:
                _write_lf(go_flag, "go\n")
                self._wait_flag(done_flag, 10.0, "test_command did not finish before deadline")
                if settle_seconds > 0:
                    time.sleep(settle_seconds)

            yield task_proc, resume_test
        finally:
            if task_proc.poll() is None:
                task_proc.kill()
                task_proc.wait(timeout=5)
            for s in (task_proc.stdout, task_proc.stderr):
                if s is not None:
                    s.close()

    def test_state_lock_waits_and_merges_concurrent_write(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        lock_path = t1_dir / "state.json.lock"

        with self._start_paused_test(tool_dir, t1_dir, env, "r1", "test") as (task_proc, resume_test):
            running_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(running_state["tests"]["r1"]["result"], "running")

            holder = self._start_lock_holder(lock_path, env)
            before_bytes = state_path.read_bytes()
            resume_test(settle_seconds=0.35)
            self.assertIsNone(task_proc.poll(), "task.ps1 should wait while lock is held")
            self.assertEqual(state_path.read_bytes(), before_bytes)

            payload = json.dumps({"state_path": str(state_path), "key": "helper_note", "value": "written_while_locked"})
            holder.stdin.write(f"WRITE_STATE:{payload}\n")
            holder.stdin.flush()
            self.assertEqual(holder.stdout.readline().strip(), "WRITTEN")
            self._release_lock_holder(holder)

            stdout, stderr = task_proc.communicate(timeout=15)
            self.assertEqual(task_proc.returncode, 0, stdout + stderr)
            self.assertIn("TEST_OK", stdout)

        final_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(final_state.get("helper_note"), "written_while_locked")
        self.assertIs(final_state["tests"]["r1"]["passed"], True)
        self.assertTrue(lock_path.exists(), "lock file must persist and not be deleted")

    def test_collect_dispatch_and_run_preserve_concurrent_state_updates(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        base = tool_dir.parent
        env = _clean_env(base / "home", extra={"FAKE_ORCA_DIR": str(orca_dir), "FAKE_ORCA_FAIL": ""})
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        self.assertEqual(task("prompt", "-Template", "dev", "-Name", "r1-dev").returncode, 0)

        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = f'& "{sys.executable}" -c "print(\'SUITE core ran=1 failed=0 skipped=0 seconds=0.1 OK\')"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        def _ps_single(val: object) -> str:
            return "'" + str(val).replace("'", "''") + "'"

        orig_orca = base / "fake-orca.ps1"
        hook_orca = base / "fake-orca-concurrent.ps1"
        hook_orca_src = (
            "$ErrorActionPreference = 'Stop'\n"
            "$all = @($args)\n"
            f"$taskPs1 = {_ps_single(TASK_PS1)}\n"
            f"$toolDir = {_ps_single(tool_dir)}\n"
            f"$orig = {_ps_single(orig_orca)}\n"
            "if ($all[1] -eq 'worker-start') {\n"
            "    $tOut = & pwsh -NoProfile -File $taskPs1 test -Task T01 -Name during_dispatch -Root $toolDir 2>&1\n"
            "    if ($LASTEXITCODE -ne 0) { throw \"concurrent test during worker-start failed: $($tOut -join ' ')\" }\n"
            "} elseif ($all[1] -eq 'inbox') {\n"
            "    $tOut = & pwsh -NoProfile -File $taskPs1 test -Task T01 -Name during_collect -Root $toolDir 2>&1\n"
            "    if ($LASTEXITCODE -ne 0) { throw \"concurrent test during inbox failed: $($tOut -join ' ')\" }\n"
            "}\n"
            "& $orig @all\n"
            "exit $LASTEXITCODE\n"
        )
        _write_lf(hook_orca, hook_orca_src)

        r_disp = _run_pwsh(
            TASK_PS1,
            ["dispatch", "-Runner", "agy", "-Name", "r1-dev", "-Task", "T01", "-Root", str(tool_dir), "-Orca", str(hook_orca)],
            base,
            env,
        )
        self.assertEqual(r_disp.returncode, 0, r_disp.stdout + r_disp.stderr)
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["orca"]["runs"]["r1-dev"]["dispatch"], "ctx_antigravity")
        self.assertIs(state["tests"]["during_dispatch"]["passed"], True)

        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "T01 done", "done")])
        r_coll = _run_pwsh(
            TASK_PS1,
            ["collect", "-Name", "r1-dev", "-Task", "T01", "-Root", str(tool_dir), "-Orca", str(hook_orca)],
            base,
            env,
        )
        self.assertEqual(r_coll.returncode, 0, r_coll.stdout + r_coll.stderr)
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["orca"]["runs"]["r1-dev"]["outcome"], "succeeded")
        self.assertEqual(state["orca"]["runs"]["r1-dev"]["check"], "CHECK_OK")
        self.assertIs(state["tests"]["during_dispatch"]["passed"], True)
        self.assertIs(state["tests"]["during_collect"]["passed"], True)

        _write_lf(wt / "src" / "app.py", "def ok():\n    return 2\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        base_delegate = base / "fake-delegate.ps1"
        _write_lf(base_delegate, FAKE_DELEGATE_PS1)
        hook_delegate = base / "fake-delegate-concurrent.ps1"
        hook_delegate_src = (
            "param(\n"
            "    [Parameter(Mandatory)][string]$Runner,\n"
            "    [Parameter(Mandatory)][string]$Workspace,\n"
            "    [Parameter(Mandatory)][string]$PromptFile,\n"
            "    [string]$Mode = 'write',\n"
            "    [string]$Session = '',\n"
            "    [int]$GuardMinutes = 60,\n"
            "    [string]$Root = (Get-Location).Path\n"
            ")\n"
            f"$taskPs1 = {_ps_single(TASK_PS1)}\n"
            f"$baseDel = {_ps_single(base_delegate)}\n"
            "$tOut = & pwsh -NoProfile -File $taskPs1 test -Task T01 -Name during_run -Root $Root 2>&1\n"
            "if ($LASTEXITCODE -ne 0) { throw \"concurrent test during run failed: $($tOut -join ' ')\" }\n"
            "& $baseDel @PSBoundParameters\n"
            "exit $LASTEXITCODE\n"
        )
        _write_lf(hook_delegate, hook_delegate_src)
        crew["repo"] = str(base / "wrong_repo_path")
        _write_lf(crew_file, json.dumps(crew, indent=2))
        r_run = _run_pwsh(
            TASK_PS1,
            ["run", "-Task", "T01", "-Runner", "codex", "-Name", "r1-review", "-Root", str(tool_dir), "-Repo", str(base / "repo"), "-Delegate", str(hook_delegate)],
            base,
            dict(env, FAKE_DELEGATE_ACTION="codex_r1"),
        )
        self.assertEqual(r_run.returncode, 0, r_run.stdout + r_run.stderr)
        self.assertIn("CHECK_OK r1-review", r_run.stdout)
        crew["repo"] = str(base / "repo")
        _write_lf(crew_file, json.dumps(crew, indent=2))
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["sessions"]["codex"], "codex-sess-1")
        self.assertIs(state["tests"]["during_run"]["passed"], True)

        # Follow up with a passing review so T16 squash gate allows squash
        self._seed_gate_passed(tool_dir, "T01", env=env, review_name="r2-review", seed_test=False)
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))

        # Also check squash preserves concurrent state updates
        msg_file = t1_dir / "squash-msg.txt"
        _write_lf(msg_file, "T01: concurrent test\n")
        state["squash_concurrent"] = "preserved"
        _write_lf(t1_dir / "state.json", json.dumps(state, indent=2))
        r_sq = task("squash", "-MessageFile", str(msg_file))
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
        final_state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(final_state.get("squash_concurrent"), "preserved")
        self.assertEqual(final_state["head"], final_state["squashed"])

    def test_state_lock_released_when_holder_killed(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        t1_dir = tool_dir / "tasks" / "T01"
        lock_path = t1_dir / "state.json.lock"

        with self._start_paused_test(tool_dir, t1_dir, env, "after-kill", "kill") as (task_proc, resume_test):
            holder = self._start_lock_holder(lock_path, env)
            resume_test(settle_seconds=0.15)
            self.assertIsNone(task_proc.poll(), "task.ps1 should wait while holder is alive")

            t_kill = time.monotonic()
            holder.kill()
            holder.wait(timeout=5)
            stdout, stderr = task_proc.communicate(timeout=10)
            elapsed = time.monotonic() - t_kill
            self.assertEqual(task_proc.returncode, 0, stdout + stderr)
            self.assertIn("TEST_OK", stdout)
            self.assertLess(elapsed, 5.0, "task.ps1 should acquire lock promptly after holder is killed")

        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        self.assertIs(state["tests"]["after-kill"]["passed"], True)
        self.assertTrue(lock_path.exists())

    def test_state_lock_timeout_and_snapshot_dispatch_write_failed(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start", task_id="T01").returncode, 0)
        self.assertEqual(task("start", task_id="T02").returncode, 0)

        wt1 = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        t2_dir = tool_dir / "tasks" / "T02"
        card1 = t1_dir / "card.md"
        _write_lf(card1, card1.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        t1_state_before = (t1_dir / "state.json").read_bytes()
        t2_state_before = (t2_dir / "state.json").read_bytes()
        commits_before = int(_git(wt1, ["rev-list", "--count", "HEAD"], env))

        holder1 = self._start_lock_holder(t1_dir / "state.json.lock", env)
        short_wait = {"OIL_CREW_LOCK_WAIT_MS": "120"}

        t0 = time.monotonic()
        r_test = task("test", "-Name", "timeout_test", task_id="T01", extra_env=short_wait)
        elapsed_test = time.monotonic() - t0
        self.assertLess(elapsed_test, 5.0, f"short lock wait should finish well under 10s, took {elapsed_test:.2f}s")
        self.assertNotEqual(r_test.returncode, 0)
        self.assertIn(f"STATE_LOCK_TIMEOUT {t1_dir / 'state.json.lock'}", r_test.stdout)
        self.assertEqual((t1_dir / "state.json").read_bytes(), t1_state_before)

        _write_lf(wt1 / "src" / "app.py", "def ok():\n    return 99\n")
        t0 = time.monotonic()
        r_snap = task("snapshot", "-Name", "r1", task_id="T01", extra_env=short_wait)
        elapsed_snap = time.monotonic() - t0
        self.assertLess(elapsed_snap, 5.0, f"short lock wait should finish well under 10s, took {elapsed_snap:.2f}s")
        self.assertNotEqual(r_snap.returncode, 0)
        self.assertIn(f"STATE_LOCK_TIMEOUT {t1_dir / 'state.json.lock'}", r_snap.stdout)
        self.assertEqual((t1_dir / "state.json").read_bytes(), t1_state_before)
        new_sha = _git(wt1, ["rev-parse", "HEAD"], env)
        self.assertEqual(int(_git(wt1, ["rev-list", "--count", "HEAD"], env)), commits_before + 1)
        self.assertIn(f"STATE_WRITE_FAILED snapshot {new_sha}", r_snap.stdout)

        self._release_lock_holder(holder1)
        r_snap_again = task("snapshot", "-Name", "r1", task_id="T01")
        self.assertNotEqual(r_snap_again.returncode, 0)
        self.assertIn("HEAD_MOVED", r_snap_again.stdout)
        self.assertEqual(int(_git(wt1, ["rev-list", "--count", "HEAD"], env)), commits_before + 1)
        self.assertEqual((t1_dir / "state.json").read_bytes(), t1_state_before)

        # Dispatch timeout after Orca worker-start succeeds -> STATE_LOCK_TIMEOUT + STATE_WRITE_FAILED dispatch <id>
        p2 = t2_dir / "prompts" / "r1-dev.md"
        _write_lf(p2, "T02 dev prompt\n")
        holder2 = self._start_lock_holder(t2_dir / "state.json.lock", env)
        t0 = time.monotonic()
        r_disp = task("dispatch", "-Runner", "agy", "-Name", "r1-dev", task_id="T02", extra_env=short_wait)
        elapsed_disp = time.monotonic() - t0
        self.assertLess(elapsed_disp, 5.0, f"short lock wait should finish well under 10s, took {elapsed_disp:.2f}s")
        self.assertNotEqual(r_disp.returncode, 0)
        self.assertIn(f"STATE_LOCK_TIMEOUT {t2_dir / 'state.json.lock'}", r_disp.stdout)
        self.assertIn("STATE_WRITE_FAILED dispatch ctx_antigravity", r_disp.stdout)
        self.assertEqual((t2_dir / "state.json").read_bytes(), t2_state_before)
        self._release_lock_holder(holder2)

        # Verify tools.md documents OIL_CREW_LOCK_WAIT_MS, STATE_LOCK_TIMEOUT, and STATE_WRITE_FAILED recovery
        tools_text = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8")
        self.assertIn("OIL_CREW_LOCK_WAIT_MS", tools_text)
        self.assertIn("STATE_LOCK_TIMEOUT", tools_text)
        self.assertIn("STATE_WRITE_FAILED", tools_text)
        self.assertIn("orca.runs.<名>", tools_text)
        self.assertIn("orca.last", tools_text)

    def test_state_atomic_replace_retries_and_write_failed_on_exhaustion(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        lock_path = t1_dir / "state.json.lock"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        # Part A: brief reader handle on state.json is tolerated by atomic replacement retries
        with self._start_paused_test(tool_dir, t1_dir, env, "retry_ok", "retry") as (task_proc, resume_test):
            lock_holder = self._start_lock_holder(lock_path, env)
            state_reader = self._start_lock_holder(state_path, env, mode="hold_state_read")
            resume_test(settle_seconds=0.15)
            self._release_lock_holder(lock_holder)
            time.sleep(0.06)
            self.assertIsNone(task_proc.poll(), "task.ps1 should be retrying atomic replace while state.json is open")
            self._release_lock_holder(state_reader)
            stdout, stderr = task_proc.communicate(timeout=10)
            self.assertEqual(task_proc.returncode, 0, stdout + stderr)
            self.assertIn("TEST_OK", stdout)
        self.assertIs(json.loads(state_path.read_text(encoding="utf-8"))["tests"]["retry_ok"]["passed"], True)

        # Part B: persistent unreplaceable state.json exhausts replace retries on snapshot, emits STATE_WRITE_FAILED, cleans temp file, releases lock
        _write_lf(wt / "src" / "app.py", "def ok():\n    return 123\n")
        state_before = state_path.read_bytes()
        persistent_reader = self._start_lock_holder(state_path, env, mode="hold_state_read")
        r_snap = task("snapshot", "-Name", "r1")
        self._release_lock_holder(persistent_reader)

        self.assertNotEqual(r_snap.returncode, 0)
        self.assertNotIn("STATE_LOCK_TIMEOUT", r_snap.stdout)
        new_sha = _git(wt, ["rev-parse", "HEAD"], env)
        self.assertIn(f"STATE_WRITE_FAILED snapshot {new_sha}", r_snap.stdout)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(list(t1_dir.glob("state.json.tmp*")), [])
        # Lock must be released after write error
        probe_holder = self._start_lock_holder(lock_path, env)
        self._release_lock_holder(probe_holder)

    def test_state_atomic_replace_changes_inode_without_leftover_tmp(self):
        tool_dir, _, task = self.make_orca_fixture()
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = f'& "{sys.executable}" -c "print(\'ok\')"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        ino_before_test = os.stat(state_path).st_ino
        self.assertGreater(ino_before_test, 0)

        r_test = task("test", "-Name", "atomic_ino")
        self.assertEqual(r_test.returncode, 0, r_test.stdout + r_test.stderr)
        ino_after_test = os.stat(state_path).st_ino
        self.assertGreater(ino_after_test, 0)
        self.assertNotEqual(
            ino_after_test,
            ino_before_test,
            "state.json file identity (st_ino) must change after atomic replacement",
        )
        self.assertEqual(list(t1_dir.glob("state.json.tmp*")), [])

        _write_lf(wt / "src" / "app.py", "def ok():\n    return 7\n")
        r_snap = task("snapshot", "-Name", "r1")
        self.assertEqual(r_snap.returncode, 0, r_snap.stdout + r_snap.stderr)
        ino_after_snap = os.stat(state_path).st_ino
        self.assertNotEqual(
            ino_after_snap,
            ino_after_test,
            "snapshot must atomically replace state.json instead of overwriting in place",
        )
        self.assertEqual(list(t1_dir.glob("state.json.tmp*")), [])

    def test_state_clean_env_strips_lock_wait_ms_unless_explicit(self):
        base = self.make_temp_dir()
        prev_existed = "OIL_CREW_LOCK_WAIT_MS" in os.environ
        prev_val = os.environ.get("OIL_CREW_LOCK_WAIT_MS")
        os.environ["OIL_CREW_LOCK_WAIT_MS"] = "50"
        try:
            cleaned = _clean_env(base / "home")
            self.assertNotIn("OIL_CREW_LOCK_WAIT_MS", cleaned)
            explicit = _clean_env(base / "home", extra={"OIL_CREW_LOCK_WAIT_MS": "120"})
            self.assertEqual(explicit.get("OIL_CREW_LOCK_WAIT_MS"), "120")
        finally:
            if prev_existed and prev_val is not None:
                os.environ["OIL_CREW_LOCK_WAIT_MS"] = prev_val
            else:
                os.environ.pop("OIL_CREW_LOCK_WAIT_MS", None)

    def test_collect_state_lock_timeout_recovery_and_tools_docs(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        lock_path = t1_dir / "state.json.lock"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        self.assertEqual(task("prompt", "-Template", "dev", "-Name", "r1-dev").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "agy", "-Name", "r1-dev").returncode, 0)

        _write_lf(wt / "src" / "app.py", "def ok():\n    return 5\n")
        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "T01 done", "first report body")])

        state_before = state_path.read_bytes()
        holder = self._start_lock_holder(lock_path, env)
        t0 = time.monotonic()
        r_fail = task("collect", "-Name", "r1-dev", extra_env={"OIL_CREW_LOCK_WAIT_MS": "120"})
        elapsed_collect = time.monotonic() - t0
        self._release_lock_holder(holder)

        self.assertLess(elapsed_collect, 5.0)
        self.assertNotEqual(r_fail.returncode, 0)
        self.assertIn(f"STATE_LOCK_TIMEOUT {lock_path}", r_fail.stdout)
        self.assertEqual(state_path.read_bytes(), state_before)
        report_path = t1_dir / "logs" / "r1-dev.md"
        self.assertTrue(report_path.exists())
        self.assertIn("first report body", report_path.read_text(encoding="utf-8"))

        r_status = task("status")
        self.assertEqual(r_status.returncode, 0, r_status.stdout + r_status.stderr)
        run_line = next(ln for ln in r_status.stdout.splitlines() if ln.startswith("RUN r1-dev "))
        self.assertIn("logs\\r1-dev.md=在", run_line)
        self.assertNotIn("未 collect", run_line)
        self.assertIn("outcome=-", run_line)
        self.assertIn("check=-", run_line)

        _write_inbox(orca_dir, [("worker_done", "ctx_antigravity", "T01 done", "recovered report body")])
        r_ok = task("collect", "-Name", "r1-dev")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("COLLECT_OK", r_ok.stdout)
        self.assertIn("recovered report body", report_path.read_text(encoding="utf-8"))
        final_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(final_state["orca"]["runs"]["r1-dev"]["outcome"], "succeeded")
        self.assertEqual(final_state["orca"]["runs"]["r1-dev"]["check"], "CHECK_OK")

        tools_lines = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8").splitlines()
        sw_line = next(ln for ln in tools_lines if ln.startswith("| `STATE_WRITE_FAILED` |"))
        for token in (
            r"logs\<名>.dispatch.json",
            "runner",
            "role",
            "run",
            "model",
            "effort",
            "started",
            "resumed_from",
            "old_worktree",
            "没有别的命令在跑",
            "collect",
            "STATE_LOCK_TIMEOUT",
            "ERROR",
            "outcome",
            "-Name",
            "重跑",
        ):
            self.assertIn(token, sw_line)

    @staticmethod
    def _is_win_pid_alive(pid: int) -> bool:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(0x00101000, False, int(pid))
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            k32.CloseHandle(h)

    def _spawn_unrelated_ws_python(self, ws: Path, env: dict[str, str]) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; sys.stdout.write('READY\\n'); sys.stdout.flush(); time.sleep(60)", str(ws)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )

        def _cleanup():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    s.close()

        self.addCleanup(_cleanup)
        ready = proc.stdout.readline().strip()
        self.assertEqual(ready, "READY")
        return proc

    def test_test_timeout_kills_process_tree_and_preserves_unrelated_process(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"

        pids_file = tool_dir / "spawned_pids.json"
        orphan_ready = tool_dir / "orphan_pid.txt"
        grandchild_code = (
            "import os, pathlib, time; "
            f"pathlib.Path({str(tool_dir / 'gc_alive.flag')!r}).write_text(str(os.getpid()), encoding='utf-8'); "
            "time.sleep(60)"
        )
        orphan_child_code = (
            "import os, pathlib, subprocess, sys, time; "
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"pathlib.Path({str(orphan_ready)!r}).write_text(str(gc.pid), encoding='utf-8'); "
            "sys.exit(0)"
        )
        child_script = t1_dir / "hang_tree.py"
        _write_lf(
            child_script,
            (
                "import json, os, pathlib, subprocess, sys, time\n"
                f"gc_flag = pathlib.Path({str(tool_dir / 'gc_alive.flag')!r})\n"
                f"gc = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
                f"mid = subprocess.Popen([sys.executable, '-c', {orphan_child_code!r}])\n"
                "mid.wait(timeout=10)\n"
                f"orphan_pid_p = pathlib.Path({str(orphan_ready)!r})\n"
                "deadline = time.monotonic() + 10.0\n"
                "while (not gc_flag.exists() or not orphan_pid_p.exists()) and time.monotonic() < deadline:\n"
                "    time.sleep(0.02)\n"
                f"pathlib.Path({str(pids_file)!r}).write_text("
                "json.dumps({'child': os.getpid(), 'grandchild': gc.pid, 'orphan': int(orphan_pid_p.read_text(encoding='utf-8'))}), "
                "encoding='utf-8')\n"
                "print('日志输出_中文准备挂起', flush=True)\n"
                "time.sleep(60)\n"
            ),
        )

        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_timeout_seconds"] = 3
        crew["test_command"] = f'& "{sys.executable}" -X utf8 "{child_script}"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        unrelated = self._spawn_unrelated_ws_python(wt, env)

        t0 = time.monotonic()
        r = task("test", "-Name", "r1")
        elapsed = time.monotonic() - t0

        self.assertIsNone(unrelated.poll(), "unrelated process mentioning wt must remain alive after test timeout")
        self.assertLess(elapsed, 15.0, f"test timeout took too long: {elapsed:.2f}s")
        self.assertNotEqual(r.returncode, 0)
        log_path = t1_dir / "logs" / "r1.log"
        self.assertRegex(r.stdout.strip(), rf"^TEST_TIMEOUT wall=\d+s（日志 {re.escape(str(log_path))}）$")
        self.assertTrue(log_path.exists())
        self.assertIn("日志输出_中文准备挂起", log_path.read_text(encoding="utf-8"))

        self.assertTrue(pids_file.exists(), "child test script did not record spawned PIDs before timeout")
        pids = json.loads(pids_file.read_text(encoding="utf-8"))
        for role, pid in pids.items():
            self.assertFalse(self._is_win_pid_alive(pid), f"{role} process pid={pid} must be terminated on timeout")

        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        entry = state["tests"]["r1"]
        self.assertIs(entry["passed"], False)
        self.assertEqual(entry["result"], "timeout")
        self.assertEqual(entry["summary"], r.stdout.strip())
        self.assertIsInstance(entry["seconds"], int)
        self.assertTrue(entry["ended"])

        # status still reads timeout entries cleanly
        r_status = task("status")
        self.assertEqual(r_status.returncode, 0, r_status.stdout + r_status.stderr)
        self.assertIn("TEST r1 passed=false", r_status.stdout)
        self.assertIn("TEST_TIMEOUT", r_status.stdout)

    def test_run_delegate_timeout_kills_tree_and_marks_unrelated_not_killed(self):
        base = self.make_temp_dir()
        home = base / "home"
        tool_dir = base / "crew"
        ws = tool_dir / "wt" / "T15"
        prompt = tool_dir / "tasks" / "T15" / "prompts" / "r1-dev.md"
        ws.mkdir(parents=True)
        _write_lf(prompt, "timeout delegate prompt")

        pids_file = base / "dlg_pids.json"
        dlg_py = home / ".claude" / "skills" / "oil-delegate" / "scripts" / "delegate.py"
        _write_lf(
            dlg_py,
            (
                "import json, os, pathlib, subprocess, sys, time\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"pathlib.Path({str(pids_file)!r}).write_text(json.dumps({{'child': os.getpid(), 'grandchild': gc.pid}}), encoding='utf-8')\n"
                "time.sleep(60)\n"
            ),
        )
        _write_lf(
            tool_dir / "crew.json",
            json.dumps({"schema_version": 1, "repo": str(base), "python": sys.executable, "test_command": "echo ok"}),
        )

        env = _clean_env(home)
        unrelated = self._spawn_unrelated_ws_python(ws, env)

        t0 = time.monotonic()
        res = _run_pwsh(
            RUN_DELEGATE_PS1,
            ["-Runner", "agy", "-Workspace", str(ws), "-PromptFile", str(prompt), "-GuardMinutes", "0.02", "-Root", str(tool_dir)],
            base,
            env,
        )
        elapsed = time.monotonic() - t0

        self.assertIsNone(unrelated.poll(), "unrelated process in same ws must stay alive on guard timeout")
        self.assertLess(elapsed, 15.0)
        self.assertEqual(res.returncode, 124, res.stdout + res.stderr)
        self.assertIn("delegate_pid=", res.stdout)
        self.assertIn("guard_timeout=", res.stdout)
        self.assertNotIn("killed_leftover", res.stdout)
        self.assertRegex(res.stdout, rf"(?m)^not_killed pid={unrelated.pid} name=")

        self.assertTrue(pids_file.exists())
        pids = json.loads(pids_file.read_text(encoding="utf-8"))
        for role, pid in pids.items():
            self.assertFalse(self._is_win_pid_alive(pid), f"delegate {role} pid={pid} must be terminated on timeout")

    def test_timeout_config_validation_init_default_and_tools_doc(self):
        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        tool_dir = base / "crew"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)

        init_res = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        crew_file = tool_dir / "crew.json"
        crew_data = json.loads(crew_file.read_text(encoding="utf-8"))
        self.assertEqual(crew_data.get("test_timeout_seconds"), 1200)

        self.assertEqual(_run_pwsh(TASK_PS1, ["start", "-Task", "T01", "-Root", str(tool_dir)], base, env).returncode, 0)

        # Invalid test_timeout_seconds values must error and name the field
        for bad_val in (0, -5, "10", "abc", 1.5, True, None):
            bad_cfg = dict(crew_data, test_timeout_seconds=bad_val)
            _write_lf(crew_file, json.dumps(bad_cfg))
            r_bad = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "badcfg", "-Root", str(tool_dir)], base, env)
            self.assertEqual(r_bad.returncode, 2, f"expected exit 2 for {bad_val!r}: {r_bad.stdout}")
            self.assertIn("test_timeout_seconds", r_bad.stdout)

        # Omitted test_timeout_seconds remains valid (backwards-compatible default 1200)
        omitted_cfg = dict(crew_data)
        omitted_cfg.pop("test_timeout_seconds", None)
        omitted_cfg["test_command"] = f'& "{sys.executable}" -c "print(\'ok\')"'
        _write_lf(crew_file, json.dumps(omitted_cfg))
        r_omit = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "omitok", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_omit.returncode, 0, r_omit.stdout + r_omit.stderr)

        tools_text = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8")
        self.assertIn("test_timeout_seconds", tools_text)
        self.assertIn("TEST_TIMEOUT", tools_text)
        self.assertIn("not_killed", tools_text)
        self.assertIn("不再输出 `killed_leftover`", tools_text)
        self.assertIn("后台命令的时限要大于 `crew.json` 的 `test_timeout_seconds`", tools_text)
        self.assertIn("`result`（`running`/`passed`/`failed`/`timeout`）", tools_text)
        self.assertIn("`test` 正常结束时，测试命令留在后台的子孙进程也会被结束", tools_text)

    def test_test_log_bytes_match_direct_pwsh_redirection(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))

        for name_tag, py_exit in (("cmp_ok", 0), ("cmp_fail", 1)):
            test_cmd = (
                "Write-Output 'pwsh标准输出中文'\n"
                f'& "{{{{PYTHON}}}}" -c "import sys; print(\'python标准输出中文\'); sys.stderr.write(\'标准错误无换行中文\'); sys.stderr.flush(); sys.exit({py_exit})"'
            )
            crew["test_command"] = test_cmd
            _write_lf(crew_file, json.dumps(crew, indent=2, ensure_ascii=False))

            expanded = test_cmd.replace("{{PYTHON}}", sys.executable)
            wrapper = (
                "$ErrorActionPreference = 'Continue'; $PSNativeCommandUseErrorActionPreference = $false; $LASTEXITCODE = 0\n"
                f"{expanded}\n"
                "$ok = $?; if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; if (-not $ok) { exit 1 }; exit 0"
            )
            enc = base64.b64encode(wrapper.encode("utf-16-le")).decode("ascii")
            ref_log = tool_dir / f"ref_{name_tag}.log"
            ref_cmd = f"& pwsh -NoProfile -EncodedCommand '{enc}' *> '{ref_log}'; exit $LASTEXITCODE"
            r_ref = _run(["pwsh", "-NoProfile", "-Command", ref_cmd], cwd=wt, env=env)
            self.assertEqual(r_ref.returncode, py_exit, r_ref.stdout + r_ref.stderr)

            r_task = task("test", "-Name", name_tag)
            expected_rc = 0 if py_exit == 0 else 1
            self.assertEqual(r_task.returncode, expected_rc, r_task.stdout + r_task.stderr)
            task_log = t1_dir / "logs" / f"{name_tag}.log"
            self.assertTrue(task_log.is_file())
            task_bytes = task_log.read_bytes()
            self.assertFalse(task_bytes.startswith(b"\xef\xbb\xbf"), f"BOM found in {task_log}")
            self.assertIn("pwsh标准输出中文", task_bytes.decode("utf-8"))
            self.assertEqual(
                task_bytes,
                ref_log.read_bytes(),
                f"log bytes differ for {name_tag}: task={task_bytes!r} vs ref={ref_log.read_bytes()!r}",
            )

        tests_state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))["tests"]
        self.assertIs(tests_state["cmp_ok"]["passed"], True)
        self.assertEqual(tests_state["cmp_ok"]["result"], "passed")
        self.assertIs(tests_state["cmp_fail"]["passed"], False)
        self.assertEqual(tests_state["cmp_fail"]["result"], "failed")

    def test_test_timeout_does_not_read_log_file(self):
        tool_dir, _, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        t1_dir = tool_dir / "tasks" / "T01"
        log_path = t1_dir / "logs" / "locked_log.log"

        def _restore_log_acl() -> None:
            if log_path.exists():
                restore_ps = (
                    f"$p = '{str(log_path).replace(chr(39), chr(39) * 2)}'; "
                    "$acl = Get-Acl -LiteralPath $p; "
                    "foreach ($r in @($acl.GetAccessRules($true, $false, [System.Security.Principal.NTAccount]))) { "
                    "if ($r.AccessControlType -eq 'Deny') { $null = $acl.RemoveAccessRule($r) } }; "
                    "Set-Acl -LiteralPath $p -AclObject $acl"
                )
                _run(["pwsh", "-NoProfile", "-Command", restore_ps], cwd=tool_dir, env=env)

        self.addCleanup(_restore_log_acl)

        lock_script = t1_dir / "deny_log_read.ps1"
        _write_lf(
            lock_script,
            (
                f"$p = '{str(log_path).replace(chr(39), chr(39) * 2)}'\n"
                "Write-Output 'started_before_acl'\n"
                "$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name\n"
                "$acl = Get-Acl -LiteralPath $p\n"
                "$rule = [System.Security.AccessControl.FileSystemAccessRule]::new("
                "$user, [System.Security.AccessControl.FileSystemRights]::ReadData, [System.Security.AccessControl.AccessControlType]::Deny)\n"
                "$acl.AddAccessRule($rule)\n"
                "Set-Acl -LiteralPath $p -AclObject $acl\n"
                "Start-Sleep -Seconds 60\n"
            ),
        )

        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_timeout_seconds"] = 2
        crew["test_command"] = f'& "{lock_script}"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        r = task("test", "-Name", "locked_log")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("TEST_TIMEOUT", r.stdout)
        state = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
        self.assertIs(state["tests"]["locked_log"]["passed"], False)
        self.assertEqual(state["tests"]["locked_log"]["result"], "timeout")

    def test_tracked_process_shared_cs_and_same_session_load(self):
        self.assertTrue(TRACKED_PROCESS_CS.is_file(), f"missing {TRACKED_PROCESS_CS}")
        cs_src = TRACKED_PROCESS_CS.read_text(encoding="utf-8")
        self.assertIn("class TrackedProcess", cs_src)
        self.assertNotIn("CreateFileW", cs_src)
        self.assertNotIn("STARTF_USESTDHANDLES", cs_src)

        task_src = TASK_PS1.read_text(encoding="utf-8")
        dlg_src = RUN_DELEGATE_PS1.read_text(encoding="utf-8")
        self.assertNotIn("class TrackedProcess", task_src)
        self.assertNotIn("class TrackedProcess", dlg_src)
        self.assertIn("TrackedProcess.cs", task_src)
        self.assertIn("TrackedProcess.cs", dlg_src)

        base = self.make_temp_dir()
        home = base / "home"
        repo = base / "repo"
        tool_dir = base / "crew"
        env = _clean_env(home)
        self.init_git_repo(repo, env=env)
        self.assertEqual(_run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env).returncode, 0)
        self.assertEqual(_run_pwsh(TASK_PS1, ["start", "-Task", "T01", "-Root", str(tool_dir)], base, env).returncode, 0)

        dlg_py = home / ".claude" / "skills" / "oil-delegate" / "scripts" / "delegate.py"
        _write_lf(dlg_py, "import json\nprint(json.dumps({'status': 'completed', 'session_id': 's1'}))\n")
        prompt = tool_dir / "tasks" / "T01" / "prompts" / "r1-dev.md"
        _write_lf(prompt, "hi")
        ws = tool_dir / "wt" / "T01"

        same_session = (
            f"& '{RUN_DELEGATE_PS1}' -Runner agy -Workspace '{ws}' -PromptFile '{prompt}' -Root '{tool_dir}'\n"
            "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
            f"& '{TASK_PS1}' test -Task T01 -Name sameproc -Root '{tool_dir}'\n"
            "exit $LASTEXITCODE"
        )
        r = _run(["pwsh", "-NoProfile", "-Command", same_session], cwd=tool_dir, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("TEST_OK", r.stdout)

    def test_t16_test_dirty_precondition_and_dirty_post_blocks_squash(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        # 1a. Dirty tracked file -> test refuses without writing state or log
        app = wt / "src" / "app.py"
        app_orig = app.read_bytes()
        _write_lf(app, "def ok():\n    return 9\n")
        state_before = state_path.read_bytes()
        r_dirty_tracked = task("test", "-Name", "dirty1")
        self.assertNotEqual(r_dirty_tracked.returncode, 0)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertFalse((t1_dir / "logs" / "dirty1.log").exists())
        app.write_bytes(app_orig)

        # 1b. Untracked non-ignored file in a subdir -> test refuses without writing state
        sub_new = wt / "newsub" / "extra.py"
        _write_lf(sub_new, "x = 1\n")
        r_dirty_untracked = task("test", "-Name", "dirty2")
        self.assertNotEqual(r_dirty_untracked.returncode, 0)
        self.assertEqual(state_path.read_bytes(), state_before)
        shutil.rmtree(wt / "newsub")

        # 1c. HEAD moved off state.head -> test refuses without writing state
        base_head = _git(wt, ["rev-parse", "HEAD"], env)
        _git(wt, ["commit", "--allow-empty", "-m", "unrecorded"], env)
        r_head_moved = task("test", "-Name", "dirty3")
        self.assertNotEqual(r_head_moved.returncode, 0)
        self.assertEqual(state_path.read_bytes(), state_before)
        _git(wt, ["reset", "--hard", base_head], env)

        # 2. Test command dirties tracked & untracked files (plus ignored __pycache__): marked clean=False & listed; squash refuses
        _write_lf(app, "def ok():\n    return 10\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        dirty_script = t1_dir / "dirty_test.py"
        _write_lf(
            dirty_script,
            (
                "import pathlib\n"
                "pathlib.Path('src/app.py').write_text('def ok():\\n    return 11\\n', encoding='utf-8')\n"
                "pathlib.Path('unignored_output.txt').write_text('dirty\\n', encoding='utf-8')\n"
                "pathlib.Path('__pycache__').mkdir(exist_ok=True)\n"
                "pathlib.Path('__pycache__/ignored.pyc').write_bytes(b'00')\n"
                "print('SUITE core ran=1 failed=0 skipped=0 seconds=0.1 OK')\n"
            ),
        )
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = f'& "{sys.executable}" -X utf8 "{dirty_script}"'
        _write_lf(crew_file, json.dumps(crew, indent=2))

        r_dirty_run = task("test", "-Name", "dirty_post")
        self.assertEqual(r_dirty_run.returncode, 0, r_dirty_run.stdout + r_dirty_run.stderr)
        entry = json.loads(state_path.read_text(encoding="utf-8"))["tests"]["dirty_post"]
        self.assertIs(entry["clean"], False)
        self.assertEqual(entry["result"], "passed")
        self.assertIn("src/app.py", entry["dirty_files"])
        self.assertIn("unignored_output.txt", entry["dirty_files"])
        self.assertFalse(any("__pycache__" in f for f in entry["dirty_files"]))

        # Reset clean worktree and supply PASS review -> squash still refuses because dirty_post wasn't clean!
        _git(wt, ["checkout", "--", "src/app.py"], env)
        (wt / "unignored_output.txt").unlink()
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "PASS"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")])
        self.assertEqual(task("collect", "-Name", "r1-review").returncode, 0)

        msg = t1_dir / "squash.txt"
        _write_lf(msg, "T01: dirty post test block\n")
        r_sq = task("squash", "-MessageFile", str(msg))
        self.assertNotEqual(r_sq.returncode, 0)
        self.assertIn("GATE_REFUSED", r_sq.stdout)
        self.assertEqual(_git(repo, ["branch", "--list", "agent/T01-wip"], env), "")

    def test_t16_squash_gate_refuses_all_invalid_cases(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        crew_file = tool_dir / "crew.json"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        app = wt / "src" / "app.py"
        _write_lf(app, "def ok():\n    return 2\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)

        msg = t1_dir / "squash.txt"
        _write_lf(msg, "T01: gate check\n")

        def assert_gate_refused(reason: str) -> None:
            head_before = _git(wt, ["rev-parse", "HEAD"], env)
            state_before = state_path.read_bytes()
            r_sq = task("squash", "-MessageFile", str(msg))
            self.assertEqual(r_sq.returncode, 1, r_sq.stdout + r_sq.stderr)
            self.assertEqual(
                [line for line in r_sq.stdout.splitlines() if line.startswith("GATE_REFUSED ")],
                [f"GATE_REFUSED {reason}"],
            )
            self.assertNotIn("GATE_OK", r_sq.stdout)
            self.assertEqual(_git(repo, ["branch", "--list", "agent/T01-wip"], env), "")
            self.assertEqual(_git(wt, ["rev-parse", "HEAD"], env), head_before)
            self.assertNotIn("squashed", json.loads(state_path.read_text(encoding="utf-8")))
            self.assertEqual(state_path.read_bytes(), state_before)

        self.assertEqual(task("test", "-Name", "r1").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)
        dispatched = json.loads(state_path.read_bytes())["orca"]["runs"]["r1-review"]
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "PASS"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")])

        # Exercise the writeback from a real failed readonly check.
        app_clean = app.read_bytes()
        _write_lf(app, "def ok():\n    return 999\n")
        r_chkfail_col = task("collect", "-Name", "r1-review")
        self.assertEqual(r_chkfail_col.returncode, 1)
        self.assertIn("COLLECT_FAILED", r_chkfail_col.stdout)
        self.assertNotIn("COLLECT_OK", r_chkfail_col.stdout)
        app.write_bytes(app_clean)
        assert_gate_refused("最后一次审查 r1-review 收集未成功（outcome=succeeded check=CHECK_FAILED 1）")

        self.assertEqual(task("collect", "-Name", "r1-review").returncode, 0)
        passed_state = state_path.read_bytes()
        baseline = json.loads(passed_state)
        passed_test = baseline["tests"]["r1"]
        passed_review = baseline["orca"]["runs"]["r1-review"]
        base_head = baseline["base"]
        base_tree = _git(wt, ["rev-parse", f"{base_head}^{{tree}}"], env)
        failed_reason = "当前代码树和命令上没有通过的干净测试记录：请重跑 test"
        expired_reason = "测试记录已过期（代码树或 test_command/python 已变化）：请重跑 test"
        log = t1_dir / "logs" / "r1.log"
        passed_log = log.read_bytes()
        legacy_test = dict(passed_test)
        del legacy_test["tree"]

        for case, record, log_text, reason in (
            ("missing_test", None, None, "缺少测试记录：请先运行 task.ps1 test"),
            ("failed_test", dict(passed_test, passed=False, result="failed",
                                 summary=f"TEST_FAILED exit=1 wall={passed_test['seconds']}s（日志 {log}）"),
             "FAILED (failures=1)\n", failed_reason),
            ("timed_out_test", dict(passed_test, passed=False, result="timeout", seconds=1,
                                    summary=f"TEST_TIMEOUT wall=1s（日志 {log}）"), "", failed_reason),
            ("legacy_test", legacy_test, None, "测试记录为旧格式（缺少代码树或命令哈希）：请重跑 test"),
            ("old_test_tree", dict(passed_test, commit=base_head, tree=base_tree), None, expired_reason),
        ):
            with self.subTest(case=case):
                state = json.loads(passed_state)
                if record is None:
                    del state["tests"]["r1"]
                    log.unlink()
                else:
                    state["tests"]["r1"] = record
                    if log_text is not None:
                        _write_lf(log, log_text)
                try:
                    _write_lf(state_path, json.dumps(state, indent=2))
                    assert_gate_refused(reason)
                finally:
                    log.write_bytes(passed_log)

        review_log = t1_dir / "logs" / "r1-review.md"
        passed_report = review_log.read_bytes()
        for case, record, reason in (
            ("missing_review", None, "缺少 review 审查记录"),
            ("old_review_tree", dict(passed_review, head=base_head, tree=base_tree),
             "最后一次审查 r1-review 看的是旧代码树，请对当前 HEAD 重跑审查"),
            ("unaccepted_review", dict(passed_review, verdict="NEEDS_CHANGES"),
             "最后一次审查 r1-review 结论为 NEEDS_CHANGES（需要 PASS 或主控 accept）"),
            ("failed_outcome", dict(passed_review, outcome="failed", collected_ok=False),
             "最后一次审查 r1-review 收集未成功（outcome=failed check=CHECK_OK）"),
        ):
            with self.subTest(case=case):
                state = json.loads(passed_state)
                if record is None:
                    del state["orca"]
                    review_log.unlink()
                else:
                    state["orca"]["runs"]["r1-review"] = record
                    if record["verdict"] != passed_review["verdict"]:
                        _write_lf(review_log, record["verdict"] + "\n")
                try:
                    _write_lf(state_path, json.dumps(state, indent=2))
                    assert_gate_refused(reason)
                finally:
                    review_log.write_bytes(passed_report)

        with self.subTest(case="latest_review_pending"):
            state = json.loads(passed_state)
            latest_started = datetime.fromisoformat(passed_review["started"].replace("Z", "+00:00"))
            new_dispatch = "ctx_codex_next"
            state["orca"]["last"]["codex"] = new_dispatch
            state["orca"]["runs"]["r2-review"] = dict(
                dispatched, dispatch=new_dispatch, started=(latest_started + timedelta(seconds=1)).isoformat(),
            )
            _write_lf(state_path, json.dumps(state, indent=2))
            assert_gate_refused("最后一次审查 r2-review 尚未 collect")

        state_path.write_bytes(passed_state)
        original_crew = crew_file.read_bytes()
        crew = json.loads(original_crew)
        alt_py = tool_dir.parent / "alt_py_dir" / "python.exe"
        alt_py.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sys.executable, alt_py)
        for field, value in (("test_command", crew["test_command"] + " # changed"), ("python", str(alt_py))):
            with self.subTest(changed_config=field):
                try:
                    _write_lf(crew_file, json.dumps(dict(crew, **{field: value}), indent=2))
                    assert_gate_refused(expired_reason)
                finally:
                    crew_file.write_bytes(original_crew)

        r_sq = task("squash", "-MessageFile", str(msg))
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
        self.assertIn("GATE_OK r1-review PASS", r_sq.stdout)
        self.assertIn("SQUASHED", r_sq.stdout)

    def test_t16_squash_gate_resync_same_snapshot_redispatch_and_run_fallback(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        base = tool_dir.parent
        env = _clean_env(base / "home")
        fake_delegate = base / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)

        # Case A (Acceptance 5): PASS review -> snapshot -Force AGENTS.md -> refused -> retest + rereview PASS -> squash OK
        self.assertEqual(task("start", task_id="T01").returncode, 0)
        wt1 = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        c1 = t1_dir / "card.md"
        _write_lf(c1, c1.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt1 / "src" / "app.py", "def ok():\n    return 20\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T01").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1", task_id="T01").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T01").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review", task_id="T01").returncode, 0)
        r1_msg_ts = _now_ms(5)
        old_long_pass = ("详细审查意见...\n" * 30) + "PASS"
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": r1_msg_ts, "blocks": [{"type": "text", "text": old_long_pass}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")])
        self.assertEqual(task("collect", "-Name", "r1-review", task_id="T01").returncode, 0)

        _write_lf(wt1 / "AGENTS.md", "# Updated\n")
        self.assertEqual(task("snapshot", "-Name", "agents-md", "-Force", task_id="T01").returncode, 0)
        msg1 = t1_dir / "sq.txt"
        _write_lf(msg1, "T01: resync check\n")
        self.assertEqual(task("squash", "-MessageFile", str(msg1), task_id="T01").returncode, 1)

        self.assertEqual(task("test", "-Name", "r2", task_id="T01").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "rereview", "-Name", "r2-rereview", "-Round", "2", "-Ids", "AGENTS", "-Extra", "无补充", task_id="T01").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r2-rereview", "-Resume", task_id="T01").returncode, 0)

        # (F1-1) Transcript only has pre-dispatch old PASS and worker_done body lacks verdict -> COLLECT_FAILED, gate refuses
        _write_inbox(orca_dir, [("worker_done", "ctx_codex_f", "rev2", "ok")])
        r_stale_col = task("collect", "-Name", "r2-rereview", task_id="T01")
        self.assertEqual(r_stale_col.returncode, 1, r_stale_col.stdout + r_stale_col.stderr)
        self.assertIn("COLLECT_FAILED", r_stale_col.stdout)
        self.assertIn("REVIEW_VERDICT_MISSING", r_stale_col.stdout)
        self.assertEqual(task("squash", "-MessageFile", str(msg1), task_id="T01").returncode, 1)

        # (F1-2a) Current round worker_done delivers short NEEDS_CHANGES -> NOT overwritten by long old PASS
        _write_inbox(orca_dir, [("worker_done", "ctx_codex_f", "rev2", "新问题\nNEEDS_CHANGES")])
        r_nc_body = task("collect", "-Name", "r2-rereview", task_id="T01")
        self.assertEqual(r_nc_body.returncode, 0, r_nc_body.stdout + r_nc_body.stderr)
        self.assertIn("review=NEEDS_CHANGES", r_nc_body.stdout)
        self.assertEqual(task("squash", "-MessageFile", str(msg1), task_id="T01").returncode, 1)

        # (F1-2b) Current round post-dispatch transcript message delivers short NEEDS_CHANGES -> NOT overwritten by old PASS
        r2_nc_ts = _now_ms(5)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": r1_msg_ts, "blocks": [{"type": "text", "text": old_long_pass}]},
                {"role": "assistant", "timestamp": r2_nc_ts, "blocks": [{"type": "text", "text": "复审仍有问题\nNEEDS_CHANGES"}]},
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex_f", "rev2", "ok")])
        r_nc_tr = task("collect", "-Name", "r2-rereview", task_id="T01")
        self.assertEqual(r_nc_tr.returncode, 0, r_nc_tr.stdout + r_nc_tr.stderr)
        self.assertIn("review=NEEDS_CHANGES", r_nc_tr.stdout)
        self.assertEqual(task("squash", "-MessageFile", str(msg1), task_id="T01").returncode, 1)

        # (F1-3) Current round delivers post-dispatch PASS -> gate succeeds!
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": r1_msg_ts, "blocks": [{"type": "text", "text": old_long_pass}]},
                {"role": "assistant", "timestamp": r2_nc_ts, "blocks": [{"type": "text", "text": "复审仍有问题\nNEEDS_CHANGES"}]},
                {"role": "assistant", "timestamp": r2_nc_ts + 50, "blocks": [{"type": "text", "text": "确认已解决\nPASS"}]},
            ]}}
        }, ensure_ascii=False))
        r_pass_tr = task("collect", "-Name", "r2-rereview", task_id="T01")
        self.assertEqual(r_pass_tr.returncode, 0, r_pass_tr.stdout + r_pass_tr.stderr)
        self.assertIn("COLLECT_OK", r_pass_tr.stdout)
        self.assertIn("review=PASS", r_pass_tr.stdout)
        r_sq1 = task("squash", "-MessageFile", str(msg1), task_id="T01")
        self.assertEqual(r_sq1.returncode, 0, r_sq1.stdout + r_sq1.stderr)
        self.assertIn("GATE_OK r2-rereview PASS", r_sq1.stdout)

        # Case B (Acceptance 6): Re-dispatch PASS on SAME snapshot reuses prior test + prompt -> squash OK without retesting
        self.assertEqual(task("start", task_id="T02").returncode, 0)
        wt2 = tool_dir / "wt" / "T02"
        t2_dir = tool_dir / "tasks" / "T02"
        c2 = t2_dir / "card.md"
        _write_lf(c2, c2.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt2 / "src" / "app.py", "def ok():\n    return 21\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T02").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1", task_id="T02").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T02").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review", task_id="T02").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "**F1** fix\n\nNEEDS_CHANGES"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev1", "nc")])
        self.assertEqual(task("collect", "-Name", "r1-review", task_id="T02").returncode, 0)

        old_prompt = t2_dir / "prompts" / "r1-review.md"
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review-2", "-PromptFile", str(old_prompt), task_id="T02").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "PASS"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev2", "ok")])
        self.assertEqual(task("collect", "-Name", "r1-review-2", task_id="T02").returncode, 0)
        msg2 = t2_dir / "sq.txt"
        _write_lf(msg2, "T02: same snapshot redispatch\n")
        r_sq2 = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq2.returncode, 0, r_sq2.stdout + r_sq2.stderr)
        self.assertIn("GATE_OK r1-review-2 PASS", r_sq2.stdout)

        # Case C (Acceptance 7): run fallback path recorded under state.runs and treated equally by squash
        self.assertEqual(task("start", task_id="T03").returncode, 0)
        wt3 = tool_dir / "wt" / "T03"
        t3_dir = tool_dir / "tasks" / "T03"
        c3 = t3_dir / "card.md"
        _write_lf(c3, c3.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt3 / "src" / "app.py", "def ok():\n    return 22\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T03").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1", task_id="T03").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T03").returncode, 0)
        self.assertEqual(
            task("run", "-Runner", "codex", "-Name", "r1-review", "-Delegate", str(fake_delegate), task_id="T03",
                 extra_env={"FAKE_DELEGATE_ACTION": "codex_r1"}).returncode,
            0,
        )
        msg3 = t3_dir / "sq.txt"
        _write_lf(msg3, "T03: run fallback\n")
        r_sq3_nc = task("squash", "-MessageFile", str(msg3), task_id="T03")
        self.assertEqual(r_sq3_nc.returncode, 1)
        self.assertIn("GATE_REFUSED", r_sq3_nc.stdout)

        r_run_pass = task("run", "-Runner", "codex", "-Name", "r1-review-2", "-PromptFile", str(t3_dir / "prompts" / "r1-review.md"),
                          "-Delegate", str(fake_delegate), task_id="T03")
        self.assertEqual(r_run_pass.returncode, 0, r_run_pass.stdout + r_run_pass.stderr)
        t3_state = json.loads((t3_dir / "state.json").read_text(encoding="utf-8"))
        self.assertTrue(t3_state["runs"]["r1-review-2"]["collected_ok"])
        self.assertEqual(t3_state["runs"]["r1-review-2"]["verdict"], "PASS")
        r_sq3_ok = task("squash", "-MessageFile", str(msg3), task_id="T03")
        self.assertEqual(r_sq3_ok.returncode, 0, r_sq3_ok.stdout + r_sq3_ok.stderr)
        self.assertIn("GATE_OK r1-review-2 PASS", r_sq3_ok.stdout)

    def test_t16_accept_command_and_squash_gate(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        base = tool_dir.parent
        repo = base / "repo"
        env = _clean_env(base / "home")
        fake_delegate = base / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)

        # Part A: dispatch, collect and accept a review, with isolated accept refusals.
        self.assertEqual(task("start", task_id="T01").returncode, 0)
        wt1 = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state1 = t1_dir / "state.json"
        c1 = t1_dir / "card.md"
        _write_lf(c1, c1.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt1 / "src" / "app.py", "def ok():\n    return 30\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T01").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1", task_id="T01").returncode, 0)

        triage1 = t1_dir / "r1-triage.md"
        _write_lf(triage1, "- F1: deferred\n")
        outside_triage = tool_dir / "outside.md"
        _write_lf(outside_triage, "outside\n")
        sibling_triage = tool_dir / "tasks" / "T010" / "sib.md"
        _write_lf(sibling_triage, "sibling prefix\n")

        def assert_accept_refused(name: str, items: Path, reason: str, tid: str = "T01") -> None:
            st_p = tool_dir / "tasks" / tid / "state.json"
            before = st_p.read_bytes()
            r_acc = task("accept", "-Name", name, "-Items", str(items), task_id=tid)
            self.assertNotEqual(r_acc.returncode, 0, r_acc.stdout + r_acc.stderr)
            self.assertEqual(
                [line for line in r_acc.stdout.splitlines() if line.startswith("ACCEPT_REFUSED ")],
                [f"ACCEPT_REFUSED {reason}"],
            )
            self.assertEqual(st_p.read_bytes(), before)

        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)
        pending_state = state1.read_bytes()

        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "**F1** minor\n\nNEEDS_CHANGES"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "r1", "ok")], outcome="succeeded")
        self.assertEqual(task("collect", "-Name", "r1-review").returncode, 0)
        collected_state = state1.read_bytes()
        collected_review = json.loads(collected_state)["orca"]["runs"]["r1-review"]
        review_log = t1_dir / "logs" / "r1-review.md"
        collected_report = review_log.read_bytes()

        for case, record, reason in (
            ("pass_verdict", dict(collected_review, verdict="PASS"),
             "审查 r1-review 结论为 PASS（需要 NEEDS_CHANGES）"),
            ("failed_outcome", dict(collected_review, outcome="failed", collected_ok=False),
             "最后一次审查 r1-review 收集未成功（outcome=failed check=CHECK_OK）"),
        ):
            with self.subTest(case=case):
                state = json.loads(collected_state)
                state["orca"]["runs"]["r1-review"] = record
                _write_lf(state1, json.dumps(state, indent=2))
                _write_lf(review_log, record["verdict"] + "\n")
                assert_accept_refused("r1-review", triage1, reason)

        with self.subTest(case="pending_review"):
            state1.write_bytes(pending_state)
            review_log.unlink()
            assert_accept_refused("r1-review", triage1, "最后一次审查 r1-review 尚未 collect")
        review_log.write_bytes(collected_report)

        # Both reviews qualify for acceptance on their own. Only the requested review is older.
        latest_started = datetime.fromisoformat(collected_review["started"].replace("Z", "+00:00"))
        state = json.loads(collected_state)
        state["orca"]["runs"]["r0-review"] = dict(
            collected_review, dispatch="ctx_codex_old", started=(latest_started - timedelta(seconds=1)).isoformat(),
        )
        _write_lf(state1, json.dumps(state, indent=2))
        _write_lf(t1_dir / "logs" / "r0-review.md", collected_report.decode("utf-8"))
        assert_accept_refused("r0-review", triage1, "r0-review 不是派发时间最晚的那次审查（最晚是 r1-review）")
        state1.write_bytes(collected_state)
        (t1_dir / "logs" / "r0-review.md").unlink()

        missing_triage = t1_dir / "missing.md"
        assert_accept_refused("r1-review", missing_triage, f"分诊文件不存在：{missing_triage}")
        for items in (outside_triage, sibling_triage):
            with self.subTest(items=items):
                assert_accept_refused("r1-review", items, f"分诊文件必须在本任务目录 {t1_dir} 内：{items}")

        r_acc_ok = task("accept", "-Name", "r1-review", "-Items", str(triage1), task_id="T01")
        self.assertEqual(r_acc_ok.returncode, 0, r_acc_ok.stdout + r_acc_ok.stderr)
        self.assertIn("ACCEPTED r1-review", r_acc_ok.stdout)
        rec = json.loads(state1.read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertEqual(rec["accepted_items"], "r1-triage.md")
        self.assertTrue(rec["accepted_at"])

        r_st1 = task("status", task_id="T01")
        self.assertEqual(r_st1.returncode, 0, r_st1.stdout + r_st1.stderr)
        self.assertIn("门禁：可合并（主控接受 r1-review）", r_st1.stdout)

        msg1 = t1_dir / "sq.txt"
        _write_lf(msg1, "T01: accept squash\n")
        r_sq1 = task("squash", "-MessageFile", str(msg1), task_id="T01")
        self.assertEqual(r_sq1.returncode, 0, r_sq1.stdout + r_sq1.stderr)
        self.assertIn("GATE_OK r1-review ACCEPTED r1-triage.md", r_sq1.stdout)
        self.assertIn("SQUASHED", r_sq1.stdout)

        # Part B: keep a real fallback review and read an older-tree variant of that record.
        self.assertEqual(task("start", task_id="T02").returncode, 0)
        wt2 = tool_dir / "wt" / "T02"
        t2_dir = tool_dir / "tasks" / "T02"
        state2 = t2_dir / "state.json"
        c2 = t2_dir / "card.md"
        _write_lf(c2, c2.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt2 / "src" / "app.py", "def ok():\n    return 32\n")
        self.assertEqual(task("snapshot", "-Name", "r2", task_id="T02").returncode, 0)
        self._seed_gate_passed(tool_dir, "T02", env=env, test_name="r2", seed_review=False)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r2-review", task_id="T02").returncode, 0)
        self.assertEqual(
            task("run", "-Runner", "codex", "-Name", "r2-review", "-Delegate", str(fake_delegate), task_id="T02",
                 extra_env={"FAKE_DELEGATE_ACTION": "codex_r1"}).returncode,
            0,
        )
        triage2 = t2_dir / "checks" / "r1-triage.md"
        _write_lf(triage2, "- F1: accepted\n")
        self.assertEqual(task("accept", "-Name", "r2-review", "-Items", str(triage2), task_id="T02").returncode, 0)
        r_st2 = task("status", task_id="T02")
        self.assertEqual(r_st2.returncode, 0, r_st2.stdout + r_st2.stderr)
        self.assertIn("门禁：可合并（主控接受 r2-review）", r_st2.stdout)

        accepted_state = state2.read_bytes()
        state = json.loads(accepted_state)
        base_head = state["base"]
        base_tree = _git(wt2, ["rev-parse", f"{base_head}^{{tree}}"], env)
        state["runs"]["r2-review"].update(head=base_head, tree=base_tree)
        _write_lf(state2, json.dumps(state, indent=2))
        msg2 = t2_dir / "sq.txt"
        _write_lf(msg2, "T02: after snapshot\n")
        stale_reason = "最后一次审查 r2-review 看的是旧代码树，请对当前 HEAD 重跑审查"
        r_sq2_refused = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq2_refused.returncode, 1)
        self.assertIn(f"GATE_REFUSED {stale_reason}", r_sq2_refused.stdout.splitlines())
        self.assertEqual(_git(repo, ["branch", "--list", "agent/T02-wip"], env), "")
        assert_accept_refused("r2-review", triage2, stale_reason, tid="T02")

        state2.write_bytes(accepted_state)
        r_sq2_ok = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq2_ok.returncode, 0, r_sq2_ok.stdout + r_sq2_ok.stderr)
        self.assertIn("GATE_OK r2-review ACCEPTED checks/r1-triage.md", r_sq2_ok.stdout)

    def test_t16_start_baseline_detection_and_prompt_prev_and_stale(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        base = tool_dir.parent
        repo = base / "repo"
        env = _clean_env(base / "home")
        crew_file = tool_dir / "crew.json"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        fake_delegate = base / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)

        # (Acceptance 9) Baseline test sharing across tasks
        def assert_base_untested(task_id: str) -> None:
            result = task("start", task_id=task_id)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("BASE_UNTESTED", result.stdout.splitlines())

        assert_base_untested("T01")
        self.assertEqual(task("test", "-Name", "clean_base", task_id="T01").returncode, 0)
        baseline_state = tool_dir / "tasks" / "T01" / "state.json"
        clean_state = baseline_state.read_bytes()
        dirty_state = json.loads(clean_state)
        # Only the recorded post-test cleanliness differs. Keep the tree and command hash current.
        dirty_state["tests"]["clean_base"].update(clean=False, dirty_files=["dirty.txt"])
        _write_lf(baseline_state, json.dumps(dirty_state, indent=2))
        assert_base_untested("T02")

        # Clean pass on T01 baseline -> T03 gets BASE_TESTED T01/clean_base
        baseline_state.write_bytes(clean_state)
        r_s3 = task("start", task_id="T03")
        self.assertEqual(r_s3.returncode, 0, r_s3.stdout + r_s3.stderr)
        self.assertIn("BASE_TESTED T01/clean_base", r_s3.stdout.splitlines())

        # Changing crew.json python only -> T04 gets BASE_UNTESTED
        orig_cmd = crew["test_command"]
        alt_py = base / "alt_py" / "python.exe"
        alt_py.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sys.executable, alt_py)
        crew["python"] = str(alt_py)
        _write_lf(crew_file, json.dumps(crew, indent=2))
        assert_base_untested("T04")

        # Restore python, change test_command -> T05 gets BASE_UNTESTED
        crew["python"] = sys.executable
        crew["test_command"] = orig_cmd + " # changed"
        _write_lf(crew_file, json.dumps(crew, indent=2))
        assert_base_untested("T05")

        # Restore test_command, advance master tree -> T06 gets BASE_UNTESTED
        crew["test_command"] = orig_cmd
        _write_lf(crew_file, json.dumps(crew, indent=2))
        _write_lf(repo / "README.md", "new base tree\n")
        _git(repo, ["add", "README.md"], env)
        _git(repo, ["commit", "-m", "advance base"], env)
        assert_base_untested("T06")

        # (Acceptance 10 & 11) PROMPT_STALE + {{PREV}} points to latest review dispatch HEAD (use T06 on latest master)
        wt6 = tool_dir / "wt" / "T06"
        t6_dir = tool_dir / "tasks" / "T06"
        c6 = t6_dir / "card.md"
        _write_lf(c6, c6.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\ntests/*\n```"))
        _write_lf(wt6 / "src" / "app.py", "def ok():\n    return 100\n")
        test_app6 = wt6 / "tests" / "test_app.py"
        _write_lf(
            test_app6,
            "import unittest\n\n\nclass TestApp(unittest.TestCase):\n    def test_smoke_r1(self):\n        self.assertEqual(1 + 1, 2)\n",
        )
        expected_ren1 = "TEST_RENAMED tests/test_app.py：去掉 test_smoke；新增 test_smoke_r1；旧断言 1 行都在"
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T06").returncode, 0)
        r1_sha = _git(wt6, ["rev-parse", "HEAD"], env)

        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T06").returncode, 0)
        r1_rev_prompt = t6_dir / "prompts" / "r1-review.md"
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review", task_id="T06").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "**F1** bug\n\nNEEDS_CHANGES"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "r1", "nc")])
        self.assertEqual(task("collect", "-Name", "r1-review", task_id="T06").returncode, 0)

        # Fix snapshot r2 (with test rename), then snapshot -Force AGENTS.md r3
        _write_lf(wt6 / "src" / "app.py", "def ok():\n    return 200\n")
        _write_lf(
            test_app6,
            "import unittest\n\n\nclass TestApp(unittest.TestCase):\n    def test_smoke_r2(self):\n        self.assertEqual(1 + 1, 2)\n",
        )
        expected_ren2 = "TEST_RENAMED tests/test_app.py：去掉 test_smoke_r1；新增 test_smoke_r2；旧断言 1 行都在"
        self.assertEqual(task("snapshot", "-Name", "r2", task_id="T06").returncode, 0)
        r2_sha = _git(wt6, ["rev-parse", "HEAD"], env)

        # Try stale r1_rev_prompt on dispatch (codex, agy -Role review, -Resume) and run -> PROMPT_STALE, zero side effects
        calls_log = orca_dir / "calls.log"
        for args in (
            ("dispatch", "-Runner", "codex", "-Name", "stale1", "-PromptFile", str(r1_rev_prompt)),
            ("dispatch", "-Runner", "agy", "-Role", "review", "-Name", "stale2", "-PromptFile", str(r1_rev_prompt)),
            ("dispatch", "-Runner", "codex", "-Resume", "-Name", "stale3", "-PromptFile", str(r1_rev_prompt)),
            ("run", "-Runner", "codex", "-Name", "stale4", "-PromptFile", str(r1_rev_prompt), "-Delegate", str(fake_delegate)),
        ):
            calls_before = calls_log.read_bytes()
            state_before = (t6_dir / "state.json").read_bytes()
            r_stale = task(*args, task_id="T06")
            self.assertEqual(r_stale.returncode, 1, r_stale.stdout + r_stale.stderr)
            self.assertIn(f"PROMPT_STALE {args[args.index('-Name') + 1]}", r_stale.stdout)
            self.assertEqual(calls_log.read_bytes(), calls_before)
            self.assertEqual((t6_dir / "state.json").read_bytes(), state_before)

        # Take r3 (snapshot -Force AGENTS.md) and generate rereview prompt: {{PREV}} must equal r1_sha, NOT r2_sha!
        # Renamed tests must cover all snapshots after {{PREV}} (r2 included, already-reviewed r1 excluded).
        _write_lf(wt6 / "AGENTS.md", "# Updated rules\n")
        self.assertEqual(task("snapshot", "-Name", "r3", "-Force", task_id="T06").returncode, 0)
        r3_sha = _git(wt6, ["rev-parse", "HEAD"], env)
        r_rrp = task("prompt", "-Template", "rereview", "-Name", "r2-rereview", "-Round", "2", "-Ids", "F1", "-Extra", "无补充", task_id="T06")
        self.assertEqual(r_rrp.returncode, 0, r_rrp.stdout + r_rrp.stderr)
        rrp_text = (t6_dir / "prompts" / "r2-rereview.md").read_text(encoding="utf-8")
        self.assertIn(f"上一轮快照 `{r1_sha}`", rrp_text)
        self.assertIn(f"git diff {r1_sha} {r3_sha}", rrp_text)
        self.assertNotIn(r2_sha, rrp_text)
        self.assertIn(expected_ren2, rrp_text)
        self.assertNotIn(expected_ren1, rrp_text)

        # Take r4 with another rename while r1-review is still latest -> both r2 (at -3) and r4 appear, r1 still excluded.
        _write_lf(
            test_app6,
            "import unittest\n\n\nclass TestApp(unittest.TestCase):\n    def test_smoke_r4(self):\n        self.assertEqual(1 + 1, 2)\n",
        )
        expected_ren4 = "TEST_RENAMED tests/test_app.py：去掉 test_smoke_r2；新增 test_smoke_r4；旧断言 1 行都在"
        self.assertEqual(task("snapshot", "-Name", "r4", task_id="T06").returncode, 0)
        r4_sha = _git(wt6, ["rev-parse", "HEAD"], env)
        r_rrp4 = task("prompt", "-Template", "rereview", "-Name", "r3-rereview", "-Round", "3", "-Ids", "F1", "-Extra", "无补充", task_id="T06")
        self.assertEqual(r_rrp4.returncode, 0, r_rrp4.stdout + r_rrp4.stderr)
        rrp4_text = (t6_dir / "prompts" / "r3-rereview.md").read_text(encoding="utf-8")
        self.assertIn(f"git diff {r1_sha} {r4_sha}", rrp4_text)
        self.assertIn(expected_ren2, rrp4_text)
        self.assertIn(expected_ren4, rrp4_text)
        self.assertNotIn(expected_ren1, rrp4_text)

    def test_t16_status_distinguishes_all_test_states_and_gate_line(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        env = _clean_env(tool_dir.parent / "home")
        self.assertEqual(task("start").returncode, 0)
        wt = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state_path = t1_dir / "state.json"
        crew_file = tool_dir / "crew.json"
        card = t1_dir / "card.md"
        _write_lf(card, card.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))

        # A real running record supplies the baseline for the PID variants.
        flag_started = tool_dir / "kill_mid_started.flag"
        crew = json.loads(crew_file.read_text(encoding="utf-8"))
        crew["test_command"] = (
            "if ($env:T16_STATUS_WAIT -eq '1') { "
            f'& "{sys.executable}" -c "import time; from pathlib import Path; '
            f'Path({str(flag_started)!r}).write_text(\'ok\'); time.sleep(30)"'
            ' } else { & "{{PYTHON}}" -X utf8 -m unittest discover -s tests }'
        )
        _write_lf(crew_file, json.dumps(crew, indent=2))
        pid_states = {"fake_dead": "未完成", "fake_reused": "未完成", "live_without_start_time": "运行中"}
        mid_proc = subprocess.Popen(
            ["pwsh", "-NoProfile", "-File", str(TASK_PS1), "test", "-Task", "T01", "-Name", "killed_mid", "-Root", str(tool_dir)],
            cwd=str(tool_dir),
            env=dict(env, T16_STATUS_WAIT="1"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not flag_started.exists():
                if time.monotonic() > deadline:
                    self.fail("killed_mid did not start")
                time.sleep(0.02)
            state = json.loads(state_path.read_bytes())
            running = state["tests"]["killed_mid"]
            live_without_start_time = dict(running)
            del live_without_start_time["pid_started"]
            state["tests"].update(
                fake_dead=dict(running, pid=99999999),
                fake_reused=dict(running, pid_started="2020-01-01T00:00:00Z"),
                live_without_start_time=live_without_start_time,
            )
            _write_lf(state_path, json.dumps(state, indent=2))
            r_live = task("status")
            self.assertEqual(r_live.returncode, 0, r_live.stdout + r_live.stderr)
            self.assertRegex(r_live.stdout, r"(?m)^TEST killed_mid\b.*\bstate=运行中\b")
            for name, expected in pid_states.items():
                with self.subTest(test_entry=name):
                    self.assertRegex(r_live.stdout, rf"(?m)^TEST {name}\b.*\bstate={expected}\b")
        finally:
            if mid_proc.poll() is None:
                mid_proc.kill()
                mid_proc.wait(timeout=5)
            for s in (mid_proc.stdout, mid_proc.stderr):
                if s is not None:
                    s.close()

        _write_lf(wt / "src" / "app.py", "def ok():\n    return 50\n")
        self.assertEqual(task("snapshot", "-Name", "r1").returncode, 0)
        self.assertEqual(task("test", "-Name", "cur_pass", extra_env={"T16_STATUS_WAIT": "0"}).returncode, 0)

        state = json.loads(state_path.read_bytes())
        tests = state["tests"]
        for name in pid_states:
            del tests[name]
        passed = tests["cur_pass"]
        killed = tests["killed_mid"]
        expected_hash = hashlib.sha256(f"{crew['test_command']}\0{crew['python']}".encode("utf-8")).hexdigest()
        old_hash = hashlib.sha256(f"{crew['test_command']} # previous\0{crew['python']}".encode("utf-8")).hexdigest()
        fail_log = t1_dir / "logs" / "cur_fail_same.log"
        timeout_log = t1_dir / "logs" / "cur_to_same.log"
        _write_lf(fail_log, "FAILED (failures=1)\n")
        _write_lf(timeout_log, "")
        tests.update(
            cur_fail_same=dict(passed, passed=False, result="failed",
                               summary=f"TEST_FAILED exit=1 wall={passed['seconds']}s（日志 {fail_log}）"),
            cur_to_same=dict(passed, passed=False, result="timeout", seconds=1,
                             summary=f"TEST_TIMEOUT wall=1s（日志 {timeout_log}）"),
            old_tree_test=dict(passed, commit=killed["commit"], tree=killed["tree"]),
            old_hash_test=dict(passed, command_hash=old_hash),
            legacy_entry={key: passed[key] for key in ("passed", "seconds", "summary")},
        )
        _write_lf(state_path, json.dumps(state, indent=2))

        r_st = task("status")
        self.assertEqual(r_st.returncode, 0, r_st.stdout + r_st.stderr)
        st_lines = r_st.stdout.splitlines()
        t_map = {ln.split()[1]: ln for ln in st_lines if ln.startswith("TEST ")}
        for name, expected in (
            ("killed_mid", "未完成"),
            ("cur_pass", "通过"),
            ("cur_fail_same", "失败"),
            ("cur_to_same", "超时"),
            ("old_tree_test", "已过期"),
            ("old_hash_test", "已过期"),
            ("legacy_entry", "旧格式"),
        ):
            with self.subTest(test_entry=name):
                self.assertIn(f"state={expected} |", t_map[name])

        gate_line = next(ln for ln in st_lines if ln.startswith("门禁："))
        self.assertEqual(gate_line, f"门禁：不可合并（缺少 review 审查记录） | 命令哈希={expected_hash[:12]}")

        # A real PASS review makes the same test history mergeable.
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "PASS"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")])
        self.assertEqual(task("collect", "-Name", "r1-review").returncode, 0)

        r_st_ok = task("status")
        self.assertEqual(r_st_ok.returncode, 0, r_st_ok.stdout + r_st_ok.stderr)
        gate_ok_line = next(ln for ln in r_st_ok.stdout.splitlines() if ln.startswith("门禁："))
        self.assertEqual(gate_ok_line, f"门禁：可合并（审查通过 r1-review） | 命令哈希={expected_hash[:12]}")

    def test_t16_run_pending_record_and_collect_consistency_f2_f4(self):
        tool_dir, orca_dir, task = self.make_orca_fixture()
        base = tool_dir.parent
        repo = base / "repo"
        env = _clean_env(base / "home")
        fake_delegate = base / "fake-delegate.ps1"
        _write_lf(fake_delegate, FAKE_DELEGATE_PS1)

        # Part A (F2): pending run review record blocks squash even if prior PASS exists on same tree
        self.assertEqual(task("start", task_id="T01").returncode, 0)
        wt1 = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        c1 = t1_dir / "card.md"
        _write_lf(c1, c1.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt1 / "src" / "app.py", "def ok():\n    return 60\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T01").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1", task_id="T01").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T01").returncode, 0)
        self.assertEqual(task("run", "-Runner", "codex", "-Name", "r1-review", "-Delegate", str(fake_delegate), task_id="T01").returncode, 0)
        r1_sha = _git(wt1, ["rev-parse", "HEAD"], env)
        r1_tree = _git(wt1, ["rev-parse", "HEAD^{tree}"], env)

        wait_flag = tool_dir / "run_started.flag"
        stop_flag = tool_dir / "run_stop.flag"
        slow_delegate = base / "slow-delegate.ps1"
        _write_lf(
            slow_delegate,
            f"param([string]$Runner,[string]$Mode,[string]$Workspace,[string]$PromptFile,[string]$Session='',[double]$GuardMinutes=60,[string]$Root='')\n"
            f"[IO.File]::WriteAllText('{wait_flag}', 'go')\n"
            f"for ($i = 0; $i -lt 300; $i++) {{\n"
            f"    if (Test-Path -LiteralPath '{stop_flag}') {{ exit 1 }}\n"
            f"    Start-Sleep -Milliseconds 50\n"
            f"}}\n",
        )
        run_proc = subprocess.Popen(
            [
                "pwsh", "-NoProfile", "-File", str(TASK_PS1), "run",
                "-Task", "T01", "-Runner", "codex", "-Name", "r2-review",
                "-PromptFile", str(t1_dir / "prompts" / "r1-review.md"),
                "-Root", str(tool_dir), "-Delegate", str(slow_delegate),
            ],
            cwd=str(base),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not wait_flag.exists():
                if run_proc.poll() is not None:
                    out, err = run_proc.communicate()
                    self.fail(f"slow run exited early: {out}\n{err}")
                if time.monotonic() > deadline:
                    self.fail("slow run did not reach delegate start")
                time.sleep(0.02)

            state_mid = json.loads((t1_dir / "state.json").read_text(encoding="utf-8"))
            self.assertIn("r2-review", state_mid.get("runs", {}), state_mid)
            pending_rec = state_mid["runs"]["r2-review"]
            self.assertEqual(pending_rec["role"], "review")
            self.assertEqual(pending_rec["head"], r1_sha)
            self.assertEqual(pending_rec["tree"], r1_tree)
            self.assertTrue(pending_rec["started"])
            self.assertIs(pending_rec["collected_ok"], False)

            r_st_mid = task("status", task_id="T01")
            self.assertEqual(r_st_mid.returncode, 0, r_st_mid.stdout + r_st_mid.stderr)
            self.assertRegex(r_st_mid.stdout, r"(?m)^RUN r2-review\b.*\bsource=run\b.*\b未 collect\b")
        finally:
            if run_proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(run_proc.pid), "/T", "/F"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                run_proc.wait(timeout=5)
            for s in (run_proc.stdout, run_proc.stderr):
                if s is not None:
                    s.close()

        msg1 = t1_dir / "sq.txt"
        _write_lf(msg1, "T01: blocked by unfinished run review\n")
        r_sq_blk = task("squash", "-MessageFile", str(msg1), task_id="T01")
        self.assertEqual(r_sq_blk.returncode, 1, r_sq_blk.stdout + r_sq_blk.stderr)
        self.assertIn("GATE_REFUSED", r_sq_blk.stdout)
        self.assertIn("尚未 collect", r_sq_blk.stdout)
        self.assertEqual(_git(repo, ["branch", "--list", "agent/T01-wip"], env), "")

        # Part B (F4 & F11): collect prints COLLECT_FAILED when readonly check fails, and missing outcome is not success
        self.assertEqual(task("start", task_id="T02").returncode, 0)
        wt2 = tool_dir / "wt" / "T02"
        t2_dir = tool_dir / "tasks" / "T02"
        c2 = t2_dir / "card.md"
        _write_lf(c2, c2.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt2 / "src" / "app.py", "def ok():\n    return 70\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T02").returncode, 0)
        self.assertEqual(task("test", "-Name", "r1", task_id="T02").returncode, 0)
        self.assertEqual(task("prompt", "-Template", "review", "-Name", "r1-review", task_id="T02").returncode, 0)
        self.assertEqual(task("dispatch", "-Runner", "codex", "-Name", "r1-review", task_id="T02").returncode, 0)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "**F1** minor\n\nNEEDS_CHANGES"}]}
            ]}}
        }))

        # Missing outcome on review collect -> COLLECT_FAILED, collected_ok=False, accept and squash both refuse (F11)
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "nc")], outcome=None)
        r_no_out = task("collect", "-Name", "r1-review", task_id="T02")
        self.assertEqual(r_no_out.returncode, 1, r_no_out.stdout + r_no_out.stderr)
        self.assertIn("COLLECT_FAILED", r_no_out.stdout)
        self.assertNotIn("COLLECT_OK", r_no_out.stdout)
        self.assertIn("WORKER_OUTCOME", r_no_out.stdout)
        st2 = json.loads((t2_dir / "state.json").read_text(encoding="utf-8"))
        self.assertIs(st2["orca"]["runs"]["r1-review"]["collected_ok"], False)

        triage2 = t2_dir / "triage.md"
        _write_lf(triage2, "- F1: later\n")
        r_acc_fail = task("accept", "-Name", "r1-review", "-Items", str(triage2), task_id="T02")
        self.assertEqual(r_acc_fail.returncode, 1, r_acc_fail.stdout + r_acc_fail.stderr)
        self.assertIn("ACCEPT_REFUSED", r_acc_fail.stdout)
        msg2 = t2_dir / "sq.txt"
        _write_lf(msg2, "T02: missing outcome\n")
        r_sq_no_out = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq_no_out.returncode, 1, r_sq_no_out.stdout + r_sq_no_out.stderr)
        self.assertIn("GATE_REFUSED", r_sq_no_out.stdout)

        # Even if collected_ok is forged True without outcome=succeeded, shared helper rejects in BOTH accept and squash
        st2["orca"]["runs"]["r1-review"]["collected_ok"] = True
        _write_lf(t2_dir / "state.json", json.dumps(st2, indent=2))
        self.assertEqual(task("accept", "-Name", "r1-review", "-Items", str(triage2), task_id="T02").returncode, 1)
        self.assertEqual(task("squash", "-MessageFile", str(msg2), task_id="T02").returncode, 1)

        # Re-collect with succeeded & PASS finally unlocks squash
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(10), "blocks": [{"type": "text", "text": "PASS"}]}
            ]}}
        }))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "ok")], outcome="succeeded")
        r_ok_final = task("collect", "-Name", "r1-review", task_id="T02")
        self.assertEqual(r_ok_final.returncode, 0, r_ok_final.stdout + r_ok_final.stderr)
        self.assertIn("COLLECT_OK", r_ok_final.stdout)

        # F3: Even if writing conflict evidence fails (e.g. transcript.md is an existing directory),
        # collect must emit an error line, still clear verdict & collected_ok=False, and keep gate closed.
        tr_conflict_path = t2_dir / "logs" / "r1-review.transcript.md"
        wd_conflict_path = t2_dir / "logs" / "r1-review.worker_done.md"
        tr_conflict_path.mkdir(parents=True, exist_ok=True)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(20), "blocks": [{"type": "text", "text": "阻塞问题\nNEEDS_CHANGES"}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "很长很长的总结报告但写了通过\n\nPASS")], outcome="succeeded")
        r_err_conflict = task("collect", "-Name", "r1-review", task_id="T02")
        self.assertEqual(r_err_conflict.returncode, 1, r_err_conflict.stdout + r_err_conflict.stderr)
        self.assertIn("COLLECT_FAILED", r_err_conflict.stdout)
        self.assertIn("REVIEW_VERDICT_CONFLICT", r_err_conflict.stdout)
        self.assertTrue(
            any(ln.startswith("ERROR ") and "r1-review.transcript.md" in ln for ln in r_err_conflict.stdout.splitlines()),
            r_err_conflict.stdout,
        )
        self.assertTrue(wd_conflict_path.exists())
        self.assertFalse((t2_dir / "logs" / "r1-review.md").exists())
        st2_err_conf = json.loads((t2_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertIs(st2_err_conf["collected_ok"], False)
        self.assertNotIn("verdict", st2_err_conf)
        r_sq_err_conf = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq_err_conf.returncode, 1, r_sq_err_conf.stdout + r_sq_err_conf.stderr)
        self.assertEqual(
            [ln for ln in r_sq_err_conf.stdout.splitlines() if ln.startswith("GATE_REFUSED ")],
            ["GATE_REFUSED 最后一次审查 r1-review 收集未成功（outcome=succeeded check=CHECK_OK）"],
        )
        tr_conflict_path.rmdir()

        # Re-collecting an already collected PASS review with conflicting verdicts must clear verdict & collected_ok and block squash/accept
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(20), "blocks": [{"type": "text", "text": "阻塞问题\nNEEDS_CHANGES"}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex", "rev", "很长很长的总结报告但写了通过\n\nPASS")], outcome="succeeded")
        r_recollect_conflict = task("collect", "-Name", "r1-review", task_id="T02")
        self.assertEqual(r_recollect_conflict.returncode, 1, r_recollect_conflict.stdout + r_recollect_conflict.stderr)
        self.assertIn("COLLECT_FAILED", r_recollect_conflict.stdout)
        self.assertNotIn("COLLECT_OK", r_recollect_conflict.stdout)
        self.assertIn("REVIEW_VERDICT_CONFLICT", r_recollect_conflict.stdout)
        self.assertIn("transcript=NEEDS_CHANGES", r_recollect_conflict.stdout)
        self.assertIn("worker_done=PASS", r_recollect_conflict.stdout)
        self.assertTrue((t2_dir / "logs" / "r1-review.transcript.md").exists())
        self.assertTrue((t2_dir / "logs" / "r1-review.worker_done.md").exists())
        self.assertFalse((t2_dir / "logs" / "r1-review.md").exists())
        st2_conflict = json.loads((t2_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-review"]
        self.assertIs(st2_conflict["collected_ok"], False)
        self.assertNotIn("verdict", st2_conflict)

        r_acc_conflict = task("accept", "-Name", "r1-review", "-Items", str(triage2), task_id="T02")
        self.assertEqual(r_acc_conflict.returncode, 1, r_acc_conflict.stdout + r_acc_conflict.stderr)
        self.assertEqual(
            [ln for ln in r_acc_conflict.stdout.splitlines() if ln.startswith("ACCEPT_REFUSED ")],
            ["ACCEPT_REFUSED 最后一次审查 r1-review 收集未成功（outcome=succeeded check=CHECK_OK）"],
        )
        r_sq_conflict = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq_conflict.returncode, 1, r_sq_conflict.stdout + r_sq_conflict.stderr)
        self.assertEqual(
            [ln for ln in r_sq_conflict.stdout.splitlines() if ln.startswith("GATE_REFUSED ")],
            ["GATE_REFUSED 最后一次审查 r1-review 收集未成功（outcome=succeeded check=CHECK_OK）"],
        )
        self.assertEqual(_git(repo, ["branch", "--list", "agent/T02-wip"], env), "")

        # F2: Recover via dispatch -Resume (follow_up gets new dispatch id ctx_codex_f) + collect -Name r1-review-2
        t2_head_sha = _git(wt2, ["rev-parse", "HEAD"], env)
        resubmit_prompt = t2_dir / "prompts" / "r1-review-2.md"
        _write_lf(resubmit_prompt, f"续接同一审查会话重交完整报告，当前 HEAD {t2_head_sha}，最后一行写 PASS 或 NEEDS_CHANGES。\n")
        r_resub_disp = task(
            "dispatch", "-Runner", "codex", "-Role", "review",
            "-Name", "r1-review-2", "-PromptFile", str(resubmit_prompt), "-Resume", task_id="T02",
        )
        self.assertEqual(r_resub_disp.returncode, 0, r_resub_disp.stdout + r_resub_disp.stderr)
        self.assertIn("dispatch=ctx_codex_f", r_resub_disp.stdout)
        self.assertIn("resumed_from=ctx_codex", r_resub_disp.stdout)
        _write_lf(orca_dir / "transcript.json", json.dumps({
            "ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": _now_ms(30), "blocks": [{"type": "text", "text": "完整复核报告\n\nPASS"}]}
            ]}}
        }, ensure_ascii=False))
        _write_inbox(orca_dir, [("worker_done", "ctx_codex_f", "rev2", "完整复核报告\n\nPASS")], outcome="succeeded")
        r_recovered = task("collect", "-Name", "r1-review-2", task_id="T02")
        self.assertEqual(r_recovered.returncode, 0, r_recovered.stdout + r_recovered.stderr)
        self.assertIn("COLLECT_OK r1-review-2 codex dispatch=ctx_codex_f", r_recovered.stdout)
        self.assertIn("review=PASS", r_recovered.stdout)
        st2_resub = json.loads((t2_dir / "state.json").read_text(encoding="utf-8"))["orca"]["runs"]["r1-review-2"]
        self.assertIs(st2_resub["collected_ok"], True)
        self.assertEqual(st2_resub["verdict"], "PASS")

        r_sq_ok = task("squash", "-MessageFile", str(msg2), task_id="T02")
        self.assertEqual(r_sq_ok.returncode, 0, r_sq_ok.stdout + r_sq_ok.stderr)
        self.assertIn("GATE_OK r1-review-2 PASS", r_sq_ok.stdout)

    def test_t16_review_missing_or_invalid_started_gate_and_prompt(self):
        tool_dir, _, task = self.make_orca_fixture()
        repo = tool_dir.parent / "repo"
        env = _clean_env(tool_dir.parent / "home")

        # Part A: qualifying test + earlier PASS + review missing/unparseable started -> squash & status refuse, naming record.
        self.assertEqual(task("start", task_id="T01").returncode, 0)
        wt1 = tool_dir / "wt" / "T01"
        t1_dir = tool_dir / "tasks" / "T01"
        state1_path = t1_dir / "state.json"
        c1 = t1_dir / "card.md"
        _write_lf(c1, c1.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt1 / "src" / "app.py", "def ok():\n    return 1\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T01").returncode, 0)
        _write_lf(wt1 / "src" / "app.py", "def ok():\n    return 2\n")
        self.assertEqual(task("snapshot", "-Name", "r2", task_id="T01").returncode, 0)
        r2_sha = _git(wt1, ["rev-parse", "HEAD"], env)
        r2_tree = _git(wt1, ["rev-parse", "HEAD^{tree}"], env)
        self._seed_gate_passed(tool_dir, "T01", env=env, test_name="r2", review_name="r1-review")
        passed_state1 = state1_path.read_bytes()

        r_st1_ok = task("status", task_id="T01")
        self.assertEqual(r_st1_ok.returncode, 0, r_st1_ok.stdout + r_st1_ok.stderr)
        self.assertIn("门禁：可合并（审查通过 r1-review）", r_st1_ok.stdout)

        msg1 = t1_dir / "sq.txt"
        _write_lf(msg1, "T01: missing started gate check\n")
        base_rev = dict(json.loads(passed_state1)["orca"]["runs"]["r1-review"], dispatch="ctx_codex_2", head=r2_sha, tree=r2_tree)
        for case, container, started_val in (
            ("missing_started", "orca", ...),
            ("empty_started", "orca", ""),
            ("bad_started", "orca", "not-a-timestamp"),
            ("bool_started", "orca", True),
            ("runs_missing_started", "runs", ...),
        ):
            with self.subTest(case=case):
                st = json.loads(passed_state1)
                bad_rev = dict(base_rev)
                if started_val is ...:
                    bad_rev.pop("started", None)
                else:
                    bad_rev["started"] = started_val
                if container == "runs":
                    bad_rev.pop("dispatch", None)
                    st.setdefault("runs", {})["r2-review"] = bad_rev
                else:
                    st["orca"]["runs"]["r2-review"] = bad_rev
                _write_lf(state1_path, json.dumps(st, ensure_ascii=False, indent=2) + "\n")
                before = state1_path.read_bytes()

                r_sq = task("squash", "-MessageFile", str(msg1), task_id="T01")
                self.assertEqual(r_sq.returncode, 1, r_sq.stdout + r_sq.stderr)
                refused_lines = [ln for ln in r_sq.stdout.splitlines() if ln.startswith("GATE_REFUSED ")]
                self.assertEqual(len(refused_lines), 1, r_sq.stdout)
                self.assertIn("r2-review", refused_lines[0])
                self.assertNotIn("GATE_OK", r_sq.stdout)
                self.assertEqual(_git(repo, ["branch", "--list", "agent/T01-wip"], env), "")
                self.assertEqual(state1_path.read_bytes(), before)

                r_st = task("status", task_id="T01")
                self.assertEqual(r_st.returncode, 0, r_st.stdout + r_st.stderr)
                gate_line = next(ln for ln in r_st.stdout.splitlines() if ln.startswith("门禁："))
                self.assertTrue(gate_line.startswith("门禁：不可合并（"), gate_line)
                self.assertIn("r2-review", gate_line)

        # Valid numeric/offset timestamps are still accepted without narrowing ConvertTo-UtcDateTime.
        for valid_case, valid_started in (
            ("numeric_epoch_s", int(time.time()) + 3600),
            ("string_epoch_s", str(int(time.time()) + 3600)),
            ("tz_offset_str", "2099-01-01T08:00:00+08:00"),
        ):
            with self.subTest(valid_case=valid_case):
                st = json.loads(passed_state1)
                st["orca"]["runs"]["r2-review"] = dict(base_rev, started=valid_started)
                _write_lf(state1_path, json.dumps(st, ensure_ascii=False, indent=2) + "\n")
                r_st_valid = task("status", task_id="T01")
                self.assertEqual(r_st_valid.returncode, 0, r_st_valid.stdout + r_st_valid.stderr)
                self.assertIn("门禁：可合并（审查通过 r2-review）", r_st_valid.stdout)

        # Part B: accept baseline (old NEEDS_CHANGES + valid triage passes), then newer missing-started refuses accept.
        self.assertEqual(task("start", task_id="T02").returncode, 0)
        wt2 = tool_dir / "wt" / "T02"
        t2_dir = tool_dir / "tasks" / "T02"
        state2_path = t2_dir / "state.json"
        c2 = t2_dir / "card.md"
        _write_lf(c2, c2.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        _write_lf(wt2 / "src" / "app.py", "def ok():\n    return 20\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T02").returncode, 0)
        self._seed_gate_passed(tool_dir, "T02", env=env, test_name="r1", review_name="r1-review")
        st2 = json.loads(state2_path.read_text(encoding="utf-8"))
        st2["orca"]["runs"]["r1-review"]["verdict"] = "NEEDS_CHANGES"
        _write_lf(state2_path, json.dumps(st2, ensure_ascii=False, indent=2) + "\n")
        nc_baseline = state2_path.read_bytes()
        triage2 = t2_dir / "r1-triage.md"
        _write_lf(triage2, "- F1: deferred\n")

        r_acc_base = task("accept", "-Name", "r1-review", "-Items", str(triage2), task_id="T02")
        self.assertEqual(r_acc_base.returncode, 0, r_acc_base.stdout + r_acc_base.stderr)
        self.assertIn("ACCEPTED r1-review", r_acc_base.stdout)

        for acc_case, bad_started in (("missing", ...), ("unparseable", "bad-date")):
            with self.subTest(acc_case=acc_case):
                state2_path.write_bytes(nc_baseline)
                st2_bad = json.loads(nc_baseline)
                r2_bad = dict(st2_bad["orca"]["runs"]["r1-review"], dispatch="ctx_codex_2")
                if bad_started is ...:
                    r2_bad.pop("started", None)
                else:
                    r2_bad["started"] = bad_started
                st2_bad["orca"]["runs"]["r2-review"] = r2_bad
                _write_lf(state2_path, json.dumps(st2_bad, ensure_ascii=False, indent=2) + "\n")
                before2 = state2_path.read_bytes()

                for target_name in ("r1-review", "r2-review"):
                    r_acc_ref = task("accept", "-Name", target_name, "-Items", str(triage2), task_id="T02")
                    self.assertEqual(r_acc_ref.returncode, 1, r_acc_ref.stdout + r_acc_ref.stderr)
                    ref_lines = [ln for ln in r_acc_ref.stdout.splitlines() if ln.startswith("ACCEPT_REFUSED ")]
                    self.assertEqual(len(ref_lines), 1, r_acc_ref.stdout)
                    self.assertIn("r2-review", ref_lines[0])
                    self.assertEqual(state2_path.read_bytes(), before2)

                r_st2 = task("status", task_id="T02")
                self.assertEqual(r_st2.returncode, 0, r_st2.stdout + r_st2.stderr)
                gate_line2 = next(ln for ln in r_st2.stdout.splitlines() if ln.startswith("门禁："))
                self.assertTrue(gate_line2.startswith("门禁：不可合并（"), gate_line2)
                self.assertIn("r2-review", gate_line2)

        # Part C: prompt skips review records with missing/unparseable started when computing {{PREV}}.
        self.assertEqual(task("start", task_id="T03").returncode, 0)
        wt3 = tool_dir / "wt" / "T03"
        t3_dir = tool_dir / "tasks" / "T03"
        state3_path = t3_dir / "state.json"
        c3 = t3_dir / "card.md"
        _write_lf(c3, c3.read_text(encoding="utf-8").replace("```allow\n```", "```allow\nsrc/*\n```"))
        base3_sha = json.loads(state3_path.read_text(encoding="utf-8"))["base"]

        _write_lf(wt3 / "src" / "app.py", "def ok():\n    return 31\n")
        self.assertEqual(task("snapshot", "-Name", "r1", task_id="T03").returncode, 0)
        r3_1_sha = _git(wt3, ["rev-parse", "HEAD"], env)
        r3_1_tree = _git(wt3, ["rev-parse", "HEAD^{tree}"], env)

        # Only an invalid review exists on 1 snapshot -> skips it and falls back to base.
        st3 = json.loads(state3_path.read_text(encoding="utf-8"))
        st3["orca"] = {"runs": {"r1-review": {
            "runner": "codex", "role": "review", "dispatch": "ctx_3_1",
            "head": r3_1_sha, "tree": r3_1_tree, "verdict": "NEEDS_CHANGES",
        }}}
        _write_lf(state3_path, json.dumps(st3, ensure_ascii=False, indent=2) + "\n")
        r_p1 = task("prompt", "-Template", "rereview", "-Name", "rr-c1", "-Round", "2", "-Ids", "F1", "-Extra", "无补充", task_id="T03")
        self.assertEqual(r_p1.returncode, 0, r_p1.stdout + r_p1.stderr)
        p1_text = (t3_dir / "prompts" / "rr-c1.md").read_text(encoding="utf-8")
        self.assertIn(f"上一轮快照 `{base3_sha}`", p1_text)
        self.assertNotIn(f"上一轮快照 `{r3_1_sha}`", p1_text)

        # 3 snapshots with only invalid review (head=r1) -> skips it and falls back to snaps[-2] (r2).
        _write_lf(wt3 / "src" / "app.py", "def ok():\n    return 32\n")
        self.assertEqual(task("snapshot", "-Name", "r2", task_id="T03").returncode, 0)
        r3_2_sha = _git(wt3, ["rev-parse", "HEAD"], env)
        r3_2_tree = _git(wt3, ["rev-parse", "HEAD^{tree}"], env)
        _write_lf(wt3 / "src" / "app.py", "def ok():\n    return 33\n")
        self.assertEqual(task("snapshot", "-Name", "r3", task_id="T03").returncode, 0)
        r_p2 = task("prompt", "-Template", "rereview", "-Name", "rr-c2", "-Round", "2", "-Ids", "F1", "-Extra", "无补充", task_id="T03")
        self.assertEqual(r_p2.returncode, 0, r_p2.stdout + r_p2.stderr)
        p2_text = (t3_dir / "prompts" / "rr-c2.md").read_text(encoding="utf-8")
        self.assertIn(f"上一轮快照 `{r3_2_sha}`", p2_text)
        self.assertNotIn(f"上一轮快照 `{r3_1_sha}`", p2_text)

        # Valid earlier review (r1) + newer unparseable review (r2) -> skips invalid r2-review, uses r1-review.
        st3 = json.loads(state3_path.read_text(encoding="utf-8"))
        st3["orca"]["runs"]["r1-review"]["started"] = "2026-12-03T00:00:00Z"
        st3["orca"]["runs"]["r2-review"] = {
            "runner": "codex", "role": "review", "dispatch": "ctx_3_2",
            "head": r3_2_sha, "tree": r3_2_tree, "started": "bad-ts", "verdict": "NEEDS_CHANGES",
        }
        _write_lf(state3_path, json.dumps(st3, ensure_ascii=False, indent=2) + "\n")
        r_p3 = task("prompt", "-Template", "rereview", "-Name", "rr-c3", "-Round", "3", "-Ids", "F1", "-Extra", "无补充", task_id="T03")
        self.assertEqual(r_p3.returncode, 0, r_p3.stdout + r_p3.stderr)
        p3_text = (t3_dir / "prompts" / "rr-c3.md").read_text(encoding="utf-8")
        self.assertIn(f"上一轮快照 `{r3_1_sha}`", p3_text)
        self.assertNotIn(f"上一轮快照 `{r3_2_sha}`", p3_text)


if __name__ == "__main__":
    unittest.main()
