from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
TEMPLATES_DIR = SKILL_DIR / "templates"
REFERENCES_DIR = SKILL_DIR / "references"
TASK_PS1 = SCRIPTS_DIR / "task.ps1"
INIT_PS1 = SCRIPTS_DIR / "init.ps1"
RUN_DELEGATE_PS1 = SCRIPTS_DIR / "run-delegate.ps1"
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
    'worker-read' { Get-Content -LiteralPath (Join-Path $dir 'transcript.json') -Raw -Encoding utf8 }
    default { exit 3 }
}
"""


def _write_inbox(orca_dir: Path, messages: list[tuple[str, str, str, str]]) -> None:
    # (type, dispatchId, subject, body)；--full 视图里 payload 是 JSON 字符串
    rows = [
        {
            "type": t,
            "subject": subj,
            "body": body,
            "sequence": i + 1,
            "created_at": "2099-01-01T00:00:00Z",
            "payload": json.dumps({"dispatchId": d, "outcome": "succeeded"}),
        }
        for i, (t, d, subj, body) in enumerate(messages)
    ]
    _write_lf(orca_dir / "inbox.json", json.dumps({"ok": True, "result": {"messages": rows}}, ensure_ascii=False))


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
        init = _run_pwsh(INIT_PS1, ["-Root", str(tool_dir), "-Repo", str(repo), "-Python", sys.executable], base, env)
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)

        def task(*args: str, task_id: str = "T01", extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            return _run_pwsh(
                TASK_PS1, [*args, "-Task", task_id, "-Root", str(tool_dir), "-Orca", str(fake_orca)],
                base, dict(env, **(extra_env or {})),
            )

        return tool_dir, orca_dir, task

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
        for tag in ("MISSING python", "MISSING repo_git", "MISSING oil-delegate", "MISSING agy", "MISSING codex"):
            self.assertIn(tag, res_miss.stdout)

        # Now provide isolated oil-delegate, git repo, and dummy agy/codex shims on PATH (never invoked).
        repo = base / "real_repo"
        self.init_git_repo(repo, env=env_missing)
        dlg_script = home / ".claude" / "skills" / "oil-delegate" / "scripts" / "delegate.py"
        _write_lf(dlg_script, "# stub\n")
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

        # 4. test r1 + snapshot r1
        r_t1 = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "r1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_t1.returncode, 0, r_t1.stdout + r_t1.stderr)
        self.assertIn("TEST_OK", r_t1.stdout)

        r_s1 = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T01", "-Name", "r1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_s1.returncode, 0, r_s1.stdout + r_s1.stderr)
        self.assertIn("SNAPSHOT r1", r_s1.stdout)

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
        self.assertNotIn("hc", pr1_text.lower())
        self.assertNotIn("master", pr1_text.lower())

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

        r_t2 = _run_pwsh(TASK_PS1, ["test", "-Task", "T01", "-Name", "r2", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_t2.returncode, 0, r_t2.stdout + r_t2.stderr)
        r_s2 = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T01", "-Name", "r2", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_s2.returncode, 0, r_s2.stdout + r_s2.stderr)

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

        # 8. coordinator check / snapshot -Force / squash
        _write_lf(wt / "AGENTS.md", "# Project Rules\n\nUpdated docs.\n")
        r_chk_fail = _run_pwsh(TASK_PS1, ["check", "-Task", "T01", "-Name", "doc-scope", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_chk_fail.returncode, 1)
        self.assertIn("OUT_OF_SCOPE AGENTS.md", r_chk_fail.stdout)

        r_sf = _run_pwsh(TASK_PS1, ["snapshot", "-Task", "T01", "-Name", "agents-md", "-Force", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sf.returncode, 0, r_sf.stdout + r_sf.stderr)

        msg_file = task_dir / "squash-msg.txt"
        _write_lf(msg_file, "T01: complete workflow\n")
        pre_tree = _git(wt, ["rev-parse", "HEAD^{tree}"], env)
        r_sq = _run_pwsh(TASK_PS1, ["squash", "-Task", "T01", "-MessageFile", str(msg_file), "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_sq.returncode, 0, r_sq.stdout + r_sq.stderr)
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
        transcript = {
            "ok": True,
            "result": {"transcript": {"nextCursor": None, "messages": [
                {"role": "assistant", "timestamp": 3, "blocks": [{"type": "text", "text": "**F1 · P1** 问题\n\nNEEDS_CHANGES"}]},
                {"role": "user", "timestamp": 1, "blocks": [{"type": "text", "text": "审查"}]},
                {"role": "assistant", "timestamp": 2, "blocks": [{"type": "tool_use"}, {"type": "text", "text": "先看 diff"}]},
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
        transcript = {"ok": True, "result": {"transcript": {"nextCursor": None, "messages": [
            {"role": "assistant", "timestamp": 1, "blocks": [{"type": "text", "text": "改了 src/app.py，快测通过"}]},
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
            {"role": "assistant", "timestamp": 2, "blocks": [{"type": "text", "text": "T01"}]})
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
        for runner in ("codex", "agy"):
            r = task("dispatch", "-Name", runner, "-Runner", runner, "-PromptFile", str(prompt))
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

        r = task("dispatch", "-Runner", "codex", "-Name", "pinned", "-Model", "gpt-6.2-sol", "-PromptFile", str(prompt))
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
        r = task("dispatch", "-Runner", "codex", "-Name", "pinned-resume", "-Resume", "-Model", "gpt-6.2-sol", "-PromptFile", str(prompt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("send --to dispatch:ctx_codex", calls.read_text(encoding="utf-8").splitlines()[-1])
        record = json.loads(state_path.read_bytes())["orca"]["runs"]["pinned-resume"]
        self.assertEqual(record["model"], "gpt-6.2-sol")

    def test_tools_documents_distinct_resume_keys(self):
        lines = (REFERENCES_DIR / "tools.md").read_text(encoding="utf-8").splitlines()
        roles = next(line for line in lines if line.startswith("- `run`、`dispatch` 可加"))
        self.assertIn("`dispatch` 按 `orca.last[执行器]` 续接", roles)
        self.assertIn("`run` 按 `sessions[执行器]` 续接", roles)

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
        tool_dir = base / "crew"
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
        set_test_cmd(f'& "{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(1)"')
        r_fail = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "fail1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_fail.returncode, 1, r_fail.stdout + r_fail.stderr)
        self.assertIn("TEST_FAILED exit=1", r_fail.stdout)
        self.assertIn("boom", (tool_dir / "tasks" / "T03" / "logs" / "fail1.log").read_text(encoding="utf-8"))

        # 2. Passing exit code with {{WT}} substitution -> TEST_OK, exit 0
        set_test_cmd(f'& "{sys.executable}" -X utf8 -c "import sys; print(sys.argv[1])" "{{{{WT}}}}"')
        r_pass = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "ok1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_pass.returncode, 0, r_pass.stdout + r_pass.stderr)
        self.assertIn("TEST_OK exit=0", r_pass.stdout)
        log_ok = (tool_dir / "tasks" / "T03" / "logs" / "ok1.log").read_text(encoding="utf-8")
        self.assertIn(str(tool_dir / "wt" / "T03"), log_ok)

        # 2b. Array test_command is rejected (only string supported), exit 2
        data = json.loads(crew_file.read_text(encoding="utf-8"))
        data["test_command"] = ["{{PYTHON}}", "-X", "utf8", "-c", "print('x')"]
        _write_lf(crew_file, json.dumps(data, indent=2))
        r_arr = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "arr_bad", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_arr.returncode, 2, r_arr.stdout + r_arr.stderr)
        self.assertIn("test_command", r_arr.stdout)

        # 2c. .ps1 test script: normal return -> PASS; exit 1 -> FAIL; throw -> FAIL
        wt3 = tool_dir / "wt" / "T03"
        _write_lf(wt3 / "run_ok.ps1", "Write-Output 'ps1_passed'\n")
        _write_lf(wt3 / "run_exit1.ps1", "Write-Output 'ps1_exit1'\nexit 1\n")
        _write_lf(wt3 / "run_throw.ps1", "Write-Output 'ps1_throw'\nthrow 'ps1_boom'\n")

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
            f'& "{sys.executable}" -c "print(\'SUITE alpha ran=3 failed=0 skipped=0 seconds=0.4 OK\'); '
            f'print(\'SUITE beta ran=2 failed=0 skipped=1 seconds=0.2 OK\')"'
        )
        r_suite_ok = _run_pwsh(TASK_PS1, ["test", "-Task", "T03", "-Name", "suiteok", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_suite_ok.returncode, 0, r_suite_ok.stdout + r_suite_ok.stderr)
        self.assertRegex(r_suite_ok.stdout.strip(), r"^TEST_OK 5/5 skipped=1 wall=\d+s \| alpha 3 0\.4s \| beta 2 0\.2s$")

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

        # Changing only case of a test name must also be caught as removed.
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
        r_case = _run_pwsh(TASK_PS1, ["check", "-Task", "T06", "-Name", "case1", "-Root", str(tool_dir)], base, env)
        self.assertEqual(r_case.returncode, 1, r_case.stdout + r_case.stderr)
        self.assertIn("TEST_REMOVED tests/test_dup.py：test_Case", r_case.stdout)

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
        checked = [
            *SCRIPTS_DIR.glob("*"),
            *TEMPLATES_DIR.glob("*.md"),
            REFERENCES_DIR / "tools.md",
            REFERENCES_DIR / "setup.md",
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


if __name__ == "__main__":
    unittest.main()
