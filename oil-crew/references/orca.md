# 用 Orca 派发开发和审查

用户要求用 Orca 派活时读。流程、门禁、分诊、git 一律照 `workflow.md` 和 `triage.md`；Orca 只替换 `task.ps1 run` 这一步，换成 `dispatch` 和 `collect`。下面的行为在 T08 试跑中核对过（2026-12-04，Orca 1.4.288）。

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

- **工作树由 `task.ps1 start` 建。** `dispatch` 用 `--worktree path:<工作树>` 指过去，不用 `new-child`、`new-top-level`。
- **一张接一张做卡。** 不用 `run-create`、`task-create`、`--deps`；下一步由主控读完结果再派。Orca 的 completed 只说明跑完了，不代表通过。只读的分析和审查可以有限并行，见下面的「只读并行」。
- **提示词照旧由 `task.ps1 prompt` 生成**，`dispatch` 用 `--spec-file` 传，不另写。

## 替换 `run`：`dispatch` 和 `collect`

`run` 一条命令做完的事，在 Orca 下拆成两条，中间隔着一次唤醒：

1. **派发：** `task.ps1 dispatch -Runner agy|codex [-Role dev|review] -Name <名>`。它先查 HEAD 在最近的快照上、工作树没有未提交的改动，再调 `ORCA orchestration worker-start`（agy 用 agent `antigravity`，codex 用 `codex`；角色默认 agy=dev、codex=review，`-Role` 可互换），并把 `oil-delegate\config.json` 固定的模型和推理强度作为 `--model`、`--effort` 传给 Orca。dispatch id 和角色记进 `state.json`，回执存 `logs\<名>.dispatch.json`。`DISPATCH_FAILED` 时不要换个名字重试，按回执里 Orca 的提示处理。
2. **结束本轮**，等 Orca 唤醒，不轮询。
3. **收到 `worker_done`：** `task.ps1 collect -Name <名>`。它把报告原文存进 `logs\<名>.md`，开发取 `worker_done` 正文，审查取 transcript 里最后一段 assistant 文本（codex 的 `worker_done` 只是摘要）。agy 没有 transcript，只能取 `worker_done` 正文：2026-12-04 agy 只交了摘要，`collect` 报 `REVIEW_VERDICT_MISSING`，完整报告只能用 `ORCA terminal read --terminal <句柄> --cursor <oldestCursor> --limit 2000` 从终端翻出来。所以两个审查模板都要求 `worker_done` 正文写完整报告。codex 续接的会话里常反过来：完整报告写进 `worker_done`，交付后再补一句短话，收集时这句话可能还没写完；所以 codex 两者取长的（2026-12-07 Campus Map Lab B3-F2 修，此前 B3-F1 r2-fix 只存下了卡名）。审查读最后一行的 `PASS` 或 `NEEDS_CHANGES`；然后自动 `check`，审查用只读模式。之后照 `workflow.md` 测试、快照、分诊。
4. **收到 `escalation`**（没交 `worker_done` 就停了，`collect` 会打印 `COLLECT_PENDING`）：按 Orca 指南看 `worker-show`，不自行重试，报告用户。Orca 没有 delegate 那样的运行超时。
5. **worker 提问：** 能从任务卡答的直接答，否则问用户。

两个执行器在 Orca 里的样子：agy 是本机的 `%LOCALAPPDATA%\agy\bin\agy.EXE`，以交互界面启动，带 `--dangerously-skip-permissions`，没有 transcript；codex 以 structured 模式启动 npm 版的 `codex app-server`。T08 试跑时模型和推理强度按用户自己的 CLI 配置；2026-12-04 起 `dispatch` 显式传 `--model`、`--effort`，Orca 照用（2026-12-04 核对：agy 进程命令行带 `--model gemini-4-neon-xhigh`，不是默认的 Hydrogen；codex 会话日志记的是配置里的模型和强度）。

## 续接

- 返修、复审加 `-Resume`：`dispatch` 对同一执行器上一次的 dispatch 用 `ORCA orchestration send`，相当于 `run -Resume`。
- 已结束的 worker 收到后，Orca 给一个新的 dispatch id（`follow_up`），`dispatch` 会记下它，下一轮续接就用它。会话是接上的：agy 带 `--conversation <第一轮的会话 id>` 重启，codex 用回同一个终端，transcript 里能看到上一轮。终端已被 Orca 释放（worker 退出）后也一样：2026-12-04 Campus Map Lab B0-1 返修时，codex 没有新建会话文件，返修提示词追加进第一轮的 `~\.codex\sessions\...\rollout-*.jsonl`。
- 首审开新的审查 worker（不加 `-Resume`），不复用开发的。
- 同一里程碑的后续卡，开发续接上一张卡的会话：`dispatch -ResumeFrom <上一张卡>`，从那张卡的 `state.json` 取同一执行器最后的 dispatch id（含它返修时的 follow_up）。审查不用它：每张卡首审开新会话。
- **主控上下文压缩或换了会话后，** 派发会被拒（`consumer_fenced: worker-start needs the coordinator bound to the Run`）：新会话没绑定 Run。用 `ORCA orchestration run-use --id <run>` 重新绑定（run 号在之前的回执里，`run-current` 为空就是没绑），再用 `request-show --request <回执里的请求 id>` 确认被拒的那次没有生效。`dispatch` 不让同名回执重来，把失败的回执改名留下再重派（2026-12-07 Campus Map Lab B3-F3 r2-fix 实测）。
- 续接的 worker 起初停在上一张卡的工作树里，但能改新工作树里的文件（2026-12-05 Campus Map Lab B1-2、B1-3 实测：codex 续接后改动都落在新工作树，旧工作树无改动）。提示词里写明新工作树的绝对路径、让它先 cd 过去；`collect` 后顺手看一眼旧工作树的 `git status`。

### 找回别的会话开的 Agent

换了主控会话，或者要用用户自己开的会话（比如做原型的设计会话），按 dispatch 续派会被拒（`forbidden: Dispatch … does not belong to this caller or Run`）：dispatch 只对派它的那个 run 开放。改按 Orca 会话 ID 找（2026-12-07 Campus Map Lab B3-F2 视觉审查实测）：

- **找：** 用户在标签页上 Copy Orca Session ID 给你，或者 `ORCA agent list --json` 按 `title` 找。`ORCA agent show <id> --json` 看它在哪个工作区、什么状态。
- **发：** 聊天会话用 `ORCA agent send orca_session_id:<id> "<消息>" --json`。消息只能写在命令行里，长任务说明写成文件，消息里给路径让它读。终端 agent 不能 `agent send`，用 `orchestration send --to <终端句柄>`。
- **等：** `ORCA agent wait <requestId> --timeout 600 --json`，一次最多 600 秒；`timed_out` 就再等，放后台循环。`done` 且 `outcome: success` 才算答完。
- **取：** `ORCA agent read <id> --json`，取 `result.entries` 里最后一条 `kind: message`、`role: assistant` 的 `text`，存进任务目录。提示词里要求它「最后一条回复写完整报告」。
- 不经 `task.ps1`、不写 `state.json`；自己核对工作树的 `git status`。消息来自主控不是用户，它可能回头找用户确认，要先告诉用户。

## 只读并行

开发和合并照旧一张接一张。只读的事可以同时派几个 worker，前提是都看同一个稳定的快照：

- **可以并行：**
  - 卡流程以外的只读分析，比如疑难问题让两家各查一遍。不经 `task.ps1`，直接 `worker-start`，不写 `state.json`；跑完看一眼 `git status`。
    - 没有 `collect`，报告要自己取出来存进任务目录，比如 `arch-review-report.md`。
    - agy 的完整报告就是 `worker_done` 的正文：用 `orca orchestration inbox --run <run> --full --json` 读，按 `sequence` 取这个 dispatch 的最后一条 `worker_done`。run 号在 `worker-start` 的回执里。
    - codex 的 `worker_done` 只是摘要，完整报告在 transcript 里，取法照 `task.ps1` 的 `collect`。
    - 存好后 `worker-release`。
  - 里程碑架构审查分范围时，两家同时审（`workflow.md`）。
- **同一张卡：** 独立审查照常 `task.ps1 dispatch`。要同时做专项检查（比如界面观感），派给不同的执行器；派给这张卡的开发执行器时，它算自检，不算审查门禁，而且不能走 `task.ps1`：`state.json` 按执行器记会话（`tools.md`），会覆盖它的开发会话，返修就续接错了。所以自检直接用 `worker-start` 派到同一个工作树，不写 `state.json`，提示词用审查模板填好、写明【只读】。等两个都结束再 `collect` 独立审查，以它的 `check -ReadOnly` 为准，有改动就退回快照、这一轮作废。
- **收齐再动手：** 每个 worker 都 `collect` 完，主控才改文件（`workflow.md` 的「先 `collect` 再动手」）。几份报告由主控合成一份，统一分诊。

## 只读审查

Orca 没有沙箱参数，codex worker 按用户自己的设置运行。工作树被标成受信任（见「前提」），codex 对受信任项目默认可以写工作区，所以要当作能写文件（推断，试跑中审查员没写过）。只读靠模板里的【只读】要求，审查后用 `check -ReadOnly` 兜底；改了就退回快照，这一轮作废。

## 显示

过程在 Orca 里看。用户只看，不往 worker 里打字。
