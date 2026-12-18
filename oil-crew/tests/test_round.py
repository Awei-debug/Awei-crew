from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = TESTS_DIR.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
TASK_PS1 = SCRIPTS_DIR / "task.ps1"
ROUND_PS1 = SCRIPTS_DIR / "round.ps1"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import test_crew  # noqa: E402

ROUND_FAKE_ORCA_PS1 = r"""$ErrorActionPreference = 'Stop'
$all = @($args)
$dir = $env:FAKE_ORCA_DIR
$flag = if ($env:FAKE_TEST_FLAG) { Test-Path -LiteralPath $env:FAKE_TEST_FLAG } else { $false }
Add-Content -LiteralPath (Join-Path $dir 'calls.log') -Value "$($all -join ' ') [test_flag=$flag]" -Encoding utf8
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
        if ($env:FAKE_ORCA_DIRTY_FILE) {
            Set-Content -LiteralPath $env:FAKE_ORCA_DIRTY_FILE -Value 'dirty' -Encoding utf8
        }
        $seqFile = Join-Path $dir 'inbox-seq.json'
        if (Test-Path -LiteralPath $seqFile) {
            $plan = @(Get-Content -LiteralPath $seqFile -Raw -Encoding utf8 | ConvertFrom-Json)
            $idxFile = Join-Path $dir 'inbox-idx.txt'
            $idx = if (Test-Path -LiteralPath $idxFile) { [int](Get-Content -LiteralPath $idxFile -Raw).Trim() } else { 0 }
            if ($idx -lt $plan.Count) {
                $step = $plan[$idx]
                [IO.File]::WriteAllText($idxFile, [string]($idx + 1), [Text.UTF8Encoding]::new($false))
                [string]$step.raw
                exit ([int]$step.code)
            }
        }
        $f = Join-Path $dir 'inbox.json'
        if (Test-Path -LiteralPath $f) { Get-Content -LiteralPath $f -Raw -Encoding utf8 } else { '{"ok":true,"result":{"messages":[]}}' }
    }
    'worker-read' {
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


def _read_calls(orca_dir: Path) -> list[str]:
    p = orca_dir / "calls.log"
    return p.read_text(encoding="utf-8-sig").splitlines() if p.exists() else []


def _dispatch_count(orca_dir: Path) -> int:
    return sum(
        1 for ln in _read_calls(orca_dir)
        if ln.startswith("orchestration worker-start ") or ln.startswith("orchestration send ")
    )


def _inbox_count(orca_dir: Path) -> int:
    return sum(1 for ln in _read_calls(orca_dir) if ln.startswith("orchestration inbox "))


def _assert_no_orca_check(tc: unittest.TestCase, orca_dir: Path) -> None:
    checks = [ln for ln in _read_calls(orca_dir) if ln.startswith("orchestration check ")]
    tc.assertEqual(checks, [], f"round.ps1 must never call orca check: {checks}")


def _write_transcript(orca_dir: Path, text: str) -> None:
    test_crew._write_lf(
        orca_dir / "transcript.json",
        json.dumps(
            {
                "ok": True,
                "result": {
                    "transcript": {
                        "nextCursor": None,
                        "messages": [
                            {
                                "role": "assistant",
                                "timestamp": test_crew._now_ms(10_000),
                                "blocks": [{"type": "text", "text": text}],
                            }
                        ],
                    }
                },
            },
            ensure_ascii=False,
        ),
    )


def _write_inbox_seq(orca_dir: Path, steps: list[tuple[int, str]]) -> None:
    idx_file = orca_dir / "inbox-idx.txt"
    if idx_file.exists():
        idx_file.unlink()
    test_crew._write_lf(
        orca_dir / "inbox-seq.json",
        json.dumps([{"code": code, "raw": raw} for code, raw in steps], ensure_ascii=False),
    )


def _make_inbox_json(messages: list[tuple[str, str, str, str]], outcome: str = "succeeded") -> str:
    rows = [
        {
            "type": t,
            "subject": subj,
            "body": body,
            "sequence": i + 1,
            "created_at": "2099-01-01T00:00:00Z",
            "payload": json.dumps(
                {"dispatchId": d, "outcome": outcome} if t == "worker_done" else {"dispatchId": d}
            ),
        }
        for i, (t, d, subj, body) in enumerate(messages)
    ]
    return json.dumps({"ok": True, "result": {"messages": rows}}, ensure_ascii=False)


class RoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="oil_round_test_")
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        self.tool_dir = self.base / "crew with space"
        self.orca_dir = self.base / "orca"
        self.orca_dir.mkdir()
        self.test_flag = self.base / "test_ran.flag"
        self.env = test_crew._clean_env(
            self.base / "home",
            extra={
                "FAKE_ORCA_DIR": str(self.orca_dir),
                "FAKE_ORCA_FAIL": "",
                "FAKE_TEST_FLAG": str(self.test_flag),
            },
        )
        self.fake_orca = self.base / "fake-orca.ps1"
        test_crew._write_lf(self.fake_orca, ROUND_FAKE_ORCA_PS1)
        self._init_repo_and_configs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _init_repo_and_configs(self) -> None:
        env = self.env
        self.repo.mkdir(parents=True, exist_ok=True)
        test_crew._git(self.repo, ["init", "-b", "master"], env)
        test_crew._git(self.repo, ["config", "user.name", "Test User"], env)
        test_crew._git(self.repo, ["config", "user.email", "test@example.com"], env)
        test_crew._write_lf(self.repo / "src" / "app.py", "def ok():\n    return 1\n")
        test_crew._write_lf(
            self.repo / "tests" / "test_app.py",
            "import unittest\n\nclass TestApp(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n",
        )
        test_crew._git(self.repo, ["add", "."], env)
        test_crew._git(self.repo, ["commit", "-m", "initial"], env)
        self.base_sha = test_crew._git(self.repo, ["rev-parse", "HEAD"], env)
        self.base_tree = test_crew._git(self.repo, ["rev-parse", "HEAD^{tree}"], env)

        self.test_cmd = f'Set-Content -LiteralPath "{self.test_flag}" -Value "ran" -Encoding utf8; exit 0'
        self.cmd_hash = hashlib.sha256(f"{self.test_cmd}\0{sys.executable}".encode("utf-8")).hexdigest()
        self.tool_dir.mkdir(parents=True, exist_ok=True)
        test_crew._write_lf(
            self.tool_dir / "crew.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "repo": str(self.repo),
                    "main_branch": "master",
                    "python": sys.executable,
                    "test_command": self.test_cmd,
                    "test_timeout_seconds": 30,
                    "rules": "rules {{WT}}",
                    "test_rules": {
                        "file_pattern": r"(^|/)tests/[^/]+\.py$",
                        "name_pattern": r"^\s*def (test\w*)\s*\(",
                        "assert_pattern": r"\bassert",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        test_crew._write_lf(
            self.tool_dir / "oil-delegate" / "config.json",
            json.dumps(
                {
                    "enabled_runners": ["agy", "codex"],
                    "runner_models": {"antigravity": "gemini-4-neon-xhigh", "codex": "gpt-6.2-sol"},
                    "runner_efforts": {"antigravity": "", "codex": "xhigh"},
                    "roles": {"dev": "antigravity", "review": "codex"},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )

    def _set_test_command(self, cmd: str) -> None:
        cfg_path = self.tool_dir / "crew.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["test_command"] = cmd
        test_crew._write_lf(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
        self.test_cmd = cmd
        self.cmd_hash = hashlib.sha256(f"{cmd}\0{sys.executable}".encode("utf-8")).hexdigest() if cmd.strip() else ""

    def _make_task(self, task_id: str = "T01", allow: str = "src/*\nAGENTS.md\n", commit_change: str | None = None) -> tuple[Path, Path, str, str]:
        tdir = self.tool_dir / "tasks" / task_id
        wt = self.tool_dir / "wt" / task_id
        for sub in ("logs", "checks", "prompts"):
            (tdir / sub).mkdir(parents=True, exist_ok=True)
        test_crew._git(self.repo, ["worktree", "add", "-b", f"agent/{task_id}", str(wt), self.base_sha], self.env)
        if commit_change is not None:
            test_crew._write_lf(wt / "src" / "app.py", commit_change)
            test_crew._git(wt, ["add", "src/app.py"], self.env)
            test_crew._git(wt, ["commit", "-m", f"{task_id} snap"], self.env)
        head_sha = test_crew._git(wt, ["rev-parse", "HEAD"], self.env)
        head_tree = test_crew._git(wt, ["rev-parse", "HEAD^{tree}"], self.env)
        test_crew._write_lf(tdir / "card.md", f"# {task_id}\n\n```allow\n{allow}```\n")
        state = {"task": task_id, "base": self.base_sha, "head": head_sha, "snapshots": [], "sessions": {}}
        test_crew._write_lf(tdir / "state.json", json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        return tdir, wt, head_sha, head_tree

    def _update_state(self, tdir: Path, mutator) -> dict:
        p = tdir / "state.json"
        st = json.loads(p.read_text(encoding="utf-8"))
        mutator(st)
        test_crew._write_lf(p, json.dumps(st, ensure_ascii=False, indent=2) + "\n")
        return st

    def _round(self, *args: str, task_id: str = "T01", round_num: int = 1, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return test_crew._run_pwsh(
            ROUND_PS1,
            [
                args[0],
                "-Task", task_id,
                "-Round", str(round_num),
                "-Root", str(self.tool_dir),
                "-Orca", str(self.fake_orca),
                *args[1:],
            ],
            self.base,
            dict(self.env, **(extra_env or {})),
        )

    def _task(self, *args: str, task_id: str = "T01") -> subprocess.CompletedProcess[str]:
        return test_crew._run_pwsh(
            TASK_PS1,
            [*args, "-Task", task_id, "-Root", str(self.tool_dir), "-Orca", str(self.fake_orca)],
            self.base,
            self.env,
        )

    def test_round_review_r1_and_r2_full_flow_and_extra_verbatim(self) -> None:
        # Cross-task dev r1 with -ResumeFrom
        t0_dir, _, t0_sha, t0_tree = self._make_task("T00")
        self._update_state(
            t0_dir,
            lambda s: s.update({
                "orca": {
                    "last": {"agy": "ctx_t0"},
                    "runs": {
                        "r1-dev": {
                            "runner": "agy", "role": "dev", "model": "gemini-4-neon-xhigh", "effort": "",
                            "dispatch": "ctx_t0", "run": "run_0", "head": t0_sha, "tree": t0_tree,
                            "started": "2026-12-01T00:00:00Z", "ended": "2026-12-01T00:01:00Z",
                            "outcome": "succeeded", "check": "CHECK_OK", "collected_ok": True,
                        }
                    },
                }
            }),
        )

        tdir, wt, _, _ = self._make_task("T01")
        r_dev1 = self._round("dev", "-ResumeFrom", "T00", round_num=1)
        self.assertEqual(r_dev1.returncode, 0, r_dev1.stdout + r_dev1.stderr)
        self.assertRegex(r_dev1.stdout.splitlines()[-1], r"^ROUND_DISPATCHED T01 r1-dev dispatch=ctx_t0_f（已派发）$")
        self.assertTrue((tdir / "prompts" / "r1-dev.md").is_file())
        self.assertIn("跨卡续接：先 cd 到新工作树", (self.orca_dir / "sent.md").read_text(encoding="utf-8"))

        # Mark r1-dev collected OK and leave uncommitted dev change
        st = json.loads((tdir / "state.json").read_text(encoding="utf-8"))
        dev1_disp = st["orca"]["runs"]["r1-dev"]["dispatch"]
        self._update_state(
            tdir,
            lambda s: s["orca"]["runs"]["r1-dev"].update({
                "ended": "2026-12-01T00:02:00Z", "outcome": "succeeded",
                "check": "CHECK_OK", "collected_ok": True,
            }),
        )
        # Re-running dev r1 must NOT dispatch again or rewrite prompt
        disp_before = _dispatch_count(self.orca_dir)
        dev1_prompt = tdir / "prompts" / "r1-dev.md"
        dev1_bytes = dev1_prompt.read_bytes()
        dev1_mtime = dev1_prompt.stat().st_mtime_ns
        r_dev1_again = self._round("dev", round_num=1)
        self.assertEqual(r_dev1_again.returncode, 0, r_dev1_again.stdout + r_dev1_again.stderr)
        self.assertIn("下一步：结束本轮，等 Orca 唤醒后运行 collect", r_dev1.stdout)
        self.assertIn(f"ROUND_DISPATCHED T01 r1-dev dispatch={dev1_disp}（早就派过）", r_dev1_again.stdout.splitlines()[-1])
        self.assertEqual(_dispatch_count(self.orca_dir), disp_before)
        self.assertEqual(dev1_prompt.read_bytes(), dev1_bytes)
        self.assertEqual(dev1_prompt.stat().st_mtime_ns, dev1_mtime)

        # Round 1 review: snapshot -> dispatch codex (worker-start) BEFORE test -> test -> collect (NEEDS_CHANGES = exit 0)
        test_crew._write_lf(wt / "src" / "app.py", "def ok():\n    return 2\n")
        _write_transcript(self.orca_dir, "F1: check\nNEEDS_CHANGES")
        test_crew._write_inbox(self.orca_dir, [("worker_done", "ctx_codex", "r1", "F1: check\nNEEDS_CHANGES")])
        if self.test_flag.exists():
            self.test_flag.unlink()
        r_rev1 = self._round("review", round_num=1, extra_env={"FAKE_TEST_FLAG": str(self.test_flag)})
        self.assertEqual(r_rev1.returncode, 0, r_rev1.stdout + r_rev1.stderr)
        self.assertEqual(r_rev1.stdout.splitlines()[-1], "ROUND_DONE T01 r1 test=passed(r1) review=NEEDS_CHANGES")
        self.assertNotIn("下一步：结束本轮，等 Orca 唤醒后运行 collect", r_rev1.stdout)
        calls = _read_calls(self.orca_dir)
        ws_line = next(ln for ln in calls if ln.startswith("orchestration worker-start ") and "--agent codex" in ln)
        inb_line = next(ln for ln in calls if ln.startswith("orchestration inbox "))
        self.assertIn("[test_flag=False]", ws_line)
        self.assertIn("[test_flag=True]", inb_line)
        self.assertIn("请审查任务 T01 的改动，在合并主分支之前找出问题。", (tdir / "prompts" / "r1-review.md").read_text(encoding="utf-8"))

        # Round 2 dev (fix) with -Items and -Resume
        items_file = tdir / "fix-r1-items.md"
        test_crew._write_lf(items_file, "F1: update return value\n")
        r_dev2 = self._round("dev", "-Items", str(items_file), round_num=2)
        self.assertEqual(r_dev2.returncode, 0, r_dev2.stdout + r_dev2.stderr)
        self.assertIn("下一步：结束本轮，等 Orca 唤醒后运行 collect", r_dev2.stdout)
        self.assertIn("ROUND_DISPATCHED T01 r2-fix dispatch=ctx_t0_f_f（已派发）", r_dev2.stdout.splitlines()[-1])
        self._update_state(
            tdir,
            lambda s: s["orca"]["runs"]["r2-fix"].update({
                "ended": "2026-12-01T00:05:00Z", "outcome": "succeeded",
                "check": "CHECK_OK", "collected_ok": True,
            }),
        )

        # Round 2 review (rereview) with tricky multiline -Extra preserved verbatim (byte-level)
        test_crew._write_lf(wt / "src" / "app.py", "def ok():\n    return 3\n")
        tricky_extra = (
            "- F1 已改\n"
            "  第2行：\"双引号\" '单引号' `反引号` $var $(1+1) a\\b\\c\n"
            "  F2 不修，理由见 tasks\\T01\\fix-r1-items.md"
        )
        _write_transcript(self.orca_dir, "F1 已关闭\nPASS")
        test_crew._write_inbox(self.orca_dir, [("worker_done", "ctx_codex_f", "r2", "F1 已关闭\nPASS")])
        if self.test_flag.exists():
            self.test_flag.unlink()
        r_rev2 = self._round("review", "-Ids", "F1", "-Extra", tricky_extra, round_num=2)
        self.assertEqual(r_rev2.returncode, 0, r_rev2.stdout + r_rev2.stderr)
        self.assertEqual(r_rev2.stdout.splitlines()[-1], "ROUND_DONE T01 r2 test=passed(r2) review=PASS")
        self.assertNotIn("下一步：结束本轮，等 Orca 唤醒后运行 collect", r_rev2.stdout)
        rr_prompt_bytes = (tdir / "prompts" / "r2-rereview.md").read_bytes()
        self.assertIn("返修后的定向复审，续接你上一轮的审查。".encode("utf-8"), rr_prompt_bytes)
        self.assertIn(tricky_extra.encode("utf-8"), rr_prompt_bytes)
        self.assertIn(tricky_extra.encode("utf-8"), (self.orca_dir / "sent.md").read_bytes())
        calls_r2 = _read_calls(self.orca_dir)
        send_r2 = [ln for ln in calls_r2 if ln.startswith("orchestration send ") and "--to dispatch:ctx_codex" in ln]
        self.assertEqual(len(send_r2), 1, calls_r2)
        self.assertIn("[test_flag=False]", send_r2[0])
        _assert_no_orca_check(self, self.orca_dir)

    def test_round_lock_running_test_and_snapshot_guards(self) -> None:
        tdir, wt, head_sha, _ = self._make_task("T01", commit_change="def ok():\n    return 2\n")
        lock_path = tdir / "round.lock"

        # 1. Active round.lock blocks both review and dev before snapshot/dispatch
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import msvcrt, sys, time; "
                    f"f = open(r'{lock_path}', 'r+b' if __import__('os').path.exists(r'{lock_path}') else 'w+b'); "
                    "f.write(b'1'); f.flush(); f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1); "
                    "print('LOCKED', flush=True); time.sleep(30)"
                ),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            r_locked = self._round("review", round_num=1)
            self.assertEqual(r_locked.returncode, 2, r_locked.stdout + r_locked.stderr)
            self.assertIn("ROUND_STOPPED T01 r1 锁：", r_locked.stdout)
            self.assertEqual(_dispatch_count(self.orca_dir), 0)
            holder.kill()
            holder.wait(timeout=5)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
            if holder.stdout:
                holder.stdout.close()

        # After killed holder, leftover round.lock file must NOT block next run
        self.assertTrue(lock_path.exists())

        # 2. Running test stops BOTH review and dev before snapshot and dispatch
        live_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            p_start = subprocess.run(
                ["pwsh", "-NoProfile", "-Command", f"(Get-Process -Id {live_proc.pid}).StartTime.ToUniversalTime().ToString('o')"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self._update_state(
                tdir,
                lambda s: s.update({
                    "tests": {
                        "r1": {
                            "passed": False, "result": "running", "commit": head_sha,
                            "tree": self.base_tree, "command_hash": self.cmd_hash,
                            "pid": live_proc.pid, "pid_started": p_start, "started": p_start,
                        }
                    }
                }),
            )
            run_res = self._run_batch(ROUND_PS1, [
                ("rev", self._round_p("review", 1)),
                ("dev", self._round_p("dev", 1)),
            ])
            self.assertEqual(run_res["rev"][0], 1, run_res["rev"][1])
            self.assertIn("ROUND_STOPPED T01 r1 测试运行中：", run_res["rev"][1])
            self.assertEqual(run_res["dev"][0], 1, run_res["dev"][1])
            self.assertIn("ROUND_STOPPED T01 r1 测试运行中：", run_res["dev"][1])
            self.assertEqual(_dispatch_count(self.orca_dir), 0)
            self.assertEqual(json.loads((tdir / "state.json").read_text(encoding="utf-8"))["snapshots"], [])
        finally:
            live_proc.kill()
            live_proc.wait(timeout=5)

        # 3 & 4. r1 snapshot missing and latest dev uncollected or collected_ok=false -> stops even with -Force
        st_uncol = json.loads((tdir / "state.json").read_text(encoding="utf-8"))
        st_uncol.update({
            "tests": {},
            "orca": {"runs": {"r1-dev": {
                "runner": "agy", "role": "dev", "dispatch": "d1", "run": "run_1",
                "started": "2026-12-01T00:00:00Z",
            }}},
        })
        st_fail = json.loads(json.dumps(st_uncol))
        st_fail["orca"]["runs"]["r1-dev"].update({
            "ended": "2026-12-01T00:01:00Z", "outcome": "succeeded",
            "check": "CHECK_FAILED 1", "collected_ok": False,
        })
        st_uncol_run = json.loads(json.dumps(st_uncol))
        st_uncol_run["runs"] = {"r1-dev": {"runner": "agy", "role": "dev", "started": "2026-12-01T00:00:00Z"}}
        st_uncol_run.pop("orca")
        st_no_dev = json.loads((tdir / "state.json").read_text(encoding="utf-8"))
        st_no_dev.update({"tests": {}})
        st_no_dev.pop("orca", None)
        out_of_scope = wt / "outside.txt"
        if self.test_flag.exists():
            self.test_flag.unlink()
        snap_res = self._run_batch(ROUND_PS1, [
            ("uncol", {**self._round_p("review", 1, Force=True), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_uncol)}),
            ("uncol_run", {**self._round_p("review", 1, Force=True), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_uncol_run)}),
            ("fail", {**self._round_p("review", 1, Force=True), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_fail)}),
            ("force_no_dev", {**self._round_p("review", 1, Force=True), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_no_dev)}),
            ("snap_fail", {**self._round_p("review", 1), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_no_dev), "__write_file": str(out_of_scope), "__write_text": "bad\n"}),
        ])
        out_of_scope.unlink(missing_ok=True)
        self.assertEqual(snap_res["uncol"][0], 1, snap_res["uncol"][1])
        self.assertIn("ROUND_STOPPED T01 r1 快照：", snap_res["uncol"][1])
        self.assertIn("collect -Task T01 -Name r1-dev", snap_res["uncol"][1])
        self.assertNotIn("-Force", snap_res["uncol"][1])
        self.assertEqual(snap_res["uncol_run"][0], 1, snap_res["uncol_run"][1])
        self.assertIn("ROUND_STOPPED T01 r1 快照：最后一次开发派发 r1-dev 还没收集；它不经 Orca，等那条 run 命令自己结束后重跑本命令", snap_res["uncol_run"][1])
        self.assertNotIn("collect", snap_res["uncol_run"][1])
        self.assertNotIn("-Force", snap_res["uncol_run"][1])
        self.assertEqual(snap_res["fail"][0], 1, snap_res["fail"][1])
        self.assertIn("ROUND_STOPPED T01 r1 快照：最后一次开发派发 r1-dev 收集未通过", snap_res["fail"][1])
        self.assertRegex(
            snap_res["fail"][1],
            r"；先按 checks\\r1-dev\.txt 和 logs\\ 下同名文件里的原因处理，Orca 派发的处理后同名重跑 collect 复查；"
            r"核实改动确实该保留时，才手工运行 task\.ps1 snapshot -Task T01 -Name r1 -Force",
        )
        self.assertEqual(snap_res["force_no_dev"][0], 1, snap_res["force_no_dev"][1])
        self.assertIn("ROUND_STOPPED T01 r1 快照：", snap_res["force_no_dev"][1])
        self.assertIn("snapshot -Task T01 -Name r1 -Force", snap_res["force_no_dev"][1])
        self.assertEqual(snap_res["snap_fail"][0], 1, snap_res["snap_fail"][1])
        self.assertIn("ROUND_STOPPED T01 r1 快照：", snap_res["snap_fail"][1])
        self.assertFalse(self.test_flag.exists())
        self.assertEqual(_inbox_count(self.orca_dir), 0)
        self.assertEqual(_dispatch_count(self.orca_dir), 0)

        # 4. r1 snapshot exists, HEAD or worktree changed -> stops
        self._update_state(
            tdir,
            lambda s: s.update({"snapshots": [{"name": "r1", "sha": head_sha}]}),
        )
        test_crew._write_lf(wt / "src" / "app.py", "def ok():\n    return 99\n")
        r_dirty = self._round("review", round_num=1)
        self.assertEqual(r_dirty.returncode, 1, r_dirty.stdout + r_dirty.stderr)
        self.assertIn("ROUND_STOPPED T01 r1 快照：", r_dirty.stdout)
        self.assertIn("已变化", r_dirty.stdout)
        self.assertEqual(_dispatch_count(self.orca_dir), 0)

        # Clean worktree with r1 snapshot existing and HEAD on it -> skips snapshot (and then hits dispatch guard or succeeds)
        test_crew._write_lf(wt / "src" / "app.py", "def ok():\n    return 2\n")
        self._update_state(
            tdir,
            lambda s: s.update({
                "orca": {"runs": {"r1-dev": {
                    **st_fail["orca"]["runs"]["r1-dev"],
                    "check": "CHECK_OK", "collected_ok": True,
                }}},
            }),
        )
        test_crew._write_lf(tdir / "prompts" / "r1-review.md", "leftover\n")
        r_skip_snap = self._round("review", round_num=1)
        self.assertEqual(r_skip_snap.returncode, 1, r_skip_snap.stdout + r_skip_snap.stderr)
        self.assertIn("SKIP_SNAPSHOT r1", r_skip_snap.stdout)
        self.assertIn("ROUND_STOPPED T01 r1 派发：", r_skip_snap.stdout)
        self.assertEqual(_dispatch_count(self.orca_dir), 0)
        _assert_no_orca_check(self, self.orca_dir)

    def test_round_dispatch_guards_and_accept_preserved(self) -> None:
        tdir, wt, head_sha, head_tree = self._make_task("T01", commit_change="def ok():\n    return 2\n")
        self._update_state(tdir, lambda s: s.update({"snapshots": [{"name": "r1", "sha": head_sha}]}))

        # 1 & 2. Receipt/prompt leftover, dev -Round 2 without -Items,
        #        real dev dispatch followed by missing state entry (total dispatches stays 1),
        #        and dispatch failure (test and collect do not run)
        st_snap_only = json.loads((tdir / "state.json").read_text(encoding="utf-8"))
        if self.test_flag.exists():
            self.test_flag.unlink()
        left_res = self._run_batch(ROUND_PS1, [
            ("rec", {**self._round_p("review", 1), "__write_file": str(tdir / "logs" / "r1-review.dispatch.json"), "__write_text": "{}\n"}),
            ("dev_left", {**self._round_p("dev", 1), "__unlink": str(tdir / "logs" / "r1-review.dispatch.json"), "__write_file": str(tdir / "prompts" / "r1-dev.md"), "__write_text": "leftover\n"}),
            ("no_items", {**self._round_p("dev", 2), "__unlink": str(tdir / "prompts" / "r1-dev.md")}),
            ("dev_real", {**self._round_p("dev", 1)}),
            ("dev_after_sw", {**self._round_p("dev", 1), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_snap_only)}),
            ("disp_fail", {**self._round_p("review", 1), "__state_file": str(tdir / "state.json"), "__state_json": json.dumps(st_snap_only), "__env": {"FAKE_ORCA_FAIL": "1"}}),
        ])
        self.assertEqual(left_res["rec"][0], 1, left_res["rec"][1])
        self.assertIn("STATE_WRITE_FAILED", left_res["rec"][1])
        self.assertEqual(left_res["dev_left"][0], 1, left_res["dev_left"][1])
        self.assertIn("STATE_WRITE_FAILED", left_res["dev_left"][1])
        self.assertEqual(left_res["no_items"][0], 2, left_res["no_items"][1])
        self.assertIn("ROUND_STOPPED T01 r2 提示词：", left_res["no_items"][1])
        self.assertFalse((tdir / "prompts" / "r2-fix.md").exists())
        self.assertEqual(left_res["dev_real"][0], 0, left_res["dev_real"][1])
        self.assertRegex(left_res["dev_real"][1].splitlines()[-1], r"^ROUND_DISPATCHED T01 r1-dev dispatch=ctx_antigravity（已派发）$")
        self.assertEqual(left_res["dev_after_sw"][0], 1, left_res["dev_after_sw"][1])
        self.assertIn("STATE_WRITE_FAILED", left_res["dev_after_sw"][1])
        self.assertEqual(left_res["disp_fail"][0], 1, left_res["disp_fail"][1])
        self.assertIn("ROUND_STOPPED T01 r1 派发：", left_res["disp_fail"][1])
        self.assertFalse(self.test_flag.exists())
        self.assertEqual(_inbox_count(self.orca_dir), 0)
        # dev_real succeeded (1) and disp_fail hit worker-start (failed, total 2); dev_after_sw did NOT add a 2nd dev dispatch
        calls_b1 = _read_calls(self.orca_dir)
        self.assertEqual(sum(1 for ln in calls_b1 if ln.startswith("orchestration worker-start ") and "--agent antigravity" in ln), 1, calls_b1)
        self.assertEqual(sum(1 for ln in calls_b1 if ln.startswith("orchestration worker-start ") and "--agent codex" in ln), 1, calls_b1)
        disp_after_b1 = _dispatch_count(self.orca_dir)

        # 3, 4, 5 & F1/F2/F6: accept preserved (prompt bytes unchanged), review started-order (both directions),
        #                     unresolvable review snapshot, invalid started, and dev renamed-redispatch guards
        test_crew._write_lf(tdir / "triage.md", "ok\n")
        orig_rev_prompt = b"original-prompt-baseline\n"
        rev_prompt_path = tdir / "prompts" / "r1-review.md"
        rev_prompt_path.write_bytes(orig_rev_prompt)
        items_file = tdir / "fix-r1-items.md"
        test_crew._write_lf(items_file, "F1: fix it\n")
        clean_test_obj = {"manual-pass": {
            "passed": True, "result": "passed", "clean": True, "clean_before": True,
            "commit": head_sha, "tree": head_tree, "command_hash": self.cmd_hash,
            "summary": "TEST_OK exit=0 wall=1s",
        }}
        acc_run = {
            "runner": "codex", "role": "review", "dispatch": "ctx_rev1", "run": "run_1",
            "head": head_sha, "tree": head_tree,
            "started": "2026-12-01T00:01:00Z", "ended": "2026-12-01T00:02:00Z",
            "outcome": "succeeded", "verdict": "NEEDS_CHANGES",
            "check": "CHECK_OK", "collected_ok": True,
            "accepted_at": "2026-12-01T00:03:00Z", "accepted_items": "triage.md",
        }
        st_acc_in = {**st_snap_only, "orca": {"runs": {"r1-review": acc_run}}, "tests": clean_test_obj}
        st_rev_order_stop = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {
                "r1-review-b": {
                    "runner": "codex", "role": "review", "dispatch": "ctx_rev1b", "run": "run_1",
                    "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:05:00Z",
                },
                "r1-review": acc_run,
            }},
        }
        st_rev_order_pass = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {
                "r1-review": {**acc_run, "started": "2026-12-01T00:05:00Z"},
                "r1-review-b": {
                    "runner": "codex", "role": "review", "dispatch": "ctx_rev1b", "run": "run_1",
                    "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:01:00Z",
                },
            }},
        }
        st_rev_bad_head = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {"r1-review-old": {
                "runner": "codex", "role": "review", "dispatch": "ctx_rev_old", "run": "run_1",
                "head": "0" * 40, "started": "2026-12-01T00:01:00Z",
            }}},
        }
        st_rev_no_head = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {"r1-review-old": {
                "runner": "codex", "role": "review", "dispatch": "ctx_rev_old", "run": "run_1",
                "started": "2026-12-01T00:01:00Z",
            }}},
        }
        st_bad_ts = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {"r1-review-b": {
                "runner": "codex", "role": "review", "dispatch": "ctx_rev1b", "run": "run_1",
                "head": head_sha, "tree": head_tree, "started": "not-a-timestamp",
            }}},
        }
        st_dev_renamed_only = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {"r1-dev-b": {
                "runner": "agy", "role": "dev", "dispatch": "ctx_d1b", "run": "run_1",
                "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:05:00Z",
            }}},
        }
        st_dev_renamed_rev_order = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {"runs": {
                "r1-dev-b": {
                    "runner": "agy", "role": "dev", "dispatch": "ctx_d1b", "run": "run_1",
                    "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:05:00Z",
                },
                "r1-dev": {
                    "runner": "agy", "role": "dev", "dispatch": "ctx_d1", "run": "run_1",
                    "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:01:00Z",
                },
            }},
        }
        st_dev_old_snap = {
            **st_snap_only, "tests": clean_test_obj,
            "orca": {
                "last": {"agy": "ctx_old"},
                "runs": {"r1-dev": {
                    "runner": "agy", "role": "dev", "model": "gemini-4-neon-xhigh", "effort": "",
                    "dispatch": "ctx_old", "run": "run_1",
                    "head": self.base_sha, "tree": self.base_tree, "started": "2026-12-01T00:01:00Z",
                    "ended": "2026-12-01T00:02:00Z", "outcome": "succeeded",
                    "check": "CHECK_OK", "collected_ok": True,
                }},
            },
        }
        st_file = str(tdir / "state.json")
        guard_bat = self._run_batch(ROUND_PS1, [
            ("rev_order_stop", {**self._round_p("review", 1), "__state_file": st_file, "__state_json": json.dumps(st_rev_order_stop)}),
            ("rev_order_pass", {**self._round_p("review", 1), "__state_file": st_file, "__state_json": json.dumps(st_rev_order_pass)}),
            ("rev_bad_head", {**self._round_p("review", 1), "__state_file": st_file, "__state_json": json.dumps(st_rev_bad_head)}),
            ("rev_no_head", {**self._round_p("review", 1), "__state_file": st_file, "__state_json": json.dumps(st_rev_no_head)}),
            ("bad_ts", {**self._round_p("review", 1), "__state_file": st_file, "__state_json": json.dumps(st_bad_ts)}),
            ("dev_renamed_only", {**self._round_p("dev", 1), "__state_file": st_file, "__state_json": json.dumps(st_dev_renamed_only)}),
            ("dev_renamed_rev", {**self._round_p("dev", 1), "__state_file": st_file, "__state_json": json.dumps(st_dev_renamed_rev_order)}),
            ("dev_old_snap_ok", {**self._round_p("dev", 2, Items=str(items_file)), "__state_file": st_file, "__state_json": json.dumps(st_dev_old_snap)}),
            ("acc", {**self._round_p("review", 1), "__state_file": st_file, "__state_json": json.dumps(st_acc_in)}),
        ])
        self.assertEqual(guard_bat["acc"][0], 0, guard_bat["acc"][1])
        self.assertIn("SKIP_DISPATCH r1-review", guard_bat["acc"][1])
        self.assertIn("SKIP_TEST r1", guard_bat["acc"][1])
        self.assertIn("SKIP_COLLECT r1-review", guard_bat["acc"][1])
        self.assertEqual(guard_bat["acc"][1].splitlines()[-1], "ROUND_DONE T01 r1 test=passed(manual-pass) review=NEEDS_CHANGES(accepted)")
        self.assertEqual(rev_prompt_path.read_bytes(), orig_rev_prompt)
        self.assertEqual(guard_bat["rev_order_stop"][0], 1, guard_bat["rev_order_stop"][1])
        self.assertNotIn("ROUND_DONE", guard_bat["rev_order_stop"][1])
        self.assertIn("r1-review-b", guard_bat["rev_order_stop"][1])
        self.assertEqual(guard_bat["rev_order_pass"][0], 0, guard_bat["rev_order_pass"][1])
        self.assertEqual(guard_bat["rev_order_pass"][1].splitlines()[-1], "ROUND_DONE T01 r1 test=passed(manual-pass) review=NEEDS_CHANGES(accepted)")
        for lbl in ("rev_bad_head", "rev_no_head"):
            self.assertEqual(guard_bat[lbl][0], 1, guard_bat[lbl][1])
            self.assertIn("ROUND_STOPPED T01 r1 派发：", guard_bat[lbl][1])
            self.assertIn("r1-review-old", guard_bat[lbl][1])
        self.assertEqual(guard_bat["bad_ts"][0], 1, guard_bat["bad_ts"][1])
        self.assertIn("ROUND_STOPPED T01 r1 派发：", guard_bat["bad_ts"][1])
        for lbl in ("dev_renamed_only", "dev_renamed_rev"):
            self.assertEqual(guard_bat[lbl][0], 1, guard_bat[lbl][1])
            self.assertIn("ROUND_STOPPED T01 r1 派发：", guard_bat[lbl][1])
            self.assertIn("r1-dev-b", guard_bat[lbl][1])
        self.assertEqual(guard_bat["dev_old_snap_ok"][0], 0, guard_bat["dev_old_snap_ok"][1])
        self.assertRegex(guard_bat["dev_old_snap_ok"][1].splitlines()[-1], r"^ROUND_DISPATCHED T01 r2-fix dispatch=ctx_old_f（已派发）$")
        self.assertEqual(_dispatch_count(self.orca_dir), disp_after_b1 + 1)
        self.assertEqual(_inbox_count(self.orca_dir), 0)
        st_acc_after = json.loads((tdir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_acc_after["orca"]["runs"]["r1-review"]["accepted_at"], "2026-12-01T00:03:00Z")
        self.assertEqual(st_acc_after["orca"]["runs"]["r1-review"]["accepted_items"], "triage.md")
        _assert_no_orca_check(self, self.orca_dir)

    def test_round_test_classification_and_stop_on_test_error(self) -> None:
        tdir, _, head_sha, head_tree = self._make_task("T01", commit_change="def ok():\n    return 2\n")
        base_state = {
            "snapshots": [{"name": "r1", "sha": head_sha}],
            "orca": {"runs": {"r1-review": {
                "runner": "codex", "role": "review", "dispatch": "ctx_rev1", "run": "run_1",
                "head": head_sha, "tree": head_tree,
                "started": "2026-12-01T00:01:00Z", "ended": "2026-12-01T00:02:00Z",
                "outcome": "succeeded", "verdict": "PASS", "check": "CHECK_OK", "collected_ok": True,
            }}},
        }

        # 1. Failed / timeout / dirty-pass do NOT auto-rerun and exit 1; plus manual-retest skip
        st_path = tdir / "state.json"
        st_base = json.loads(st_path.read_text(encoding="utf-8"))
        cases = []
        for label, tests_obj in (
            ("failed", {"r1": {"passed": False, "result": "failed", "clean": True, "tree": head_tree, "command_hash": self.cmd_hash, "summary": "TEST_FAILED"}}),
            ("timeout", {"r1": {"passed": False, "result": "timeout", "clean": True, "tree": head_tree, "command_hash": self.cmd_hash, "summary": "TEST_TIMEOUT"}}),
            ("dirty", {"r1": {"passed": True, "result": "passed", "clean": False, "dirty_files": ["tmp.txt"], "tree": head_tree, "command_hash": self.cmd_hash, "summary": "TEST_OK"}}),
            ("manual_skip", {
                "r1": {"passed": False, "result": "failed", "clean": True, "tree": head_tree, "command_hash": self.cmd_hash, "summary": "TEST_FAILED"},
                "manual-retest": {"passed": True, "result": "passed", "clean": True, "clean_before": True, "tree": head_tree, "command_hash": self.cmd_hash, "summary": "TEST_OK"},
            }),
        ):
            st_case = {**st_base, **base_state, "tests": tests_obj}
            cases.append((label, {**self._round_p("review", 1), "__state_file": str(st_path), "__state_json": json.dumps(st_case)}))
        if self.test_flag.exists():
            self.test_flag.unlink()
        bat = self._run_batch(ROUND_PS1, cases)
        self.assertFalse(self.test_flag.exists())
        for label, expect_tag in (("failed", "test=failed(r1)"), ("timeout", "test=timeout(r1)"), ("dirty", "test=dirty(r1)")):
            code, out = bat[label]
            self.assertEqual(code, 1, (label, out))
            self.assertIn(expect_tag, out.splitlines()[-1], (label, out))
            self.assertIn("-Name r1-2", out, (label, out))
        self.assertEqual(bat["manual_skip"][0], 0, bat["manual_skip"][1])
        self.assertIn("SKIP_TEST r1", bat["manual_skip"][1])
        self.assertIn("test=passed(manual-retest)", bat["manual_skip"][1].splitlines()[-1])

        # 3. Only interrupted (未完成), expired (已过期), and legacy (旧格式) -> reruns with next r1-* name
        self._update_state(
            tdir,
            lambda s: s.update({
                **base_state,
                "tests": {
                    "r1": {"passed": False, "result": "running", "pid": 999999, "pid_started": "2020-01-01T00:00:00Z"},
                    "r1-2": {"passed": True, "result": "passed", "clean": True, "tree": "0" * 40, "command_hash": self.cmd_hash},
                    "r1-3": {"passed": True, "result": "passed"},
                },
            }),
        )
        res_rerun = self._round("review", round_num=1)
        self.assertEqual(res_rerun.returncode, 0, res_rerun.stdout + res_rerun.stderr)
        self.assertEqual(res_rerun.stdout.splitlines()[-1], "ROUND_DONE T01 r1 test=passed(r1-4) review=PASS")

        # 4. Real test failure still collects uncollected review and exits 1
        self._set_test_command("exit 1")
        self._update_state(
            tdir,
            lambda s: s.update({
                "snapshots": [{"name": "r1", "sha": head_sha}],
                "tests": {},
                "orca": {"runs": {"r1-review": {
                    "runner": "codex", "role": "review", "dispatch": "ctx_codex", "run": "run_1",
                    "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:01:00Z",
                }}},
            }),
        )
        _write_transcript(self.orca_dir, "looks good\nPASS")
        test_crew._write_inbox(self.orca_dir, [("worker_done", "ctx_codex", "r1", "looks good\nPASS")])
        res_fail_collect = self._round("review", round_num=1)
        self.assertEqual(res_fail_collect.returncode, 1, res_fail_collect.stdout + res_fail_collect.stderr)
        self.assertEqual(res_fail_collect.stdout.splitlines()[-1], "ROUND_DONE T01 r1 test=failed(r1) review=PASS")
        self.assertGreaterEqual(_inbox_count(self.orca_dir), 1)

        # 5. Test command errors without leaving a result -> stops at 测试 and does NOT collect review
        self._set_test_command("   ")
        inbox_before = _inbox_count(self.orca_dir)
        self._update_state(
            tdir,
            lambda s: s.update({
                "tests": {},
                "orca": {"runs": {"r1-review": {
                    "runner": "codex", "role": "review", "dispatch": "ctx_codex", "run": "run_1",
                    "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:01:00Z",
                }}},
            }),
        )
        res_err = self._round("review", round_num=1)
        self.assertEqual(res_err.returncode, 2, res_err.stdout + res_err.stderr)
        self.assertIn("ROUND_STOPPED T01 r1 测试：", res_err.stdout)
        self.assertEqual(_inbox_count(self.orca_dir), inbox_before)
        _assert_no_orca_check(self, self.orca_dir)

    def test_round_collect_states_polling_escalation_timeout_and_inbox_retries(self) -> None:
        tdir, _, head_sha, head_tree = self._make_task("T01", commit_change="def ok():\n    return 2\n")
        clean_test = {
            "r1": {
                "passed": True, "result": "passed", "clean": True, "clean_before": True,
                "tree": head_tree, "command_hash": self.cmd_hash, "summary": "TEST_OK",
            }
        }

        # 1. Already collected (failed) in state -> skip collect (no inbox call), cite orca.md, exit 1
        self._update_state(
            tdir,
            lambda s: s.update({
                "snapshots": [{"name": "r1", "sha": head_sha}],
                "tests": clean_test,
                "orca": {"runs": {"r1-review": {
                    "runner": "codex", "role": "review", "dispatch": "ctx_codex", "run": "run_1",
                    "head": head_sha, "tree": head_tree,
                    "started": "2026-12-01T00:01:00Z", "ended": "2026-12-01T00:02:00Z",
                    "outcome": "succeeded", "check": "CHECK_FAILED 1", "collected_ok": False,
                }}},
            }),
        )
        r_skip_fail = self._round("review", round_num=1)
        self.assertEqual(r_skip_fail.returncode, 1, r_skip_fail.stdout + r_skip_fail.stderr)
        self.assertIn("SKIP_COLLECT r1-review", r_skip_fail.stdout)
        self.assertIn("references/orca.md", r_skip_fail.stdout)
        self.assertEqual(_inbox_count(self.orca_dir), 0)

        # 2. Report exists on disk, but state has no collect result -> still collects;
        #    2x inbox failure -> question pending (resets counter!) -> 1x inbox failure -> worker_done PASS
        test_crew._write_lf(tdir / "logs" / "r1-review.md", "stale saved report\n")
        uncol_state_obj = {
            **json.loads((tdir / "state.json").read_text(encoding="utf-8")),
            "snapshots": [{"name": "r1", "sha": head_sha}],
            "tests": clean_test,
            "orca": {"runs": {"r1-review": {
                "runner": "codex", "role": "review", "dispatch": "ctx_codex", "run": "run_1",
                "head": head_sha, "tree": head_tree, "started": "2026-12-01T00:01:00Z",
            }}},
        }
        test_crew._write_lf(tdir / "state.json", json.dumps(uncol_state_obj, ensure_ascii=False, indent=2) + "\n")
        _write_transcript(self.orca_dir, "all good\nPASS")
        _write_inbox_seq(
            self.orca_dir,
            [
                (1, '{"ok":false,"error":{"code":"temp","message":"boom1"}}'),
                (1, '{"ok":false,"error":{"code":"temp","message":"boom2"}}'),
                (0, _make_inbox_json([("question", "ctx_codex", "q", "clarify")])),
                (1, '{"ok":false,"error":{"code":"temp","message":"boom3"}}'),
                (0, _make_inbox_json([("worker_done", "ctx_codex", "r1", "all good\nPASS")])),
            ],
        )
        r_poll = self._round("review", "-WaitMinutes", "0.5", "-PollSeconds", "0.05", round_num=1)
        self.assertEqual(r_poll.returncode, 0, r_poll.stdout + r_poll.stderr)
        self.assertNotIn("COLLECT_PENDING", r_poll.stdout)
        self.assertNotIn("读不了 Orca 收件箱", r_poll.stdout)
        self.assertEqual(r_poll.stdout.splitlines()[-1], "ROUND_DONE T01 r1 test=passed(r1) review=PASS")
        self.assertEqual(_inbox_count(self.orca_dir), 5)

        # 3, 4, 5, F7 & F8: 3x inbox failure (exit 2), escalation (exit 1), wait limit exceeded + rerun succeeds,
        #                    first COLLECT_FAILED (PASS + readonly fail) exits 1 immediately & matches rerun summary,
        #                    and collect other error stops at 收集 (exit 2)
        inb_seq_file = str(self.orca_dir / "inbox-seq.json")
        idx_file = str(self.orca_dir / "inbox-idx.txt")
        inbox_file = str(self.orca_dir / "inbox.json")
        st_file = str(tdir / "state.json")
        dirty_file = str(self.tool_dir / "wt" / "T01" / "stray-review-write.txt")
        uncol_json = json.dumps(uncol_state_obj)
        done_pass_json = _make_inbox_json([("worker_done", "ctx_codex", "r1", "all good\nPASS")])
        test_crew._write_lf(self.orca_dir / "inbox.json", _make_inbox_json([]))
        inb3_json = json.dumps([
            {"code": 1, "raw": '{"ok":false,"error":{"code":"temp","message":"e1"}}'},
            {"code": 1, "raw": '{"ok":false,"error":{"code":"temp","message":"e2"}}'},
            {"code": 1, "raw": '{"ok":false,"error":{"code":"temp","message":"e3"}}'},
        ])
        esc_json = json.dumps([{"code": 0, "raw": _make_inbox_json([("escalation", "ctx_codex", "blk", "help")])}])
        inbox_before = _inbox_count(self.orca_dir)
        col_bat = self._run_batch(ROUND_PS1, [
            ("inb3", {**self._round_p("review", 1, WaitMinutes=0.5, PollSeconds=0.05), "__state_file": st_file, "__state_json": uncol_json, "__unlink": idx_file, "__write_file": inb_seq_file, "__write_text": inb3_json}),
            ("esc", {**self._round_p("review", 1, WaitMinutes=0.5, PollSeconds=0.05), "__unlink": idx_file, "__write_file": inb_seq_file, "__write_text": esc_json}),
            ("wait", {**self._round_p("review", 1, WaitMinutes=0, PollSeconds=0.05), "__unlink": inb_seq_file}),
            ("wait_resume", {**self._round_p("review", 1, WaitMinutes=0.5, PollSeconds=0.05), "__write_file": inbox_file, "__write_text": done_pass_json}),
            ("col_fail_first", {**self._round_p("review", 1, WaitMinutes=0.5, PollSeconds=0.05), "__state_file": st_file, "__state_json": uncol_json, "__env": {"FAKE_ORCA_DIRTY_FILE": dirty_file}}),
            ("col_fail_rerun", {**self._round_p("review", 1, WaitMinutes=0.5, PollSeconds=0.05), "__unlink": dirty_file}),
            ("col_other_err", {**self._round_p("review", 1, WaitMinutes=0.5, PollSeconds=0.05), "__state_file": st_file, "__state_json": uncol_json, "__unlink": str(self.orca_dir / "transcript.json")}),
        ])
        self.assertEqual(col_bat["inb3"][0], 2, col_bat["inb3"][1])
        self.assertIn("连续 3 次读不了 Orca 收件箱", col_bat["inb3"][1])
        self.assertEqual(col_bat["esc"][0], 1, col_bat["esc"][1])
        self.assertIn("收到 escalation", col_bat["esc"][1])
        self.assertEqual(col_bat["wait"][0], 1, col_bat["wait"][1])
        self.assertIn("超过上限", col_bat["wait"][1])
        self.assertEqual(col_bat["wait_resume"][0], 0, col_bat["wait_resume"][1])
        self.assertEqual(col_bat["wait_resume"][1].splitlines()[-1], "ROUND_DONE T01 r1 test=passed(r1) review=PASS")
        self.assertEqual(col_bat["col_fail_first"][0], 1, col_bat["col_fail_first"][1])
        self.assertIn("COLLECT_FAILED ", col_bat["col_fail_first"][1])
        cf_first_last = col_bat["col_fail_first"][1].splitlines()[-1]
        cf_rerun_last = col_bat["col_fail_rerun"][1].splitlines()[-1]
        self.assertIn("review=COLLECT_FAILED(", cf_first_last)
        self.assertNotIn("review=PASS", cf_first_last)
        self.assertEqual(col_bat["col_fail_rerun"][0], 1, col_bat["col_fail_rerun"][1])
        self.assertIn("SKIP_COLLECT r1-review", col_bat["col_fail_rerun"][1])
        self.assertEqual(cf_first_last, cf_rerun_last)
        self.assertEqual(col_bat["col_other_err"][0], 2, col_bat["col_other_err"][1])
        self.assertIn("ROUND_STOPPED T01 r1 收集：", col_bat["col_other_err"][1])
        self.assertNotIn("ROUND_DONE", col_bat["col_other_err"][1])
        self.assertEqual(_inbox_count(self.orca_dir) - inbox_before, 8)
        _assert_no_orca_check(self, self.orca_dir)

    def _run_batch(self, script_ps1: Path, cases: list[tuple[str, dict]]) -> dict[str, tuple[int, str]]:
        # Invoke the target .ps1 via hashtable splatting inside a single pwsh process to cut startup overhead.
        # Core CLI/escaping paths still run as direct pwsh subprocesses via _round / _run_pwsh.
        payload = self.base / f"batch_{script_ps1.stem}_{time.monotonic_ns()}.json"
        driver = self.base / f"driver_{script_ps1.stem}_{time.monotonic_ns()}.ps1"
        test_crew._write_lf(payload, json.dumps([{"label": lbl, "params": params} for lbl, params in cases], ensure_ascii=False))
        test_crew._write_lf(
            driver,
            (
                "param([string]$Target, [string]$Payload)\n"
                "$ErrorActionPreference = 'Stop'\n"
                "$items = Get-Content -LiteralPath $Payload -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable\n"
                "$results = @()\n"
                "foreach ($item in $items) {\n"
                "    $p = @{}\n"
                "    foreach ($k in $item.params.Keys) { $p[$k] = $item.params[$k] }\n"
                "    if ($p.ContainsKey('__state_file') -and $p.ContainsKey('__state_json')) {\n"
                "        [IO.File]::WriteAllText([string]$p['__state_file'], [string]$p['__state_json'], [Text.UTF8Encoding]::new($false))\n"
                "        $null = $p.Remove('__state_file')\n"
                "        $null = $p.Remove('__state_json')\n"
                "    }\n"
                "    if ($p.ContainsKey('__write_file') -and $p.ContainsKey('__write_text')) {\n"
                "        [IO.File]::WriteAllText([string]$p['__write_file'], [string]$p['__write_text'], [Text.UTF8Encoding]::new($false))\n"
                "        $null = $p.Remove('__write_file')\n"
                "        $null = $p.Remove('__write_text')\n"
                "    }\n"
                "    if ($p.ContainsKey('__unlink')) {\n"
                "        if (Test-Path -LiteralPath ([string]$p['__unlink'])) { Remove-Item -LiteralPath ([string]$p['__unlink']) -Force }\n"
                "        $null = $p.Remove('__unlink')\n"
                "    }\n"
                "    $savedEnv = @{}\n"
                "    if ($p.ContainsKey('__env')) {\n"
                "        foreach ($ek in $p['__env'].Keys) {\n"
                "            $savedEnv[$ek] = [Environment]::GetEnvironmentVariable($ek, 'Process')\n"
                "            [Environment]::SetEnvironmentVariable($ek, [string]$p['__env'][$ek], 'Process')\n"
                "        }\n"
                "        $null = $p.Remove('__env')\n"
                "    }\n"
                "    $global:LASTEXITCODE = 0\n"
                "    try {\n"
                "        $lines = @(& $Target @p | ForEach-Object { \"$_\" })\n"
                "    } finally {\n"
                "        foreach ($ek in $savedEnv.Keys) {\n"
                "            [Environment]::SetEnvironmentVariable($ek, $savedEnv[$ek], 'Process')\n"
                "        }\n"
                "    }\n"
                "    $results += [ordered]@{ label = $item.label; code = [int]$LASTEXITCODE; stdout = ($lines -join \"`n\") }\n"
                "}\n"
                "$results | ConvertTo-Json -Depth 5 -Compress\n"
            ),
        )
        try:
            r = test_crew._run_pwsh(driver, ["-Target", str(script_ps1), "-Payload", str(payload)], self.base, self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            rows = json.loads(r.stdout)
            if isinstance(rows, dict):
                rows = [rows]
            return {row["label"]: (int(row["code"]), str(row["stdout"])) for row in rows}
        finally:
            payload.unlink(missing_ok=True)
            driver.unlink(missing_ok=True)

    def _round_p(self, cmd: str, round_num: int = 1, task_id: str = "T01", **kw) -> dict:
        return {"Command": cmd, "Task": task_id, "Round": round_num, "Root": str(self.tool_dir), "Orca": str(self.fake_orca), **kw}

    def test_round_task_extra_validation(self) -> None:
        tdir, _, _, _ = self._make_task("T01", commit_change="def ok():\n    return 2\n")
        extra_file = tdir / "note.md"
        test_crew._write_lf(extra_file, "file body\n")
        rel_extra = str(extra_file.relative_to(self.base))
        items_file = tdir / "items.md"
        test_crew._write_lf(items_file, "F1: do it\n")

        def base_p(tpl: str, name: str, **kw) -> dict:
            return {"Command": "prompt", "Task": "T01", "Root": str(self.tool_dir), "Template": tpl, "Name": name, **kw}

        # Direct subprocess check for missing -Extra on rereview (verifies CLI exit code & no file written)
        r_miss = test_crew._run_pwsh(
            TASK_PS1,
            ["prompt", "-Task", "T01", "-Root", str(self.tool_dir), "-Template", "rereview", "-Name", "rr-missing", "-Round", "2", "-Ids", "F1"],
            self.base,
            self.env,
        )
        self.assertEqual(r_miss.returncode, 2, r_miss.stdout + r_miss.stderr)
        self.assertIn("无补充", r_miss.stdout)
        self.assertFalse((tdir / "prompts" / "rr-missing.md").exists())

        cases = [
            ("rr-empty", base_p("rereview", "rr-empty", Round="2", Ids="F1", Extra="")),
            ("rr-spaces", base_p("rereview", "rr-spaces", Round="2", Ids="F1", Extra="   \t\n")),
            ("fp-rereview", base_p("rereview", "fp-rereview", Round="2", Ids="F1", Extra=rel_extra)),
            ("fp-review", base_p("review", "fp-review", Extra=str(extra_file))),
            ("fp-dev", base_p("dev", "fp-dev", Extra=f"{rel_extra}\n")),
            ("ok-mention", base_p("rereview", "ok-mention", Round="2", Ids="F1", Extra="F2 不修，理由见 tasks\\T01\\fix-r1-items.md")),
            ("ok-special", base_p("rereview", "ok-special", Round="2", Ids="F1", Extra="行1\n引号\"' * ? < > | $var `bt`")),
            ("ok-nonexistent", base_p("rereview", "ok-nonexistent", Round="2", Ids="F1", Extra="tasks\\T01\\nope.md")),
            ("ok-dir", base_p("rereview", "ok-dir", Round="2", Ids="F1", Extra=str(tdir))),
            ("ok-long", base_p("rereview", "ok-long", Round="2", Ids="F1", Extra="L" * 1100)),
            ("noex-dev", base_p("dev", "noex-dev")),
            ("noex-fix", base_p("fix", "noex-fix", Round="2", Items=str(items_file))),
            ("noex-review", base_p("review", "noex-review")),
        ]
        res_map = self._run_batch(TASK_PS1, cases)

        for label in ("rr-empty", "rr-spaces"):
            code, out = res_map[label]
            self.assertEqual(code, 2, (label, out))
            self.assertIn("无补充", out)
            self.assertFalse((tdir / "prompts" / f"{label}.md").exists(), label)

        for label in ("fp-rereview", "fp-review", "fp-dev"):
            code, out = res_map[label]
            self.assertEqual(code, 2, (label, out))
            self.assertIn("Get-Content -Raw -Encoding utf8", out)
            self.assertFalse((tdir / "prompts" / f"{label}.md").exists(), label)

        for label, expected_text in (
            ("ok-mention", "F2 不修，理由见 tasks\\T01\\fix-r1-items.md"),
            ("ok-special", "行1\n引号\"' * ? < > | $var `bt`"),
            ("ok-nonexistent", "tasks\\T01\\nope.md"),
            ("ok-dir", str(tdir)),
            ("ok-long", "L" * 1100),
        ):
            code, out = res_map[label]
            self.assertEqual(code, 0, (label, out))
            self.assertIn(expected_text, (tdir / "prompts" / f"{label}.md").read_text(encoding="utf-8"), label)

        for label in ("noex-dev", "noex-fix", "noex-review"):
            code, out = res_map[label]
            self.assertEqual(code, 0, (label, out))
            self.assertTrue((tdir / "prompts" / f"{label}.md").is_file(), label)


SHARED_FUNCTIONS = (
    "Resolve-Abs",
    "Get-RootException",
    "ConvertTo-UtcDateTime",
    "Get-CommitTree",
    "Get-AllRunEntries",
)


def _extract_ps_functions(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    funcs: dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = re.match(r"^function\s+([A-Za-z0-9_-]+)", lines[i])
        if not m:
            i += 1
            continue
        name = m.group(1)
        start = i
        depth = lines[i].count("{") - lines[i].count("}")
        i += 1
        while i < len(lines) and depth > 0:
            depth += lines[i].count("{") - lines[i].count("}")
            i += 1
        if depth != 0:
            raise AssertionError(f"{path.name}: unclosed function {name} starting at line {start + 1}")
        funcs[name] = "\n".join(lines[start:i])
    return funcs


class RoundStaticSyncTests(unittest.TestCase):
    def test_round_shared_functions_match_task_ps1(self) -> None:
        task_funcs = _extract_ps_functions(TASK_PS1)
        round_funcs = _extract_ps_functions(ROUND_PS1)
        for name in SHARED_FUNCTIONS:
            self.assertIn(name, task_funcs, f"task.ps1 missing shared function {name}")
            self.assertIn(name, round_funcs, f"round.ps1 missing shared function {name}")
            if task_funcs[name] != round_funcs[name]:
                diff = "".join(
                    difflib.unified_diff(
                        task_funcs[name].splitlines(True),
                        round_funcs[name].splitlines(True),
                        fromfile=f"task.ps1:{name}",
                        tofile=f"round.ps1:{name}",
                    )
                )
                self.fail(f"shared function {name} diverged:\n{diff}")


if __name__ == "__main__":
    unittest.main()
