# 用 Orca 派发开发和审查

用户要求用 Orca 派活时读。流程、门禁、分诊、git 一律照 `workflow.md` 和 `triage.md`；Orca 只替换 `task.ps1 run` 这一步，脚本不改。

## 前提

- 主控是 Orca 里开的 Claude Code：Orca 靠这个唤醒主控。在 Orca 外的会话里能不能用 `check --wait` 代替【待核验】。
- 按 `orchestration` 技能解析出 Orca 命令（下文写作 `ORCA`），读一次 `ORCA skills get orchestration`。
- 注入：worker 前面的 Task/Dispatch 前言、主控加载的 Orca 指南，都由 Orca 负责；Oil 不另加提示词。

## 和 Orca 指南不同的约定（以这里为准）

- **工作树由 `task.ps1 start` 建。** worker 用 `--worktree path:<工作树>`，不用 `new-child`、`new-top-level`。
- **一张接一张做卡。** 不用 `run-create`、`task-create`、`--deps`；下一步由主控读完结果再派。Orca 的 completed 只说明跑完了，不代表通过。
- **提示词照旧由 `task.ps1 prompt` 生成**，用 `--spec-file` 传，不另写。

## 替换 `run`

1. **派发前**自己核对两条（`run` 原本替你查）：工作树没有未提交的改动；HEAD 是 `state.json` 里最近的快照。
2. **派发：**
   ```
   ORCA orchestration worker-start --environment local --spec-file <提示词的绝对路径> --worktree path:<工作树> --agent <antigravity|codex> --task-title <任务号>-<名>
   ```
   开发用 `antigravity`（是不是本机的 agy【待核验】），审查用 `codex`。把 dispatch id 写进 `tasks\<任务号>\logs\<名>.dispatch`。
3. **结束本轮**，等 Orca 唤醒，不轮询。
4. **收到 `worker_done`：** 报告原文存进 `tasks\<任务号>\logs\<名>.md`，不由主控转抄（用哪条命令存【待核验】）。审查看最后一行 `PASS` 或 `NEEDS_CHANGES`。
5. **检查：** 开发后 `task.ps1 check -Name <名>`；审查后 `task.ps1 check -Name <名> -ReadOnly`。之后照 `workflow.md` 测试、快照、分诊。
6. **收到 `escalation`**（没交 `worker_done` 就停了）：按 Orca 指南看 `worker-show`，不自行重试，报告用户。Orca 没有 delegate 那样的运行超时。
7. **worker 提问：** 能从任务卡答的直接答，否则问用户。

## 续接

- 返修、复审接上一轮的 worker：`ORCA orchestration send --to dispatch:<上一轮的 id> --subject <任务号>-<名> --body-file <提示词>`，相当于 `run -Resume`（已结束的 worker 收到后是不是接着原会话【待核验】）。
- 首审开新的 codex worker，不复用开发的。

## 只读审查

Orca 没有沙箱参数，codex worker 按用户自己的设置运行。只读靠模板里的【只读】要求，审查后用 `check -ReadOnly` 兜底；改了就退回快照，这一轮作废。

## 显示

过程在 Orca 里看。用户只看，不往 worker 里打字。
