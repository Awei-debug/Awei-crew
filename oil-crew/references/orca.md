# 用 Orca 派发开发和审查

用户要求用 Orca 派活时读。流程、门禁、分诊、git 一律照 `workflow.md` 和 `triage.md`；Orca 只替换 `task.ps1 run` 这一步，脚本不改。下面的命令在 T08 试跑中跑通（2026-12-04，Orca 1.4.288）。

## 前提

- 主控是 Orca 里开的 Claude Code：Orca 靠这个唤醒主控。在 Orca 外的会话里能不能用 `check --wait` 代替【待核验】。
- 按 `orchestration` 技能解析出 Orca 命令（下文写作 `ORCA`），读一次 `ORCA skills get orchestration`。
- 注入：worker 前面的 Task/Dispatch 前言、主控加载的 Orca 指南，都由 Orca 负责；Oil 不另加提示词。
- **仓库要先在 Orca 登记**，否则 `task.ps1 start` 建的工作树选不到（`selector_not_found`）。每个仓库做一次，要用户同意：
  ```
  ORCA repo add --path <仓库>
  ORCA repo set --repo id:<回执里的 id> --external-worktree-visibility show
  ```
  之后 `ORCA worktree ps` 能列出工作树。CLI 只能 `repo hide`，要删掉登记得在 Orca 界面里操作。
- Orca 会把每个派过活的工作树标成受信任：写进 `~\.codex\config.toml`（`trust_level = "trusted"`）和 agy 的 `~\.gemini\antigravity-cli\settings.json`，记录在 `%APPDATA%\orca\*-trust-created.json`。清理工作树时这些条目不会自动删除。

## 和 Orca 指南不同的约定（以这里为准）

- **工作树由 `task.ps1 start` 建。** worker 用 `--worktree path:<工作树>`，路径写正斜杠（`path:D:/项目/wt/T08`），不用 `new-child`、`new-top-level`。
- **一张接一张做卡。** 不用 `run-create`、`task-create`、`--deps`；下一步由主控读完结果再派。Orca 的 completed 只说明跑完了，不代表通过。
- **提示词照旧由 `task.ps1 prompt` 生成**，用 `--spec-file` 传，不另写。

## 替换 `run`

1. **派发前**自己核对两条（`run` 原本替你查）：工作树没有未提交的改动；HEAD 是 `state.json` 里最近的快照。
2. **派发：**
   ```
   ORCA orchestration worker-start --environment local --spec-file <提示词的绝对路径> --worktree path:<工作树> --agent <antigravity|codex> --task-title <任务号>-<名> --json
   ```
   开发用 `antigravity`，它就是本机的 agy（`%LOCALAPPDATA%\agy\bin\agy.EXE`），以交互界面启动，带 `--dangerously-skip-permissions`。审查用 `codex`，以 structured 模式启动 npm 版的 `codex app-server`，模型和推理强度按用户自己的 codex 配置。把回执里的 `dispatchId` 写进 `tasks\<任务号>\logs\<名>.dispatch`。
3. **结束本轮**，等 Orca 唤醒，不轮询。
4. **收到 `worker_done`：** 报告原文存进 `tasks\<任务号>\logs\<名>.md`，用命令直接写文件，不由主控转抄：
   - 开发（agy）：报告就是 `worker_done` 的正文。`--full` 里的 `payload` 是字符串，要再解析一次：
     ```
     $m = (ORCA orchestration inbox --run <run_id> --full --json | ConvertFrom-Json).result.messages | Where-Object { $_.type -eq 'worker_done' -and ($_.payload | ConvertFrom-Json).dispatchId -eq '<id>' } | Select-Object -Last 1
     Set-Content -Encoding utf8NoBOM <文件> "Subject: $($m.subject)`n`n$($m.body)"
     ```
   - 审查（codex）：`worker_done` 正文只是摘要，没有合并前三问和逐条证据。完整报告是 transcript 里最后一段 assistant 文本：
     ```
     $t = (ORCA orchestration worker-read --dispatch <id> --source transcript --limit 200 --json | ConvertFrom-Json).result.transcript
     ($t.messages | Where-Object role -eq 'assistant' | ForEach-Object { $_.blocks | Where-Object type -eq 'text' } | Select-Object -Last 1).text | Set-Content -Encoding utf8NoBOM <文件>
     ```
     agy 没有 transcript（`provider_unsupported`，只有终端输出），所以开发报告只能用上一种办法存。
   
   审查看存下来的报告最后一行，是 `PASS` 还是 `NEEDS_CHANGES`。
5. **检查：** 开发后 `task.ps1 check -Name <名>`；审查后 `task.ps1 check -Name <名> -ReadOnly`。之后照 `workflow.md` 测试、快照、分诊。
6. **收到 `escalation`**（没交 `worker_done` 就停了）：按 Orca 指南看 `worker-show`，不自行重试，报告用户。Orca 没有 delegate 那样的运行超时。
7. **worker 提问：** 能从任务卡答的直接答，否则问用户。

## 续接

- 返修、复审接上一轮的 worker：`ORCA orchestration send --to dispatch:<上一轮的 id> --subject <任务号>-<名> --body-file <提示词> --json`，相当于 `run -Resume`。
- 已结束的 worker 收到后，回执是 `delivery: follow_up`，带一个新的 `dispatchId`，写进这一轮的 `.dispatch`，读报告用它。会话是接上的：
  - agy 重新启动时带 `--conversation <第一轮的会话 id>`，写进同一个会话库；
  - codex 用回同一个 structured 终端，transcript 里能看到上一轮的内容。
- 首审开新的 codex worker，不复用开发的。

## 只读审查

Orca 没有沙箱参数，codex worker 按用户自己的设置运行。工作树被标成受信任（见「前提」），codex 对受信任项目默认可以写工作区，所以要当作能写文件（推断，试跑中审查员没写过）。只读靠模板里的【只读】要求，审查后用 `check -ReadOnly` 兜底；改了就退回快照，这一轮作废。

## 显示

过程在 Orca 里看。用户只看，不往 worker 里打字。
