# 在新项目里初始化

## 布局

**工具目录**和仓库分开放（例：仓库 `E:\MiniGIS_Repo`，工具目录 `E:\MiniGIS_agent`）。工作树放在仓库外面，所以仓库目录始终干净，几个工作树也能同时测试。

| 工具目录里 | 内容 |
|---|---|
| `crew.json` | 仓库路径、主分支、Python 路径、测试命令、规则说明、测试识别规则；可选的 `models`（`dispatch -Model` 能用的模型登记） |
| `tasks\<任务号>\` | 一个任务的全部过程文件，见下 |
| `wt\<任务号>\` | 这个任务的 git 工作树 |
| `oil-delegate\` | oil-delegate 的 `config.json`（固定执行器、角色、模型和推理强度）和运行记录 `runs\` |

脚本和模板留在技能目录里（审查标准和 `arch-review` 在 oil-code-review，`critique` 在 oil-plan，其余在本技能），不复制进工具目录：技能升级，所有项目跟着升级。

| 一个任务的目录 | 内容 |
|---|---|
| `card.md` | 任务卡 |
| `state.json` | 基线、当前 HEAD、每轮的快照、每次派发的记录（执行器、角色、模型、强度、dispatch id、run、开始时间，`collect` 与 `accept` 后的结果）、每次测试的结果、压缩后的提交 |
| `prompts\` | 每次运行的提示词，如 `r1-dev.md`、`r1-review.md`、`r2-fix.md`、`r2-rereview.md` |
| `logs\`、`checks\` | 运行输出、Agent 报告原文、派发回执和检查明细 |
| `fix-r<N>-items.md` | 分诊清单（交开发返修，或作为 `accept` 指向的分诊文件） |
| `squash-msg.txt` | 压缩提交的说明 |

一批的计划和 `status.md` 放在批次目录（如 `tasks\<批次>\`），各卡不单写报告。

**仓库里：**
- `AGENTS.md`：唯一的项目规则源，写法见下。
- `CLAUDE.md`：只有一行 `@AGENTS.md`。
- Codex 会自动读 `AGENTS.md`；不会自动读的 Agent，开发模板第一段已经指过去。
- 每个工作树都从 master 拉出来，所以都带着最新的 `AGENTS.md`。

## init 做什么

1. 问清仓库路径、工具目录、测试命令、规则说明；先运行 `pwsh -NoProfile -File <oil-crew>\scripts\init.ps1 -Root <工具目录> -Repo <仓库> ... -DryRun` 列出要建的目录和要写的文件，用户确认后去掉 `-DryRun` 执行。已有的文件不覆盖，重复运行只补缺的。
2. `init.ps1` 会建工具目录、`tasks\`、`wt\`、`oil-delegate\`，写入 `crew.json` 和 `oil-delegate\config.json`，**不修改仓库里的 `AGENTS.md`**。
3. 核对 `init.ps1` 打印的前提检查结果（**只检查，不安装**）：pwsh 7、Python 3.10+、git、仓库是 git 仓库、`~/.claude/skills/oil-delegate`、`~/.claude/skills/oil-code-review`（`prompt` 要读它的 `references\standard.md`）、`agy` 和 `codex` 能否找到。
4. 主控按下面「`AGENTS.md` 写什么」在仓库的 `AGENTS.md` 里补充一节「多 Agent 任务」（写明本项目用 oil-crew，以及本项目和通用流程不同的地方）。
5. 先确认测试不改已跟踪的文件（`task.ps1 test` 每次结束都会核对工作树，有变化记 `clean=false`、不能用作门禁）。第一张卡挑小的，主控全程盯着，跑完看各步的耗时和日志，顺了再给批次授权。

**别一上来就上重流程。** 例：一个任务写了 674 行的方案，规划比执行还久；改成一页任务卡加通用脚本以后，三张卡的里程碑一个多小时就做完了。

## `AGENTS.md` 写什么

按下面的顺序写，每节尽量短：
1. **项目概况：** 做什么，用什么技术。
2. **目录：** 每个目录一句话，写清关键文件和模块边界。
3. **按任务先读：** 做某一类事之前，先读哪个文件的哪一节。
4. **红线：**
   - master 只在用户批准后由主控合并；不强推，不改写已推送的历史；
   - 每个任务在自己的工作树和分支上做；
   - 开发只改任务卡允许的文件，不提交、不推送、不建或删分支，不装依赖，不改系统或全局配置；
   - 审查不改文件，不做 git 写操作，不构建；
   - 冻结的接口要改，就停下报告；
   - 规则文件只由用户和主控改：`AGENTS.md`、`CLAUDE.md` 和各 Agent 的配置目录；
   - 保持文件原有的编码和换行，不批量格式化；
   - 测试只用工作树里的临时目录，不写用户目录，不抢窗口焦点。
   再加上项目特有的几条。例：C++ 只写 ASCII，因为本机代码页会把中文读坏。
5. **构建和测试：** 唯一的入口；测试清单和大致耗时，不写精确的用例数（每张卡都会变）。测试分层和各层什么时候跑，按 oil-govern 的测试分层（`oil-govern/references/governance-guide.md` 第 2 节）。oil-crew 这一处是逐卡入口：全量门禁每轮由主控跑，门禁由 `task.ps1` 的 `test` 和 `squash` 核对，细节见 oil-crew 的 `tools.md`。
6. **多 Agent 任务：** 写"流程用 oil-crew"，再只写本项目不同的地方，比如默认的开发和审查组合（模型以执行器配置为准）、项目特有的卫生检查、测试的识别方式。用户要把完成的任务目录归档到别处的，写明归档位置、命名和收尾时要同步改的文档（见 `workflow.md` 的「收尾」）。另加一行声明本项目的记录文件（供批末收尾区分收尾卡和轻量核验）：
   - `记录文件：<路径或章节>，或写无`
   - 准入条件：程序、测试、Agent 提示词都不把它当规则输入。
   - 同一个文件里既有记录、又有现行规则或用户确认过的决定时，按章节声明。
   - 每批都会变的内容（测试数、本批归档位置）只写进记录文件。
7. **开发约定：** 写成 `## 开发约定（oil-dev）` 一节，格式见 `oil-govern/references/dev-profile.md`（各层测试命令、高风险路径、禁改路径）。

**维护：** 有新模块或新约定时，主控在 `snapshot` 之前同步进 `AGENTS.md`，用 `snapshot -Force` 提交，跟着这个任务一起测试、审查和合并。记录文件批末走轻量核验更新；批末要改 `AGENTS.md` 里没声明为记录的规则部分或其他规则文档时走收尾卡（见 `workflow.md` 的「收尾」）。文档和代码对不上时以代码为准。

## Windows 上的注意事项

- 系统级 `core.autocrlf=true` 时，在仓库的 `.git/config` 里设 `core.autocrlf=false`，写进去什么换行就提交什么换行。
- GUI 子系统的程序从命令行启动时，命令行不会等它退出。要等它退出、看它的日志，用 `Start-Process -Wait -RedirectStandardError <文件>`。
- 中文路径和带空格的路径，参数逐个传，不要拼成一个字符串。
- 测试只用所在工作树里的临时目录，不用系统临时目录，几个工作树同时跑测试才不会互相干扰。
