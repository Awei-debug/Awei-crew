# 用 Orca 派发开发和审查

Orca 是默认的派发路径。流程、门禁、分诊、git 按 `workflow.md` 和 `triage.md` 执行，`task.ps1` 用 `dispatch` 和 `collect` 代替 `run`。Orca 接入实测记录在知识库的 `knowledge/tooling/agent-cli-facts.md`：Orca 或执行器的表现和本文对不上时先读它；仍对不上，在批次 `status.md` 记一条沉淀候选。

## 前提

- 主控是 Orca 里开的 Claude Code：Orca 靠这个唤醒主控。在 Orca 外的会话里能不能用 `check --wait` 代替【待核验】。主控会话开在这批任务的工具目录或仓库里：开在别的项目里，会把那个项目的规则也加载进上下文。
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

## `dispatch` 和 `collect`

`run` 一条命令做完的事，在 Orca 下拆成两条，中间隔着一次唤醒：

1. **派发：** `task.ps1 dispatch -Runner agy|codex [-Role dev|review] -Name <名>`。模型和强度取 `-Model` / `-Effort`，没传用 `oil-delegate\config.json` 的固定值。报 `PROMPT_STALE`（提示词里没有当前 `HEAD` 完整提交号）时，不要往旧提示词里补提交号，先看 `state.json` 里最近一次审查记录的 `head`：和当前 `HEAD` 不同，或者还没有审查记录，就用 `prompt` 重新生成；相同就用原提示词重派（重新生成会丢掉原来的比较基线）。手写的续接短提示词漏了提交号的，重写时补全，比较范围照抄原提示词。报 `DISPATCH_FAILED` 不要换名字重试，按回执 `logs\<名>.dispatch.json` 里的 Orca 提示处理。
2. **结束本轮**，等 Orca 唤醒，不轮询。审查与 `test` 同时跑时，两边都结束前不改工作树（`workflow.md`「任务」）。
3. **收到 `worker_done`：** 开发跑 `task.ps1 collect -Name <名>`；审查由后台 `round.ps1 review` 收集（单用 `task.ps1` 时等 `test` 也结束再跑 `collect`）。它选好报告存进 `logs\<名>.md` 并自动 `check`（审查用只读模式），异常时打印结论：`REVIEW_VERDICT_CONFLICT` 按下面「审查结论冲突的恢复」；`REVIEW_VERDICT_MISSING` 时 agy 从终端翻（见下），codex 按「取报告」从会话日志取；打印了 transcript 被截断的 `NOTE`、而存下的只是摘要时，也按「取报告」取全文。通过后，开发照 `workflow.md` 按需同步 `AGENTS.md` 并把 `round.ps1 review` 放后台；审查照 `workflow.md` 分诊与收口。
   - **审查结论冲突的恢复：** 两条路：
     1. 续接同一审查会话：写一份短提示词（须包含当前 `HEAD` 完整提交号），要求它重交完整报告、最后一行写结论；运行 `task.ps1 dispatch -Runner <审查执行器> -Role review -Name <新名> -PromptFile <文件> -Resume`，再 `task.ps1 collect -Name <新名>`（续接会生成新的 dispatch id，不能沿用旧名字重收集）。
     2. 在同一快照上用原提示词另派一次审查：`task.ps1 dispatch -Runner <审查执行器> -Role review -Name <新名> -PromptFile <原提示词>`，规矩见 `workflow.md`「并行时的规矩」。原提示词是 `rereview` 时它依赖续接，用第 1 条；要开新会话按 `triage.md` 的「复审要开新会话」。
     - 同名重跑 `collect -Name <原名>` 只适合 `worker_done` 没变、只是 `transcript` 当时还在变的情形。
   - agy 只交了摘要、`collect` 报 `REVIEW_VERDICT_MISSING` 时，用 `ORCA terminal read --terminal <句柄> --cursor <oldestCursor> --limit 2000` 从终端翻出完整报告（agy 改成 structured 模式后这条还能不能用【待核验】）。
   - 报 `source_changed`（读 transcript 时它正好在变）：`collect` 已自动重读过一次，再跑一次 `collect` 即可。
4. **收到 `escalation`**（没交 `worker_done` 就停了，`collect` 会打印 `COLLECT_PENDING`）：按 Orca 指南看 `worker-show`，不自行重试，报告用户。Orca 没有 delegate 那样的运行超时。
5. **worker 提问：** 能从任务卡答的直接答，否则问用户。

核对实际用的模型：agy 看 `~\.gemini\antigravity-cli\brain\<会话>\.system_generated\logs\transcript.jsonl` 里的 `"model"` 字段（文件内容里出现的模型名不算），codex 看会话日志（`~\.codex\sessions\`，见「取报告」）。agy 的命令行不带模型，续接的回执里也不带。

## 续接

- 返修、复审加 `-Resume`。脚本核对来源记录的角色、模型和强度，缺记录或对不上报 `RESUME_REFUSED`：由主控决定是否去掉续接参数开新会话；只有模型不一致时，可按提示用 `-Model` 沿用来源模型。
- worker 已结束、终端已释放也能续接，会话是接上的；新的 dispatch id 由脚本记下，下一轮就用它。
- 首审开新的审查 worker（不加 `-Resume`），不复用开发的。
- 跨卡开发续接用 `dispatch -ResumeFrom <上一张卡>`，按同样规则核对来源。脚本自动在原提示词前加工作树说明（先进新工作树、不再改旧工作树、行号可能漂移），发出的正文存 `logs\<名>.sent.md`。Orca 回执的工作区仍可能显示上一张卡的路径。
- `collect` 核对开发报告开头的 Git 根目录，并检查仍存在的旧工作树有没有改动；跨卡报告缺 Git 根目录时只打印提示。结论见 `tools.md`。
- **主控上下文压缩或换了会话后，** 派发会被拒（`consumer_fenced`），因为新会话没绑定 Run（`run-current` 为空就是没绑）：先 `ORCA orchestration run-use --id <run>`（run 号在之前的回执里），再用 `request-show --request <回执里的请求 id>` 确认被拒的那次没生效，把失败的回执改名留下（`dispatch` 不让同名回执重来），重新派。完整步骤见 `workflow.md` 的「恢复」。

### 找回别的会话开的 Agent

换了主控会话，或者要用用户自己开的会话（比如做原型的设计会话），按 dispatch 续派会被拒（`forbidden: Dispatch … does not belong to this caller or Run`）：dispatch 只对派它的那个 run 开放。改按 Orca 会话 ID 找：

- **找：** 用户在标签页上 Copy Orca Session ID 给你，或者 `ORCA agent list --json` 按 `title` 找。`ORCA agent show <id> --json` 看它在哪个工作区、什么状态。
- **发：** 聊天会话用 `ORCA agent send orca_session_id:<id> "<消息>" --json`。消息只能写在命令行里，长任务说明写成文件，消息里给路径让它读。终端 agent 不能 `agent send`，用 `orchestration send --to <终端句柄>`。
- **等：** `ORCA agent wait <requestId> --timeout 600 --json`，一次最多 600 秒；`timed_out` 就再等，放后台循环。`done` 且 `outcome: success` 才算答完。
- **取：** `ORCA agent read <id> --json`，取 `result.entries` 里最后一条 `kind: message`、`role: assistant` 的 `text`，存进任务目录。提示词里要求它「最后一条回复写完整报告」。
- 不经 `task.ps1`、不写 `state.json`；自己核对工作树的 `git status`。消息来自主控不是用户，它可能回头找用户确认，要先告诉用户。

## 只读并行

开发和合并照旧一张接一张。只读的事可以同时派几个 worker，前提是：
- 都看同一个稳定的快照；
- 审查员满足独立性；
- 跑完核对工作树没被改（`task.ps1` 派的看 `check -ReadOnly`，其余看 `git status`），改了就退回快照、这一轮作废；
- 全部收齐再改文件，几份报告由主控合成一份，统一分诊。

派给本卡开发执行器的专项自检不经 `task.ps1`：`state.json` 按执行器记会话，会覆盖它的开发会话，返修就续接错了。直接 `worker-start` 派到同一个工作树，提示词用审查模板填好、写明【只读】，它算自检，不算审查门禁。

## 卡流程外的 worker

技术分析、方案挑刺、架构审查、设计原型这类不经 `task.ps1` 的 worker：
- 直接 `ORCA orchestration worker-start`，不写 `state.json`；提示词和报告都存进对应的任务或里程碑目录。`--agent` 写 `antigravity`（agy）或 `codex`；agy 的推理强度写在模型 ID 里（如 `--model gemini-4-neon-xhigh`），不另传 `--effort`，传了会被拒。
- **取报告：** 完整报告在 `worker_done` 正文里：`ORCA orchestration inbox --run <run> --full --json`，按 `sequence` 取这个 dispatch 的最后一条 `worker_done`（run 号在 `worker-start` 的回执里）。codex 的正文只是摘要时，去 `~\.codex\sessions\<年>\<月>\<日>\rollout-*.jsonl` 取 `task_complete` 的 `last_agent_message`（比 `worker_done` 晚几十秒写入）。存好后 `ORCA orchestration worker-release --dispatch <dispatch>`；还要续接复审的，等复审完再释放。
- 跑完看一眼 `git status`，确认仓库没被改。

## 只读审查

Orca 没有沙箱参数，codex 对受信任的工作树（见「前提」）默认可写，所以审查 worker 一律当作能写文件：只读靠模板里的【只读】要求，审查后用 `check -ReadOnly` 兜底；改了就退回快照，这一轮作废。

## 显示

过程在 Orca 里看。用户只看，不往 worker 里打字。
