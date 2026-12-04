"""Judge one run-delegate.ps1 run of an oil-crew task. Called by task.ps1 run; read-only.

Usage:
  python -I -X utf8 parse_run.py --log LOG --exit-file EXIT --runner agy|codex --mode write|read [--session ID] [--config CONFIG]
    LOG        captured output of run-delegate.ps1
    EXIT       file with "exit=<code> seconds=<n>" (the wrapper's own exit code)
    --session  the session id the run was asked to resume (fix rounds and targeted re-reviews)
    --config   path to oil-delegate/config.json (defaults to ./oil-delegate/config.json)

Reads pinned runner_models and runner_efforts from oil-delegate/config.json.
Prints details, then the verdict as the last line; the exit code is 0 only for RUN_OK.
  RUN_OK          completed normally with the pinned runner, mode, model and effort
  GUARD_TIMEOUT   the guard script stopped the run (exit 124 or its guard_timeout= line): stop, no retry
  LAUNCH_FAILED   no result JSON in the wrapper output: retry once only if the check shows no change
  RUN_FAILED      the CLI reported a failure: auth or quota -> stop; failed at launch with no change -> retry once
  MODEL_MISMATCH  runner, mode, model or effort differ from the pinned values: stop and ask (no silent switch)
  CHECK_BY_HAND   config/stderr/output could not be read, config has no pinned model, stderr has auth/quota/permission words,
                  a resumed run reports another session id, or a Codex review does not end with
                  PASS or NEEDS_CHANGES: coordinator decides by reading the files
For read-mode (review) runs a review_verdict=PASS|NEEDS_CHANGES line comes from the last line of output.md.
"""
import argparse
import json
import re
import sys
from pathlib import Path

RUNNER_MAP = {
    "agy": "antigravity",
    "codex": "codex",
}
KEYWORDS = re.compile(r"(unauthori[sz]ed|authenticat|login required|not logged in|sign in|quota|rate.?limit|"
                      r"insufficient|credit|billing|permission denied|access is denied|\b401\b|\b403\b|\b429\b)", re.I)
WRAPPER_LINE = re.compile(r"^(delegate_pid=|guard_timeout=|killed_leftover |not_killed )")
VERDICT_LINE = re.compile(r"(?:结论[:：]\s*)?(PASS|NEEDS_CHANGES)")
FIELDS = ("status", "exit_code", "error", "runner", "mode", "session_id", "model", "model_source",
          "effort", "effort_source", "elapsed_seconds", "started_at", "finished_at", "output_path", "stderr_path")


def finish(verdict, lines):
    for ln in lines:
        print(ln)
    print(verdict)
    return 0 if verdict == "RUN_OK" else 1


def load_pinned(config_path: Path, runner_cli: str):
    canonical = RUNNER_MAP[runner_cli]
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"cannot read oil-delegate config {config_path}: {exc}"
    if not isinstance(cfg, dict):
        return None, f"oil-delegate config {config_path} must be a JSON object"
    models = cfg.get("runner_models")
    if not isinstance(models, dict):
        return None, f"oil-delegate config {config_path} is missing runner_models object"
    efforts = cfg.get("runner_efforts")
    if efforts is None:
        efforts = {}
    elif not isinstance(efforts, dict):
        return None, f"oil-delegate config {config_path} has invalid runner_efforts object"
    pinned_model = models.get(canonical)
    if not isinstance(pinned_model, str) or not pinned_model.strip():
        return None, f"no pinned model for {canonical!r} in {config_path}"
    raw_effort = efforts.get(canonical)
    if raw_effort is None or (isinstance(raw_effort, str) and not raw_effort.strip()):
        pinned_effort = None
    elif isinstance(raw_effort, str):
        pinned_effort = raw_effort
    else:
        return None, f"invalid pinned effort for {canonical!r} in {config_path}: {raw_effort!r}"
    return {"runner": canonical, "model": pinned_model, "effort": pinned_effort}, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--exit-file", required=True)
    ap.add_argument("--runner", required=True, choices=sorted(RUNNER_MAP))
    ap.add_argument("--mode", required=True, choices=["write", "read"])
    ap.add_argument("--session", default="")
    ap.add_argument("--config", default="")
    a = ap.parse_args()
    out = []

    config_path = Path(a.config) if a.config else (Path.cwd() / "oil-delegate" / "config.json")
    pinned, cfg_err = load_pinned(config_path, a.runner)
    if cfg_err:
        return finish("CHECK_BY_HAND", [cfg_err])

    try:
        log = Path(a.log).read_text(encoding="utf-8", errors="replace").splitlines()
        exit_text = Path(a.exit_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        return finish("CHECK_BY_HAND", [f"cannot read the log or exit file: {exc}"])
    m = re.match(r"exit=(-?\d+) seconds=(\d+)", exit_text)
    if not m:
        return finish("CHECK_BY_HAND", [f"unexpected exit file content: {exit_text!r}"])
    wrapper_exit = int(m.group(1))
    out.append(f"wrapper_exit={wrapper_exit} wall_seconds={m.group(2)}")
    wrapper = [ln for ln in log if WRAPPER_LINE.match(ln)]
    out += ["wrapper: " + ln for ln in wrapper]
    if wrapper_exit == 124 or any(ln.startswith("guard_timeout=") for ln in wrapper):
        return finish("GUARD_TIMEOUT", out)

    # delegate.py prints its result JSON starting at column 0; text inside the JSON never starts a line.
    start = next((i for i, ln in enumerate(log) if ln.startswith("{")), None)
    if start is None:
        return finish("LAUNCH_FAILED", out + ["no result JSON in the wrapper output; log tail:"] +
                      ["  " + ln[:300] for ln in log[-15:]])
    try:
        printed, _ = json.JSONDecoder().raw_decode("\n".join(log[start:]))
        result_path = Path(printed["result_path"])
        res = json.loads(result_path.read_text(encoding="utf-8"))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return finish("CHECK_BY_HAND", out + [f"cannot read the run's result.json: {exc}"])
    out.append(f"run_dir={result_path.parent}")
    out += [f"{k}={res.get(k)}" for k in FIELDS]

    failed = (wrapper_exit != 0 or res.get("status") != "completed" or res.get("exit_code") != 0
              or bool(res.get("error")))
    mismatch = []
    if res.get("runner") != pinned["runner"]:
        mismatch.append(f"runner is {res.get('runner')!r}, pinned {pinned['runner']!r}")
    if res.get("mode") != a.mode:
        mismatch.append(f"mode is {res.get('mode')!r}, expected {a.mode!r}")
    if res.get("model") != pinned["model"]:
        mismatch.append(f"model is {res.get('model')!r}, pinned {pinned['model']!r}")
    if pinned["effort"] is not None and res.get("effort") != pinned["effort"]:
        mismatch.append(f"effort is {res.get('effort')!r}, pinned {pinned['effort']!r}")
    by_hand = []
    if a.session and res.get("session_id") != a.session:
        by_hand.append(f"resumed run reports session {res.get('session_id')!r}, asked to resume {a.session!r}")

    try:
        stderr = Path(res["stderr_path"]).read_text(encoding="utf-8", errors="replace").splitlines()
        hits = [ln for ln in stderr if KEYWORDS.search(ln)]
        out.append(f"stderr_lines={len(stderr)} keyword_hits={len(hits)} (keywords can be false alarms)")
        out += ["  HIT " + ln[:300] for ln in hits[:10]]
        out.append("stderr tail:")
        out += ["  " + ln[:300] for ln in stderr[-15:]]
        if hits:
            by_hand.append("stderr mentions auth, quota or permission: read it before going on")
    except (KeyError, TypeError, OSError) as exc:
        by_hand.append(f"cannot read stderr: {exc}")
    try:
        text = Path(res["output_path"]).read_text(encoding="utf-8", errors="replace")
        lines = [ln.strip().strip("*`").strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            by_hand.append("output.md is empty")
        elif a.mode == "read":
            # 只读运行就是审查或挑刺，不论哪个执行器，最后一行都要是结论
            vm = VERDICT_LINE.fullmatch(lines[-1])
            if vm:
                out.append(f"review_verdict={vm.group(1)}")
            else:
                by_hand.append(f"the review output does not end with PASS or NEEDS_CHANGES: {lines[-1][:80]!r}")
    except (KeyError, TypeError, OSError) as exc:
        by_hand.append(f"cannot read output.md: {exc}")

    if failed:
        hint = []
        if "is not recognized as a known model" in str(res.get("error") or ""):
            hint.append("hint: agy did not get its model list at startup (slow network); nothing ran, retry once")
        return finish("RUN_FAILED", out + mismatch + by_hand + hint)
    if mismatch:
        return finish("MODEL_MISMATCH", out + mismatch + by_hand)
    if by_hand:
        return finish("CHECK_BY_HAND", out + by_hand)
    return finish("RUN_OK", out)


if __name__ == "__main__":
    sys.exit(main())
