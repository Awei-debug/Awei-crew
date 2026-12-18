# 工具

## `task.ps1` 的命令

在工具目录里运行：`pwsh -NoProfile -File <oil-crew>\scripts\task.ps1 <命令> -Task <任务号> [-Root <工具目录>] [参数]`。

- `-Root` 默认当前目录（也可用 `-Repo` 临时覆盖 `crew.json` 的仓库路径）。工具目录缺少 `crew.json` 时退出码 2，并说明缺什么。

| 命令 | 做什么 |
|---|---|
| `start` | 从配置的主分支建分支 `agent/<任务号>` 和工作树 `wt\<任务号>`，记下基线，把任务卡模板复制成 `card.md`，并输出基线有没有测过（`BASE_TESTED` / `BASE_UNTESTED`，见下表） |
| `prompt` | 用技能的 `templates\<模板>.md` 生成 `prompts\<名>.md`，自动填入占位符；`{{PREV}}` 用最近一次有效审查（按派发时间，跳过缺少或无法解析 `started` 的记录）派发时的 `HEAD`，没有有效审查记录时退回倒数第二个快照（或 `base`） |
| `run` | 没有 Orca 时的回退：经 `run-delegate.ps1` 调用开发（写模式）或审查（只读模式），跑完自动 `check`，结果记进 `runs.<名>`；`-Resume` 续接；审查同样核对 `PROMPT_STALE` |
| `dispatch` | 用 Orca 开新会话，或用 `-Resume` / `-ResumeFrom <任务号>` 核对来源后续接；派发记进 `orca.runs.<名>`，回执存 `logs\<名>.dispatch.json`；审查时核对 `PROMPT_STALE`。见 `orca.md` |
| `collect` | Orca 送来 `worker_done` 后运行：报告原文存进 `logs\<名>.md`；审查读结论并用只读模式 `check`，开发核对工作树并按任务卡范围 `check`；结果写回 `orca.runs[<名>]`。还没交回时打印 `COLLECT_PENDING`，不写回。异常怎么恢复见 `orca.md` |
| `check` | 检查本轮的改动，见下 |
| `accept` | 记下主控对最晚一次 `NEEDS_CHANGES` 审查的接受：`accept -Name <审查名> -Items <分诊文件>`。条件：这次审查按派发时间最晚、已收集成功、派发时的代码树等于当前 `HEAD` 的树；`HEAD` 在最后快照上；所有审查记录的 `started` 都能解析；分诊文件存在且在本任务目录内 |
| `test` | 在工作树里跑 `crew.json` 的 `test_command`，输出进 `logs\<名>.log`，打印一行结论和用时，结果写进 `state.json` 的 `tests[<名>]`。开跑要求工作树干净、`HEAD` 在最后快照上，否则拒绝且不写记录；结束时工作树或 `HEAD` 有变化记 `clean=false` 与 `dirty_files`，不能用作门禁 |
| `snapshot` | `check` 通过后提交 `wip(<任务号>): <名>`；`-Force` 用于主控自己的改动，门禁只查主分支、HEAD 和分支，测试改名照常记下 |
| `squash` | 先过只读 `check` 并核对合并门禁：当前代码树和测试命令上至少有一条干净通过的 `test`；所有审查记录的 `started` 都能解析；按派发时间最晚的审查收集成功、在当前代码树上、结论为 `PASS` 或已 `accept`。放行后留备份分支 `agent/<任务号>-wip`，把基线之后的提交压成一个，核对树不变，打印快进合并命令。不自己合并，没有绕过参数；提交说明有多行时第二行须为空行 |
| `status` | 只读打印卡摘要、派发与测试明细（每条测试标明 `运行中`/`未完成`/`通过`/`失败`/`超时`/`已过期`/`旧格式`）、一行 `门禁：可合并（依据）` 或 `门禁：不可合并（原因）`，以及 6 列「各轮记录」表（`accept` 的审查注明已接受和分诊文件）；`-Task` 支持逗号分隔多卡，多卡时省略已合并卡的门禁和未收集派发（只看 `state.json` 判断未收集，报告已存而状态未写时提示同名重跑 `collect`），无 `state.json` 的卡打印 `STATUS <卡> 未开工`，末尾附最近一次派发的 Orca run；不调 Orca、不写文件（其余命令收到多个任务号报错退出码 2） |

- `run`、`dispatch` 可加 `-Role dev|review`。默认 agy=dev、codex=review。`dispatch` 按 `orca.last[执行器]` 续接，`run` 按 `sessions[执行器]` 续接。同一卡应为开发、审查选不同执行器。
- `dispatch` 可加 `-Model <id>`、`-Effort <low|medium|high|xhigh|max>`、`-ResumeFrom <任务号>`。开新会话时，按次参数覆盖 `oil-delegate\config.json` 的固定值，最终模型不能为空；`-Model` 须在当前执行器的 `models` 列表中登记，固定模型自动视为已登记。续接时 `-Model` 和 `-Effort` 只参与来源比对。`run` 等其他命令传这三个参数会报错。
- **运行记录：** `dispatch` 写进 `state.json` 的 `orca.runs.<名>`，`run` 写进 `runs.<名>`，在 `accept`、`squash` 门禁与 `status` 中一视同仁。`model` 一定有值（更早的旧记录可能是空串），`effort` 没有固定值也没传时记空串。续接时沿用来源记录的模型和强度，`resumed_from` 记来源卡号，跨卡时 `old_worktree` 记旧工作树，随后同卡续接时沿用该值。
- **测试命令哈希与基线：** `command_hash` 只算 `crew.json` 原始的 `test_command` 与 `python` 字段，不含它调用的外部测试入口脚本。这类脚本改过后，下一张卡 `start` 时主控不认 `BASE_TESTED`，照样跑 `test -Name base`。
- **输出：** 除 `status` 外，每个命令只打印结论，细节写进 `logs\` 和 `checks\`。
- **测试超时：** 主控在后台跑 `test` 时，后台命令的时限要大于 `crew.json` 的 `test_timeout_seconds`（默认 `1200` 秒），避免外层提前中断。`test` 正常结束时，测试命令留在后台的子孙进程也会被结束。
- **退出码：** 0 通过；1 检查、运行或测试没过；2 用法或环境出错（包括缺少 `crew.json`）。
- **状态锁：** 写 `state.json` 前先独占打开同目录的 `state.json.lock`，再原子替换（`status` 不加锁）；环境变量 `OIL_CREW_LOCK_WAIT_MS` 可设等锁上限（默认 `10000` 毫秒，只用于测试）。
- **模板：** `prompt -Template` 只用卡内的四个：开发 `dev`、返修 `fix`、审查 `review`、复审 `rereview`；其余模板见 `templates.md`。
- **提示词的占位符：** `RULES`（来自 `crew.json` 的 `rules`）、`TASK`、`WT`、`BRANCH`、`BASE`、`HEAD`、`PREV`、`CARD`、`STANDARD_REVIEW`、`STANDARD_REREVIEW`（只给 `review`、`rereview` 用：内联 `oil-code-review\references\standard.md` 的「首审」「复审」原文，找不到就报错、不写提示词）、`RENAMED_TESTS`（`review` 从 base 起、`rereview` 从 `{{PREV}}` 之后到当前快照为止各快照记下的 `TEST_RENAMED` 行，没有时整段不出现）自动填；`N`、`IDS`、`EXTRA`、`ITEMS` 分别来自 `-Round`、`-Ids`、`-Extra`、`-Items`。`-Template rereview` 必须传非空白的 `-Extra`（没有要补充的就写「无补充」），否则报错退出码 2 且不写提示词；任何模板下，`-Extra` 整段若是已存在的文件路径（相对路径与 `-Items` 同样从当前目录解析），报错退出码 2、不写提示词并提示改用 `(Get-Content -Raw -Encoding utf8 <文件>).Trim()`；正文里提到路径或含换行、引号、通配符等照常原样写入。`-Items` 收的是文件路径，相对工具目录，要写成 `tasks\<卡>\<文件>`。给了 `-Extra` 而模板没有 `{{EXTRA}}` 时直接报错。提示词超过 30000 字会被拒绝，因为它要作为命令行参数传给 agy。

| 结论或问题 | 含义 |
|---|---|
| `RESUME_REFUSED` | 续接记录或字段缺失、角色/模型/强度不同，或尝试跨卡续接审查会话。脚本在调用 Orca 和写状态前退出 |
| `WRONG_GIT_ROOT` | 开发报告首个非空行里的 Git 根目录和本卡工作树不同。跨卡派发当轮的报告缺路径时只提示 |
| `OLD_WORKTREE_CHANGED` | `old_worktree` 记录的旧工作树仍在，且有未提交的改动。旧目录还在但已无法确认为工作树根目录时只提示 |
| `STATE_LOCK_TIMEOUT` | 等 `state.json.lock` 超时，`state.json` 保持原样并退出（退出码 2） |
| `STATE_WRITE_FAILED` | `snapshot` / `squash` 已提交或 `dispatch` 已派出 worker 后写 `state.json` 失败（等锁超时或替换重试用完），不回滚外部操作。恢复：先确认这张卡没有别的命令在跑，再按这一行给出的提交号或 dispatch id 手工补 `state.json` 里对应的字段（`snapshot` 补 `head` 和 `snapshots`，`dispatch` 补 `orca.runs.<名>` 和 `orca.last`，其中除 dispatch id 外的 `runner`、`role`、`run`、`head`、`tree`、`model`、`effort`、`started` 以及续接时的 `resumed_from`、`old_worktree` 从回执 `logs\<名>.dispatch.json`、当时 `HEAD`/`HEAD^{tree}` 与派发参数补，`squash` 补 `head` 和 `squashed`）；不要重跑 `snapshot`/`dispatch`/`squash` 原命令，换个名字重派会多派一个 worker。另：`collect` 存好报告后若写状态失败（`STATE_LOCK_TIMEOUT` 或 `ERROR`），`status` 单卡模式会把它当成已收集，但状态里没有 `outcome` 和检查结果；多卡模式仍算未收集并提示同名重跑 `collect`；故障解除后用同一个 `-Name` 重跑 `collect` 即可（`collect` 允许同名重跑，会覆盖报告并补写状态） |
| `TEST_TIMEOUT` | `test` 超过 `test_timeout_seconds`：只结束本次启动的整棵进程树，`tests[<名>]` 记 `passed=false`、`result="timeout"`，退出码 1 |
| `BASE_TESTED` / `BASE_UNTESTED` | `start` 在同工具目录的其他任务里，找到 / 没找到基线代码树与当前测试命令哈希都匹配的干净通过记录；找到时写明 `<任务>/<名>` |
| `PROMPT_STALE` | 审查的 `dispatch` 或 `run`（含 `-Resume`）发现提示词里没有当前 `HEAD` 完整提交号；不派发、不写记录，退出码 1 |
| `GATE_REFUSED` | 合并门禁没过（条件见上表 `squash`），没建 `-wip` 分支，退出码 1。按打印的原因处理：旧格式测试记录重跑 `test`；审查记录缺 `started` 或无法解析时，在 `state.json` 补上再重跑 |
| `GATE_OK` | 合并门禁放行：`GATE_OK <审查名> PASS` 或 `GATE_OK <审查名> ACCEPTED <分诊文件>` |
| `ACCEPTED` / `ACCEPT_REFUSED` | `ACCEPTED <审查名>`：已记下接受时间和分诊文件。`ACCEPT_REFUSED <原因>`：条件（见上表 `accept`）不满足，不写记录，退出码 1；审查记录缺 `started` 或无法解析时，在 `state.json` 补上再重跑 |
| `REVIEW_VERDICT_CONFLICT` | codex 审查的 transcript 和 `worker_done` 各有结论且相互冲突；两份原文存进 `logs\<名>.transcript.md` 和 `logs\<名>.worker_done.md`，`collected_ok=false`，门禁拒收，退出码 1（恢复见 `orca.md`） |

## `round.ps1`：一轮一条命令

```powershell
pwsh -NoProfile -File <oil-crew>\scripts\round.ps1 review|dev -Task <任务号> -Round <轮次> [-Root <工具目录>] [-Repo <仓库>] [-Orca <命令>] [-Runner agy|codex] [-Model <id>] [-Effort <级别>] [-Extra <分诊说明>] [-Ids <问题编号>] [-Items <问题清单文件>] [-ResumeFrom <上一张卡>] [-Force] [-WaitMinutes <分钟>] [-PollSeconds <秒>]
```

- **两个子命令：** `review` 依次执行 `snapshot r<N>` → 生成提示词并派发审查（`r1-review` 开新会话，`r<N>-rereview` 续接）→ `test r<N>` → 等审查交回并 `collect`（默认 `-Runner codex`，`-WaitMinutes` 默认 30 分钟、`-PollSeconds` 默认 15 秒）；`dev` 生成提示词并派发开发（`r1-dev` 可用 `-ResumeFrom`，`r<N>-fix` 续接且必传 `-Items`），派完即结束不等待（默认 `-Runner agy`）。
- **参数与不变量：** `-Root`、`-Repo`、`-Orca`、`-Runner`、`-Model`、`-Effort`、`-Extra`、`-Ids`、`-Items`、`-ResumeFrom`、`-Force` 原样传给 `task.ps1` 子命令（`-Force` 只传给 `snapshot`）。`round.ps1` 不写 `state.json`，不调 Orca `check`，不做 `accept`/`squash`/合并/推送。
- **结论行：**
  - `ROUND_DISPATCHED <卡> <名字> dispatch=…`（已派发 / 早就派过）：只用于 `dev`，退出码 0。
  - `ROUND_DONE <卡> r<N> test=… review=…`：两边都有结果；测试干净通过且审查收集成功时退出码 0，否则 1（`NEEDS_CHANGES` 不算失败）。
  - `ROUND_STOPPED <卡> r<N> <步骤>：<原因>`：没走完，退出码 1 或 2，与出错的子命令一致，并说明处理完怎么接着跑。
- **重跑与停下规则（只看 `state.json`、`task.ps1 status`、git 与任务目录，不另存阶段）：**
  - **并发与测试：** 同卡 `round.lock` 已被占用（OS 文件句柄锁，进程被杀自动释放）或已有 `state=运行中` 的测试时，在快照和派发之前停。
  - **快照（`review`）：** `r<N>` 已有且 HEAD 在其上、工作树干净则跳过；HEAD 或工作树变了则停；`r<N>` 未建且最后一次开发派发未收集或收集未通过时，即使传了 `-Force` 也停；没有任何开发记录时，传了 `-Force` 也停。
  - **派发：** 当前快照上最晚派发的审查（口径同门禁，按 `started`）就是本轮固定名字则跳过；是别的名字则停；`state.json` 无记录但提示词或派发回执已存在时停，防重复派发。最晚的审查认不出属于哪个快照时也停。`dev`：当前 `HEAD` 上最晚派发的开发是别的名字则停；已有同名 Orca 记录则直接返回 `ROUND_DISPATCHED`（早就派过）。
  - **测试（`review`）：** 直接读 `task.ps1 status` 的 `state=` 和 `clean=`：已有干净通过的记录则跳过；有失败、超时或通过却弄脏工作树的则不自动重跑并计入未通过，提示手工复测可用名；只有未完成、已过期或旧格式时换下一个 `r<N>` 开头可用名重跑；测试命令报错未留下结果则停且不收集审查。
  - **收集（`review`）：** 状态里已有收集结果（无论成败）就不再收，避免清掉 `accept`；报告文件在但状态无收集结果则照常再收；`COLLECT_PENDING` 静默等待（收到 `escalation` 或超过 `-WaitMinutes` 立即停）；读不了 Orca 收件箱连续 3 次才停；其他错误立即停。

## 项目配置（`crew.json`）

放在工具目录根目录，由 `init.ps1` 生成或手工维护：

| 字段 | 必填 | 含义 |
|---|---|---|
| `schema_version` | 是 | 配置版本号（当前为 `1`） |
| `repo` | 是 | Git 仓库路径（`task.ps1 -Repo` 可覆盖） |
| `main_branch` | 否 | 主分支名（默认 `master`，如 `main`） |
| `python` | 是 | Python 解释器路径（供 `run-delegate.ps1`、`parse_run.py` 和命令中的 `{{PYTHON}}` 使用） |
| `test_command` | 是 | 测试命令（字符串，在工作树目录下通过 pwsh 执行；支持 `{{WT}}`、`{{PYTHON}}`、`{{REPO}}`、`{{ROOT}}`、`{{TASK}}`、`{{BRANCH}}`、`{{MAIN_BRANCH}}`）。按退出码判通过与否；若输出包含 `SUITE <名> ran=... failed=... skipped=... seconds=... OK\|FAILED` 行，则照旧汇总显示各套件耗时；`state.json` 的 `tests.<名>` 记 `passed`、`result`（`running`/`passed`/`failed`/`timeout`）、`commit`、`tree`、`command_hash`、`pid`、`pid_started`、`started`、`ended`、`clean` 与 `dirty_files` |
| `test_timeout_seconds` | 否 | 测试超时秒数（正整数，默认 `1200`；填 `0`、负数或非整数报错退出） |
| `rules` | 是 | 提示词里「先读哪份规则」的说明，填入模板的 `{{RULES}}`（可引用 `{{WT}}`） |
| `models` | 否 | 按执行器登记可用的模型 ID，如 `{"agy": ["gemini-4-neon-xhigh"], "codex": ["gpt-6.2-sol"]}` |
| `test_rules` | 否 | `check` 检查「不许删测试」的规则对象；省略或设为 `null` 时跳过该检查并在结论注明 `[跳过删测试检查：未配置 test_rules]` |
| `test_rules.file_pattern` | 配 `test_rules` 时必填 | 匹配测试文件相对路径（`/` 分隔）的正则，如 `(^\|/)tests/[^/]+\.py$` |
| `test_rules.name_pattern` | 配 `test_rules` 时必填 | 从测试文件行提取测试名的正则（优先取第 1 个非空捕获组），如 `^\s*def (test\w*)\s*\(` |
| `test_rules.assert_pattern` | 否 | 匹配断言行的正则（选行时不区分大小写，去首尾空白后按区分大小写的多重集比对）：测试名减少且旧版有匹配断言并都在时记 `TEST_RENAMED` 只提示不拦，少了旧断言或旧版没有任何匹配 `assert_pattern` 的断言行时判 `TEST_REMOVED`；测试名都在但少了旧断言时只提示不拦；省略时认不出改名，少测试名一律判 `TEST_REMOVED` |
| `test_rules.skip_pattern` | 否 | 覆盖内置的跳过测试行正则（内置覆盖 unittest、pytest、Vitest/Jest 常见跳过写法）；新增跳过行时判 `TEST_SKIPPED` 失败 |

## 初始化（`init.ps1`）

```powershell
pwsh -NoProfile -File <oil-crew>\scripts\init.ps1 -Root <工具目录> -Repo <仓库> [-MainBranch <分支>] [-Python <路径>] [-TestCommand <命令>] [-Rules <规则说明>] [-TestFilePattern <正则>] [-TestNamePattern <正则>] [-AssertPattern <正则>] [-NoTestRules] [-DryRun]
```

- 创建工具目录及 `tasks\`、`wt\`、`oil-delegate\`，写入 `crew.json` 和 `oil-delegate\config.json`（固定 `enabled_runners`、`runner_models`、`runner_efforts`、`roles`）。
- 已有目录和文件不覆盖，重复运行只补缺项；`-DryRun` 只列出要建、要写的项，不写任何文件或目录。
- 检查本机前提（只检查，不安装，不改 `AGENTS.md`），每缺一项打印一行 `MISSING ...`；检查哪些见 `setup.md` 的「init 做什么」。

## `check` 查什么

- 主分支没动过；HEAD 在最近的快照上，分支没换。
- 改动都在任务卡 `allow` 代码块列出的文件里；没删文件。
- 没删测试、没新增跳过；改名且文件内旧断言都在只提示（`TEST_RENAMED`），只改或少了旧断言只提示。按 `crew.json` 的 `test_rules` 识别，未配置时跳过并在结论注明。
- 改过的文本文件无 BOM；CRLF 只提示。
- `-ReadOnly`：什么都不许改，用于审查这类只读运行。

- 只有 `TEST_REMOVED`、`TEST_SKIPPED` 才需要主控核实，核实后用 `snapshot -Force` 提交。改名按文件内断言行多重集比对，不解析函数体：只有旧断言行确实消失时（如断言挪进辅助函数且文件内无同文旧断言）才会报 `TEST_REMOVED`；若同文件另有匹配 `assert_pattern` 的旧断言都在，删掉无断言用例也会记成 `TEST_RENAMED`，交审查逐个核对。
- 主控每轮还要补查项目特有的卫生（写在项目的 `AGENTS.md` 里）。
- 审查提示词里写明"这些主控已经查过"，审查就能把时间花在需要判断的地方。

## 回退：没有 Orca 时用 `run`

Orca 不可用时，`task.ps1 run` 经 `run-delegate.ps1` 调 oil-delegate，一条命令做完派发、等待和检查；方案挑刺、架构审查这类卡流程外的只读运行，直接用 `run-delegate.ps1 -Runner <执行器> -Mode read`，再用 `parse_run.py` 判结论。

### `run-delegate.ps1`：超时守护

oil-delegate 在 Windows 上超时后只杀它的直接子进程，所以外面加了一层守护（默认 60 分钟）。超时后：
1. 只结束本次自己启动的那棵进程树（通过作业对象与核对创建时间，不动无关进程）；
2. 同工作树路径下按路径匹配到或其他认不出归属的运行中进程不动，只列为 `not_killed` 写进输出（不再输出 `killed_leftover`）。

另外：
- oil-delegate 自己的超时比守护多 10 分钟，保证守护先触发。
- 启动前去掉 `HTTP_PROXY`、`HTTPS_PROXY`：Claude 桌面版会给子进程加上这两个变量，走那个代理时 agy 拉模型列表会超时。
- 长中文提示词逐个参数交给 .NET 转义，不经过 PowerShell 拼接。
- 传入 `-Root <工具目录>`（默认当前目录）：从 `<工具目录>\crew.json` 读 `python` 路径，并将 `--home` 设为 `<工具目录>\oil-delegate`。

### `parse_run.py`：一次运行的结论

从 `<工具目录>\oil-delegate\config.json`（可通过 `--config` 指定，默认当前目录下的 `oil-delegate\config.json`）读取 `runner_models`、`runner_efforts` 作为固定值，最后一行是结论，写进 `checks\<名>.run.txt`：

| 结论 | 含义 | 主控怎么办 |
|---|---|---|
| `RUN_OK` | 正常完成；执行器、模式、模型都和固定值一致 | 继续 |
| `GUARD_TIMEOUT` | 守护叫停了这次运行 | 停下，不重试 |
| `LAUNCH_FAILED` | 输出里没有结果 | `check` 显示没有改动时，才重试一次 |
| `RUN_FAILED` | CLI 报告失败 | 认证或额度出了问题就停下；启动时就失败、也没有改动的，重试一次 |
| `MODEL_MISMATCH` | 执行器、模式、模型或推理强度和固定值不一致 | 停下问用户，不默默换 |
| `CHECK_BY_HAND` | 输出读不出来；错误输出里有认证、额度、权限相关的字；续接后会话号对不上；审查最后一行不是 PASS 或 NEEDS_CHANGES | 主控自己看文件判断 |

- agy 启动时要先拉模型列表，网络慢时会超时，随后报"认不出模型"（`is not recognized as a known model`），其实模型名没错。这发生在开工之前，可以直接重试。

### 运行记录

oil-delegate 的 home 在工具目录的 `oil-delegate\`：`config.json` 固定执行器、角色和模型；每次运行在 `runs\<时间戳>\` 留下提示词、原始事件流、stderr、`output.md` 和 `result.json`，永不自动删除。结果以运行记录为准。

模型只固定在这个文件里，不改各个 CLI 的全局配置。
